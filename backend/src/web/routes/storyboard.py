"""PATCH v4.59 —— 镜头编排、Reset/Generate/BGM 建议、格级识图纠偏路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Request

from typing import Any

from core import panel_edit, panel_narration, review_marks
from core.io_utils import write_json_atomic, write_text_atomic
from core.manifest import ManifestManager
from web.episode_locks import ensure_episode_idle_for_edit, episode_edit_lock
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    EpisodeStoryboard,
    FileResponse,
    HTTPException,
    JobError,
    PANEL_MEDIA_TYPES,
    PANEL_SUFFIXES,
    PanelCropRequest,
    PanelFlagRequest,
    PanelNarrationRequest,
    PanelReviewRequest,
    PanelSplitRequest,
    Path,
    Query,
    STORYBOARD_MODES,
    StoryboardGenerateRequest,
    StoryboardUpdateRequest,
    VisionReplaceSpeakerRequest,
    _load_episode_vision,
    _panel_thumbnail,
    _storyboard_payload,
    _validate_storyboard_scenes,
    json,
    s3b_scenes,
    to_simplified_chinese,
)

router = APIRouter()


@router.get("/api/episodes/{episode_id}/storyboard")
async def get_storyboard(request: Request, episode_id: str) -> dict[str, Any]:
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    vision = _load_episode_vision(episode_dir)
    if vision is None:
        raise HTTPException(
            status_code=404, detail="该话还没有 Stage 3 视觉结果，无法编排镜头组"
        )
    storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
    storyboard = s3b_scenes.load_storyboard(storyboard_path)
    if storyboard is None:
        # 首次打开：自动聚类并落盘，后续人工编辑与重置都基于这份文件。
        # Patch v4.21：这是**规则切幕的占位编排**，标记出来，Stage 4 拿到
        # 后会自动升级成语义切幕一次（前端预览不该把语义切幕绕过）。
        storyboard = s3b_scenes.auto_build_storyboard(episode_id, vision)
        storyboard = storyboard.model_copy(update={"auto_strategy": "rule"})
        s3b_scenes.save_storyboard(storyboard, storyboard_path)
    # Patch v4.20：分镜页不列出纯文字卡（章节标题条 / 字幕条）——它们不是
    # 剧情画面，留在幕里只会被 Stage 6 渲成成片里用户没配过的一帧。
    storyboard = s3b_scenes.strip_text_cards_from_storyboard(storyboard, vision)
    return _storyboard_payload(view, storyboard, episode_id, series_id, episode_no)


@router.put("/api/episodes/{episode_id}/storyboard")
async def save_storyboard(
    request: Request,
    episode_id: str, payload: StoryboardUpdateRequest
) -> dict[str, Any]:
    view = request.app.state.view
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        vision = _load_episode_vision(episode_dir)
        if vision is None:
            raise HTTPException(status_code=404, detail="该话还没有 Stage 3 视觉结果")
        valid_panel_ids = {panel.panel_id for panel in vision.panels}
        storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
        existing_storyboard = s3b_scenes.load_storyboard(storyboard_path)
        scenes = _validate_storyboard_scenes(
            payload.scenes,
            valid_panel_ids,
            existing_scenes=existing_storyboard.scenes if existing_storyboard else None,
        )
        # 人工保存一律标记 source="human"，此后自动流程与 reset 之外绝不覆写。
        storyboard = EpisodeStoryboard(
            episode_id=episode_id, source="human", scenes=scenes
        )
        s3b_scenes.save_storyboard(storyboard, storyboard_path)
        return _storyboard_payload(
            view, storyboard, episode_id, series_id, episode_no
        )


@router.post("/api/episodes/{episode_id}/storyboard/reset")
async def reset_storyboard(request: Request, episode_id: str) -> dict[str, Any]:
    view = request.app.state.view
    # Patch v4.85 P1-2：reset 会直接读 vision.json 重写 storyboard.json，
    # 必须与其它分镜写接口共用单话编辑锁与运行态 409 防护。
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        vision = _load_episode_vision(episode_dir)
        if vision is None:
            raise HTTPException(status_code=404, detail="该话还没有 Stage 3 视觉结果")
        storyboard = s3b_scenes.auto_build_storyboard(episode_id, vision)
        # Patch v4.21：重置同样产出规则切幕的占位编排，标记后 Stage 4 会升级一次。
        storyboard = storyboard.model_copy(update={"auto_strategy": "rule"})
        storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
        s3b_scenes.save_storyboard(storyboard, storyboard_path)
        # Patch v4.21：重置返回前与 GET 保持同一口径——不列出纯文字卡。
        storyboard = s3b_scenes.strip_text_cards_from_storyboard(storyboard, vision)
        return _storyboard_payload(view, storyboard, episode_id, series_id, episode_no)


@router.post("/api/episodes/{episode_id}/storyboard/generate")
async def generate_from_storyboard(
    request: Request,
    episode_id: str, payload: StoryboardGenerateRequest
) -> dict[str, Any]:
    view = request.app.state.view
    job_runner = request.app.state.runner
    # Patch v4.85 P1-2：参数错误提前 400，不占锁。
    if payload.mode not in STORYBOARD_MODES:
        raise HTTPException(
            status_code=400, detail="mode 只支持 phase1_only / full_video"
        )
    # generate 在入队前就会改写 storyboard.json：必须由编辑锁串行化，并在
    # running/queued 时先被 guard 以 409 拦下，不能先篡改磁盘再报错。
    # submit_episode 不获取 episode_edit_lock，锁内 await 不会死锁。
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        vision = _load_episode_vision(episode_dir)
        if vision is None:
            raise HTTPException(status_code=404, detail="该话还没有 Stage 3 视觉结果")
        storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
        if payload.scenes:
            # 带 scenes：先按人工编排保存（source="human"），再入队重跑。
            valid_panel_ids = {panel.panel_id for panel in vision.panels}
            existing_storyboard = s3b_scenes.load_storyboard(storyboard_path)
            scenes = _validate_storyboard_scenes(
                payload.scenes,
                valid_panel_ids,
                existing_scenes=existing_storyboard.scenes if existing_storyboard else None,
            )
            storyboard = EpisodeStoryboard(
                episode_id=episode_id, source="human", scenes=scenes
            )
            s3b_scenes.save_storyboard(storyboard, storyboard_path)
        else:
            storyboard = s3b_scenes.load_storyboard(storyboard_path)
            if storyboard is None:
                storyboard = s3b_scenes.auto_build_storyboard(episode_id, vision)
                # Patch v4.21：同上，标记为规则切幕占位，等 Stage 4 升级。
                storyboard = storyboard.model_copy(update={"auto_strategy": "rule"})
                s3b_scenes.save_storyboard(storyboard, storyboard_path)
        try:
            job = await job_runner.submit_episode(
                series_id,
                episode_no,
                from_stage="s4_scriptwriter",
                mode=payload.mode,
            )
        except JobError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "job": job,
            "storyboard": _storyboard_payload(
                view, storyboard, episode_id, series_id, episode_no
            ),
        }


@router.post("/api/episodes/{episode_id}/storyboard/suggest-bgm")
async def suggest_episode_bgm(request: Request, episode_id: str) -> dict[str, Any]:
    """对存量话次一键补全各幕 AI 配乐建议（只写 mood/suggestion，不动人工 bgm）。"""
    view = request.app.state.view
    # Patch v4.85 P1-2：suggest-bgm 会覆盖 storyboard.json，改为 async 并纳入
    # 单话编辑锁 + 运行态 409 防护，避免与并发保存或后台任务互相覆盖。
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
        storyboard = s3b_scenes.load_storyboard(storyboard_path)
        if storyboard is None:
            vision = _load_episode_vision(episode_dir)
            if vision is None:
                raise HTTPException(
                    status_code=404, detail="该话还没有分镜，无法生成配乐建议"
                )
            storyboard = s3b_scenes.auto_build_storyboard(episode_id, vision)
        else:
            vision = _load_episode_vision(episode_dir)
        storyboard = s3b_scenes.suggest_storyboard_bgm(storyboard, vision)
        s3b_scenes.save_storyboard(storyboard, storyboard_path)
        return _storyboard_payload(view, storyboard, episode_id, series_id, episode_no)


@router.get("/api/episodes/{episode_id}/panels/{filename}")
async def get_episode_panel_file(
    request: Request,
    episode_id: str,
    filename: str,
    w: int | None = Query(default=None, ge=64, le=800),
) -> FileResponse:
    """按文件名回源一话的分镜图（Storyboard 缩略图与识图复核共用）。

    Patch v4.25：可选查询参数 ``w``（64~800）——带上就返回按该宽度
    等比缩小的 JPEG 缩略图（只缩不放，缓存在 ``02_panels/.thumbs/``），
    不带则原样返回高清原图。
    """
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    safe_name = Path(filename).name  # 只取文件名，防路径穿越
    suffix = Path(safe_name).suffix.lower()
    if suffix not in PANEL_SUFFIXES:
        raise HTTPException(status_code=404, detail="不支持的图片格式")
    path = view.episode_dir(series_id, episode_no) / "02_panels" / safe_name
    if not path.is_file():
        raise HTTPException(
            status_code=404, detail=f"找不到分镜图片：{safe_name}"
        )
    if w is None:
        return FileResponse(
            path,
            media_type=PANEL_MEDIA_TYPES.get(suffix, "application/octet-stream"),
            filename=safe_name,
            content_disposition_type="inline",
        )
    thumb_path, thumb_type = _panel_thumbnail(path, w)
    return FileResponse(
        thumb_path,
        media_type=thumb_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.patch("/api/episodes/{episode_id}/panels/{panel_id}/review")
async def set_panel_review(
    request: Request,
    episode_id: str,
    panel_id: str,
    payload: PanelReviewRequest,
) -> dict[str, Any]:
    """标记 / 取消「这一格已经人工逐格核对过」（Patch v4.76）。

    只写话次根目录的 ``panel_review_marks.json``，**不碰** ``vision.json``：

    * 核对进度是人的工作痕迹，不该和识图结果混在一起，也不该被一次
      ``reset_from_stage("s3_vision")`` 顺手清掉；
    * 重跑识图后如果确实要重新核对，用户逐格取消勾选即可。

    合法性与"有没有识图"无关——Stage 2 刚切完图也可以先标，方便边切边筛废格。
    """
    async with _episode_edit_guard(request, episode_id) as (
        _series_id,
        _episode_no,
        episode_dir,
    ):
        return review_marks.set_panel_reviewed(
            episode_dir, panel_id, bool(payload.reviewed)
        )


@router.put("/api/episodes/{episode_id}/panels/{panel_id}/narration")
async def set_panel_narration(
    request: Request,
    episode_id: str,
    panel_id: str,
    payload: PanelNarrationRequest,
) -> dict[str, Any]:
    """写入 / 更新「这一格必须有旁白」的人工标注（Patch v4.79）。

    只写话次根目录的 ``panel_narration.json``，**不碰** ``vision.json``：

    * 纯字卡按 v3.2 契约不进画面池，模型不会给它写句子；人工在这里写一句，
      Stage 4 定稿时会**原样**生成一条 beat，并让这一格作为画面出镜；
    * 空文本是合法标注——意思是「这一格要讲，但话由 AI 来写」；
    * 标注是人的意图，重跑 Stage 3 不该把它清掉。

    撤销标注请调 ``DELETE``。
    """
    async with _episode_edit_guard(request, episode_id) as (
        _series_id,
        _episode_no,
        episode_dir,
    ):
        vision = _load_episode_vision(episode_dir)
        if vision is not None and panel_id not in {
            str(panel.panel_id) for panel in vision.panels
        }:
            # 有识图结果却找不到这一格：多半是手滑写错 ID，早点拒绝别落一份脏标注。
            raise HTTPException(status_code=404, detail=f"这一话没有这一格：{panel_id}")
        try:
            return panel_narration.save_panel_narration(
                episode_dir, panel_id, payload.text
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/episodes/{episode_id}/panels/{panel_id}/narration")
async def clear_panel_narration(request: Request, episode_id: str, panel_id: str) -> dict[str, Any]:
    """撤销「这一格必须有旁白」的标注（回到按 AI 判断）。"""
    async with _episode_edit_guard(request, episode_id) as (
        _series_id,
        _episode_no,
        episode_dir,
    ):
        return panel_narration.clear_panel_narration(episode_dir, panel_id)


def _clean_characters(names: list[str]) -> list[str]:
    """Patch v4.77：出镜人物规范化——去空、去重、保序，不做繁简转换。"""
    out: list[str] = []
    for raw in names:
        name = str(raw or "").strip()
        if name and name not in out:
            out.append(name)
    return out


@router.patch("/api/episodes/{episode_id}/panels/{panel_id}")
async def flag_panel(
    request: Request,
    episode_id: str, panel_id: str, payload: PanelFlagRequest
) -> dict[str, Any]:
    async with _episode_edit_guard(request, episode_id) as (
        _series_id,
        _episode_no,
        episode_dir,
    ):
        vision_path = episode_dir / "03_vision" / "vision.json"
        if not vision_path.is_file():
            # Patch v4.70：只跑到 Stage 2 时也能预先标废格／取消跳过。
            # 画面描述与对白依赖 Stage 3 的识图结果，此刻没有可改的对象，
            # 明确拒绝而不是静默丢弃用户输入。
            return _flag_panel_without_vision(episode_dir, panel_id, payload)
        data = json.loads(vision_path.read_text(encoding="utf-8"))
        panels = data.get("panels") or []
        matched = False
        updated: dict[str, Any] = {}
        for panel in panels:
            panel_id_value = str(panel.get("panel_id") or "")
            digits_panel = "".join(ch for ch in panel_id_value if ch.isdigit())
            digits_target = "".join(ch for ch in panel_id if ch.isdigit())
            if panel_id_value == panel_id or (
                digits_panel and digits_panel == digits_target
            ):
                if payload.is_transition_blank is not None:
                    panel["is_transition_blank"] = bool(payload.is_transition_blank)
                edited = False
                if payload.scene_summary is not None:
                    panel["scene_summary"] = to_simplified_chinese(
                        payload.scene_summary.strip()
                    )
                    edited = True
                if payload.dialogues is not None:
                    new_dialogues: list[dict[str, Any]] = []
                    for item in payload.dialogues:
                        text = to_simplified_chinese(item.text.strip())
                        if not text:
                            continue
                        new_dialogues.append(
                            {
                                "speaker_guess": to_simplified_chinese(
                                    item.speaker_guess.strip()
                                ),
                                "text": text,
                                "emotion": item.emotion,
                                # Patch v4.76：原文原样带回——人工只改译文时绝不能
                                # 顺手把校对用的原文抹掉。原文不做繁简转换。
                                "original_text": (item.original_text or "").strip(),
                            }
                        )
                    panel["dialogues"] = new_dialogues
                    edited = True
                if payload.characters is not None:
                    # Patch v4.77：人工标记的「画面出镜人物」。规范化走 normalize
                    # 同一套口径（去空、去重、保序），不排序也不做繁简转换——
                    # 这里放的是作品角色档案里的名字，动了就会和档案对不上。
                    panel["characters"] = _clean_characters(payload.characters)
                    edited = True
                # 人工刚亲手校对过该格 → 清除识图存疑告警。
                if payload.clear_warnings or edited:
                    panel["vision_warnings"] = []
                updated = {
                    "panel_id": str(panel.get("panel_id") or panel_id),
                    "is_transition_blank": bool(panel.get("is_transition_blank")),
                    "scene_summary": str(panel.get("scene_summary") or ""),
                    "dialogues": list(panel.get("dialogues") or []),
                    "vision_warnings": list(panel.get("vision_warnings") or []),
                    "characters": list(panel.get("characters") or []),
                    "has_vision": True,
                }
                matched = True
                break
        if not matched:
            raise HTTPException(status_code=404, detail=f"找不到分镜：{panel_id}")
        write_json_atomic(vision_path, data)
        if not updated:
            updated = {
                "panel_id": panel_id,
                "is_transition_blank": False,
                "scene_summary": "",
                "dialogues": [],
                "vision_warnings": [],
                "has_vision": True,
            }
        return updated


def _flag_panel_without_vision(
    episode_dir: Path, panel_id: str, payload: PanelFlagRequest
) -> dict[str, Any]:
    """Stage 2 之后、Stage 3 之前的「预先标记」通道（Patch v4.70）。

    ``02_panels/panels.json`` 是 Stage 2 的事实来源，``stages.s3_vision.blank_panel_ids``
    直接读它的 ``is_transition_blank`` 并在识图时跳过——所以在跑 S3 之前先把
    废格标好是有效的，且能让 S3 少跑几十格。
    """
    if (
        payload.scene_summary is not None
        or payload.dialogues is not None
        or payload.characters is not None
    ):
        raise HTTPException(
            status_code=400,
            detail="请先运行 Stage 3 视觉抽取后再编辑画面描述、台词与出镜人物",
        )
    if payload.is_transition_blank is None:
        raise HTTPException(status_code=404, detail="该话还没有 Stage 3 视觉结果")
    panels_dir = panel_edit.panels_dir_for(episode_dir)
    data = panel_edit.load_manifest(panels_dir)
    items = panel_edit.manifest_items(data)
    entry = panel_edit.find_manifest_entry(items, panel_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"找不到分镜：{panel_id}")
    entry["is_transition_blank"] = bool(payload.is_transition_blank)
    payload_data = dict(data)
    payload_data["panels"] = items
    payload_data["panel_count"] = len(items)
    write_json_atomic(panel_edit.manifest_path(panels_dir), payload_data)
    return {
        "panel_id": str(entry.get("panel_id") or panel_id),
        "is_transition_blank": bool(entry.get("is_transition_blank")),
        "scene_summary": "",
        "dialogues": [],
        "vision_warnings": [],
        "has_vision": False,
    }


# ---------------------------------------------------------------------------
# Patch v4.70：Stage 2 审图期的单格改图（框选裁剪 / 还原 / 横向拆分 / 撤销）
# ---------------------------------------------------------------------------
def _locate_episode(request: Request, episode_id: str) -> tuple[str, int, Path]:
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    return series_id, episode_no, view.episode_dir(series_id, episode_no)


def _reset_downstream_vision(
    request: Request, series_id: str, episode_no: int, episode_dir: Path
) -> bool:
    """改图后让旧识图失效。

    原图变了而 ``03_vision/vision.json`` 还是老图的结果，下游会「图与描述错位」
    ——比清空更危险。这里从 ``s3_vision`` 起清理（``02_panels`` 在它上游，
    由 ``ManifestManager.reset_from_stage`` 的阶段顺序天然保护，绝不会被删）。
    """
    view = request.app.state.view
    has_vision = (episode_dir / "03_vision" / "vision.json").is_file()
    if not has_vision:
        return False
    manager = ManifestManager(
        view.registry.series_dir(series_id), series_id=series_id
    )
    manager.reset_from_stage(
        episode_no, "s3_vision", include_human_storyboard=False
    )
    return True


def _panel_payload(panels_dir: Path, panel_id: str) -> dict[str, Any]:
    """改图后回传给前端的该格最新状态。"""
    data = panel_edit.load_manifest(panels_dir)
    items = panel_edit.manifest_items(data)
    entry = panel_edit.find_manifest_entry(items, panel_id) or {}
    return {
        "panel_id": str(entry.get("panel_id") or panel_id),
        "width": int(entry.get("width") or 0),
        "height": int(entry.get("height") or 0),
        "source_slice_range": list(entry.get("source_slice_range") or [0, 0]),
        "is_tall_panel": bool(entry.get("is_tall_panel")),
        "is_transition_blank": bool(entry.get("is_transition_blank")),
        "has_original_backup": panel_edit.has_original_backup(panels_dir, panel_id),
        "has_vision": False,
    }


@asynccontextmanager
async def _episode_edit_guard(
    request: Request, episode_id: str
) -> AsyncIterator[tuple[str, int, Path]]:
    """Patch v4.84：单话写操作的互斥锁 + 运行态冲突防护。

    先在锁外定位话次（404 不占锁），再以规范话次 ID（``series_ep_NNN``）加锁；
    409 运行态检查放在锁内，保证检查与随后的读改写之间不会有别的写请求插队。
    """
    series_id, episode_no, episode_dir = _locate_episode(request, episode_id)
    runner = getattr(request.app.state, "runner", None)
    lock_key = episode_id
    episode_id_fn = getattr(runner, "episode_id", None)
    if callable(episode_id_fn):
        lock_key = str(episode_id_fn(series_id, episode_no))
    async with episode_edit_lock(lock_key):
        ensure_episode_idle_for_edit(runner, lock_key)
        yield series_id, episode_no, episode_dir


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """读取 JSON 对象；文件缺失、损坏或不是对象时返回 ``None``（不动原文件）。"""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _sidecar_panels(data: dict[str, Any]) -> dict[str, Any]:
    """取 sidecar 的 ``panels`` 映射；兼容早期平铺写法（跳过元字段）。"""
    raw = data.get("panels")
    if isinstance(raw, dict):
        return raw
    return {
        str(key): value
        for key, value in data.items()
        if str(key) not in {"version", "panel_count"}
    }


def _remap_review_marks(
    episode_dir: Path, id_mapping: dict[str, list[str]], panel_count: int
) -> None:
    """拆分后重映射逐格核对进度（Patch v4.84）。

    * 未拆分格 → 平移后的新 ID，``at`` 等原样保留；
    * 被拆分格 → 取消已核对（旧 mark 丢弃，新拆两格都没有 mark）；
    * 未知 / 已过期的旧条目保守保留，不误删；
    * 重映射后一条 mark 都没有 → 删文件（与 ``review_marks`` 语义一致）。
    """
    path = review_marks.review_marks_path(episode_dir)
    data = _read_json_object(path)
    if data is None:
        return
    raw = _sidecar_panels(data)
    remapped: dict[str, Any] = {}
    stale: list[tuple[str, Any]] = []
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        panel_key = str(key)
        new_ids = id_mapping.get(panel_key)
        if new_ids is None:
            stale.append((panel_key, value))
        elif len(new_ids) == 1:
            remapped[new_ids[0]] = value
        # len(new_ids) > 1：被拆分，取消已核对标记
    for panel_key, value in stale:
        remapped.setdefault(panel_key, value)
    if not remapped:
        path.unlink(missing_ok=True)
        return
    write_json_atomic(
        path,
        {
            "version": review_marks.REVIEW_MARKS_VERSION,
            "panel_count": panel_count,
            "panels": remapped,
        },
    )


def _remap_panel_narration(
    episode_dir: Path, id_mapping: dict[str, list[str]], panel_count: int
) -> None:
    """拆分后重映射本格旁白标注（Patch v4.84）。

    * 未拆分格 → 平移后的新 ID，手写文案与 ``at`` 原样保留；
    * 被拆分格 → 原标注迁移到拆分后的首格 ``new_ids[0]``；
    * 未知 / 已过期的旧条目保守保留；
    * 重映射后一条标注都没有 → 删文件。
    """
    path = panel_narration.panel_narration_path(episode_dir)
    data = _read_json_object(path)
    if data is None:
        return
    raw = _sidecar_panels(data)
    remapped: dict[str, Any] = {}
    stale: list[tuple[str, Any]] = []
    for key, value in raw.items():
        panel_key = str(key)
        new_ids = id_mapping.get(panel_key)
        if new_ids:
            remapped[new_ids[0]] = value
        else:
            stale.append((panel_key, value))
    for panel_key, value in stale:
        remapped.setdefault(panel_key, value)
    if not remapped:
        path.unlink(missing_ok=True)
        return
    write_json_atomic(
        path,
        {
            "version": panel_narration.PANEL_NARRATION_VERSION,
            "panel_count": panel_count,
            "panels": remapped,
        },
    )


def _remap_human_storyboard(
    episode_dir: Path, id_mapping: dict[str, list[str]]
) -> str | None:
    """按 ``id_mapping`` 展平替换人工分镜各幕的 ``scene.panel_ids``。

    仅当 ``04_script/storyboard.json`` 存在且 ``source == "human"`` 时改写；
    其余字段（``locked_quotes`` / ``user_note`` 等）原样不动。返回写回后的
    文本，供调用方在 ``_reset_downstream_vision`` 删除它后恢复。
    """
    path = episode_dir / "04_script" / "storyboard.json"
    data = _read_json_object(path)
    if data is None or data.get("source") != "human":
        return None
    scenes = data.get("scenes")
    if isinstance(scenes, list):
        for scene in scenes:
            if not isinstance(scene, dict):
                continue
            panel_ids = scene.get("panel_ids")
            if not isinstance(panel_ids, list):
                continue
            flattened: list[Any] = []
            for panel_id in panel_ids:
                new_ids = id_mapping.get(str(panel_id))
                if new_ids:
                    flattened.extend(new_ids)
                else:
                    flattened.append(panel_id)
            scene["panel_ids"] = flattened
    write_json_atomic(path, data)
    return path.read_text(encoding="utf-8")


def _sync_sidecars_after_split(
    episode_dir: Path,
    id_mapping: dict[str, list[str]],
    panel_count: int,
) -> str | None:
    """拆分成功后同步三份 sidecar，返回改写后的人工分镜文本（若有）。"""
    if not id_mapping:
        return None
    _remap_review_marks(episode_dir, id_mapping, panel_count)
    _remap_panel_narration(episode_dir, id_mapping, panel_count)
    return _remap_human_storyboard(episode_dir, id_mapping)


def _restore_text_file(path: Path, text: str) -> None:
    """把此前读到的文本原子写回（用于下游 reset 删掉人工分镜后的恢复）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, text)


@router.post("/api/episodes/{episode_id}/panels/{panel_id}/crop")
async def crop_panel(
    request: Request, episode_id: str, panel_id: str, payload: PanelCropRequest
) -> dict[str, Any]:
    """框选裁剪主体并覆盖 ``02_panels`` 原图（方式 A，Patch v4.70）。"""
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        panels_dir = panel_edit.panels_dir_for(episode_dir)
        try:
            result = panel_edit.crop_panel_image(panels_dir, panel_id, payload.box)
        except panel_edit.PanelEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        reset_downstream = _reset_downstream_vision(
            request, series_id, episode_no, episode_dir
        )
        panel = _panel_payload(panels_dir, str(result.get("panel_id") or panel_id))
        panel["has_original_backup"] = bool(result.get("has_original_backup"))
        return {"panel": panel, "reset_downstream": reset_downstream}


@router.post("/api/episodes/{episode_id}/panels/{panel_id}/restore")
async def restore_panel(
    request: Request, episode_id: str, panel_id: str
) -> dict[str, Any]:
    """把某一格还原成首次裁剪前的原图（Patch v4.70）。"""
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        panels_dir = panel_edit.panels_dir_for(episode_dir)
        try:
            panel_edit.restore_panel_image(panels_dir, panel_id)
        except panel_edit.PanelEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        reset_downstream = _reset_downstream_vision(
            request, series_id, episode_no, episode_dir
        )
        panel = _panel_payload(panels_dir, panel_id)
        panel["has_original_backup"] = False
        return {"panel": panel, "reset_downstream": reset_downstream}


@router.post("/api/episodes/{episode_id}/panels/{panel_id}/split")
async def split_panel(
    request: Request, episode_id: str, panel_id: str, payload: PanelSplitRequest
) -> dict[str, Any]:
    """横向一刀切分粘连格，并对全目录重新编号（Patch v4.70）。"""
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        panels_dir = panel_edit.panels_dir_for(episode_dir)
        try:
            result = panel_edit.split_panel_image(
                panels_dir, panel_id, payload.split_y
            )
        except panel_edit.PanelEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        panel_count = int(result.get("panel_count") or 0)
        id_mapping = {
            str(old): [str(new) for new in new_ids]
            for old, new_ids in (result.get("id_mapping") or {}).items()
        }
        human_storyboard_text = _sync_sidecars_after_split(
            episode_dir, id_mapping, panel_count
        )
        reset_downstream = _reset_downstream_vision(
            request, series_id, episode_no, episode_dir
        )
        if reset_downstream and human_storyboard_text is not None:
            _restore_text_file(
                episode_dir / "04_script" / "storyboard.json",
                human_storyboard_text,
            )
        return {
            "panel_ids": list(result.get("panel_ids") or []),
            "panel_count": panel_count,
            "split_y": float(result.get("split_y") or 0.0),
            "can_undo": bool(result.get("can_undo")),
            "reset_downstream": reset_downstream,
        }


@router.post("/api/episodes/{episode_id}/panels/undo-split")
async def undo_split_panels(request: Request, episode_id: str) -> dict[str, Any]:
    """撤销最近一次横向拆分，整目录回滚（Patch v4.70）。"""
    async with _episode_edit_guard(request, episode_id) as (
        series_id,
        episode_no,
        episode_dir,
    ):
        panels_dir = panel_edit.panels_dir_for(episode_dir)
        try:
            result = panel_edit.undo_split_panels(panels_dir)
        except panel_edit.PanelEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        storyboard_path = episode_dir / "04_script" / "storyboard.json"
        storyboard_text = (
            storyboard_path.read_text(encoding="utf-8")
            if storyboard_path.is_file()
            else None
        )
        reset_downstream = _reset_downstream_vision(
            request, series_id, episode_no, episode_dir
        )
        if reset_downstream and storyboard_text is not None:
            _restore_text_file(storyboard_path, storyboard_text)
        return {
            "panel_count": int(result.get("panel_count") or 0),
            "restored_files": int(result.get("restored_files") or 0),
            "can_undo": False,
            "reset_downstream": reset_downstream,
        }


@router.post("/api/episodes/{episode_id}/vision/replace-speaker")
async def replace_vision_speaker(
    request: Request,
    episode_id: str, payload: VisionReplaceSpeakerRequest
) -> dict[str, Any]:
    """本幕 / 整话一键替换错认名字（Patch v4.58）。

    ``panel_ids`` 为空表示整话所有格；非空则只处理指定格（例如当前幕）。
    对白说话人支持 ``X(内心独白)`` / ``X（回忆）`` 等后缀的自动兼容替换。
    """
    from_name = to_simplified_chinese(payload.from_name.strip())
    to_name = to_simplified_chinese(payload.to_name.strip())
    if not from_name or not to_name:
        raise HTTPException(status_code=400, detail="原错认名与替换名都不能为空")
    if from_name == to_name:
        raise HTTPException(status_code=400, detail="原错认名与替换名不能相同")
    async with _episode_edit_guard(request, episode_id) as (
        _series_id,
        _episode_no,
        episode_dir,
    ):
        vision_path = episode_dir / "03_vision" / "vision.json"
        if not vision_path.is_file():
            raise HTTPException(status_code=404, detail="该话还没有 Stage 3 视觉结果")
        data = json.loads(vision_path.read_text(encoding="utf-8"))
        panels = data.get("panels") or []
        target_ids = {str(item) for item in (payload.panel_ids or [])}
        updated_panels: list[dict[str, Any]] = []
        replaced_dialogues = 0
        replaced_summaries = 0
        for panel in panels:
            panel_id_value = str(panel.get("panel_id") or "")
            if target_ids and panel_id_value not in target_ids:
                continue
            changed = False
            for bubble in panel.get("dialogues") or []:
                speaker = str(bubble.get("speaker_guess") or "")
                if not speaker:
                    continue
                if speaker == from_name:
                    bubble["speaker_guess"] = to_name
                    replaced_dialogues += 1
                    changed = True
                    continue
                for suffix in ("(内心独白)", "（内心独白）", "(回忆)", "（回忆）"):
                    if speaker.endswith(suffix) and speaker[: -len(suffix)] == from_name:
                        bubble["speaker_guess"] = f"{to_name}{suffix}"
                        replaced_dialogues += 1
                        changed = True
                        break
            summary = str(panel.get("scene_summary") or "")
            if payload.replace_in_summary and len(from_name) >= 2 and from_name in summary:
                panel["scene_summary"] = summary.replace(from_name, to_name)
                replaced_summaries += 1
                changed = True
            if not changed:
                continue
            # 人工纠偏过的格子不再需要识图存疑告警。
            panel["vision_warnings"] = []
            updated_panels.append(
                {
                    "panel_id": panel_id_value,
                    "is_transition_blank": bool(panel.get("is_transition_blank")),
                    "scene_summary": str(panel.get("scene_summary") or ""),
                    "dialogues": list(panel.get("dialogues") or []),
                    "vision_warnings": list(panel.get("vision_warnings") or []),
                }
            )
        if updated_panels:
            write_json_atomic(vision_path, data)
    return {
        "episode_id": episode_id,
        "updated_panels": updated_panels,
        "replaced_dialogues": replaced_dialogues,
        "replaced_summaries": replaced_summaries,
    }
