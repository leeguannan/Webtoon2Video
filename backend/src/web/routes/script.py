"""PATCH v4.59 —— 剧本保存、角色校验、自动留白/动效、AI 校正路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from typing import Any
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    CalibrateRequest,
    CharacterCheckRequest,
    HTTPException,
    NarrationScript,
    ScriptUpdateRequest,
    ValidationError,
    _apply_character_sync,
    _canonicalize_script_beats,
    _clamp_beat_dicts,
    _detect_order_violations,
    _inspect_character_warnings,
    _load_episode_vision,
    _merge_beats_for_check,
    _merge_script_beats,
    _reorder_beats_by_scene,
    _sync_pause_to_audio_manifest,
    _to_simplified_beat,
    clamp_beats_to_scope,
    load_model,
    load_panel_scope,
    load_series_config,
    order_beats_by_scene,
    resolve_calibrator_model,
    resolve_series_style_profile,
    s3b_scenes,
    save_model,
    sys,
    time,
    violations_payload,
)

router = APIRouter()


@router.post("/api/episodes/{episode_id}/scenes/{scene_id}/compress-montage")
async def compress_scene_montage_endpoint(
    request: Request,
    episode_id: str, scene_id: str
) -> dict[str, Any]:
    """把某一幕内连续的动作解说压成多镜蒙太奇（Patch v4.44）。

    * **只动这一幕**：其它幕的 Beat 一字不改，绝不跨幕；
    * 有 LLM 就让 LLM 改写成短促总括句，没有就用确定性规则兜底；
    * 写回 ``04_script/script.json`` 与 ``script_readable.md``，
      音频清单与 S5/S6 **不触发**（配音需从 S5 重跑）。
    """
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本")
    script = load_model(NarrationScript, script_path)
    vision = _load_episode_vision(episode_dir)
    series_config = load_series_config(view.registry.series_dir(series_id))
    profile = resolve_series_style_profile(series_config)
    client = None
    model = ""
    try:
        from providers.llm_bailian import BailianClient

        client = BailianClient(config=request.app.state.config)
        model = str(getattr(request.app.state.config.models, "script", "") or "")
    except Exception as exc:  # noqa: BLE001 - 没有 LLM 就走确定性兜底
        print(
            f"[server] 连招蒙太奇改写不可用，用确定性规则：{exc}",
            file=sys.stderr,
        )
        client = None
    from stages.s4_scriptwriter import (
        compress_scene_montage,
        render_readable_script,
    )

    beats, report = await compress_scene_montage(
        script.beats,
        scene_id=scene_id,
        vision=vision,
        style_profile=profile,
        client=client,
        model=model,
    )
    if report.get("changed"):
        try:
            updated = NarrationScript.model_validate(
                {**script.model_dump(), "beats": [b.model_dump() for b in beats]}
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"连招蒙太奇产出非法剧本：{exc}"
            ) from exc
        save_model(updated, script_path)
        readable_path = script_dir / "script_readable.md"
        readable_path.write_text(
            render_readable_script(updated), encoding="utf-8"
        )
        script = updated
    scene_beats = [
        beat.model_dump()
        for beat in script.beats
        if str(beat.scene_id or "") == str(scene_id)
    ]
    return {"beats": scene_beats, "report": report}


@router.post("/api/episodes/{episode_id}/calibrate")
async def calibrate_episode(
    request: Request,
    episode_id: str, payload: CalibrateRequest | None = None
) -> dict[str, Any]:
    """AI 一键校正（Patch v4.47）。

    把当前话交给「AI 校正模型」做一次**统一上下文精修**：情绪 / 声场 /
    语气停顿 / 句中音效 / 留白 / 运镜一次过完。

    * 模型只给建议，**所有写回都要过安全收敛**（见
      :mod:`stages.s4b_calibrator`）：字幕正文零修改、人工锁定不覆盖、
      运镜过状态机闸门、音效密度有上限、留白钳位；
    * 写回 ``04_script/script.json`` 与 ``script_readable.md``；
    * 音频清单与 S5/S6 **不触发**（配音需从 S5 重跑）。
    """
    view = request.app.state.view
    body = payload or CalibrateRequest()
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本")

    script = load_model(NarrationScript, script_path)
    series_config = load_series_config(view.registry.series_dir(series_id))
    profile = resolve_series_style_profile(series_config)
    scenes = []
    try:
        from stages import s3b_scenes

        storyboard = s3b_scenes.load_storyboard(
            s3b_scenes.storyboard_path_for(episode_dir)
        )
        if storyboard is not None:
            scenes = list(storyboard.scenes)
    except Exception as exc:  # noqa: BLE001 - 缺编排不影响校正
        print(
            f"[server] 读镜头编排失败，校正将不带幕信息：{exc}",
            file=sys.stderr,
        )

    panel_metas = []
    try:
        from stages.s4_scriptwriter import load_episode_panel_metas

        panel_metas = load_episode_panel_metas(episode_dir)
    except Exception as exc:  # noqa: BLE001 - 缺分镜尺寸不影响校正
        print(
            f"[server] 读分镜尺寸失败，校正将不带宽格信息：{exc}",
            file=sys.stderr,
        )

    client = None
    model = ""
    try:
        from providers.llm_bailian import BailianClient

        client = BailianClient(config=request.app.state.config)
        model = str(body.model or "").strip() or resolve_calibrator_model(
            request.app.state.config
        )
    except Exception as exc:  # noqa: BLE001 - 没有 LLM 就直接拒绝
        raise HTTPException(
            status_code=503, detail=f"AI 校正模型不可用：{exc}"
        ) from exc

    from stages.s4b_calibrator import calibrate_episode_script
    from stages.s4_scriptwriter import render_readable_script

    # Patch v4.47c+d：分幕进度，供前端居中弹窗 500ms 轮询。
    scene_titles = {
        str(getattr(scene, "scene_id", "") or ""): str(
            getattr(scene, "title", "") or ""
        )
        for scene in scenes
    }
    progress: dict[str, Any] = {
        "running": True,
        "finished": False,
        "batch_index": 0,
        "total_batches": 0,
        "scene_id": "",
        "scene_title": "",
        "done": False,
        "error": None,
        "updated_at": time.time(),
    }
    request.app.state.calibrate_progress[episode_id] = progress

    def _on_calibration_progress(event: dict[str, Any]) -> None:
        scene_id = str(event.get("scene_id") or "")
        # Patch v4.49：并发批处理下，进度事件可能乱序到达（先完成的批先上报）。
        # 这里做**单调保护**：批次序号只增不减，总批数只增不减，
        # 前端进度条因此永远不会从 3 退回 1。
        incoming_idx = int(event.get("batch_index") or 0)
        prev_idx = int(progress.get("batch_index") or 0)
        incoming_total = int(event.get("total_batches") or 0)
        prev_total = int(progress.get("total_batches") or 0)
        progress.update(
            {
                "batch_index": max(prev_idx, incoming_idx),
                "total_batches": max(prev_total, incoming_total),
                "scene_id": scene_id or str(progress.get("scene_id") or ""),
                "scene_title": scene_titles.get(scene_id, "")
                or str(progress.get("scene_title") or ""),
                "done": bool(event.get("done")),
                "updated_at": time.time(),
            }
        )

    try:
        beats, report = await calibrate_episode_script(
            client,
            model=model,
            beats=[beat.model_dump() for beat in script.beats],
            scenes=scenes,
            panel_metas=panel_metas,
            style_profile=profile,
            fields=body.fields,
            respect_locks=body.respect_locks,
            on_progress=_on_calibration_progress,
        )
    except HTTPException:
        progress.update(
            {"running": False, "error": "校正被服务端拒绝", "updated_at": time.time()}
        )
        raise
    except Exception as exc:  # noqa: BLE001 - 进度态要标记失败再抛出
        progress.update(
            {
                "running": False,
                "error": f"{type(exc).__name__}: {exc}",
                "updated_at": time.time(),
            }
        )
        raise
    try:
        updated = NarrationScript.model_validate(
            {**script.model_dump(), "beats": [dict(b) for b in beats]}
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=400, detail=f"AI 校正产出非法剧本：{exc}"
        ) from exc
    save_model(updated, script_path)
    (script_dir / "script_readable.md").write_text(
        render_readable_script(updated), encoding="utf-8"
    )
    progress.update(
        {
            "running": False,
            "finished": True,
            "done": True,
            "updated_at": time.time(),
        }
    )
    return {
        "script": updated.model_dump(),
        "report": report.to_dict(),
    }


@router.get("/api/episodes/{episode_id}/calibrate/progress")
async def get_calibrate_progress(request: Request, episode_id: str) -> dict[str, Any]:
    """AI 校正分幕进度（Patch v4.47c+d）。

    从未发起过校正时返回空进度（200），前端据此自然停轮询，不做 404。
    """
    progress = getattr(request.app.state, "calibrate_progress", {}).get(episode_id)
    if progress is None:
        return {
            "running": False,
            "finished": False,
            "batch_index": 0,
            "total_batches": 0,
            "scene_id": "",
            "scene_title": "",
            "done": False,
            "error": None,
        }
    return dict(progress)


@router.put("/api/episodes/{episode_id}/script")
async def update_script(request: Request, episode_id: str, payload: ScriptUpdateRequest) -> dict[str, Any]:
    view = request.app.state.view
    job_runner = request.app.state.runner
    reload_config = request.app.state.reload_config
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    script_path = view.episode_dir(series_id, episode_no) / "04_script" / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本")
    script = load_model(NarrationScript, script_path)
    beats = _merge_script_beats(script.beats, payload.beats)
    # Patch v4.13：人工保存也强制简体中文（字幕与送音文本一起转）。
    beats = [_to_simplified_beat(beat) for beat in beats]
    # Patch v4.32：镜头编排（启用幕引用的分镜）是「用户在分镜里选过的画面」
    # 的唯一权威口径 —— 保存前把越界引用收口回编排范围，避免成片出现
    # 用户从没选过的画面。收口记录随响应返回，前端据此提示。
    scope = load_panel_scope(view.episode_dir(series_id, episode_no))
    beats, scope_violations = clamp_beats_to_scope(beats, scope)
    if scope_violations:
        print(
            "[server] 分镜引用超出镜头编排范围，已收口："
            + "; ".join(
                f"{item.beat_id} 去掉 {list(item.removed)}"
                + (f" → {item.replacement}" if item.replacement else "")
                for item in scope_violations
            ),
            file=sys.stderr,
        )
    # Patch v4.39：按幕归属重排一次。人工挪句子、或 Stage 4 逐幕写作
    # 合并后，都可能让 A 幕的句子落在 B 幕的句子中间——画面本身没错，
    # 但成片按数组顺序播放，看上去就是「画面和配音跑到了不该在的位置」。
    order_violations = _detect_order_violations(beats, scope)
    if order_violations:
        reordered = _reorder_beats_by_scene(beats, scope)
        remaining = _detect_order_violations(reordered, scope)
        if len(remaining) < len(order_violations):
            beats = reordered
            order_violations = remaining
            print(
                "[server] 剧本顺序存在画面回退，已按镜头编排的幕顺序重排："
                f"剩余 {len(order_violations)} 处",
                file=sys.stderr,
            )
    if order_violations:
        print(
            "[server] 剧本顺序仍存在画面回退（重排后未收敛）："
            + "; ".join(item["message"] for item in order_violations),
            file=sys.stderr,
        )
    series_dir = view.registry.series_dir(series_id)
    # Patch v4.25：用户勾选的档案同步**先落地**，再算角色名告警——
    # 这样「记为规范名」之后同一句不会再被报成别名写法。
    if payload.sync_character_updates:
        applied = _apply_character_sync(
            series_dir,
            payload.sync_character_updates,
            episode_no=episode_no,
        )
        if applied:
            print(
                f"[server] 角色档案同步：{applied}", file=sys.stderr
            )
            reload_config()
    # Patch v4.23：人工保存**默认原样落盘**——用户写的「未来的丈夫」不该
    # 被悄悄改回角色本名。只有显式打开 auto_unify_characters 才归一。
    if payload.auto_unify_characters:
        beats = _canonicalize_script_beats(series_dir, beats)
    script = script.model_copy(update={"beats": beats})
    save_model(script, script_path)
    # Patch v4.6：人工调整停顿后同步进 audio_manifest，只重跑 S6→S7 即生效。
    _sync_pause_to_audio_manifest(view.episode_dir(series_id, episode_no), script.beats)
    readable = view.episode_dir(series_id, episode_no) / "04_script" / "script_readable.md"
    if readable.is_file():
        from stages.s4_scriptwriter import render_readable_script

        readable.write_text(render_readable_script(script), encoding="utf-8")
    # Patch v4.23：附上「角色名写法」只读检查结果，前端据此温和提示。
    character_warnings = _inspect_character_warnings(series_dir, script.beats)
    result: dict[str, Any] = {
        "script": script.model_dump(),
        "job": None,
        "character_warnings": character_warnings,
        # Patch v4.32：被收口的越界分镜引用，前端据此提示「已改回编排范围内」。
        "panel_scope_violations": violations_payload(scope_violations),
        # Patch v4.39：仍存在的「画面回退」，前端据此提示用户手动调整。
        "order_violations": order_violations,
    }
    if payload.from_stage:
        job = await job_runner.submit_episode(
            series_id,
            episode_no,
            from_stage=payload.from_stage,
            to_stage=payload.to_stage,
            mode=payload.mode,
            quality=payload.quality,
        )
        result["job"] = job
    return result


@router.post("/api/episodes/{episode_id}/script/check-characters")
async def check_script_characters(
    request: Request,
    episode_id: str, payload: CharacterCheckRequest
) -> dict[str, Any]:
    """只读检查剧本里的角色名写法（Patch v4.23）。

    **不落盘、不改写**：只返回结构化告警，前端据此弹应用内确认框，
    由用户决定「原样保存」还是「统一成规范名」。
    """
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    script_path = (
        view.episode_dir(series_id, episode_no) / "04_script" / "script.json"
    )
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本")
    script = load_model(NarrationScript, script_path)
    if payload.beats:
        beats = _merge_beats_for_check(script.beats, payload.beats)
    else:
        beats = list(script.beats)
    beats = [_to_simplified_beat(beat) for beat in beats]
    warnings = _inspect_character_warnings(
        view.registry.series_dir(series_id), beats
    )
    return {"has_warnings": bool(warnings), "warnings": warnings}


@router.post("/api/episodes/{episode_id}/script/auto-pacing")
async def auto_pace_episode_script(request: Request, episode_id: str) -> dict[str, Any]:
    """Patch v4.6：对已保存剧本执行叙事节奏自动留白，并同步 audio_manifest。"""
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本")
    script = load_model(NarrationScript, script_path)

    # 启用幕：优先读已落盘 storyboard；缺失但有 vision 时内存自动编排，
    # 结果只用于本次节奏判定，绝不落盘覆盖用户的镜头编排。
    storyboard = s3b_scenes.load_storyboard(
        s3b_scenes.storyboard_path_for(episode_dir)
    )
    if storyboard is None:
        vision = _load_episode_vision(episode_dir)
        if vision is not None:
            try:
                storyboard = s3b_scenes.auto_build_storyboard(episode_id, vision)
            except Exception:  # noqa: BLE001 - 自动编排失败退化为无幕模式，规则 B/C 仍可用
                storyboard = None
    active_scenes = (
        [scene for scene in storyboard.scenes if scene.enabled]
        if storyboard is not None
        else []
    )

    from stages.s4_scriptwriter import (
        apply_narrative_pacing,
        render_readable_script,
    )

    beat_dicts = [beat.model_dump() for beat in script.beats]
    paced_beats, report = apply_narrative_pacing(
        beat_dicts,
        scenes=active_scenes or None,
        audio_durations_ms=view._audio_durations(episode_dir),
    )
    # Patch v4.32：写回前把越界（编排范围外）的分镜引用收口，避免成片出现
    # 用户没在分镜里选过的画面。
    scope = load_panel_scope(episode_dir)
    paced_beats = _clamp_beat_dicts(paced_beats, scope)
    # Patch v4.39：按幕归属重排——与 S4 落盘、审核台展示保持同一个口径。
    if scope is not None and scope.scene_order:
        paced_beats = order_beats_by_scene(
            paced_beats,
            scene_order=scope.scene_order,
            panel_owner=scope.panel_owner_map(),
        )
    try:
        updated_script = NarrationScript.model_validate(
            {**script.model_dump(), "beats": paced_beats}
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=400, detail=f"自动节奏留白产出非法剧本：{exc}"
        ) from exc
    save_model(updated_script, script_path)
    readable_path = script_dir / "script_readable.md"
    readable_path.write_text(
        render_readable_script(updated_script), encoding="utf-8"
    )
    synced = _sync_pause_to_audio_manifest(episode_dir, updated_script.beats)
    return {
        "beats": view.beats(series_id, episode_no),
        "summary": {
            "updated_count": report.updated_count,
            "scene_end_count": report.scene_end_count,
            "turn_count": report.turn_count,
            "breath_count": report.breath_count,
            "panel_switch_count": report.panel_switch_count,
            "changed_beat_ids": report.changed_beat_ids,
            "audio_manifest_synced": synced,
        },
    }


@router.post("/api/episodes/{episode_id}/auto-motions")
async def auto_assign_episode_motions(request: Request, episode_id: str) -> dict[str, Any]:
    """Patch v4.28：按分镜几何与情绪自动分配画面动效（不碰音频清单、不触发 S5）。"""
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本")
    script = load_model(NarrationScript, script_path)

    # 启用幕：优先读已落盘 storyboard；缺失但有 vision 时内存自动编排，
    # 结果只用于本次动效判定，绝不落盘覆盖用户的镜头编排。
    storyboard = s3b_scenes.load_storyboard(
        s3b_scenes.storyboard_path_for(episode_dir)
    )
    if storyboard is None:
        vision = _load_episode_vision(episode_dir)
        if vision is not None:
            try:
                storyboard = s3b_scenes.auto_build_storyboard(episode_id, vision)
            except Exception:  # noqa: BLE001 - 自动编排失败退化为无幕模式
                storyboard = None
    active_scenes = (
        [scene for scene in storyboard.scenes if scene.enabled]
        if storyboard is not None
        else []
    )

    from stages.s4_scriptwriter import (
        apply_auto_motions,
        load_episode_panel_metas,
        render_readable_script,
    )

    panel_metas = load_episode_panel_metas(episode_dir)
    beat_dicts = [beat.model_dump() for beat in script.beats]
    assigned_beats, report = apply_auto_motions(
        beat_dicts,
        panel_metas=panel_metas or None,
        scenes=active_scenes or None,
    )
    # Patch v4.32：写回前把越界（编排范围外）的分镜引用收口。
    scope = load_panel_scope(episode_dir)
    assigned_beats = _clamp_beat_dicts(assigned_beats, scope)
    # Patch v4.39：按幕归属重排——与 S4 落盘、审核台展示保持同一个口径。
    if scope is not None and scope.scene_order:
        assigned_beats = order_beats_by_scene(
            assigned_beats,
            scene_order=scope.scene_order,
            panel_owner=scope.panel_owner_map(),
        )
    try:
        updated_script = NarrationScript.model_validate(
            {**script.model_dump(), "beats": assigned_beats}
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=400, detail=f"自动分配动效产出非法剧本：{exc}"
        ) from exc
    save_model(updated_script, script_path)
    readable_path = script_dir / "script_readable.md"
    readable_path.write_text(
        render_readable_script(updated_script), encoding="utf-8"
    )
    # 只改运镜：音频清单与配音产物完全不动，用户仅需重跑 S6~S7。
    return {
        "beats": view.beats(series_id, episode_no),
        "summary": {
            "updated_count": report.updated_count,
            "tall_pan_count": report.tall_pan_count,
            "wide_pan_count": report.wide_pan_count,
            "shake_count": report.shake_count,
            "push_pull_count": report.push_pull_count,
            "static_count": report.static_count,
            "changed_beat_ids": report.changed_beat_ids,
            "panel_meta_count": len(panel_metas),
        },
    }
