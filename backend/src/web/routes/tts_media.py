"""PATCH v4.59 —— TTS 音色试听/单句重配、BGM 库、全局 SFX 库路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from typing import Any, Literal
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    BGM_ALLOWED_SUFFIXES,
    BGM_MEDIA_TYPES,
    BeatAuditionRequest,
    BeatRegenerateTTSRequest,
    BgmUploadRequest,
    DEFAULT_ENVELOPE_PROFILE,
    FileResponse,
    HTTPException,
    JobError,
    JobRunner,
    ManifestManager,
    NarrationScript,
    Path,
    Query,
    SFX_CUE_CATALOG,
    SFX_CUSTOM_KEY_RE,
    SFX_MEDIA_TYPES,
    ScriptBeat,
    SfxCreateRequest,
    SfxUpdateRequest,
    SfxUploadRequest,
    VOICE_SAMPLE_PROVIDERS,
    _SFX_DURATION_CACHE,
    _SFX_HEALTH_CACHE,
    _bgm_library_payload,
    _decode_base64_audio,
    _merge_script_beats,
    _remember_sfx_envelope_profile,
    _remove_sfx_custom_audio,
    _safe_provider_dir,
    _sfx_custom_audio_path,
    _sfx_envelope_profile,
    _sfx_library_payload,
    _sfx_preprocess_audio,
    _sfx_store_uploaded_audio,
    _sync_pause_to_audio_manifest,
    _to_simplified_beat,
    get_effective_sfx_catalog,
    is_known_envelope_profile,
    is_valid_sfx_key,
    load_custom_sfx_config,
    load_elevenlabs_pack_manifest,
    load_model,
    load_series_config,
    merge_pronunciation_overrides,
    merge_series_tts,
    merge_voice_cast,
    minimax_voice_options_payload,
    provider_voice_sample_candidates,
    get_synced_minimax_voices,
    persist_synced_minimax_voices,
    update_synced_minimax_voices,
    s3b_scenes,
    s5_tts,
    s7_renderer,
    save_custom_sfx_config,
    save_model,
    voice_options_payload,
)

router = APIRouter()


@router.get("/api/tts/voices")
async def list_tts_voices(request: Request) -> dict[str, Any]:
    """百炼官方音色 + 试听样例是否就绪 + MiniMax 音色清单（Patch v3.4 Patch 16）。

    Patch v4.64：本接口**绝不发起外网请求**，只返回静态目录与
    ``POST /api/tts/voices/sync`` 已缓存结果的合并视图，保证页面加载与
    离线单测的确定性。
    """
    return {
        "voices": voice_options_payload(),
        "minimax_voices": minimax_voice_options_payload(),
    }


@router.post("/api/tts/voices/sync")
async def sync_tts_voices(request: Request) -> dict[str, Any]:
    """同步 MiniMax 账户音色（Patch v4.64）。

    显式触发 ``POST /v1/get_voice``，把
    * 账户下的克隆音色（``voice_cloning`` / ``voice_generation``）；
    * 静态目录尚未收录、且属中文普通话的系统音色

    合并进进程内缓存并返回。未配置 API Key 或网络异常时 ``degraded=True``
    且保留静态目录，**绝不抛 500**。

    Patch v4.64 收口：``degraded=True`` 时**不重置**已有同步结果——一次临时
    断网不该把上次同步到的克隆音色清空；只有真机接口正常返回
    （``degraded=False``）才覆盖内存缓存并原子写盘到工作区，重启后无需再点
    一次同步。
    """
    from providers import tts_minimax as _tts_minimax

    voices, reason = await _tts_minimax.fetch_minimax_account_voices()
    static_ids = {str(item["id"]) for item in _tts_minimax.MINIMAX_VOICES}

    extras: list[dict[str, Any]] = []
    cloned_count = 0
    extra_system_count = 0
    for item in voices:
        voice_id = str(item.get("id") or "").strip()
        if not voice_id or voice_id in static_ids:
            continue
        if item.get("is_cloned") or item.get("category") == "cloned":
            cloned_count += 1
        elif item.get("category") == "system":
            # 外语 / 粤语音色一律挡在中文漫剧候选池外。
            if not _tts_minimax.is_mandarin_system_voice(voice_id):
                continue
            extra_system_count += 1
        else:
            continue
        extras.append(item)

    if reason:
        # 降级：接口没给出可信结果，**先于**任何写入返回——安静地保留上一次
        # 成功同步的内存缓存与磁盘文件，只把本次失败原因回给前端。
        kept = get_synced_minimax_voices()
        return {
            "minimax_voices": minimax_voice_options_payload(),
            "synced_count": len(kept),
            "cloned_count": cloned_count,
            "extra_system_count": extra_system_count,
            "degraded": True,
            "reason": reason,
        }

    merged_extras = update_synced_minimax_voices(extras)
    persist_synced_minimax_voices(
        request.app.state.config.workspace_root(), merged_extras
    )
    return {
        "minimax_voices": minimax_voice_options_payload(),
        "synced_count": len(merged_extras),
        "cloned_count": cloned_count,
        "extra_system_count": extra_system_count,
        "degraded": False,
        "reason": "",
    }


@router.get("/api/tts/samples/{voice_id}")
async def get_tts_sample(request: Request, voice_id: str) -> FileResponse:
    """试听样例音频（静态文件，浏览器用 ``playbackRate`` 变速播放）。

    Patch v3.4 Patch 16：按百炼供应商解析（``voice_samples/qwen/`` 优先，
    旧的扁平目录回退），因此旧链接在分供应商布局下依然可用。
    """
    candidates = provider_voice_sample_candidates("qwen", voice_id)
    if not candidates:
        raise HTTPException(status_code=404, detail=f"未知音色：{voice_id}")
    for candidate in candidates:
        if candidate.is_file():
            # Patch v3.3 Patch 15：含空格的 ID（Eldric Sage）下载名也走安全文件名。
            return FileResponse(candidate, media_type="audio/wav", filename=candidate.name)
    raise HTTPException(
        status_code=404,
        detail=f"音色 {voice_id} 还没有试听样例，请先运行 backend/scripts/init_voice_samples.py",
    )


@router.get("/api/tts/samples/{provider}/{voice_id}")
async def get_tts_provider_sample(request: Request, provider: str, voice_id: str) -> FileResponse:
    """按供应商试听（Patch v3.4 Patch 16）。

    路径形如 ``/api/tts/samples/minimax/Chinese%20(Mandarin)_Radio_Host``；
    样例按供应商隔离在 ``voice_samples/{provider}/``，旧的扁平目录仍可回退。
    """
    name = _safe_provider_dir(provider)
    if name not in VOICE_SAMPLE_PROVIDERS:
        raise HTTPException(status_code=404, detail=f"未知供应商：{provider}")
    candidates = provider_voice_sample_candidates(name, voice_id)
    if not candidates:
        raise HTTPException(status_code=404, detail=f"未知音色：{voice_id}")
    for candidate in candidates:
        if candidate.is_file():
            return FileResponse(candidate, media_type="audio/wav", filename=candidate.name)
    raise HTTPException(
        status_code=404,
        detail=f"音色 {voice_id} 还没有试听样例，请先运行 backend/scripts/init_voice_samples.py --provider {name}",
    )


@router.get("/api/episodes/{episode_id}/audio/{beat_id}")
async def get_episode_beat_audio(request: Request, episode_id: str, beat_id: str) -> FileResponse:
    """流式回源单句配音 WAV（真实试听）；找不到返回 404，响应不进浏览器缓存。"""
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    audio_dir = view.episode_dir(series_id, episode_no) / "05_audio"

    # 优先按音频清单里记录的实际文件名回源（兼容历史后缀 / 安全化文件名）。
    audio_path: Path | None = None
    manifest_path = audio_dir / s5_tts.AUDIO_MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            for item in s5_tts.load_audio_manifest(audio_dir):
                if item.beat_id == beat_id:
                    candidate = audio_dir / Path(item.audio_path).name
                    if candidate.is_file():
                        audio_path = candidate
                    break
        except s5_tts.TTSStageError:
            audio_path = None
    if audio_path is None:
        fallback = audio_dir / f"beat_{s5_tts.safe_beat_id(beat_id)}.wav"
        if fallback.is_file():
            audio_path = fallback
    if audio_path is None:
        raise HTTPException(
            status_code=404, detail=f"找不到该句配音：{beat_id}（请先运行 Stage 5）"
        )

    suffix = audio_path.suffix.lower()
    media_type = {".wav": "audio/wav", ".mp3": "audio/mpeg"}.get(
        suffix, "application/octet-stream"
    )
    return FileResponse(
        audio_path,
        media_type=media_type,
        filename=audio_path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/episodes/{episode_id}/beats/{beat_id}/regenerate-tts")
async def regenerate_beat_tts(
    request: Request,
    episode_id: str, beat_id: str, payload: BeatRegenerateTTSRequest
) -> dict[str, Any]:
    """只重配一个 beat 的 TTS（Patch v4.12），不重跑整话 Stage 5。"""
    view = request.app.state.view
    job_runner = request.app.state.runner
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    state = job_runner.state_of(series_id, episode_no)
    if state.status in {"queued", "running"}:
        raise HTTPException(
            status_code=409, detail="该话正在后台执行任务，请等待完成后再重配"
        )
    episode_dir = view.episode_dir(series_id, episode_no)
    series_dir = view.registry.series_dir(series_id)
    manager = ManifestManager(series_dir, series_id=series_id)
    if manager.load(episode_no).archived:
        raise HTTPException(
            status_code=400,
            detail="该话已清理过程文件（仅留成片），无法单句重配，请先从 Stage 1 重跑",
        )
    script_dir = episode_dir / "04_script"
    script_path = script_dir / "script.json"
    if not script_path.is_file():
        raise HTTPException(status_code=400, detail="该话还没有 Stage 4 剧本，请先运行撰稿")
    audio_manifest_path = episode_dir / "05_audio" / s5_tts.AUDIO_MANIFEST_FILENAME
    if not audio_manifest_path.is_file():
        raise HTTPException(
            status_code=400,
            detail="该话还没跑过 Stage 5 配音，请先运行 Stage 5 后再使用单句重配",
        )

    # 可选：先把该句的表单草稿按 PUT /script 同款合并策略落盘并刷新可读稿。
    if payload.beat is not None:
        incoming = payload.beat
        if str(incoming.get("beat_id") or "") != beat_id:
            raise HTTPException(
                status_code=400, detail="请求体 beat.beat_id 与路径 beat_id 不一致"
            )
        narration_text = str(incoming.get("narration_text") or "").strip()
        if len(narration_text) < 2:
            raise HTTPException(status_code=400, detail="字幕原文去空白后至少需要 2 个字")
        script = load_model(NarrationScript, script_path)
        old_beat = next((beat for beat in script.beats if beat.beat_id == beat_id), None)
        if old_beat is None:
            raise HTTPException(
                status_code=404, detail=f"剧本里找不到该句：{beat_id}"
            )
        # 单句请求只带部分字段：用旧 beat 的完整快照打底，再让提交值覆盖，
        # 避免 target_panel_ids 等必填键缺失导致 _merge_script_beats 校验失败。
        # 注意 _merge_script_beats 是全量语义（输出跟随 incoming），这里只对
        # 单条合并，再原位替换，其余 beat 与顺序一个不动。
        merged_input = {**old_beat.model_dump(mode="json"), **incoming}
        replacement = _merge_script_beats([old_beat], [merged_input])[0]
        # Patch v4.13：单句重配前也强制简体中文，避免繁体送进 TTS。
        replacement = _to_simplified_beat(replacement)
        merged_beats = [
            replacement if beat.beat_id == beat_id else beat for beat in script.beats
        ]
        script = script.model_copy(update={"beats": merged_beats})
        save_model(script, script_path)
        readable_path = script_dir / "script_readable.md"
        if readable_path.is_file():
            from stages.s4_scriptwriter import render_readable_script

            readable_path.write_text(
                render_readable_script(script), encoding="utf-8"
            )
        # 停顿改动同步进音频清单（与 PUT /script 同口径），S6 重建即生效。
        _sync_pause_to_audio_manifest(episode_dir, script.beats)

    # 与 JobRunner._stage_tts 完全相同的配置加载，保证单句重配与整话合成同源。
    series_config = load_series_config(series_dir)
    overrides = merge_pronunciation_overrides(
        dict(view.config.pronunciation_overrides),
        dict(series_config.pronunciation_overrides),
    )
    voice_cast = merge_voice_cast(
        view.config.tts.voice_cast, series_config.voice_cast
    )
    series_tts = merge_series_tts(view.config.tts, series_config.tts)
    characters = s5_tts.load_bible_characters(series_dir)

    client = job_runner.make_tts_client()
    try:
        try:
            clip = await s5_tts.resynthesize_single_beat(
                client,
                series_dir,
                episode_no,
                beat_id,
                overrides=overrides,
                default_voice=view.config.tts.default_voice,
                voice_cast=voice_cast,
                series_tts=series_tts,
                characters=characters,
                ffmpeg_bin=view.config.render.ffmpeg_bin,
                tts_model=view.config.models.tts,
            )
        except s5_tts.TTSStageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        close = getattr(client, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重配结果
                pass

    job = None
    if payload.rerun_from_s6:
        try:
            job = await job_runner.submit_episode(
                series_id,
                episode_no,
                from_stage="s6_timeline",
                mode="full_video",
            )
        except JobError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "episode_id": episode_id,
        "beat_id": beat_id,
        "clip": clip.model_dump(mode="json"),
        "duration_ms": clip.duration_ms,
        "beats": view.beats(series_id, episode_no),
        "job": job,
    }


@router.post("/api/episodes/{episode_id}/beats/{beat_id}/audition")
async def audition_beat_tts(
    request: Request,
    episode_id: str, beat_id: str, payload: BeatAuditionRequest
) -> FileResponse:
    """Stage 5 之前的单句即时试听（Patch v4.49）。

    不要求该话跑过 Stage 5：临时合成一句，成品直接落进 ``05_audio/_cache/``，
    后续整话 S5 会命中这份缓存（不重复计费）。**不写盘**剧本 / 音频清单。
    """
    view = request.app.state.view
    job_runner = request.app.state.runner
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    state = job_runner.state_of(series_id, episode_no)
    if state.status in {"queued", "running"}:
        raise HTTPException(
            status_code=409, detail="该话正在后台执行任务，请等待完成后再试听"
        )
    episode_dir = view.episode_dir(series_id, episode_no)
    series_dir = view.registry.series_dir(series_id)
    manager = ManifestManager(series_dir, series_id=series_id)
    if manager.load(episode_no).archived:
        raise HTTPException(
            status_code=400,
            detail="该话已清理过程文件（仅留成片），无法试听，请先从 Stage 1 重跑",
        )
    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        raise HTTPException(
            status_code=400, detail="该话还没有 Stage 4 剧本，请先运行撰稿"
        )

    # 表格上还没保存的草稿也能试听：只在内存里替换这一句，**不写盘**。
    beat_override: ScriptBeat | None = None
    if payload.beat is not None:
        incoming = payload.beat
        if str(incoming.get("beat_id") or "") != beat_id:
            raise HTTPException(
                status_code=400, detail="请求体 beat.beat_id 与路径 beat_id 不一致"
            )
        script = load_model(NarrationScript, script_path)
        old_beat = next(
            (beat for beat in script.beats if beat.beat_id == beat_id), None
        )
        if old_beat is None:
            raise HTTPException(status_code=404, detail=f"剧本里找不到该句：{beat_id}")
        # 字幕原文按「草稿优先、缺省回落剧本」取：前端只改情绪/声场时
        # 不该因为没带 narration_text 就被拒。
        narration_text = str(
            incoming.get("narration_text") or old_beat.narration_text or ""
        ).strip()
        if len(narration_text) < 2:
            raise HTTPException(
                status_code=400, detail="字幕原文去空白后至少需要 2 个字"
            )
        merged_input = {**old_beat.model_dump(mode="json"), **incoming}
        replacement = _merge_script_beats([old_beat], [merged_input])[0]
        replacement = _to_simplified_beat(replacement)
        beat_override = replacement

    # 与 JobRunner._stage_tts 完全相同的配置加载，保证试听与整话合成同源。
    series_config = load_series_config(series_dir)
    overrides = merge_pronunciation_overrides(
        dict(view.config.pronunciation_overrides),
        dict(series_config.pronunciation_overrides),
    )
    voice_cast = merge_voice_cast(
        view.config.tts.voice_cast, series_config.voice_cast
    )
    series_tts = merge_series_tts(view.config.tts, series_config.tts)
    characters = s5_tts.load_bible_characters(series_dir)

    client = job_runner.make_tts_client()
    try:
        try:
            audio_path, duration_ms, cache_hit = await s5_tts.audition_single_beat(
                client,
                series_dir,
                episode_no,
                beat_id,
                beat_override=beat_override,
                overrides=overrides,
                default_voice=view.config.tts.default_voice,
                voice_cast=voice_cast,
                series_tts=series_tts,
                characters=characters,
                ffmpeg_bin=view.config.render.ffmpeg_bin,
                tts_model=view.config.models.tts,
            )
        except s5_tts.TTSStageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        close = getattr(client, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响试听结果
                pass

    suffix = audio_path.suffix.lower()
    media_type = {".wav": "audio/wav", ".mp3": "audio/mpeg"}.get(
        suffix, "application/octet-stream"
    )
    return FileResponse(
        audio_path,
        media_type=media_type,
        filename=audio_path.name,
        content_disposition_type="inline",
        headers={
            "Cache-Control": "no-store",
            "X-W2V-Cache-Hit": "1" if cache_hit else "0",
            "X-W2V-Duration-Ms": str(duration_ms),
        },
    )


@router.get("/api/series/{series_id}/bgm-library")
def get_bgm_library(request: Request, series_id: str) -> dict[str, Any]:
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    return _bgm_library_payload(view, series_id)


@router.get("/api/series/{series_id}/bgm-file/{scope}/{filename}")
def get_bgm_file(request: Request, series_id: str, scope: str, filename: str) -> FileResponse:
    """流式回源一首曲库音频（试听用），scope 仅允许 series/global。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    if scope not in ("series", "global"):
        raise HTTPException(status_code=400, detail="scope 只支持 series / global")
    safe_name = Path(filename).name  # 防路径穿越
    if Path(safe_name).suffix.lower() not in BGM_ALLOWED_SUFFIXES:
        raise HTTPException(status_code=400, detail="不支持的音频格式")
    if scope == "series":
        path = (
            view.registry.series_dir(series_id)
            / s7_renderer.ASSETS_DIR_NAME
            / s7_renderer.BGM_DIR_NAME
            / safe_name
        )
    else:
        path = s7_renderer.assets_root() / s7_renderer.BGM_DIR_NAME / safe_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"找不到曲目：{safe_name}")
    return FileResponse(
        path,
        media_type=BGM_MEDIA_TYPES.get(
            Path(safe_name).suffix.lower(), "application/octet-stream"
        ),
        filename=safe_name,
        content_disposition_type="inline",
    )


@router.post("/api/series/{series_id}/bgm-library/upload")
def upload_bgm_track(request: Request, series_id: str, payload: BgmUploadRequest) -> dict[str, Any]:
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    raw_name = Path(payload.filename or "").name
    if not raw_name:
        raise HTTPException(status_code=400, detail="filename 不能为空")
    suffix = Path(raw_name).suffix.lower()
    if suffix not in BGM_ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail=f"只支持 {', '.join(BGM_ALLOWED_SUFFIXES)} 音频",
        )
    if payload.mood_slot is not None:
        if payload.mood_slot not in s3b_scenes.BGM_MOOD_PRESETS:
            raise HTTPException(
                status_code=400,
                detail=(
                    "mood_slot 必须是五档情绪之一："
                    f"{', '.join(s3b_scenes.BGM_MOOD_PRESETS)}"
                ),
            )
        target_name = f"{payload.mood_slot}{suffix}"
    else:
        target_name = raw_name
    raw_bytes = _decode_base64_audio(payload.content_base64)
    bgm_dir = (
        view.registry.series_dir(series_id)
        / s7_renderer.ASSETS_DIR_NAME
        / s7_renderer.BGM_DIR_NAME
    )
    bgm_dir.mkdir(parents=True, exist_ok=True)
    (bgm_dir / target_name).write_bytes(raw_bytes)
    return _bgm_library_payload(view, series_id)


@router.get("/api/sfx-library")
def get_sfx_library(request: Request) -> dict[str, Any]:
    """音效曲库清单（Patch v4.43）。

    动态生效曲库 = 内置 24 条 + 用户自定义 − 已停用；
    每条带 is_builtin / has_custom_audio / source_type 等归属信息。
    """
    return _sfx_library_payload()


@router.get("/api/sfx-file/{sfx_key}")
def get_sfx_file(request: Request, sfx_key: str) -> FileResponse:
    """回源一个音效素材（试听用）。

    key 必须属于**当前生效曲库**（内置 24 条 + 用户自定义 − 已停用）；
    盘面没有真实素材时按 ``fallback_key`` 回源复用通用音效；都没有则 404。
    """
    key = Path(str(sfx_key or "")).name.strip().lower()
    if not is_valid_sfx_key(key):
        raise HTTPException(status_code=400, detail=f"不是合法的音效键：{sfx_key}")
    resolved = s7_renderer.resolve_sfx_asset(key)
    if resolved is None or not resolved.is_file():
        raise HTTPException(status_code=404, detail=f"找不到音效素材：{key}")
    media_type = SFX_MEDIA_TYPES.get(
        resolved.suffix.lower(), "application/octet-stream"
    )
    return FileResponse(
        resolved,
        media_type=media_type,
        filename=resolved.name,
        content_disposition_type="inline",
    )


@router.post("/api/sfx-library")
def create_sfx_asset(request: Request, payload: SfxCreateRequest) -> dict[str, Any]:
    """新增一个自定义音效（Patch v4.43）。

    key 必须是 ``^[a-z][a-z0-9_]{1,39}$`` 且不与已有生效条目冲突；
    可同时上传音频（``filename`` + ``content_base64``），音频落在
    ``assets/sfx/custom/<key>.<ext>``，有 FFmpeg 时顺手做
    「去首尾静音 + -16 LUFS / 44.1kHz」预处理。
    """
    view = request.app.state.view
    key = str(payload.key or "").strip().lower()
    if not SFX_CUSTOM_KEY_RE.match(key):
        raise HTTPException(
            status_code=400,
            detail=(
                "音效键只能用小写字母开头的小写字母 / 数字 / 下划线（2~40 位）："
                f"{payload.key}"
            ),
        )
    existing = {entry["key"] for entry in get_effective_sfx_catalog()}
    if key in existing:
        raise HTTPException(status_code=400, detail=f"音效键已存在：{key}")

    fallback_key = str(payload.fallback_key or "").strip().lower()
    if fallback_key and not is_valid_sfx_key(fallback_key):
        raise HTTPException(
            status_code=400, detail=f"兜底音效键不存在：{fallback_key}"
        )

    # Patch v4.46：包络档位决定这条音效入库时能留多长，非法值直接拒。
    profile = str(payload.envelope_profile or "").strip()
    if profile and not is_known_envelope_profile(profile):
        raise HTTPException(
            status_code=400, detail=f"不是合法的音效类型：{profile}"
        )

    if str(payload.filename or "").strip() and str(payload.content_base64 or "").strip():
        _sfx_store_uploaded_audio(
            key,
            payload.filename,
            payload.content_base64,
            ffmpeg_bin=view.config.render.ffmpeg_bin,
            profile=profile or None,
        )

    config = load_custom_sfx_config()
    config["custom"].append(
        {
            "key": key,
            "label": str(payload.label or "").strip() or key,
            "category": str(payload.category or "").strip() or "自定义",
            "group": str(payload.group or "").strip() or "道具",
            "fallback_key": fallback_key,
            "envelope_profile": profile or DEFAULT_ENVELOPE_PROFILE,
        }
    )
    save_custom_sfx_config(config)
    return _sfx_library_payload()


@router.patch("/api/sfx-library/{sfx_key}")
def update_sfx_asset(request: Request, sfx_key: str, payload: SfxUpdateRequest) -> dict[str, Any]:
    """修改音效元数据（label / group / category / fallback_key）。"""
    key = str(sfx_key or "").strip().lower()
    config = load_custom_sfx_config()
    builtin_keys = {entry["key"] for entry in SFX_CUE_CATALOG}
    patch: dict[str, str] = {}
    if payload.label is not None:
        patch["label"] = str(payload.label).strip()
    if payload.group is not None:
        patch["group"] = str(payload.group).strip()
    if payload.category is not None:
        patch["category"] = str(payload.category).strip()
    if payload.fallback_key is not None:
        fallback = str(payload.fallback_key).strip().lower()
        if fallback and not is_valid_sfx_key(fallback):
            raise HTTPException(
                status_code=400, detail=f"兜底音效键不存在：{fallback}"
            )
        patch["fallback_key"] = fallback
    if payload.envelope_profile is not None:
        profile = str(payload.envelope_profile).strip()
        if profile and not is_known_envelope_profile(profile):
            raise HTTPException(
                status_code=400, detail=f"不是合法的音效类型：{profile}"
            )
        if profile:
            patch["envelope_profile"] = profile
    if not patch:
        raise HTTPException(status_code=400, detail="没有要修改的字段")

    for item in config["custom"]:
        if item["key"] == key:
            item.update({field: patch[field] for field in patch if field in item})
            save_custom_sfx_config(config)
            return _sfx_library_payload()

    if key in builtin_keys:
        overrides = dict(config["overrides"])
        merged = dict(overrides.get(key) or {})
        merged.update(patch)
        overrides[key] = merged
        config["overrides"] = overrides
        save_custom_sfx_config(config)
        return _sfx_library_payload()

    raise HTTPException(status_code=404, detail=f"音效不存在：{key}")


@router.post("/api/sfx-library/upload")
def upload_sfx_asset(request: Request, payload: SfxUploadRequest) -> dict[str, Any]:
    """上传（替换）一个音效素材（Patch v4.38 / v4.43 放开自定义与内置）。

    音频落在 ``assets/sfx/custom/<key>.<ext>``，**用户上传优先于仓库默认**；
    替换前先删掉同 key 的旧扩展名文件，避免留下两份同名素材。
    """
    view = request.app.state.view
    key = Path(str(payload.sfx_key or "")).name.strip().lower()
    if not is_valid_sfx_key(key):
        raise HTTPException(status_code=400, detail=f"不是合法的音效键：{payload.sfx_key}")
    profile = str(payload.envelope_profile or "").strip()
    if profile and not is_known_envelope_profile(profile):
        raise HTTPException(
            status_code=400, detail=f"不是合法的音效类型：{profile}"
        )
    _sfx_store_uploaded_audio(
        key,
        payload.filename,
        payload.content_base64,
        ffmpeg_bin=view.config.render.ffmpeg_bin,
        profile=profile or None,
    )
    if profile:
        # 用户这次选的类型要记住，后续「一键标准化」按同一档位重整。
        _remember_sfx_envelope_profile(key, profile)
    return _sfx_library_payload()


@router.delete("/api/sfx-library/{sfx_key}")
def delete_sfx_asset(
    request: Request,
    sfx_key: str,
    mode: Literal["delete", "restore_audio", "disable"] = Query("delete"),
) -> dict[str, Any]:
    """删除 / 还原 / 停用一个音效（Patch v4.43）。

    * ``mode=delete``（默认）：删除**自定义**条目（连同它的音频）；
      内置条目不能直接删，请改用 ``disable`` 或 ``restore_audio``；
    * ``mode=restore_audio``：删掉用户上传的音频，还原仓库默认素材；
    * ``mode=disable``：把内置音效停用（不再出现在生效曲库里，随时可还原）。
    """
    key = Path(str(sfx_key or "")).name.strip().lower()
    config = load_custom_sfx_config()
    builtin_keys = {entry["key"] for entry in SFX_CUE_CATALOG}
    # Patch v4.63：官方扩展音包（pack_elevenlabs）是产品内置资产，与内置 40 条
    # 一样「不能直接删、但可以停用 / 还原」。
    pack_keys = {item["key"] for item in load_elevenlabs_pack_manifest()["items"]}
    is_custom = any(item["key"] == key for item in config["custom"])

    if mode == "restore_audio":
        removed = _remove_sfx_custom_audio(key)
        _SFX_DURATION_CACHE.clear()
        return {
            **_sfx_library_payload(),
            "message": (
                f"已还原 {key} 的默认素材"
                if removed
                else f"{key} 没有用户上传的素材，无需还原"
            ),
        }

    if mode == "disable":
        if key not in builtin_keys and key not in pack_keys and not is_custom:
            raise HTTPException(status_code=404, detail=f"音效不存在：{key}")
        hidden = list(config["hidden"])
        if key not in hidden:
            hidden.append(key)
        config["hidden"] = hidden
        # Patch v4.63：停用要压过扩展包的 default_hidden 还原记录。
        config["unhidden"] = [item for item in config["unhidden"] if item != key]
        save_custom_sfx_config(config)
        return {**_sfx_library_payload(), "message": f"已停用音效：{key}"}

    if not is_custom:
        if key in builtin_keys or key in pack_keys:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"内置音效不能直接删除：{key}。"
                    "可用 ?mode=disable 停用，或 ?mode=restore_audio 还原自定义音频。"
                ),
            )
        raise HTTPException(status_code=404, detail=f"音效不存在：{key}")

    config["custom"] = [item for item in config["custom"] if item["key"] != key]
    save_custom_sfx_config(config)
    _remove_sfx_custom_audio(key)
    _SFX_DURATION_CACHE.clear()
    return {**_sfx_library_payload(), "message": f"已删除自定义音效：{key}"}


@router.post("/api/sfx-library/{sfx_key}/restore")
def restore_sfx_asset(request: Request, sfx_key: str) -> dict[str, Any]:
    """把已停用的内置音效重新启用（Patch v4.43）。"""
    key = Path(str(sfx_key or "")).name.strip().lower()
    config = load_custom_sfx_config()
    # Patch v4.63：扩展包的 default_hidden 随仓库生效，本机无法直接删掉它；
    # 用户点「还原启用」时把键记进 unhidden，靠它压过默认停用。
    default_hidden = set(load_elevenlabs_pack_manifest()["default_hidden"])
    if key in config["hidden"]:
        config["hidden"] = [item for item in config["hidden"] if item != key]
    elif key in default_hidden and key not in config["unhidden"]:
        config["unhidden"] = [*config["unhidden"], key]
    elif key in default_hidden:
        raise HTTPException(status_code=404, detail=f"音效已处于启用状态：{key}")
    else:
        raise HTTPException(status_code=404, detail=f"音效没有被停用：{key}")
    save_custom_sfx_config(config)
    return {**_sfx_library_payload(), "message": f"已恢复音效：{key}"}


@router.post("/api/sfx-library/{sfx_key}/normalize")
def normalize_sfx_asset(request: Request, sfx_key: str) -> dict[str, Any]:
    """按包络档位重新标准化一个（或全部）音效素材（Patch v4.46）。

    ``sfx_key="all"`` 时对当前生效曲库里**盘面有素材**的条目逐条重整：
    去前导静音 → 档位裁剪 + 尾淡出 → ``-16 LUFS`` / ``TP=-1.5`` /
    ``44.1kHz``。直接覆盖原文件，返回里带 ``normalized`` 明细方便前端提示。
    """
    view = request.app.state.view
    key = Path(str(sfx_key or "")).name.strip().lower()
    if key != "all" and not is_valid_sfx_key(key):
        raise HTTPException(status_code=400, detail=f"不是合法的音效键：{sfx_key}")
    ffmpeg_bin = view.config.render.ffmpeg_bin
    if key == "all":
        keys = [entry["key"] for entry in get_effective_sfx_catalog()]
    else:
        if not any(entry["key"] == key for entry in get_effective_sfx_catalog()):
            raise HTTPException(status_code=404, detail=f"音效不存在：{key}")
        keys = [key]

    results: list[dict[str, Any]] = []
    for item_key in keys:
        asset = _sfx_custom_audio_path(item_key) or s7_renderer.resolve_sfx_asset(
            item_key
        )
        if asset is None or not asset.is_file():
            results.append(
                {"key": item_key, "normalized": False, "reason": "missing"}
            )
            continue
        profile = _sfx_envelope_profile(item_key)
        tmp = asset.with_name(f".{asset.stem}.normalized{asset.suffix}")
        if not _sfx_preprocess_audio(
            asset, tmp, ffmpeg_bin=ffmpeg_bin, profile=profile
        ):
            tmp.unlink(missing_ok=True)
            results.append(
                {"key": item_key, "normalized": False, "reason": "ffmpeg_failed"}
            )
            continue
        try:
            tmp.replace(asset)
        except OSError:
            tmp.unlink(missing_ok=True)
            results.append(
                {"key": item_key, "normalized": False, "reason": "write_failed"}
            )
            continue
        results.append(
            {"key": item_key, "normalized": True, "profile": profile}
        )

    _SFX_DURATION_CACHE.clear()
    _SFX_HEALTH_CACHE.clear()
    payload = _sfx_library_payload()
    payload["normalized"] = results
    payload["message"] = (
        f"已标准化 {sum(1 for item in results if item['normalized'])} 条音效"
    )
    return payload


@router.delete("/api/series/{series_id}/bgm-library/{filename}")
def delete_bgm_track(request: Request, series_id: str, filename: str) -> dict[str, Any]:
    """只允许删除作品专属曲目，全局曲库受保护。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    safe_name = Path(filename).name
    path = (
        view.registry.series_dir(series_id)
        / s7_renderer.ASSETS_DIR_NAME
        / s7_renderer.BGM_DIR_NAME
        / safe_name
    )
    if not path.is_file():
        raise HTTPException(
            status_code=404, detail=f"作品曲库中找不到曲目：{safe_name}"
        )
    path.unlink()
    return _bgm_library_payload(view, series_id)
