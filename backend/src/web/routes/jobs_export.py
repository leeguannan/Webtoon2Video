"""PATCH v4.59 —— 批跑/重跑/清理、SSE、成片预览与导出、health路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from typing import Any, Iterator, Literal

from core.publish_copy import export_publish_copy_text, load_publish_copy
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    EpisodeRenderOptions,
    EpisodeResetRequest,
    EventSourceResponse,
    FileResponse,
    HTTPException,
    JobBatchRequest,
    JobError,
    ManifestManager,
    MemoryGateError,
    Path,
    Query,
    Response,
    RUN_MODES,
    RerunRequest,
    STAGE_IDS,
    StreamingResponse,
    _resolve_episode_dir,
    _resolve_export_mp4,
    json,
    s7_renderer,
    save_episode_render_options,
    tempfile,
    time,
    zipfile,
)

router = APIRouter()


@router.put("/api/episodes/{episode_id}/render-options")
async def put_episode_render_options(
    request: Request,
    episode_id: str, options: EpisodeRenderOptions
) -> dict[str, Any]:
    """保存单话片包选项到 ``episodes/ep_XXX/render_options.json``。"""
    view = request.app.state.view
    _series_id, episode_dir, _episode_no = _resolve_episode_dir(view, episode_id)
    save_episode_render_options(episode_dir, options)
    return {"episode_id": episode_id, "render_options": options.model_dump()}


@router.post("/api/jobs/batch")
async def submit_jobs(request: Request, payload: JobBatchRequest) -> dict[str, Any]:
    job_runner = request.app.state.runner
    if not payload.items:
        raise HTTPException(status_code=400, detail="任务列表为空")
    if payload.mode not in RUN_MODES:
        raise HTTPException(
            status_code=400,
            detail="mode 只支持 storyboard_prep / phase1_only / full_video",
        )
    for item in payload.items:
        if "series_id" not in item or "episode_no" not in item:
            raise HTTPException(
                status_code=400, detail="任务项需要 series_id 与 episode_no"
            )
    try:
        jobs = await job_runner.submit_batch(
            payload.items, mode=payload.mode, quality=payload.quality
        )
    except MemoryGateError as exc:
        # Patch v4.57：批量里某话的上一话记忆待确认 → 409 引导先确认。
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MEMORY_CONFIRMATION_REQUIRED",
                "message": str(exc),
                "blocking_episode_id": exc.blocking_episode_id,
                "blocking_episode_no": exc.blocking_episode_no,
                "blocking_status": exc.blocking_status,
            },
        ) from exc
    return {"jobs": jobs}


@router.post("/api/episodes/{episode_id}/rerun")
async def rerun_episode(request: Request, episode_id: str, payload: RerunRequest) -> dict[str, Any]:
    view = request.app.state.view
    job_runner = request.app.state.runner
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    if payload.mode not in RUN_MODES:
        raise HTTPException(
            status_code=400,
            detail="mode 只支持 storyboard_prep / phase1_only / full_video",
        )
    # Patch v4.53：可选终点阶段 —— 必须合法且不早于起点。
    if payload.to_stage is not None:
        if payload.to_stage not in STAGE_IDS:
            raise HTTPException(
                status_code=400, detail=f"to_stage 不合法：{payload.to_stage}"
            )
        if STAGE_IDS.index(payload.from_stage) > STAGE_IDS.index(payload.to_stage):
            raise HTTPException(
                status_code=400,
                detail=(
                    "to_stage 不能早于 from_stage："
                    f"{payload.from_stage} → {payload.to_stage}"
                ),
            )
    series_id, episode_no = located
    try:
        job = await job_runner.submit_episode(
            series_id,
            episode_no,
            from_stage=payload.from_stage,
            to_stage=payload.to_stage,
            mode=payload.mode,
            quality=payload.quality,
        )
    except MemoryGateError as exc:
        # Patch v4.57：上一话记忆待确认，禁止抢跑 S3/S4 → 409 Conflict。
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MEMORY_CONFIRMATION_REQUIRED",
                "message": str(exc),
                "blocking_episode_id": exc.blocking_episode_id,
                "blocking_episode_no": exc.blocking_episode_no,
                "blocking_status": exc.blocking_status,
            },
        ) from exc
    except JobError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job


@router.post("/api/episodes/{episode_id}/reset")
async def reset_episode(
    request: Request,
    episode_id: str, payload: EpisodeResetRequest
) -> dict[str, Any]:
    """清空该话指定阶段及其下游的产物与完成标记（Patch v4.1 Patch 21）。"""
    view = request.app.state.view
    job_runner = request.app.state.runner
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    if payload.from_stage not in STAGE_IDS or payload.from_stage == "s0_catalog":
        raise HTTPException(
            status_code=400, detail="只能从 S1 ~ S7 清理单话下游阶段"
        )
    state = job_runner.state_of(series_id, episode_no)
    if state.status in {"queued", "running"}:
        raise HTTPException(
            status_code=409, detail="该话正在后台执行任务，请等待完成后再清理"
        )
    try:
        summary = job_runner.reset_episode_from_stage(
            series_id,
            episode_no,
            payload.from_stage,
            include_human_storyboard=payload.include_human_storyboard,
        )
    except JobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "episode_id": episode_id,
        "from_stage": payload.from_stage,
        "cleared_stages": summary.get("cleared_stages", []),
        "removed_count": summary.get("removed_count", 0),
        "preserved_human_storyboard": bool(
            summary.get("preserved_human_storyboard")
        ),
        "stages": view.stage_progress(series_id, episode_no, state),
        "logs": list(state.logs),
    }


@router.post("/api/episodes/{episode_id}/cleanup-intermediates")
async def cleanup_episode_intermediates(request: Request, episode_id: str) -> dict[str, Any]:
    """一键清理本话过程文件，只保留最终成片（Patch v4.11）。"""
    view = request.app.state.view
    job_runner = request.app.state.runner
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    state = job_runner.state_of(series_id, episode_no)
    if state.status in {"queued", "running"}:
        raise HTTPException(
            status_code=409, detail="该话正在后台执行任务，请等待完成后再清理"
        )
    series_dir = view.registry.series_dir(series_id)
    manager = ManifestManager(series_dir, series_id=series_id)
    if manager.load(episode_no).archived:
        raise HTTPException(
            status_code=400, detail="该话已清理过过程文件（仅留成片）"
        )
    try:
        summary = manager.archive_episode_keep_video(episode_no)
    except FileNotFoundError as exc:
        # Patch v4.52：只有审片草稿、没有正式成片 → 明确拒绝归档。
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "episode_id": episode_id,
        "freed_bytes": summary["freed_bytes"],
        "kept_bytes": summary["kept_bytes"],
        "archived": True,
        "episode": view.episode_item(series_id, episode_no),
    }


@router.post("/api/series/{series_id}/cleanup-intermediates")
async def cleanup_series_intermediates(request: Request, series_id: str) -> dict[str, Any]:
    """批量清理作品下所有已出片话次的过程文件（Patch v4.11）。"""
    view = request.app.state.view
    job_runner = request.app.state.runner
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
    catalog = view.catalog(series_id)
    if catalog is None:
        raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    manager = ManifestManager(series_dir, series_id=series_id)
    cleaned_count = 0
    freed_bytes = 0
    skipped_episode_ids: list[str] = []
    for episode in catalog.episodes:
        episode_id = f"{series_id}_ep_{episode.episode_no:03d}"
        state = job_runner.state_of(series_id, episode.episode_no)
        if state.status in {"queued", "running"}:
            skipped_episode_ids.append(episode_id)
            continue
        if manager.load(episode.episode_no).archived:
            skipped_episode_ids.append(episode_id)
            continue
        try:
            summary = manager.archive_episode_keep_video(episode.episode_no)
        except (ValueError, FileNotFoundError):
            # 没有成片（含只有审片草稿）的话次直接跳过，不阻断整批清理。
            skipped_episode_ids.append(episode_id)
            continue
        cleaned_count += 1
        freed_bytes += int(summary["freed_bytes"])
    return {
        "cleaned_count": cleaned_count,
        "freed_bytes": freed_bytes,
        "skipped_episode_ids": skipped_episode_ids,
    }


@router.get("/api/episodes/{episode_id}/events")
async def episode_events(request: Request, episode_id: str) -> EventSourceResponse:
    job_runner = request.app.state.runner
    async def _generator() -> Iterator[dict[str, Any]]:
        async for event in job_runner.bus.stream(episode_id):
            yield {
                "event": str(event.get("type") or "message"),
                "data": json.dumps(event, ensure_ascii=False),
            }

    return EventSourceResponse(_generator())


@router.get("/api/episodes/{episode_id}/video")
async def episode_video(
    request: Request,
    episode_id: str,
    quality: Literal["auto", "draft", "final"] = Query("auto"),
):
    """内联播放成片（Patch v4.52）。

    ``auto``：优先 ``render_status.latest_quality`` 指向的那一版，
    两版都在时取修改时间较新的；``draft`` / ``final``：严格指定那一版。

    返回 ``FileResponse``（**不带 attachment**），浏览器 ``<video>`` 可直接
    播放并支持 Range 拖动进度条。
    """
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    status = view.episode_render_status(series_id, episode_no, episode_dir)
    out_dir = episode_dir / "07_out"
    final_path: Path | None = None
    draft_path: Path | None = None
    if out_dir.is_dir():
        finals = sorted(
            p for p in out_dir.glob("*.mp4") if p.is_file() and p.stat().st_size > 0
        )
        if finals:
            final_path = finals[0]
        draft_dir = out_dir / "_draft"
        drafts = (
            sorted(
                p
                for p in draft_dir.glob("*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if draft_dir.is_dir()
            else []
        )
        if drafts:
            draft_path = drafts[0]
    exports_dir = view.registry.series_dir(series_id) / "exports"
    if final_path is None and exports_dir.is_dir():
        exports = sorted(
            p
            for p in exports_dir.glob(f"EP{episode_no:03d}_*.mp4")
            if p.is_file() and p.stat().st_size > 0
        )
        if exports:
            final_path = exports[0]

    if quality == "draft":
        target = draft_path
    elif quality == "final":
        target = final_path
    else:
        latest = str(status.get("latest_quality") or "")
        if latest == "draft" and draft_path is not None:
            target = draft_path
        elif latest == "final" and final_path is not None:
            target = final_path
        elif draft_path is not None and final_path is None:
            target = draft_path
        else:
            target = final_path or draft_path
    if target is None or not target.is_file():
        raise HTTPException(status_code=404, detail="尚未生成可播放的成片")
    return FileResponse(target, media_type="video/mp4")


@router.get("/api/episodes/{episode_id}/export")
async def export_episode(
    request: Request,
    episode_id: str,
    format: str = Query("mp4"),
    quality: Literal["auto", "draft", "final"] = Query("auto"),
):
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    if format == "mp4":
        # Patch v4.52：quality 决定下载正式版还是审片草稿版。
        status = view.episode_render_status(series_id, episode_no, episode_dir)
        path, filename = _resolve_export_mp4(
            episode_dir, episode_id, episode_no, status, quality
        )
        media_type = "video/mp4"
    elif format == "ass":
        path = episode_dir / "06_plan" / "subtitles.ass"
        filename = path.name
        media_type = "text/x-ssa"
    elif format == "script":
        path = episode_dir / "04_script" / "script_readable.md"
        filename = path.name
        media_type = "text/markdown; charset=utf-8"
    elif format == "publish":
        # Patch v4.67：发布文案是动态拼装的（标题 + 简介 + #标签），不落第二份文件，
        # 直接按保存的那份 publish_copy.json 导出纯文本。
        publish_copy = load_publish_copy(episode_dir)
        if publish_copy is None:
            raise HTTPException(status_code=404, detail="尚未生成发布文案")
        filename = f"publish_copy_{episode_id}.txt"
        return Response(
            content=export_publish_copy_text(publish_copy),
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            },
        )
    else:
        raise HTTPException(
            status_code=400, detail="format 只支持 mp4 / ass / script / publish"
        )
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"文件尚未生成：{path.name}")
    return FileResponse(
        path, media_type=media_type, filename=filename, content_disposition_type="attachment"
    )


@router.get("/api/series/{series_id}/export-zip")
async def export_series_zip(request: Request, series_id: str) -> StreamingResponse:
    view = request.app.state.view
    catalog = view.catalog(series_id)
    if catalog is None:
        raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    entries: list[tuple[str, Path]] = []
    for episode in catalog.episodes:
        path = s7_renderer.out_dir_for(series_dir, episode.episode_no) / (
            f"{episode.episode_id}.mp4"
        )
        if path.is_file():
            entries.append((f"{episode.episode_id}.mp4", path))
    if not entries:
        raise HTTPException(status_code=404, detail="该作品还没有已渲染的成片")

    def _stream() -> Iterator[bytes]:
        with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as buffer:
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
                for arcname, path in entries:
                    archive.write(path, arcname)
            buffer.seek(0)
            while True:
                chunk = buffer.read(256 * 1024)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(
        _stream(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{series_id}_videos.zip"'
        },
    )


@router.get("/api/health")
async def health(request: Request) -> dict[str, Any]:
    view = request.app.state.view
    return {
        "ok": True,
        "workspace": str(request.app.state.config.workspace_root()),
        "series": len(view.series_ids()),
        "time": time.time(),
    }
