"""PATCH v4.59 —— Story Bible 编辑、回填、归纳、审核、草稿确认路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from typing import Any
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    ArcSummary,
    EpisodeDigest,
    HTTPException,
    MemoryConfirmRequest,
    MemoryDraftUpdateRequest,
    MemoryRefreshRequest,
    MemoryUpdateRequest,
    NarrationScript,
    Path,
    PlotThread,
    StoryBibleManager,
    StoryBibleV2,
    ValidationError,
    _apply_memory_draft_edits,
    _load_episode_vision,
    _migrate_character_voice,
    _normalize_characters,
    _sync_bible_snapshots,
    apply_draft_to_script,
    build_draft_from_script,
    compute_script_memory_hash,
    load_memory_draft,
    load_model,
    resolve_episode_memory_status,
    save_memory_draft,
    save_model,
    sys,
    utc_now,
)

router = APIRouter()


def _reserved_thread_ids(
    manager: StoryBibleManager, base: StoryBibleV2
) -> list[str]:
    """人工新增伏笔分配 ``tN`` 时要避开的 id 集合（Patch v4.80）。

    合并写入的是 **live** 记忆体（``_merge_threads`` 的 ``existing is not None`` 分支
    会就地改标题描述），而基线快照只是「本话之前」的那一版——已确认话次的伏笔在
    live 里、却不在基线快照里。只按基线分配会撞上 live 的号，把别人那条伏笔的
    标题描述改掉，所以两边都要算进来。
    """
    ids = [thread.thread_id for thread in base.plot_threads]
    ids += [thread.thread_id for thread in manager.bible.plot_threads]
    return ids


@router.put("/api/series/{series_id}/memory")
async def update_memory(request: Request, series_id: str, payload: MemoryUpdateRequest) -> dict[str, Any]:
    view = request.app.state.view
    reload_config = request.app.state.reload_config
    series_dir = view.registry.series_dir(series_id)
    path = series_dir / "story_bible.json"
    bible: StoryBibleV2
    if path.is_file():
        try:
            bible = load_model(StoryBibleV2, path)
        except Exception:  # noqa: BLE001 - 记忆体损坏时从空白重建
            bible = StoryBibleV2(series_id=series_id, series_title="")
    else:
        bible = StoryBibleV2(series_id=series_id, series_title="")
    # Patch v4.26：先记住旧角色，用于判断 current_status 是否被改过。
    old_characters = list(bible.characters)
    # Patch v4.56：记录各层是否真的发生改动，供末尾一次性快照同步使用。
    characters_changed = False
    digests_changed = False
    threads_changed = False
    arcs_changed = False
    if payload.narration_style is not None:
        bible.narration_style = payload.narration_style
    if payload.characters is not None:
        try:
            bible.characters = _normalize_characters(payload.characters)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        characters_changed = True
        # 改名 → 迁移专属音色键（series_config.yaml 的 tts.character_voices）。
        for rename in payload.character_renames:
            if _migrate_character_voice(series_dir, rename.from_name, rename.to_name):
                reload_config()
    if payload.plot_threads is not None:
        bible.plot_threads = [PlotThread.model_validate(item) for item in payload.plot_threads]
        threads_changed = True
    if payload.arc_summaries is not None:
        bible.arc_summaries = [
            ArcSummary.model_validate(item) for item in payload.arc_summaries
        ]
        arcs_changed = True
    # Patch v4.56：分集详摘整表入参（episodes_index 优先于别名 recent_digests）。
    digests_raw = payload.episodes_index
    if digests_raw is None:
        digests_raw = payload.recent_digests
    if digests_raw is not None:
        digests: list[EpisodeDigest] = []
        seen_episode_nos: set[int] = set()
        for index, item in enumerate(digests_raw):
            try:
                digest = EpisodeDigest.model_validate(item)
            except ValidationError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"第 {index + 1} 条分集详摘格式不正确：{exc}",
                ) from exc
            if digest.episode_no < 1:
                raise HTTPException(
                    status_code=400,
                    detail=f"分集详摘的 episode_no 必须 >= 1，收到 {digest.episode_no}",
                )
            if digest.episode_no in seen_episode_nos:
                raise HTTPException(
                    status_code=400,
                    detail=f"分集详摘存在重复话次：{digest.episode_no}",
                )
            seen_episode_nos.add(digest.episode_no)
            digests.append(digest)
        bible.episodes_index = sorted(digests, key=lambda item: item.episode_no)
        digests_changed = True
    save_model(bible, path)
    if payload.sync_snapshots and (
        characters_changed or digests_changed or threads_changed or arcs_changed
    ):
        _sync_bible_snapshots(
            series_dir,
            bible,
            old_characters=old_characters,
            renames=payload.character_renames,
            deleted_names=payload.deleted_character_names,
            sync_characters=characters_changed,
            sync_episodes_index=digests_changed,
            sync_plot_threads=threads_changed,
            sync_arc_summaries=arcs_changed,
        )
    return view.story_bible(series_id)


@router.post("/api/series/{series_id}/memory/backfill-characters")
async def backfill_memory_characters(request: Request, series_id: str) -> dict[str, Any]:
    """从已生成剧本补扫漏记的新具名角色（Patch v4.48，零 LLM 成本）。

    Stage 4A 的概览产出**早于** 4B 的剧本，4B 才冒出来的新说话人永远
    没进过 ``story_bible.json`` 与按话快照，于是第 2 话起新角色持续漏记。
    这里按话次升序重扫已落盘的 ``script.json``，把漏记的具名角色补进
    档案，并同步对齐按话快照（防剧透规则仍由 ``_sync_bible_snapshots`` 负责）。
    """
    view = request.app.state.view
    from stages.s4_scriptwriter import (
        collect_missing_characters_from_script,
        extract_character_visual_traits,
    )

    series_dir = view.registry.series_dir(series_id)
    catalog = view.catalog(series_id)
    manager = StoryBibleManager(
        series_dir,
        series_id=series_id,
        series_title=catalog.series_title if catalog is not None else "",
    )
    live = manager.bible
    old_characters = [profile.model_copy(deep=True) for profile in live.characters]
    added: list[str] = []
    filled_traits: list[str] = []
    scripts: list[tuple[int, Path]] = []
    for path in sorted((series_dir / "episodes").glob("ep_*/04_script/script.json")):
        try:
            episode_no = int(path.parts[-3].split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        scripts.append((episode_no, path))
    for episode_no, path in scripts:
        try:
            script = load_model(NarrationScript, path)
        except Exception as exc:  # noqa: BLE001 - 坏剧本跳过即可
            print(f"[server] 跳过损坏的剧本 {path}：{exc}", file=sys.stderr)
            continue
        # Patch v4.49：同话识图产物一起读进来 —— 新角色能自动带上外貌特征，
        # 已有角色外貌为空时也能顺带补齐（读不到就算了，不影响主扫描）。
        vision = _load_episode_vision(path.parents[1])
        missing = collect_missing_characters_from_script(
            script.beats,
            characters_present=script.episode_digest.characters_present,
            existing_characters=live.characters,
            character_updates=script.character_updates,
            episode_no=episode_no,
            vision=vision,
        )
        if missing:
            manager._merge_characters(live, missing, episode_no)
            added.extend(profile.name for profile in missing)
        # 增量补空：档案里已登记、但外貌还是空的角色，本话有出场就顺手补上。
        if vision is not None:
            present_names = {
                str(beat.speaker_role or "").strip() for beat in script.beats
            } | {
                str(name).strip()
                for name in script.episode_digest.characters_present
            }
            present_names.discard("")
            for index, profile in enumerate(list(live.characters)):
                if (profile.visual_traits or "").strip():
                    continue
                if profile.name not in present_names:
                    continue
                traits = extract_character_visual_traits(
                    profile.name, script.beats, vision=vision
                )
                if not traits:
                    continue
                live.characters[index] = profile.model_copy(
                    update={"visual_traits": traits}
                )
                filled_traits.append(profile.name)
    updated_snapshots: list[str] = []
    if added or filled_traits or not manager.story_bible_path.is_file():
        manager.save_bible(live)
        updated_snapshots = _sync_bible_snapshots(
            series_dir,
            live,
            old_characters=old_characters,
            renames=[],
            deleted_names=[],
        )
    return {
        "story_bible": view.story_bible(series_id),
        "added_characters": added,
        "filled_visual_traits": filled_traits,
        "updated_snapshots": updated_snapshots,
    }


@router.post("/api/episodes/{episode_id}/memory/refresh")
async def refresh_episode_memory(
    request: Request,
    episode_id: str, payload: MemoryRefreshRequest
) -> dict[str, Any]:
    """基于 4B 定稿重算单话记忆（Patch v4.56）。

    读取该话 ``04_script/script.json``（缺失返回 404），``use_llm=True`` 且
    LLM 可用时走后置归纳重写五个记忆字段，否则（以及归纳失败时）只跑零 LLM 的
    确定性收口；随后重算体检报告并落盘，``apply_to_bible=True`` 时经
    :class:`StoryBibleManager` 回写 live 记忆体与按话快照。
    """
    view = request.app.state.view
    from core.memory_audit import audit_episode_memory
    from core.normalize import normalize_script_payload
    from stages.s4_scriptwriter import (
        MEMORY_AUDIT_FILENAME,
        reconcile_episode_memory_with_script,
        render_readable_script,
        synthesize_episode_memory_from_script,
    )

    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次 {episode_id}")
    series_id, episode_no = located
    series_dir = view.registry.series_dir(series_id)
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本，无法刷新记忆")
    script = load_model(NarrationScript, script_path)
    vision = _load_episode_vision(episode_dir)
    catalog = view.catalog(series_id)
    manager = StoryBibleManager(
        series_dir,
        series_id=series_id,
        series_title=catalog.series_title if catalog is not None else "",
    )
    base, source = manager.resolve_base_bible(episode_no)
    context = manager.build_stage4_context(episode_no)

    induced: dict[str, Any] | None = None
    if payload.use_llm:
        client = None
        model = ""
        try:
            from providers.llm_bailian import BailianClient

            client = BailianClient(config=request.app.state.config)
            model = str(getattr(request.app.state.config.models, "script", "") or "")
        except Exception as exc:  # noqa: BLE001 - 没有 LLM 就走确定性兜底
            print(
                f"[server] 记忆刷新 LLM 不可用，改用确定性收口：{exc}",
                file=sys.stderr,
            )
            client = None
        if client is not None and model:
            overview_fallback = {
                "hook_title": script.hook_title,
                "episode_digest": script.episode_digest.model_dump(),
                "character_updates": [
                    item.model_dump() for item in script.character_updates
                ],
                "new_plot_threads": [
                    item.model_dump() for item in script.new_plot_threads
                ],
                "resolved_thread_ids": list(script.resolved_thread_ids),
            }
            induced = await synthesize_episode_memory_from_script(
                client,
                model=model,
                context=context,
                beats=[beat.model_dump() for beat in script.beats],
                vision=vision,
                episode_id=episode_id,
                series_title=manager.series_title,
                overview=overview_fallback,
            )
            # synthesize 失败时回退的就是 overview_fallback，据此识别「无实质改写」。
            if induced is overview_fallback:
                induced = None

    if induced is not None:
        merged_payload = {
            "hook_title": induced.get("hook_title", script.hook_title),
            "episode_digest": induced.get("episode_digest")
            or script.episode_digest.model_dump(),
            "character_updates": induced.get("character_updates")
            or [item.model_dump() for item in script.character_updates],
            "new_plot_threads": induced.get("new_plot_threads")
            or [item.model_dump() for item in script.new_plot_threads],
            "resolved_thread_ids": induced.get("resolved_thread_ids")
            or list(script.resolved_thread_ids),
            "beats": [beat.model_dump() for beat in script.beats],
        }
        normalized = normalize_script_payload(
            merged_payload,
            episode_id=episode_id,
            episode_no=episode_no,
        )
        script = NarrationScript.model_validate(normalized)
        script.episode_id = episode_id
        script.episode_digest.episode_no = episode_no

    # 无论是否走 LLM，确定性收口都执行（补名单 / 清泛称 / 回填性别 / 补外貌）。
    script = reconcile_episode_memory_with_script(
        script,
        existing_characters=manager.bible.characters,
        vision=vision,
    )
    # Patch v4.57.1：原样保留已有 beat.tts_text。Stage 5 之后 tts_text 承载
    # 人工锁定的送音文本（音效标签 / 多音字 / AI 校正），「重新归纳」若清空，
    # 这些改动会静默丢失，重跑 S5 也会退回字幕原句。
    audit_report = audit_episode_memory(script, base_bible=base, vision=vision)

    save_model(script, script_path)
    (script_dir / "script_readable.md").write_text(
        render_readable_script(script, base_source=source), encoding="utf-8"
    )
    save_model(audit_report, script_dir / MEMORY_AUDIT_FILENAME)
    if payload.apply_to_bible:
        # 与 run_stage4 同一落库入口：内部负责 live 记忆体与 ep_K 快照。
        manager.apply_episode_result(script, base=base)
        # Patch v4.57：显式写库即视为人工确认，落 confirmed 草稿，
        # 并正向级联同步后续既有快照（绝不改写 1..K 历史快照）。
        draft = build_draft_from_script(
            script,
            status="confirmed",
            base_source=source,
            confirmed_by="human",
            confirmed_at=utc_now(),
        )
        save_memory_draft(series_dir, draft)
        _sync_bible_snapshots(
            series_dir,
            manager.bible,
            old_characters=list(base.characters),
            renames=[],
            deleted_names=[],
            sync_characters=True,
            sync_episodes_index=True,
            sync_plot_threads=True,
            sync_arc_summaries=True,
            min_ep_no=episode_no + 1,
        )
    else:
        # Patch v4.57 默认路径：只刷新待确认草稿，不碰 story_bible / 快照。
        draft = build_draft_from_script(
            script,
            status="pending",
            base_source=source,
        )
        save_memory_draft(series_dir, draft)
    return {
        "episode_id": episode_id,
        "script": script.model_dump(),
        "story_bible": view.story_bible(series_id),
        "memory_audit": audit_report.model_dump(),
        "memory_draft": draft.model_dump(),
    }


@router.get("/api/episodes/{episode_id}/memory-audit")
async def get_episode_memory_audit(request: Request, episode_id: str) -> dict[str, Any]:
    """读取单话记忆体检报告；报告缺失时基于剧本与基线即时计算（Patch v4.56）。"""
    view = request.app.state.view
    from core.memory_audit import MemoryAuditReport, audit_episode_memory
    from stages.s4_scriptwriter import MEMORY_AUDIT_FILENAME

    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次 {episode_id}")
    series_id, episode_no = located
    episode_dir = view.episode_dir(series_id, episode_no)
    audit_path = episode_dir / "04_script" / MEMORY_AUDIT_FILENAME
    if audit_path.is_file():
        return load_model(MemoryAuditReport, audit_path).model_dump()

    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本，无体检报告")
    script = load_model(NarrationScript, script_path)
    vision = _load_episode_vision(episode_dir)
    manager = StoryBibleManager(view.registry.series_dir(series_id), series_id=series_id)
    base, _ = manager.resolve_base_bible(episode_no)
    report = audit_episode_memory(script, base_bible=base, vision=vision)
    return report.model_dump()


@router.get("/api/episodes/{episode_id}/memory-draft")
async def get_episode_memory_draft(request: Request, episode_id: str) -> dict[str, Any]:
    """读取单话记忆确认卡数据（Patch v4.57）。

    草稿缺失时按 ``script.json`` 即时构建；历史已入库话次自动标记
    ``confirmed/legacy``。同时回传剧本改后提醒、体检报告、开放伏笔与下一话 id。
    """
    view = request.app.state.view
    from core.memory_audit import MemoryAuditReport, audit_episode_memory
    from stages.s4_scriptwriter import MEMORY_AUDIT_FILENAME

    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次 {episode_id}")
    series_id, episode_no = located
    series_dir = view.registry.series_dir(series_id)
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本，无记忆草稿")
    script = load_model(NarrationScript, script_path)

    memory_status, _ = resolve_episode_memory_status(series_dir, episode_no)
    draft = load_memory_draft(series_dir, episode_no)
    if draft is None:
        draft = build_draft_from_script(script)
        if memory_status == "confirmed":
            # 存量已入库但没有草稿文件：按历史已确认兜底，前端默认折叠。
            draft.status = "confirmed"
            draft.confirmed_by = "legacy"

    script_modified_since_draft = bool(
        draft.script_hash
        and compute_script_memory_hash(script) != draft.script_hash
    )

    audit_path = script_dir / MEMORY_AUDIT_FILENAME
    if audit_path.is_file():
        audit_report = load_model(MemoryAuditReport, audit_path)
    else:
        vision = _load_episode_vision(episode_dir)
        manager = StoryBibleManager(series_dir, series_id=series_id)
        base, _ = manager.resolve_base_bible(episode_no)
        audit_report = audit_episode_memory(
            script, base_bible=base, vision=vision
        )

    manager = StoryBibleManager(series_dir, series_id=series_id)
    # Patch v4.72：可勾选回收的开放伏笔必须按「本话之前」的基线裁剪，
    # 否则本话自己新埋的伏笔、以及后续话次才登记的伏笔都会混进候选清单。
    # 注意必须走 resolve_base_bible（快照优先 / live 兜底），与 Stage 4 撰稿
    # 看到的伏笔口径保持一致；_filtered_live 还会把「本话才解决」的旧伏笔
    # 还原成 open，保证重跑同一话时仍能再次勾选。
    base, _ = manager.resolve_base_bible(episode_no)
    open_threads = [
        thread.model_dump()
        for thread in base.plot_threads
        if thread.status == "open"
    ]
    catalog = view.catalog(series_id)
    next_no = episode_no + 1
    has_next = bool(
        catalog
        and any(item.episode_no == next_no for item in catalog.episodes)
    )
    next_episode_id = (
        f"{series_id}_ep_{next_no:03d}" if has_next else None
    )
    return {
        "memory_status": memory_status,
        "draft": draft.model_dump(),
        "script_modified_since_draft": script_modified_since_draft,
        "memory_audit": audit_report.model_dump(),
        "open_threads": open_threads,
        "next_episode_id": next_episode_id,
    }


@router.put("/api/episodes/{episode_id}/memory-draft")
async def put_episode_memory_draft(
    request: Request,
    episode_id: str, payload: MemoryDraftUpdateRequest
) -> dict[str, Any]:
    """暂存单话记忆草稿的人工编辑并重算体检（Patch v4.57）。

    只写 ``memory_draft.json`` 与 ``memory_audit.json``，不动 ``script.json``、
    ``story_bible.json`` 与快照；已确认草稿被改动时自动退回 ``pending``。
    """
    view = request.app.state.view
    from core.memory_audit import audit_episode_memory
    from stages.s4_scriptwriter import MEMORY_AUDIT_FILENAME

    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次 {episode_id}")
    series_id, episode_no = located
    series_dir = view.registry.series_dir(series_id)
    episode_dir = view.episode_dir(series_id, episode_no)
    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本，无记忆草稿")
    script = load_model(NarrationScript, script_path)

    existing = load_memory_draft(series_dir, episode_no)
    if existing is None:
        existing = build_draft_from_script(script)
    # Patch v4.80：先把基线记忆体解析出来，人工新增伏笔分配 tN 时要避开库里已占的号
    # （含已解决的历史伏笔——它们不在 open_threads 里，但仍占着 id）。
    manager = StoryBibleManager(series_dir, series_id=series_id)
    base, _ = manager.resolve_base_bible(episode_no)
    draft, edited = _apply_memory_draft_edits(
        existing,
        payload,
        episode_no=episode_no,
        reserved_thread_ids=_reserved_thread_ids(manager, base),
    )
    if edited and draft.status == "confirmed":
        # 已入库记忆又被人工改动：退回待确认，提醒重新走一次入库闸门。
        draft.status = "pending"
        draft.confirmed_by = ""
        draft.confirmed_at = ""

    # 用合回后的临时剧本重算体检（不落 script.json，beats 保持原样）。
    preview_script = apply_draft_to_script(script, draft)
    vision = _load_episode_vision(episode_dir)
    audit_report = audit_episode_memory(
        preview_script, base_bible=base, vision=vision
    )
    save_model(audit_report, episode_dir / "04_script" / MEMORY_AUDIT_FILENAME)
    save_memory_draft(series_dir, draft)
    return {
        "draft": draft.model_dump(),
        "memory_audit": audit_report.model_dump(),
    }


@router.post("/api/episodes/{episode_id}/memory/confirm")
async def confirm_episode_memory(
    request: Request,
    episode_id: str, payload: MemoryConfirmRequest
) -> dict[str, Any]:
    """确认单话记忆并正式入库（Patch v4.57）。

    合并草稿编辑 → 合回剧本 → 体检阻断（error 未放行返回 422）→ 写回
    ``script.json`` / 可读稿 / 体检 → ``apply_episode_result`` 入库 →
    正向级联同步后续快照 → 落 ``confirmed/human`` 草稿。
    """
    view = request.app.state.view
    from core.memory_audit import audit_episode_memory
    from stages.s4_scriptwriter import (
        MEMORY_AUDIT_FILENAME,
        build_arc_compressor,
        build_arc_for_confirmed_script,
        render_readable_script,
    )

    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次 {episode_id}")
    series_id, episode_no = located
    series_dir = view.registry.series_dir(series_id)
    episode_dir = view.episode_dir(series_id, episode_no)
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail="该话还没有 Stage 4 剧本，无法确认记忆")
    script = load_model(NarrationScript, script_path)
    vision = _load_episode_vision(episode_dir)
    catalog = view.catalog(series_id)
    manager = StoryBibleManager(
        series_dir,
        series_id=series_id,
        series_title=catalog.series_title if catalog is not None else "",
    )
    base, source = manager.resolve_base_bible(episode_no)

    existing = load_memory_draft(series_dir, episode_no)
    if existing is None:
        existing = build_draft_from_script(script)
    draft, _ = _apply_memory_draft_edits(
        existing,
        payload,
        episode_no=episode_no,
        reserved_thread_ids=_reserved_thread_ids(manager, base),
    )
    merged_script = apply_draft_to_script(script, draft)
    # Patch v4.57.1：确认入库时**原样保留**已有 beat.tts_text。
    # Stage 5 之后 tts_text 承载人工锁定的送音文本（音效标签 / 多音字 / AI 校正），
    # 清空会让这些改动在确认入库时静默丢失，重跑 S5 也会退回字幕原句。
    audit_report = audit_episode_memory(
        merged_script, base_bible=base, vision=vision
    )
    if audit_report.error_count > 0 and not payload.force_ignore_errors:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "MEMORY_AUDIT_ERRORS",
                "message": (
                    f"本话记忆体检存在 {audit_report.error_count} 个阻断性错误，"
                    "请先修正或勾选「忽略错误强制入库」"
                ),
                "memory_audit": audit_report.model_dump(),
            },
        )

    # 1) 剧本三件套落盘（beats 不动，仅记忆五字段被草稿覆盖）。
    save_model(merged_script, script_path)
    (script_dir / "script_readable.md").write_text(
        render_readable_script(merged_script, base_source=source),
        encoding="utf-8",
    )
    save_model(audit_report, script_dir / MEMORY_AUDIT_FILENAME)

    # 2) 满 N 话篇章压缩（LLM 不可用时 compressor=None，函数安全返回 None）。
    arc_compressor = None
    try:
        from providers.llm_bailian import BailianClient

        arc_client = BailianClient(config=request.app.state.config)
        arc_model = str(getattr(request.app.state.config.models, "script", "") or "")
        if arc_model:
            arc_compressor = build_arc_compressor(
                arc_client, model=arc_model
            )
    except Exception as exc:  # noqa: BLE001 - 无 LLM 时跳过篇章压缩
        print(
            f"[server] 确认入库篇章压缩降级（仅本话入库）：{exc}",
            file=sys.stderr,
        )
        arc_compressor = None
    arc = await build_arc_for_confirmed_script(
        manager, merged_script, arc_compressor=arc_compressor
    )

    # 3) 同一落库入口写 live 记忆体与 ep_K 快照。
    manager.apply_episode_result(
        merged_script, base=base, arc_summary=arc
    )

    # 4) 正向级联同步后续既有快照（绝不改写 1..K 历史快照）。
    _sync_bible_snapshots(
        series_dir,
        manager.bible,
        old_characters=list(base.characters),
        renames=[],
        deleted_names=[],
        sync_characters=True,
        sync_episodes_index=True,
        sync_plot_threads=True,
        sync_arc_summaries=True,
        min_ep_no=episode_no + 1,
    )

    # 5) 落 confirmed/human 草稿（哈希按合回后的剧本重算）。
    confirmed_draft = build_draft_from_script(
        merged_script,
        status="confirmed",
        base_source=source,
        confirmed_by="human",
        confirmed_at=utc_now(),
    )
    save_memory_draft(series_dir, confirmed_draft)
    return {
        "draft": confirmed_draft.model_dump(),
        "memory_audit": audit_report.model_dump(),
        "story_bible": view.story_bible(series_id),
        "episode": view.episode_item(series_id, episode_no),
    }
