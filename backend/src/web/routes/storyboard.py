"""PATCH v4.59 —— 镜头编排、Reset/Generate/BGM 建议、格级识图纠偏路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from typing import Any

from core.io_utils import write_json_atomic
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    EpisodeStoryboard,
    FileResponse,
    HTTPException,
    JobError,
    PANEL_MEDIA_TYPES,
    PANEL_SUFFIXES,
    PanelFlagRequest,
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
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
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
    return _storyboard_payload(view, storyboard, episode_id, series_id, episode_no)


@router.post("/api/episodes/{episode_id}/storyboard/reset")
async def reset_storyboard(request: Request, episode_id: str) -> dict[str, Any]:
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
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
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    if payload.mode not in STORYBOARD_MODES:
        raise HTTPException(
            status_code=400, detail="mode 只支持 phase1_only / full_video"
        )
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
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
def suggest_episode_bgm(request: Request, episode_id: str) -> dict[str, Any]:
    """对存量话次一键补全各幕 AI 配乐建议（只写 mood/suggestion，不动人工 bgm）。"""
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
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


@router.patch("/api/episodes/{episode_id}/panels/{panel_id}")
async def flag_panel(
    request: Request,
    episode_id: str, panel_id: str, payload: PanelFlagRequest
) -> dict[str, Any]:
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    vision_path = view.episode_dir(series_id, episode_no) / "03_vision" / "vision.json"
    if not vision_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 3 视觉结果")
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
                        }
                    )
                panel["dialogues"] = new_dialogues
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
        }
    return updated


@router.post("/api/episodes/{episode_id}/vision/replace-speaker")
async def replace_vision_speaker(
    request: Request,
    episode_id: str, payload: VisionReplaceSpeakerRequest
) -> dict[str, Any]:
    """本幕 / 整话一键替换错认名字（Patch v4.58）。

    ``panel_ids`` 为空表示整话所有格；非空则只处理指定格（例如当前幕）。
    对白说话人支持 ``X(内心独白)`` / ``X（回忆）`` 等后缀的自动兼容替换。
    """
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    from_name = to_simplified_chinese(payload.from_name.strip())
    to_name = to_simplified_chinese(payload.to_name.strip())
    if not from_name or not to_name:
        raise HTTPException(status_code=400, detail="原错认名与替换名都不能为空")
    if from_name == to_name:
        raise HTTPException(status_code=400, detail="原错认名与替换名不能相同")
    series_id, episode_no = located
    vision_path = view.episode_dir(series_id, episode_no) / "03_vision" / "vision.json"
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
