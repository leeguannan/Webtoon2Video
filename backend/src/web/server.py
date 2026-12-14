"""FastAPI 控制台后端（规范第 5 节）。

对外暴露规范第 5 节列出的全部端点，并与根目录已定稿的前端原型（``src/App.tsx``）
保持字段级一致：

===========================  ==========================================
端点                        功能
===========================  ==========================================
``GET/POST /api/series``    列出书架 / 导入新漫画并运行 Stage 0
``GET /api/series/{sid}``   目录 + StoryBible + 各话 manifest 状态
``PUT /api/series/{sid}/memory``  人工编辑角色图谱 / 伏笔 / 叙事基调
``POST /api/jobs/batch``    按作品下发并发任务（跨作品并发，同作品 Stage 4 串行加锁）
``POST /api/episodes/{eid}/rerun`` 从指定阶段断点重跑
``PUT /api/episodes/{eid}/script`` 保存人工修改的 beats（可选从 Stage 5 重跑）
``PATCH /api/episodes/{eid}/panels/{pid}``  标记 / 取消 ``is_transition_blank``
``GET  /api/episodes/{eid}/panels/{file}``   分镜原图回源（Storyboard 缩略图）
``GET/PUT /api/episodes/{eid}/storyboard``   镜头编排读取 / 人工保存（Patch 20）
``POST /api/episodes/{eid}/storyboard/reset``    恢复自动分组
``POST /api/episodes/{eid}/storyboard/generate`` 按镜头组重跑 S4 / 一键制片
``GET /api/episodes/{eid}/events``            SSE 实时推送阶段状态与日志
``GET /api/episodes/{eid}/export``            下载成片 / 外挂字幕 / 文稿
``GET /api/series/{sid}/export-zip``          批量打包成片为 ZIP
``GET/PUT /api/config``                       全局配置读写
``GET/PUT /api/pronunciation-rules``          多音字词典读写（全局 + 作品级）
===========================  ==========================================
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sys
import tempfile
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import ValidationError
from sse_starlette.sse import EventSourceResponse

from core.branding_render import (
    ALL_BRANDING_SLOTS,
    BRANDING_SLOTS,
    EpisodeRenderOptions,
    decode_base64_image,
    load_episode_render_options as load_episode_render_options,
    render_cover_image,
    render_disclaimer_overlay,
    render_publish_cover_image,
    save_branding_image,
    save_episode_render_options,
)
from core.config import (
    AppConfig,
    ConfigError,
    SERIES_CONFIG_FILENAME,
    SeriesBrandingConfig,
    SeriesTTSConfig as SeriesTTSConfig,
    WorkspaceConfig,
    assets_root,
    find_config_path,
    load_config,
    load_env_file,
    load_series_config,
    merge_pronunciation_overrides,
    merge_series_tts,
    merge_voice_cast,
    recommended_voice_for_tts_model,
    resolve_calibrator_model,
    resolve_voice_for_tts_model,
)
from core.subtitle_render import FONT_CANDIDATES
from core.manifest import (
    ARCHIVE_INTERMEDIATE_DIRS as ARCHIVE_INTERMEDIATE_DIRS,
    SEG_CACHE_DIR_NAME as SEG_CACHE_DIR_NAME,
    ManifestManager as ManifestManager,
    dir_size as dir_size,
    infer_stage_artifacts as infer_stage_artifacts,
    infer_stage_status as infer_stage_status,
    utc_now,
)
from core.panel_ids import panel_sort_key
from core.memory import StoryBibleManager
from core.memory_draft import (
    EpisodeMemoryDraft,
    allocate_thread_ids as allocate_thread_ids,
    apply_draft_to_script,
    build_draft_from_script,
    compute_script_memory_hash,
    load_memory_draft,
    resolve_episode_memory_status as resolve_episode_memory_status,
    save_memory_draft,
)
from core.panel_scope import (
    PanelScope,
    clamp_beats_to_scope,
    load_panel_scope,
    order_beats_by_scene,
    violations_payload,
)
from core.normalize import (
    SFX_CUE_ALIASES,
    SFX_CUE_CATALOG,
    SFX_CUSTOM_KEY_RE,
    get_effective_sfx_catalog,
    is_valid_sfx_key,
    load_custom_sfx_config,
    load_elevenlabs_pack_manifest,
    save_custom_sfx_config,
    to_simplified_chinese,
)
from core.style_profiles import (
    list_style_profiles,
    resolve_series_style_profile,
    suggest_style_profile_from_url_or_genre,
)
from core.sfx_normalizer import (
    DEFAULT_ENVELOPE_PROFILE,
    is_known_envelope_profile,
    normalize_sfx_audio,
    probe_sfx_health,
)
from core.io_utils import write_json_atomic
from core.panel_narration import load_panel_narration
from core.review_marks import reviewed_panel_ids
from core.schemas import (
    ArcSummary,
    CharacterProfile,
    EpisodeDigest,
    EpisodeStoryboard,
    NarrationScript as NarrationScript,
    PlotThread,
    ScriptBeat,
    SeriesCatalog,
    StageStatus as StageStatus,
    StoryBibleV2,
    StoryboardScene,
    VisionWindowOutput,
    load_model,
    save_model,
)
from providers.tts_minimax import (
    MINIMAX_FEMALE_VOICE_IDS,
    MINIMAX_MALE_VOICE_IDS,
    MINIMAX_NARRATOR_VOICE_IDS,
    MINIMAX_VOICES,
    voice_sample_filename as minimax_voice_sample_filename,
    DEFAULT_VOICE,
)
from providers.tts_qwen import (
    QWEN3_TTS_VOICES,
    voice_sample_filename,
)
from stages import s0_catalog, s3b_scenes, s5_tts, s6_timeline as s6_timeline, s7_renderer
# Patch v4.59：请求体集中在 web/schemas.py，这里以 ``X as X`` 显式门面重导出，
# 旧测试/旧 import 路径（``from web.server import MemoryUpdateRequest``）全部保持可用。
# Patch v4.59：工作区视图与磁盘状态转换集中在 web/workspace_views.py，门面重导出保持旧路径可用。
from web.workspace_views import (
    WorkspaceView as WorkspaceView,
    _probe_video_geometry as _probe_video_geometry,
)

from web.schemas import (
    BeatAuditionRequest as BeatAuditionRequest,
    BeatRegenerateTTSRequest as BeatRegenerateTTSRequest,
    BgmUploadRequest as BgmUploadRequest,
    BrandingUpdateRequest as BrandingUpdateRequest,
    BrandingUploadRequest as BrandingUploadRequest,
    CalibrateRequest as CalibrateRequest,
    CharacterCheckRequest as CharacterCheckRequest,
    CharacterRenameSync as CharacterRenameSync,
    ConfigUpdateRequest as ConfigUpdateRequest,
    CoverPreviewRequest as CoverPreviewRequest,
    EpisodeResetRequest as EpisodeResetRequest,
    JobBatchRequest as JobBatchRequest,
    MemoryConfirmRequest as MemoryConfirmRequest,
    MemoryDraftUpdateRequest as MemoryDraftUpdateRequest,
    MemoryRefreshRequest as MemoryRefreshRequest,
    MemoryUpdateRequest as MemoryUpdateRequest,
    PanelCropRequest as PanelCropRequest,
    PanelDialoguePatch as PanelDialoguePatch,
    PanelFlagRequest as PanelFlagRequest,
    PanelNarrationRequest as PanelNarrationRequest,
    PanelReviewRequest as PanelReviewRequest,
    PanelSplitRequest as PanelSplitRequest,
    PronunciationRulesRequest as PronunciationRulesRequest,
    PublishCopyUpdateRequest as PublishCopyUpdateRequest,
    PublishCoverGenerateRequest as PublishCoverGenerateRequest,
    RerunRequest as RerunRequest,
    ScriptUpdateRequest as ScriptUpdateRequest,
    SeriesCreateRequest as SeriesCreateRequest,
    SeriesTTSConfigRequest as SeriesTTSConfigRequest,
    SfxCreateRequest as SfxCreateRequest,
    SfxUpdateRequest as SfxUpdateRequest,
    SfxUploadRequest as SfxUploadRequest,
    StoryboardGenerateRequest as StoryboardGenerateRequest,
    StoryboardUpdateRequest as StoryboardUpdateRequest,
    StyleProfileRequest as StyleProfileRequest,
    VisionReplaceSpeakerRequest as VisionReplaceSpeakerRequest,
    VoiceSpecRequest as VoiceSpecRequest,
    _VisionPayload as _VisionPayload,
)

from web.job_runner import (
    STAGE_DEFS as STAGE_DEFS,
    STAGE_IDS,
    EpisodeState as EpisodeState,
    JobError,
    JobRunner,
    MemoryGateError,
)

#: 面板图片后缀。
# Patch v4.59：门面重导出清单。69 个端点搬到 ``web/routes/`` 之后，原先只在
# 端点内使用、但属于本模块门面的符号仍需在此显式导出，
# 令 ``from web.server import X``（routes 模块与既有测试）继续可用。
__all__ = [
    "ALL_BRANDING_SLOTS",
    "ArcSummary",
    "BRANDING_SLOTS",
    "EpisodeRenderOptions",
    "EventSourceResponse",
    "FileResponse",
    "Iterator",
    "JobError",
    "MemoryGateError",
    "PublishCopyUpdateRequest",
    "PublishCoverGenerateRequest",
    "Query",
    "Response",
    "render_disclaimer_overlay",
    "render_publish_cover_image",
    "SFX_CUSTOM_KEY_RE",
    "STAGE_IDS",
    "StoryBibleManager",
    "StreamingResponse",
    "apply_draft_to_script",
    "build_draft_from_script",
    "compute_script_memory_hash",
    "decode_base64_image",
    "is_valid_sfx_key",
    "load_memory_draft",
    "load_panel_scope",
    "merge_pronunciation_overrides",
    "merge_voice_cast",
    "recommended_voice_for_tts_model",
    "render_cover_image",
    "resolve_calibrator_model",
    "save_branding_image",
    "save_episode_render_options",
    "save_memory_draft",
    "suggest_style_profile_from_url_or_genre",
    "tempfile",
    "time",
    "utc_now",
    "violations_payload",
    "zipfile",
]


PANEL_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})

#: 前端 ``StudioConfig`` 的默认音色。
#: Patch v3.1 Patch 11 A1：直接取 provider 的系统默认音色，不再写死旧值。
#: Patch v4.59 整理：主力 TTS provider 已收敛为 MiniMax，默认音色改从
#: :mod:`providers.tts_minimax` 取（原取自 ``tts_qwen`` 的 ``Elias``）。
DEFAULT_TTS_VOICE = DEFAULT_VOICE
DEFAULT_MAX_IMAGE_LONG_EDGE = 1280

#: 可选音色清单（前端下拉展示用）：全量 34 个官方音色的精简条目。
#: Patch v3.2 Patch 13 C2：百炼官方 13 个音色；Patch v3.3 Patch 15：扩充至 34 个
#: （含方言/戏剧音色），目录外官方 ID 仍可手填透传，只是没有静态试听样例。
TTS_VOICE_OPTIONS: tuple[dict[str, str], ...] = tuple(
    {
        "id": str(item["voice_id"]),
        "label": f"{item['display_name']}（{item['description']}）",
    }
    for item in QWEN3_TTS_VOICES
)

#: 试听样例目录名（相对 ``backend/assets/``）。
VOICE_SAMPLES_DIR_NAME = "voice_samples"

#: Patch v3.4 Patch 16：试听样例按供应商分目录（``voice_samples/{provider}/``），
#: 避免百炼与 MiniMax 的同名文件互相覆盖。
VOICE_SAMPLE_PROVIDERS: tuple[str, ...] = ("qwen", "minimax")

#: Patch v3.4 Patch 16：TTS 模型下拉（百炼 / MiniMax / Edge 三套 provider）。
TTS_MODEL_OPTIONS: tuple[str, ...] = (
    "qwen3-tts-flash",
    "qwen-audio-3.1-tts-plus",
    "speech-2.8-hd",
    "speech-2.8-turbo",
    "edge-tts",
)

#: Stage 4 模型下拉推荐项（Patch v3.3 Patch 15：新增 qwen4-max / qwen3.7-plus）。
#: Patch v4.15：新增 deepseek-v4.1-flash-1017（百炼 · DeepSeek 高性价比），
#: 需先在百炼控制台开通该模型的调用权限，未开通时按 MODEL_FALLBACK_CHAIN 降级。
STORY_MODEL_OPTIONS: tuple[str, ...] = (
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.7-plus",
    "qwen-plus",
    "deepseek-v4.1-flash-1017",
)
SCRIPT_MODEL_OPTIONS: tuple[str, ...] = (
    "qwen3.7-plus",
    "qwen-plus",
    "deepseek-v4.1-flash-1017",
    "qwen3.8-max",
)

#: Patch v4.22：识图（视觉抽取）模型下拉。
#: qwen3.7-plus 原生多图 + 长上下文，Stage 3 走批窗抽取（主力推荐）；
#: qwen-vl-max 密集小字 / 气泡归属更强但百炼已下线（404），保留备查；
#: qwen3-vl-plus 经典视觉线（单图模型，逐格抽取）；
#: deepseek-v4.1-flash-1017 百炼多模态，实测带图返回空内容（对比测试用）。
VISION_MODEL_OPTIONS: tuple[str, ...] = (
    "qwen3.7-plus",
    "qwen-vl-max",
    "qwen3-vl-plus",
    "deepseek-v4.1-flash-1017",
)

#: Patch v4.47：**AI 校正模型**下拉推荐项。
#:
#: 校正器要在一屏里读完「前后各 2 句 + 本幕上下文 + 曲库」再一次性给结构化
#: 建议，对长上下文与指令遵循要求高——所以默认给 ``qwen4-max``，
#: 留空则回退使用 Stage 4 的脚本模型（兼容单模型部署）。
CALIBRATOR_MODEL_OPTIONS: tuple[str, ...] = (
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.7-plus",
    "qwen-plus",
    "deepseek-v4.1-flash-1017",
)


def voice_sample_dir() -> Path:
    """试听样例目录：``backend/assets/voice_samples/``。"""
    return assets_root() / VOICE_SAMPLES_DIR_NAME


def _safe_provider_dir(provider: str) -> str:
    """供应商目录名安全化（只允许字母/数字/下划线/连字符）。"""
    return re.sub(r"[^A-Za-z0-9_\-]+", "", (provider or "").strip())


def provider_voice_sample_dir(provider: str) -> Path:
    """某供应商的样例目录：``backend/assets/voice_samples/{provider}/``。"""
    return voice_sample_dir() / _safe_provider_dir(provider)


def voice_sample_path(voice_id: str) -> Path | None:
    """某个音色的试听样例路径。

    Patch v3.3 Patch 15：目录外的百炼官方音色 ID 也允许手填使用，因此不再以
    音色表枚举拒收；统一经 :func:`voice_sample_filename` 安全化，含空格的
    ``Eldric Sage`` 与下划线写法 ``Eldric_Sage`` 解析到同一文件。
    """
    cleaned = voice_id.strip()
    if not cleaned:
        return None
    return voice_sample_dir() / voice_sample_filename(cleaned)


def minimax_voice_sample_path(voice_id: str) -> Path | None:
    """MiniMax 音色的试听样例路径（``voice_samples/minimax/``）。"""
    cleaned = voice_id.strip()
    if not cleaned:
        return None
    return provider_voice_sample_dir("minimax") / minimax_voice_sample_filename(cleaned)


def provider_voice_sample_candidates(provider: str, voice_id: str) -> list[Path]:
    """某供应商音色的样例候选路径：供应商目录优先，回退旧的扁平目录。"""
    cleaned = voice_id.strip()
    name = _safe_provider_dir(provider)
    if not cleaned or not name:
        return []
    filename = (
        minimax_voice_sample_filename(cleaned)
        if name == "minimax"
        else voice_sample_filename(cleaned)
    )
    return [provider_voice_sample_dir(name) / filename, voice_sample_dir() / filename]


def provider_voice_sample_path(provider: str, voice_id: str) -> Path | None:
    """按供应商解析样例路径（供应商目录优先）。"""
    candidates = provider_voice_sample_candidates(provider, voice_id)
    return candidates[0] if candidates else None


def _sample_ready(*candidates: Path | None) -> bool:
    """任一候选样例文件存在即视为就绪。"""
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return True
    return False


def voice_options_payload() -> list[dict[str, Any]]:
    """音色清单（前端分组下拉 + 试听按钮用）。"""
    payload: list[dict[str, Any]] = []
    for item in QWEN3_TTS_VOICES:
        voice_id = str(item["voice_id"])
        payload.append(
            {
                # 规范字段（Patch v3.3 结构）
                "voice_id": voice_id,
                "display_name": str(item["display_name"]),
                "gender": str(item["gender"]),
                "age_group": str(item["age_group"]),
                "category": str(item["category"]),
                "description": str(item["description"]),
                # Patch v3.4 Patch 16：供应商标记，前端据此分组，避免把两套
                # provider 的音色混进同一个 optgroup。
                "provider": "qwen",
                # 兼容别名（前端既有字段名，避免重复口径）
                "id": voice_id,
                "name": str(item["display_name"]),
                "label": f"{item['display_name']}（{item['description']}）",
                # Patch v3.3 Patch 15：带空格的音色 ID 做 URL 编码（Eldric Sage →
                # /api/tts/samples/Eldric%20Sage），路由侧再安全化回 Eldric_Sage.wav。
                "sample_url": f"/api/tts/samples/{quote(voice_id, safe='')}",
                # Patch v3.4 Patch 16：供应商目录优先，旧扁平目录仍兼容。
                "sample_ready": _sample_ready(
                    provider_voice_sample_path("qwen", voice_id),
                    voice_sample_path(voice_id),
                ),
            }
        )
    return payload


def _minimax_voice_category(voice_id: str) -> str:
    """MiniMax 音色归类（前端按类分组展示）。

    narrator=推荐说书旁白、male=男角色、female=女角色。
    """
    if voice_id in MINIMAX_NARRATOR_VOICE_IDS:
        return "narrator"
    if voice_id in MINIMAX_MALE_VOICE_IDS:
        return "male"
    if voice_id in MINIMAX_FEMALE_VOICE_IDS:
        return "female"
    return "other"


#: Patch v4.64：账户音色同步的进程内缓存（只在 ``POST /api/tts/voices/sync``
#: 显式触发时写入）。常规 ``GET`` 接口只读它，绝不发起外网请求——这样页面
#: 加载与离线单测都保持确定性。
_SYNCED_MINIMAX_VOICES: list[dict[str, Any]] = []

#: 静态目录的 ID 集合（同步结果按它判断「新增系统音色」还是「已收录」）。
_STATIC_MINIMAX_VOICE_IDS: frozenset[str] = frozenset(
    str(item["id"]) for item in MINIMAX_VOICES
)


def get_synced_minimax_voices() -> list[dict[str, Any]]:
    """返回已同步的账户音色（深拷贝，调用方可随意改动）。"""
    return [dict(item) for item in _SYNCED_MINIMAX_VOICES]


def update_synced_minimax_voices(voices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """覆盖进程内同步缓存，返回写入后的快照（深拷贝）。

    Patch v4.64：只接受 ``id`` 非空且不在静态目录里的条目——静态目录
    永远是权威来源，同步结果不得覆盖它。
    """
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in voices:
        voice_id = str(item.get("id") or "").strip()
        if not voice_id or voice_id in seen or voice_id in _STATIC_MINIMAX_VOICE_IDS:
            continue
        seen.add(voice_id)
        merged.append(dict(item))
    _SYNCED_MINIMAX_VOICES[:] = merged
    return get_synced_minimax_voices()


def clear_synced_minimax_voices() -> None:
    """清空同步缓存（单测隔离状态用）。"""
    _SYNCED_MINIMAX_VOICES.clear()


#: Patch v4.64 收口：账户音色同步结果的持久化文件名。
#:
#: 刻意放在**运行时工作区**（``workspace_root``）而不是 ``backend/assets/``：
#: ``workspace/`` 已在 ``.gitignore`` 里忽略，克隆与部署都不会把用户账户的
#: 克隆音色带进仓库。
SYNCED_MINIMAX_VOICES_FILENAME = "minimax_synced_voices.json"


def synced_minimax_voices_path(workspace_root: Path | str) -> Path:
    """同步缓存的落盘位置（``workspace_root / minimax_synced_voices.json``）。"""
    return Path(workspace_root) / SYNCED_MINIMAX_VOICES_FILENAME


def load_synced_minimax_voices(workspace_root: Path | str) -> list[dict[str, Any]]:
    """从工作区加载上次同步结果（Patch v4.64 收口）。

    容错口径：文件缺失、JSON 损坏、结构异常、条目类型不对时**一律静默**
    返回当前缓存，绝不让启动阶段因为一个脏文件崩掉。真正写入仍要过一次
    :func:`update_synced_minimax_voices` 的白名单（空 ID / 重复 / 静态目录
    已收录的条目一律丢弃），因此脏数据不会被带进音色列表。
    """
    path = synced_minimax_voices_path(workspace_root)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return get_synced_minimax_voices()
    if not isinstance(data, dict):
        return get_synced_minimax_voices()
    voices = data.get("voices")
    if not isinstance(voices, list):
        return get_synced_minimax_voices()
    cleaned = [item for item in voices if isinstance(item, dict)]
    return update_synced_minimax_voices(cleaned)


def persist_synced_minimax_voices(
    workspace_root: Path | str,
    voices: list[dict[str, Any]],
) -> Path:
    """把同步结果原子写盘到工作区（Patch v4.64 收口）。

    写入失败只记日志、不抛异常：同步本身已成功，磁盘只读或空间不足不该让
    接口 500，最多是「重启后需要重新点一次同步」。
    """
    path = synced_minimax_voices_path(workspace_root)
    try:
        write_json_atomic(
            path,
            {"version": 1, "voices": [dict(item) for item in voices]},
            newline=True,
        )
    except OSError as exc:
        print(f"[server] 写入 MiniMax 同步音色缓存失败（忽略）：{exc}", file=sys.stderr)
    return path


def _iter_minimax_voice_sources() -> list[dict[str, Any]]:
    """静态目录 + 已同步动态音色的合并视图（静态条目在前且权威）。"""
    sources: list[dict[str, Any]] = [dict(item) for item in MINIMAX_VOICES]
    sources.extend(get_synced_minimax_voices())
    return sources


def minimax_voice_options_payload() -> list[dict[str, Any]]:
    """MiniMax 音色清单（Patch v4.64：静态 58 条 + 账户同步的克隆/新增音色）。

    与百炼清单分开暴露，避免前端把两套 provider 的音色混在一起
    （百炼音色发给 MiniMax 会直接 2013 invalid voice_id）。

    数据源是「静态 ``MINIMAX_VOICES`` + 进程内已同步的动态音色」，按 ``id``
    去重且静态条目元数据优先。``category`` 优先采用动态条目自带的分类
    （``cloned`` / ``system``），没有才回退 :func:`_minimax_voice_category`。
    """
    payload: list[dict[str, Any]] = []
    indexed: dict[str, dict[str, Any]] = {}
    for item in _iter_minimax_voice_sources():
        voice_id = str(item["id"])
        entry = indexed.get(voice_id)
        if entry is None:
            entry = {
                "voice_id": voice_id,
                "display_name": str(item["name"]),
                "gender": str(item["gender"]),
                "style": str(item["style"]),
                "recommended_for": str(item["recommended_for"]),
                # Patch v3.4 Patch 16：与百炼条目同构的分类/描述字段，
                # 前端一套渲染逻辑即可同时渲染两套清单。
                # Patch v4.64：动态条目自带的 cloned/system 分类优先保留。
                "category": str(item.get("category") or "")
                or _minimax_voice_category(voice_id),
                # Patch v4.64：童声不再硬编码成 adult，读条目自带 age_group。
                "age_group": str(item.get("age_group") or "adult"),
                "description": f"{item['style']}，{item['recommended_for']}",
                "provider": "minimax",
                # 兼容别名（与百炼条目同构，前端可复用一套渲染逻辑）
                "id": voice_id,
                "name": str(item["name"]),
                "label": f"{item['name']}（{item['style']}）",
                "sample_url": f"/api/tts/samples/minimax/{quote(voice_id, safe='')}",
                "sample_ready": _sample_ready(
                    provider_voice_sample_path("minimax", voice_id),
                    minimax_voice_sample_path(voice_id),
                ),
                # Patch v4.64：克隆音色无本地样例时 sample_ready=False，
                # 前端只禁用试听按钮，不报错。
                "is_cloned": bool(item.get("is_cloned")),
            }
            indexed[voice_id] = entry
            payload.append(entry)
    return payload


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


def _apply_memory_draft_edits(
    draft: EpisodeMemoryDraft,
    payload: MemoryDraftUpdateRequest,
    *,
    episode_no: int,
    reserved_thread_ids: Sequence[str] = (),
) -> tuple[EpisodeMemoryDraft, bool]:
    """把内联编辑合入草稿，返回（新草稿, 是否发生过编辑）。

    纯函数：不改写入参，非法字段交给 pydantic 校验直接抛 ValidationError，
    由 HTTP 层转 400。``episode_digest.episode_no`` 强制钉回本话防错位。

    Patch v4.80：``new_plot_threads`` 现在是**全量待入库列表**——人工可以删掉 AI
    判错的伏笔、也可以自己补一条。新增行的 ``thread_id`` 由
    :func:`core.memory_draft.allocate_thread_ids` 分配下一个空闲 ``tN``，
    ``reserved_thread_ids`` 传基线记忆体里已占用的 id（含已解决的历史伏笔），
    否则会撞号并改掉别人的伏笔。
    """
    updated = draft.model_copy(deep=True)
    edited = False
    if payload.hook_title is not None:
        updated.hook_title = str(payload.hook_title)
        edited = True
    if payload.episode_digest is not None:
        digest = EpisodeDigest.model_validate(payload.episode_digest)
        digest.episode_no = episode_no
        updated.episode_digest = digest
        edited = True
    if payload.character_updates is not None:
        updated.character_updates = [
            CharacterProfile.model_validate(item) for item in payload.character_updates
        ]
        edited = True
    if payload.new_plot_threads is not None:
        updated.new_plot_threads = allocate_thread_ids(
            [PlotThread.model_validate(item) for item in payload.new_plot_threads],
            reserved=set(reserved_thread_ids),
        )
        edited = True
    if payload.resolved_thread_ids is not None:
        updated.resolved_thread_ids = [
            str(item).strip() for item in payload.resolved_thread_ids if str(item).strip()
        ]
        edited = True
    return updated, edited


def _resolve_export_mp4(
    episode_dir: Path,
    episode_id: str,
    episode_no: int,
    render_status: dict[str, Any],
    quality: str,
) -> tuple[Path, str]:
    """定位要下载的 mp4，返回 ``(路径, 下载文件名)``。

    Patch v4.52：``quality`` 三档——

    * ``final``：严格要求正式高清成片（``07_out/*.mp4`` 或 ``exports/EP*_*.mp4``）；
    * ``draft``：只认审片草稿（``07_out/_draft/*.mp4``）；
    * ``auto``（默认）：优先正式版；没有正式版但有草稿时返回草稿版，
      并把下载文件名改成 ``ep_XXX_draft.mp4``——避免下载到正式名却是草稿。
    """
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
    if final_path is None:
        series_dir = episode_dir.parent.parent
        exports_dir = series_dir / "exports"
        if exports_dir.is_dir():
            exports = sorted(
                p
                for p in exports_dir.glob(f"EP{episode_no:03d}_*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if exports:
                final_path = exports[0]

    if quality == "draft":
        target = draft_path
        filename = f"ep_{episode_no:03d}_draft.mp4"
    elif quality == "final":
        target = final_path
        filename = f"ep_{episode_no:03d}.mp4"
    else:
        target = final_path or draft_path
        filename = (
            f"ep_{episode_no:03d}.mp4"
            if final_path is not None
            else f"ep_{episode_no:03d}_draft.mp4"
        )
    if target is None:
        # 没有任何可下载的成片：返回一个必然不存在的路径，交由上层返回 404。
        return out_dir / f"__missing_{episode_id}.mp4", filename
    return target, filename


# ---------------------------------------------------------------------------
# Patch v4.0 Patch 20：镜头编排（Storyboard）接口
# ---------------------------------------------------------------------------
#: 镜头组重生成支持的任务模式。
STORYBOARD_MODES: frozenset[str] = frozenset({"phase1_only", "full_video"})

#: 流水线调度支持的任务模式（Patch v4.36 新增 ``storyboard_prep``）。
#:
#: * ``storyboard_prep``——切幕预备：只跑 S1~S3，顺带做语义切幕，
#:   等人工确认镜头编排后再单独跑 S4（S4 只跑一遍）；
#: * ``phase1_only``——出稿止步：跑到 S4 写稿为止；
#: * ``full_video``——全流程：一直跑到 S7 成片。
RUN_MODES: frozenset[str] = frozenset({"storyboard_prep", "phase1_only", "full_video"})

#: 面板图片后缀 → media type（``/panels/{filename}`` 静态回源用）。
PANEL_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

#: 缩略图 JPEG 质量（Patch v4.25）。
PANEL_THUMBNAIL_QUALITY = 82


def _panel_thumbnail(
    source: Path, width: int
) -> tuple[Path, str]:
    """按宽度生成（并缓存）面板缩略图（Patch v4.25）。

    一话 200~300 个分镜时，前端把 690px 宽的原图整张拉进列表会瞬间吃掉
    几十兆流量与解码时间。这里按需缩到指定宽度（**只缩不放**），
    缓存到 ``02_panels/.thumbs/{stem}_w{width}.jpg``。

    缓存失效条件：目标不存在、或原图 mtime 比缓存新（重切图后原图会更新），
    或缓存文件读不出来。

    返回 ``(图片路径, media_type)``。原图本身已经比目标宽度窄时直接返回原图。
    """
    suffix = source.suffix.lower()
    media_type = PANEL_MEDIA_TYPES.get(suffix, "application/octet-stream")
    try:
        from providers.image_utils import load_image

        with load_image(source) as image:
            origin_width = int(image.width)
            if origin_width <= width:
                # 只缩不放：原图已经够窄，直接回原图。
                return source, media_type
            target_height = max(1, round(int(image.height) * width / origin_width))
            thumbs_dir = source.parent / ".thumbs"
            target = thumbs_dir / f"{source.stem}_w{width}.jpg"
            stale = True
            if target.is_file():
                try:
                    stale = target.stat().st_mtime < source.stat().st_mtime
                except OSError:
                    stale = True
            if stale:
                thumbs_dir.mkdir(parents=True, exist_ok=True)
                resized = image.resize((width, target_height), Image.LANCZOS)
                resized.save(target, format="JPEG", quality=PANEL_THUMBNAIL_QUALITY)
            return target, "image/jpeg"
    except Exception as exc:  # 缩略图失败不能挡住原图回源
        print(f"[web] 缩略图生成失败，回退原图：{source}（{exc}）", file=sys.stderr)
        return source, media_type


def _load_episode_vision(episode_dir: Path) -> VisionWindowOutput | None:
    """读取一话的 Stage 3 视觉结果；缺失或损坏时返回 ``None``。"""
    vision_path = episode_dir / "03_vision" / "vision.json"
    if not vision_path.is_file():
        return None
    try:
        return load_model(VisionWindowOutput, vision_path)
    except Exception:  # noqa: BLE001 - 视觉结果损坏按「尚未识图」处理
        return None


def _validate_storyboard_scenes(
    raw_scenes: list[dict[str, Any]],
    valid_panel_ids: set[str],
    *,
    existing_scenes: Sequence[StoryboardScene] | None = None,
) -> list[StoryboardScene]:
    """校验前端提交的镜头组并构造 ``StoryboardScene`` 列表。

    规则（违例一律抛 ``400``，不交给 pydantic 的 422）：

    * 至少保留一幕，每幕 ``panel_ids`` 非空；
    * 同一分镜不允许跨幕重复引用；
    * 所有分镜必须属于本话；
    * 幕内分镜按 :func:`panel_sort_key` 单调不减排列；
    * 跨幕顺序：后一幕的起始分镜必须排在上一幕末尾分镜之后
      （Patch v4.0 Patch 20.1），否则按剧情时间倒序了。

    Patch v4.7：请求体缺 ``bgm*`` 键时按 ``scene_id`` 从 ``existing_scenes``
    继承配乐四字段，防止其它面板保存时冲掉已配置的幕级 BGM。
    """
    if not raw_scenes:
        raise HTTPException(status_code=400, detail="至少保留一个镜头组")
    existing_by_id = {scene.scene_id: scene for scene in (existing_scenes or [])}
    seen: set[str] = set()
    scenes: list[StoryboardScene] = []
    previous_last_key: tuple[str, int, str] | None = None
    for index, raw in enumerate(raw_scenes):
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail=f"第 {index + 1} 幕格式不正确")
        scene_id = str(raw.get("scene_id") or f"sc_{index + 1:03d}")
        existing = existing_by_id.get(scene_id)
        bgm_mood = (
            str(raw["bgm_mood"])
            if raw.get("bgm_mood") is not None
            else (existing.bgm_mood if existing else "")
        )
        bgm_suggestion = (
            str(raw["bgm_suggestion"])
            if raw.get("bgm_suggestion") is not None
            else (existing.bgm_suggestion if existing else "")
        )
        # bgm / bgm_gain_db 的 None 是合法值（自动选择 / 默认增益），
        # 只能用「键是否存在」区分显式提交与缺键继承。
        bgm_value: str | None
        if "bgm" in raw:
            bgm_value = None if raw["bgm"] is None else str(raw["bgm"])
        else:
            bgm_value = existing.bgm if existing else None
        if "bgm_gain_db" in raw and raw["bgm_gain_db"] is not None:
            try:
                bgm_gain_db = float(raw["bgm_gain_db"])
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"第 {index + 1} 幕的 bgm_gain_db 必须是数字",
                ) from exc
            if not -30.0 <= bgm_gain_db <= 6.0:
                raise HTTPException(
                    status_code=400,
                    detail=f"第 {index + 1} 幕的 bgm_gain_db 必须在 -30~6 dB 之间",
                )
        else:
            bgm_gain_db = existing.bgm_gain_db if existing else None
        panel_ids = [str(pid).strip() for pid in (raw.get("panel_ids") or [])]
        panel_ids = [pid for pid in panel_ids if pid]
        if not panel_ids:
            raise HTTPException(
                status_code=400, detail=f"第 {index + 1} 幕的 panel_ids 不能为空"
            )
        duplicate = next((pid for pid in panel_ids if pid in seen), "")
        if duplicate:
            raise HTTPException(
                status_code=400,
                detail=f"分镜 {duplicate} 被多个镜头组重复引用，请先拆分或合并",
            )
        unknown = next((pid for pid in panel_ids if pid not in valid_panel_ids), "")
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"分镜 {unknown} 不属于本话有效分镜"
            )
        ordered = [panel_sort_key(pid) for pid in panel_ids]
        if any(ordered[i] > ordered[i + 1] for i in range(len(ordered) - 1)):
            raise HTTPException(
                status_code=400,
                detail=f"第 {index + 1} 幕的分镜顺序必须单调不减",
            )
        if previous_last_key is not None and ordered[0] <= previous_last_key:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"第 {index + 1} 幕与前一幕分镜顺序交叉，"
                    "请按剧情时间顺序排列镜头组"
                ),
            )
        previous_last_key = ordered[-1]
        seen.update(panel_ids)
        # Patch v4.29：重组编排（拆分幕 / 合并幕 / 跨幕移格 / 删格）之后，
        # 旧的「画面复核」摘要已经对不上新的分镜组合，必须失效——否则 4A 会
        # 拿着过期摘要去讲早就被改掉的画面。提交值仍等于旧值时强制清空；
        # 用户主动重写过的新摘要照旧保留。
        visual_recap = str(raw.get("visual_recap") or "")
        if existing is not None and list(existing.panel_ids or []) != panel_ids:
            if visual_recap == (existing.visual_recap or ""):
                visual_recap = ""
        scenes.append(
            StoryboardScene(
                # 与 s3b_scenes 约定对齐：scene_index 1-based、scene_id 前缀 sc_。
                scene_id=scene_id,
                scene_index=index + 1,
                title=str(raw.get("title") or ""),
                location=str(raw.get("location") or ""),
                panel_ids=panel_ids,
                enabled=bool(raw.get("enabled", True)),
                must_cover=bool(raw.get("must_cover", True)),
                user_note=str(raw.get("user_note") or ""),
                locked_quotes=[
                    str(item) for item in (raw.get("locked_quotes") or []) if str(item)
                ],
                visual_recap=visual_recap,
                bgm_mood=bgm_mood,
                bgm_suggestion=bgm_suggestion,
                bgm=bgm_value,
                bgm_gain_db=bgm_gain_db,
            )
        )
    return scenes


#: 前端保存脚本时不会回传这些字段（由 Stage 4 产出、前端只读展示）。
#: 客户端未提交时按 ``beat_id`` 从旧剧本继承，避免人工改一句字幕就把角色与音效标注抹掉。
PRESERVED_BEAT_FIELDS: tuple[str, ...] = (
    "speaker_role",
    "sfx_cue",
    "focus_hint",
    # Patch v3.2 Patch 12：说话人性别（前端还没回传该字段，别被前端保存抹掉）
    "speaker_gender",
    # Patch v4.2：逐句指定音色（前端未回传时继承旧值；回传空串 = 改回「跟随角色」）
    "voice_override",
    # Patch v4.4：单句语速微调（前端未回传时继承旧值；显式传 null = 清空，恢复角色默认语速）
    "speed_override",
    # Patch v4.13：解说句归属的镜头组（幕）；前端未回传时继承旧值，显式传 null = 解除归属
    "scene_id",
    # Patch v4.40：音效在本句内的落点（首/中/尾）；前端未回传时继承旧值
    "sfx_position",
    # Patch v4.43：AI 音效建议（前端未回传时继承旧值；显式传 [] = 清空建议）
    "sfx_suggestions",
    # Patch v4.47：全参数表现力（情绪 / 情绪来源 / 声场 / 力度 / 音高 / 人工锁定）。
    # 前端未回传时按 beat_id 从旧剧本继承——AI 校正器写进去的情绪与人工锁定
    # 绝不能因为前端只提交了字幕和送音文本就被抹掉。
    "emotion",
    "emotion_source",
    "tts_sound_effect",
    "tts_intensity",
    "tts_pitch",
    "manual_locks",
)

#: 上面这些字段里允许显式置 ``None``（清空）的，其余字段 ``None`` 非法，按「未提供」处理。
NULLABLE_BEAT_FIELDS: frozenset[str] = frozenset(
    {
        "sfx_cue",
        "speed_override",
        "scene_id",
        # Patch v4.47：情绪 / 声场 / 力度 / 音高都允许清空（回到「不干预」）。
        "emotion",
        "tts_sound_effect",
        "tts_intensity",
        "tts_pitch",
    }
)

_MISSING = object()


def _detect_order_violations(
    beats: Sequence[ScriptBeat],
    scope: PanelScope | None,
) -> list[dict[str, Any]]:
    """检测剧本顺序里的「画面回退」——成片会回头讲前面的画面。

    顺位口径 = 镜头编排的「幕顺序 × 幕内自然序」
    （:meth:`PanelScope.ordered_by_scene`），这正是成片的逻辑播放顺序。

    Patch v4.39：Stage 4 逐幕写作，合并后可能把 A 幕的句子落在 B 幕的
    句子中间（画面本身没错、位置错了），人工在审核台挪句子也会造成同样
    的结果。这类剧本落盘后成片一定「顺序不对」，必须在写回层就能看见。
    """
    if scope is None or scope.is_empty:
        return []
    ordered = scope.ordered_by_scene()
    index_of = {panel_id: index for index, panel_id in enumerate(ordered)}
    violations: list[dict[str, Any]] = []
    last_index = -1
    last_beat_id = ""
    for beat in beats:
        targets = [str(pid) for pid in (getattr(beat, "target_panel_ids", None) or [])]
        indexes = [index_of[pid] for pid in targets if pid in index_of]
        if not indexes:
            continue
        beat_id = str(getattr(beat, "beat_id", "") or "")
        if indexes[0] < last_index:
            violations.append(
                {
                    "beat_id": beat_id,
                    "previous_beat_id": last_beat_id,
                    "panel_ids": targets,
                    "message": (
                        f"{beat_id} 的画面（{targets[0]}）排在了 {last_beat_id} "
                        "之后更早的分镜上，成片会「回头看」"
                    ),
                }
            )
        last_index = max(last_index, indexes[-1])
        last_beat_id = beat_id
    return violations


def _reorder_beats_by_scene(
    beats: Sequence[ScriptBeat],
    scope: PanelScope | None,
) -> list[ScriptBeat]:
    """按幕归属重排解说句（Patch v4.39）。

    人工在审核台挪句子、或 Stage 4 逐幕写作合并后，剧本可能出现
    「A 幕的句子落在 B 幕的句子中间」。这类顺序落盘后成片必然错位，
    保存时按幕重排一次即可自愈（**不改动 beat_id**，用户手加的
    ``b_new_*`` 编号必须原样保留）。
    """
    if scope is None or scope.is_empty or not scope.scene_order:
        return list(beats)
    return order_beats_by_scene(
        beats,
        scene_order=scope.scene_order,
        panel_owner=scope.panel_owner_map(),
    )


def _merge_script_beats(
    existing: list[ScriptBeat], incoming: list[dict[str, Any]]
) -> list[ScriptBeat]:
    """把前端提交的 beats 合并进旧剧本，保留客户端未回传的只读字段。

    规则：请求体里**缺少**该键 → 继承旧值；显式传 ``null`` 且该字段允许为空 → 清空；
    显式传 ``null`` 但字段不允许为空（如 ``focus_hint``）→ 当作未提供并继承旧值，
    免得整个请求因为一个非法值被 422 拒掉。
    """
    by_id = {beat.beat_id: beat for beat in existing}
    merged: list[ScriptBeat] = []
    for item in incoming:
        raw = dict(item)
        old = by_id.get(str(raw.get("beat_id") or ""))
        if old is not None:
            for field in PRESERVED_BEAT_FIELDS:
                value = raw.get(field, _MISSING)
                if value is _MISSING or (
                    value is None and field not in NULLABLE_BEAT_FIELDS
                ):
                    raw[field] = getattr(old, field)
        # Patch v4.47：情绪被显式清空时，来源标签必须一起回到「自动」——
        # 否则会留下「无情绪但来源标着 llm」的矛盾状态。
        if raw.get("emotion") is None:
            raw["emotion_source"] = "auto"
        merged.append(ScriptBeat.model_validate(raw))
    return merged


def _clamp_beat_dicts(
    beats: list[dict[str, Any]], scope: PanelScope | None
) -> list[dict[str, Any]]:
    """把 beat 字典列表里越界的分镜引用收口回编排范围（Patch v4.32）。

    供 auto-pacing / auto-motions 这类「读剧本 → 改字段 → 写回」的接口使用：
    它们不新增内容，但写回时也不该把越界引用重新落盘。
    """
    if scope is None or scope.is_empty:
        return beats
    validated = [ScriptBeat.model_validate(beat) for beat in beats]
    clamped, _violations = clamp_beats_to_scope(validated, scope)
    return [beat.model_dump() for beat in clamped]


def _to_simplified_beat(beat: ScriptBeat) -> ScriptBeat:
    """把一句解说转成简体中文（Patch v4.13 全链路强制简体）。

    只动 ``narration_text``（屏幕字幕）与 ``tts_text``（送入 TTS 的文本）；
    语气词/停顿标签是 ASCII，转换器会原样透传，不会被腰斩。
    """
    updates: dict[str, Any] = {}
    narration = to_simplified_chinese(beat.narration_text)
    if narration != beat.narration_text:
        updates["narration_text"] = narration
    if beat.tts_text:
        tts_text = to_simplified_chinese(beat.tts_text)
        if tts_text != beat.tts_text:
            updates["tts_text"] = tts_text
    if not updates:
        return beat
    return beat.model_copy(update=updates)


def _episode_canonicalizer(
    series_dir: Path,
    beats: Sequence[ScriptBeat],
    *,
    include_role_names_as_candidates: bool = True,
) -> Any:
    """构建本话的角色名归一器（Patch v4.23：归一与只读检查共用一套口径）。

    规范名优先级：作品级专属音色 > 已有 StoryBible > 本话出现频次更高者。

    ``include_role_names_as_candidates=False``（**只读检查**用）：不把用户
    自己写的说话人名字当成新候选名——否则「不在作品角色表里」这件事永远
    判不出来（用户写什么，什么就成了规范名）。同时把角色名并进正文池，
    让「恩慧」这类同音写法依然能被认出来。
    """
    from stages.s4_scriptwriter import build_episode_canonicalizer

    characters = s5_tts.load_bible_characters(series_dir)
    roles = [beat.speaker_role for beat in beats if beat.speaker_role]
    texts = [
        text
        for beat in beats
        for text in (beat.narration_text, beat.tts_text or "")
        if text
    ]
    if include_role_names_as_candidates:
        extra_names: list[str] = list(roles)
    else:
        extra_names = []
        texts = texts + list(roles)
    return build_episode_canonicalizer(
        series_dir,
        characters,
        extra_names=extra_names,
        extra_texts=texts,
    )


def _canonicalize_script_beats(
    series_dir: Path, beats: list[ScriptBeat]
) -> list[ScriptBeat]:
    """统一一批句子的角色名写法（Patch v4.16）。

    * ``speaker_role`` 走角色位归一（全名 / 简称 / 同音变体 → 规范角色名）；
    * ``narration_text`` / ``tts_text`` 走正文归一（只替换确知的角色名变体，
      外貌称呼与「小恩小惠」这类惯用词不受影响）。

    任何异常都不应阻断人工保存，因此失败时原样返回。
    """
    if not beats:
        return beats
    try:
        canonicalizer = _episode_canonicalizer(series_dir, beats)
        payload = canonicalizer.canonicalize_script_dict(
            {"beats": [beat.model_dump(mode="json") for beat in beats]}
        )
        raw_beats = payload.get("beats") or []
        if len(raw_beats) != len(beats):
            return beats
        return [ScriptBeat.model_validate(raw) for raw in raw_beats]
    except Exception as exc:  # noqa: BLE001 - 角色名归一失败不应阻断保存
        print(f"[server] 角色名归一失败，保留原文：{exc}", file=sys.stderr)
        return beats


def _inspect_character_warnings(
    series_dir: Path, beats: Sequence[ScriptBeat]
) -> list[dict[str, Any]]:
    """只读检查一批句子的角色名写法（Patch v4.23）。

    **不改写任何文本**，只返回结构化告警。检查失败不阻断保存（返回空列表）。
    """
    if not beats:
        return []
    try:
        canonicalizer = _episode_canonicalizer(
            series_dir, beats, include_role_names_as_candidates=False
        )
        return [
            warning.to_dict()
            for warning in canonicalizer.inspect_script_beats(list(beats))
        ]
    except Exception as exc:  # noqa: BLE001 - 检查失败不应阻断保存
        print(f"[server] 角色名检查失败，跳过提醒：{exc}", file=sys.stderr)
        return []


def _merge_beats_for_check(
    existing: list[ScriptBeat], incoming: list[dict[str, Any]]
) -> list[ScriptBeat]:
    """检查用的宽松合并（Patch v4.23）。

    正常路径与 PUT 完全一致（继承前端没回传的只读字段）；前端草稿缺字段导致
    校验失败时，退化为「只取检查关心的字段」，不让预检接口因为一条草稿报错。
    """
    try:
        return _merge_script_beats(existing, incoming)
    except ValidationError:
        by_id = {beat.beat_id: beat for beat in existing}
        merged: list[ScriptBeat] = []
        for index, item in enumerate(incoming):
            if not isinstance(item, dict):
                continue
            raw = dict(item)
            old = by_id.get(str(raw.get("beat_id") or ""))
            base = old.model_dump() if old is not None else {}
            for key, value in raw.items():
                if value is not None or key not in base:
                    base[key] = value
            base.setdefault("beat_id", f"b{index + 1}")
            base.setdefault("narration_text", "（待填写）")
            base.setdefault("target_panel_ids", ["panel_001"])
            try:
                merged.append(ScriptBeat.model_validate(base))
            except ValidationError:
                continue
        return merged



def _migrate_character_voice(series_dir: Path, old_key: str, new_key: str) -> bool:
    """把 ``series_config.yaml`` 里的专属音色键从旧角色名迁到新角色名。

    Patch v4.25：用户把「道振」提升为规范名「南道振」后，专属音色还挂在
    旧键上会失效（``character_voices`` 的键就是角色名）。新键已经存在时
    **不覆盖**（用户手工配过的优先），只删旧键。
    """
    path = series_dir / "series_config.yaml"
    if not path.is_file() or not old_key or not new_key or old_key == new_key:
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 档案同步失败不应阻断保存
        print(f"[server] 读取 series_config.yaml 失败：{exc}", file=sys.stderr)
        return False
    if not isinstance(data, dict):
        return False
    tts = data.get("tts")
    if not isinstance(tts, dict):
        return False
    voices = tts.get("character_voices")
    if not isinstance(voices, dict) or old_key not in voices:
        return False
    if new_key not in voices:
        voices[new_key] = voices[old_key]
    del voices[old_key]
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return True


def _apply_character_sync(
    series_dir: Path,
    updates: Sequence[dict[str, Any]],
    *,
    episode_no: int = 0,
) -> list[str]:
    """把用户勾选的角色名写法同步进作品档案（Patch v4.25）。

    **只有前端显式传了 ``sync_character_updates`` 才会调用**；默认一个都不传，
    绝不动档案（Patch v4.23「人工保存原样落盘」铁律）。

    支持三种动作：

    * ``add_alias``：把 ``found_name`` 加进 ``target_canonical`` 的 aliases；
    * ``promote_canonical``：把 ``target_canonical`` 改名为 ``found_name``
      （原名并入 aliases，并去掉重复的 found_name），同时迁移
      ``series_config.yaml`` 里 ``tts.character_voices`` 的旧键；
    * ``register_character``：把 ``found_name`` 登记成新角色。

    返回实际执行的动作列表（形如 ``add_alias:道振<-南道振``）。
    """
    applied: list[str] = []
    if not updates:
        return applied
    bible_path = series_dir / "story_bible.json"
    if not bible_path.is_file():
        print(
            "[server] 没有 story_bible.json，跳过角色档案同步", file=sys.stderr
        )
        return applied
    try:
        bible = load_model(StoryBibleV2, bible_path)
    except Exception as exc:  # noqa: BLE001 - 档案同步失败不应阻断保存
        print(
            f"[server] 读取 story_bible.json 失败，跳过角色档案同步：{exc}",
            file=sys.stderr,
        )
        return applied
    characters = list(bible.characters)
    # Patch v4.48：记住改动前的角色（供快照同步判断 current_status 是否变过）
    # 与本次的改名动作（快照要跟着改名）。
    old_characters = [profile.model_copy(deep=True) for profile in characters]
    renames: list[CharacterRenameSync] = []
    for item in updates:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip()
        found = str(item.get("found_name") or "").strip()
        target = str(item.get("target_canonical") or "").strip()
        if not found:
            continue
        if action == "add_alias":
            for profile in characters:
                if profile.name != target:
                    continue
                if found != profile.name and found not in profile.aliases:
                    profile.aliases = [*profile.aliases, found]
                    applied.append(f"add_alias:{target}<-{found}")
                break
        elif action == "promote_canonical":
            for profile in characters:
                if profile.name != target:
                    continue
                aliases = [alias for alias in profile.aliases if alias != found]
                if target not in aliases:
                    aliases = [*aliases, target]
                profile.aliases = aliases
                profile.name = found
                _migrate_character_voice(series_dir, target, found)
                renames.append(CharacterRenameSync(from_name=target, to_name=found))
                applied.append(f"promote_canonical:{target}->{found}")
                break
        elif action == "register_character":
            if any(profile.name == found for profile in characters):
                continue
            characters.append(
                CharacterProfile(
                    name=found,
                    aliases=[],
                    visual_traits="",
                    current_status="",
                    first_seen_ep=episode_no,
                    last_seen_ep=episode_no,
                )
            )
            applied.append(f"register_character:{found}")
    if not applied:
        return applied
    bible = bible.model_copy(update={"characters": characters})
    save_model(bible, bible_path)
    # Patch v4.48：审核台刚登记的新角色必须立刻对后续话次生效——
    # 按话快照是「截至第 N 话」的只读基线，不同步的话新角色要等到重跑
    # 那一话才进得了档案（防剧透规则仍由 _sync_bible_snapshots 负责）。
    try:
        _sync_bible_snapshots(
            series_dir,
            bible,
            old_characters=old_characters,
            renames=renames,
            deleted_names=[],
        )
    except Exception as exc:  # noqa: BLE001 - 快照同步失败不应阻断保存
        print(f"[server] 同步按话快照失败：{exc}", file=sys.stderr)
    return applied


def _normalize_characters(items: Sequence[dict[str, Any]]) -> list[CharacterProfile]:
    """规整并校验前端提交的角色列表（Patch v4.26）。

    规则（任一不满足 → 400 中文提示）：

    * 主名去首尾空白；空名 → ``角色主名不能为空``；
    * 同一请求内主名重复 → ``角色主名重复：{name}``；
    * aliases 去重、剔除主名与空串；
    * ``first_seen_ep >= 1``（首现话次从第 1 话起）；
    * ``last_seen_ep >= first_seen_ep``（最近出场不能早于首现）。
    """
    characters: list[CharacterProfile] = []
    seen: set[str] = set()
    for item in items:
        data = dict(item)
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValueError("角色主名不能为空")
        if name in seen:
            raise ValueError(f"角色主名重复：{name}")
        seen.add(name)
        aliases: list[str] = []
        for raw_alias in data.get("aliases") or []:
            alias = str(raw_alias).strip()
            if not alias or alias == name or alias in aliases:
                continue
            aliases.append(alias)
        data["name"] = name
        data["aliases"] = aliases
        try:
            profile = CharacterProfile.model_validate(data)
        except ValidationError as exc:
            detail = exc.errors()[0].get("msg", "") if exc.errors() else ""
            raise ValueError(f"角色「{name}」数据不合法：{detail}") from exc
        if profile.first_seen_ep < 1:
            raise ValueError(f"角色「{name}」首现话次必须 ≥ 1")
        if profile.last_seen_ep < profile.first_seen_ep:
            raise ValueError(f"角色「{name}」最近出场话次不能早于首现话次")
        characters.append(profile)
    return characters


def _sync_bible_snapshots(
    series_dir: Path,
    live: StoryBibleV2,
    *,
    old_characters: Sequence[CharacterProfile],
    renames: Sequence[CharacterRenameSync],
    deleted_names: Sequence[str],
    sync_characters: bool = True,
    sync_episodes_index: bool = False,
    sync_plot_threads: bool = False,
    sync_arc_summaries: bool = False,
    min_ep_no: int = 1,
) -> list[str]:
    """把 live 记忆体改动同步到按话只读快照（Patch v4.26 / v4.56）。

    快照 ``bible_snapshots/ep_{N}.json`` 代表「截至第 N 话结束」的 live 状态，
    重跑第 N+1 话时会拿它当基线（见 ``memory.resolve_base_bible``），
    因此必须严守防剧透：

    * ``first_seen_ep > N`` 的角色一律不得进入 ep_N 快照；
    * ``last_seen_ep`` 钳位到 ``<= N``；
    * live 里 ``first_seen_ep <= N`` 但快照缺失的角色补录进去；
    * 快照里的 ``current_status`` **只有**在本次确实改了状态、或发生改名合并时
      才覆盖，否则保留历史状态（避免把最新状态倒灌进历史快照）。

    Patch v4.56 起四个 ``sync_*`` 开关分别控制角色 / 分集详摘 / 伏笔 / 篇章，
    全部带默认值：``sync_characters=True``、其余 ``False``，因此 v4.26 的既有
    调用方式（只传角色三件套）行为完全不变。非角色层同样按 ``<= N`` 裁剪，
    伏笔在 live 已解决但 ``resolved_ep > N`` 时，快照里强制还原为 open。

    返回被改写的快照文件名列表。
    """
    snapshot_dir = series_dir / "bible_snapshots"
    if not snapshot_dir.is_dir():
        return []
    old_status = {c.name: c.current_status for c in old_characters}
    live_by_name = {c.name: c for c in live.characters}
    rename_map = {
        r.from_name.strip(): r.to_name.strip()
        for r in renames
        if r.from_name.strip() and r.to_name.strip() and r.from_name.strip() != r.to_name.strip()
    }
    deleted = {name.strip() for name in deleted_names if name.strip()}
    updated: list[str] = []
    for path in sorted(snapshot_dir.glob("ep_*.json")):
        try:
            ep_no = int(path.stem.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        # Patch v4.57：确认第 K 话时只正向级联后续快照（ep_no >= min_ep_no），
        # 绝不改写第 1..K-1 话的历史快照。默认 1 保持既有全量同步行为。
        if ep_no < min_ep_no:
            continue
        try:
            snapshot = StoryBibleV2.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 坏快照不该阻断档案保存
            print(f"[server] 跳过损坏的快照 {path.name}：{exc}", file=sys.stderr)
            continue
        changed = False
        merged_names: set[str] = set()
        merged_aliases: dict[str, list[str]] = {}

        if sync_characters:
            # 1) 删除：被删角色从快照里剔除
            #    （若该角色是某次改名的源，则交给改名/合并分支处理，不在此删除）
            if deleted:
                keep = [
                    c
                    for c in snapshot.characters
                    if c.name not in deleted or c.name in rename_map
                ]
                if len(keep) != len(snapshot.characters):
                    snapshot.characters = keep
                    changed = True

            # 2) 改名 / 合并
            for old_name, new_name in rename_map.items():
                names = {c.name for c in snapshot.characters}
                if old_name in names and new_name in names:
                    # 合并：旧角色的别名并入新角色，新角色保留主名
                    old_profile = next(c for c in snapshot.characters if c.name == old_name)
                    new_profile = next(c for c in snapshot.characters if c.name == new_name)
                    aliases = list(new_profile.aliases)
                    for alias in [old_name, *old_profile.aliases]:
                        if alias and alias != new_name and alias not in aliases:
                            aliases.append(alias)
                    snapshot.characters = [
                        c for c in snapshot.characters if c.name not in {old_name, new_name}
                    ]
                    live_profile = live_by_name.get(new_name)
                    snapshot.characters.append(
                        new_profile.model_copy(
                            update={
                                "aliases": aliases,
                                "first_seen_ep": min(
                                    new_profile.first_seen_ep, old_profile.first_seen_ep
                                ),
                                "last_seen_ep": max(
                                    new_profile.last_seen_ep, old_profile.last_seen_ep
                                ),
                                "current_status": (
                                    live_profile.current_status
                                    if live_profile is not None
                                    else new_profile.current_status
                                ),
                            }
                        )
                    )
                    merged_names.add(new_name)
                    merged_aliases[new_name] = [
                        alias for alias in aliases if alias not in new_profile.aliases
                    ]
                    changed = True
                elif old_name in names:
                    snapshot.characters = [
                        c.model_copy(update={"name": new_name}) if c.name == old_name else c
                        for c in snapshot.characters
                    ]
                    merged_names.add(new_name)
                    changed = True

            # 3) 对齐 live 字段 + 防剧透剔除
            synced: list[CharacterProfile] = []
            for profile in snapshot.characters:
                live_profile = live_by_name.get(profile.name)
                if live_profile is None:
                    synced.append(profile)
                    continue
                if live_profile.first_seen_ep > ep_no:
                    # 未来才登场的角色不得出现在该话快照里（防跨话剧透）
                    changed = True
                    continue
                updates: dict[str, Any] = {
                    "aliases": list(live_profile.aliases),
                    "visual_traits": live_profile.visual_traits,
                    "gender": live_profile.gender,
                    "first_seen_ep": live_profile.first_seen_ep,
                    # 快照是「截至第 N 话」的历史记录：绝不能因为 live 的全局
                    # last_seen_ep 偏小就把「这一话里出现过」的事实抹掉，
                    # 因此取两者的较大值再钳位到本话。
                    "last_seen_ep": min(
                        max(live_profile.last_seen_ep, profile.last_seen_ep), ep_no
                    ),
                }
                for extra in merged_aliases.get(profile.name, []):
                    if extra and extra not in updates["aliases"]:
                        updates["aliases"].append(extra)
                status_changed = old_status.get(profile.name) != live_profile.current_status
                if status_changed or profile.name in merged_names:
                    updates["current_status"] = live_profile.current_status
                merged = profile.model_copy(update=updates)
                if merged != profile:
                    changed = True
                synced.append(merged)

            # 4) 补录：live 里首现不晚于该话、但快照里缺失的角色
            existing = {c.name for c in synced}
            for live_profile in live.characters:
                if live_profile.name in existing or live_profile.first_seen_ep > ep_no:
                    continue
                synced.append(
                    live_profile.model_copy(
                        update={"last_seen_ep": min(live_profile.last_seen_ep, ep_no)}
                    )
                )
                existing.add(live_profile.name)
                changed = True
            snapshot.characters = synced

        # Patch v4.56：分集详摘按 episode_no <= N 裁剪（绝不漏未来详摘进历史快照）。
        if sync_episodes_index:
            expected_digests = sorted(
                (d for d in live.episodes_index if d.episode_no <= ep_no),
                key=lambda d: d.episode_no,
            )
            if [d.model_dump() for d in expected_digests] != [
                d.model_dump() for d in snapshot.episodes_index
            ]:
                snapshot.episodes_index = [
                    digest.model_copy(deep=True) for digest in expected_digests
                ]
                changed = True

        # Patch v4.56：伏笔按 introduced_ep <= N 裁剪；live 已解决但解决话次
        # 晚于 N 的，在该历史快照里强制还原为 open（防剧透）。
        if sync_plot_threads:
            expected_threads: list[PlotThread] = []
            for thread in live.plot_threads:
                if thread.introduced_ep > ep_no:
                    continue
                if thread.status == "resolved" and (thread.resolved_ep or 0) > ep_no:
                    expected_threads.append(
                        thread.model_copy(update={"status": "open", "resolved_ep": None})
                    )
                else:
                    expected_threads.append(thread.model_copy(deep=True))
            if [t.model_dump() for t in expected_threads] != [
                t.model_dump() for t in snapshot.plot_threads
            ]:
                snapshot.plot_threads = expected_threads
                changed = True

        # Patch v4.56：篇章按 ep_range 右端 <= N 裁剪。
        if sync_arc_summaries:
            expected_arcs = [
                arc.model_copy(deep=True)
                for arc in live.arc_summaries
                if arc.ep_range[1] <= ep_no
            ]
            if [a.model_dump() for a in expected_arcs] != [
                a.model_dump() for a in snapshot.arc_summaries
            ]:
                snapshot.arc_summaries = expected_arcs
                changed = True

        if not changed:
            continue
        save_model(snapshot, path)
        updated.append(path.name)
    return updated


# ---- Patch v4.5：作品级封页 / 双结尾片包 ----
#: Patch v4.7 曲库上传限制：30MB、仅四种音频后缀（与 s7 ASSET_SUFFIX_PRIORITY 对齐）。
BGM_UPLOAD_MAX_BYTES = 30 * 1024 * 1024
BGM_ALLOWED_SUFFIXES = (".mp3", ".m4a", ".wav", ".ogg")


#: Patch v4.38：音效素材允许的后缀与媒体类型（全局音效盘面）。
SFX_ALLOWED_SUFFIXES = (".mp3", ".wav", ".m4a", ".ogg")
SFX_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
}
#: 音效上传体积上限（单个音效文件本来都很小，给 30MB 余量）。
SFX_UPLOAD_MAX_BYTES = 30 * 1024 * 1024

#: Patch v4.42：CC0 采编工具写的溯源清单（文件名固定）。
SFX_SOURCES_FILENAME = "SOURCES_CC0.json"

#: Patch v4.63：ElevenLabs 生成音效的溯源清单（与 CC0 清单并列）。
#: 命中的键在曲库里要显示成 ``elevenlabs`` 来源，而不是误报 ``freesound_cc0``。
SFX_SOURCES_ELEVENLABS_FILENAME = "SOURCES_ELEVENLABS.json"

#: Patch v4.43：全局音效资源库的请求体。
#: Patch v4.43：音效上传体积上限（单个音效文件本来都很小，给 30MB 余量）。
SFX_UPLOAD_MAX_BYTES = 30 * 1024 * 1024

#: Patch v4.42：CC0 采编工具写的溯源清单（文件名固定）。
SFX_SOURCES_FILENAME = "SOURCES_CC0.json"

#: Patch v4.42：音效时长探测缓存 —— key = (路径, mtime, size)，value = 毫秒。
#:
#: 曲库接口每次都要报时长，而探测要走一次 ffprobe；24 条素材逐次起进程
#: 会让这个接口明显变慢。素材是静态资产，按 (mtime, size) 做键缓存即可，
#: 文件一旦被替换（重新采编 / 用户上传）缓存自然失效。
_SFX_DURATION_CACHE: dict[tuple[str, float, int], int] = {}

#: Patch v4.46：音效体检报告缓存 —— key = (路径, mtime, size)，value = 体检字典。
#:
#: 曲库接口要给每条素材报 ``mean_volume_db`` / ``max_volume_db`` / ``warnings``，
#: 而体检要跑 loudnorm + volumedetect（每条两三次 ffmpeg）。素材是静态资产，
#: 按 (mtime, size) 缓存即可；重新采编 / 用户上传后缓存自动失效。
_SFX_HEALTH_CACHE: dict[tuple[str, float, int], dict[str, Any]] = {}


def _sfx_sources_index(filename: str = SFX_SOURCES_FILENAME) -> dict[str, dict[str, Any]]:
    """读取音效溯源清单（默认 ``<assets>/sfx/SOURCES_CC0.json``）。

    Patch v4.63：改为接受文件名，ElevenLabs 清单
    （``SOURCES_ELEVENLABS.json``）复用同一套容错解析。

    文件缺失 / 不是合法 JSON / 结构不是字典 —— 一律回退成空字典，
    **绝不抛异常**：溯源信息只是锦上添花，不能让它把整个曲库接口打挂。
    """
    path = assets_root() / s7_renderer.SFX_DIR_NAME / filename
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): value
        for key, value in raw.items()
        if isinstance(value, dict)
    }


def _sfx_elevenlabs_sources_index() -> dict[str, dict[str, Any]]:
    """ElevenLabs 生成音效的溯源清单（Patch v4.63）。"""
    return _sfx_sources_index(SFX_SOURCES_ELEVENLABS_FILENAME)


def _sfx_duration_ms(path: Path | None) -> int | None:
    """读一个音效文件的时长（毫秒）；读不出来返回 ``None``。"""
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    cache_key = (str(path), stat.st_mtime, stat.st_size)
    cached = _SFX_DURATION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        duration = int(s7_renderer.probe_duration_ms(path))
    except Exception:  # noqa: BLE001 —— 探测失败只影响这一条的时长展示
        return None
    if duration <= 0:
        return None
    _SFX_DURATION_CACHE[cache_key] = duration
    return duration


def _sfx_health_report(
    path: Path | None, *, ffmpeg_bin: str = "ffmpeg"
) -> dict[str, Any] | None:
    """量一条素材的体检指标（带 (mtime, size) 缓存）；没有素材返回 ``None``。"""
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    cache_key = (str(path), stat.st_mtime, stat.st_size)
    cached = _SFX_HEALTH_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        report = probe_sfx_health(path, ffmpeg_bin=str(ffmpeg_bin or "ffmpeg"))
    except Exception:  # noqa: BLE001 —— 体检失败只影响这一条的展示
        return None
    _SFX_HEALTH_CACHE[cache_key] = report
    return report


def _sfx_custom_audio_dir() -> Path:
    """用户上传 / 自定义音效的存放目录（``<assets>/sfx/custom/``）。"""
    return (
        s7_renderer.assets_root()
        / s7_renderer.SFX_DIR_NAME
        / s7_renderer.SFX_CUSTOM_AUDIO_DIRNAME
    )


def _sfx_custom_audio_path(sfx_key: str) -> Path | None:
    """用户上传的音频文件（``sfx/custom/<key>.<ext>``）；没有则返回 ``None``。"""
    return s7_renderer.resolve_audio_asset(_sfx_custom_audio_dir(), sfx_key)


def _sfx_pack_audio_dir() -> Path:
    """官方扩展音包目录（``<assets>/sfx/pack_elevenlabs/``，Patch v4.63）。"""
    return (
        s7_renderer.assets_root()
        / s7_renderer.SFX_DIR_NAME
        / s7_renderer.SFX_PACK_AUDIO_DIRNAME
    )


def _sfx_pack_audio_path(sfx_key: str) -> Path | None:
    """官方扩展音包里的音频文件；没有则返回 ``None``。"""
    return s7_renderer.resolve_audio_asset(_sfx_pack_audio_dir(), sfx_key)


def _remove_sfx_custom_audio(sfx_key: str) -> list[str]:
    """删掉 ``sfx/custom/`` 下某个 key 的全部音频文件，返回被删的文件名。"""
    removed: list[str] = []
    directory = _sfx_custom_audio_dir()
    if not directory.is_dir():
        return removed
    for suffix in s7_renderer.ASSET_SUFFIX_PRIORITY:
        candidate = directory / f"{sfx_key}{suffix}"
        if candidate.is_file():
            try:
                candidate.unlink()
            except OSError:
                continue
            removed.append(candidate.name)
    return removed


def _sfx_envelope_profile(sfx_key: str) -> str:
    """取某个音效键的包络档位（曲库里没有就退回默认瞬态档）。"""
    for entry in get_effective_sfx_catalog():
        if entry["key"] == sfx_key:
            profile = str(entry.get("envelope_profile") or DEFAULT_ENVELOPE_PROFILE)
            return profile if is_known_envelope_profile(profile) else DEFAULT_ENVELOPE_PROFILE
    return DEFAULT_ENVELOPE_PROFILE


def _sfx_preprocess_audio(
    src: Path,
    dst: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    profile: str = DEFAULT_ENVELOPE_PROFILE,
) -> bool:
    """按包络档位预处理音效（去前导静音 → 档位裁剪 + 尾淡出 → -16 LUFS / 44.1kHz）。

    Patch v4.46：改走 :func:`core.sfx_normalizer.normalize_sfx_audio`——时长上限
    与淡出长度由该条目曲库里的 ``envelope_profile`` 决定（瞬态 1.4s / 节奏信号
    2.4s / 转场 2.0s），不再用一条通用滤镜链切所有素材。

    预处理失败（没有 FFmpeg / 编码器不支持 / 文件损坏）时返回 ``False``，
    调用方**安全直存原始文件**——音效差一点处理总比整条音效用不了强。
    """
    if dst.suffix.lower() not in SFX_ALLOWED_SUFFIXES:
        return False
    return normalize_sfx_audio(
        src,
        dst,
        category_profile=profile,
        ffmpeg_bin=str(ffmpeg_bin or "ffmpeg"),
    )


def _sfx_store_uploaded_audio(
    sfx_key: str,
    filename: str,
    content_base64: str,
    *,
    ffmpeg_bin: str = "ffmpeg",
    profile: str | None = None,
) -> Path:
    """把用户上传的音效音频落盘到 ``assets/sfx/custom/<key>.<ext>``。

    * 先删同 key 的旧扩展名文件（避免留下两份同名素材）；
    * 有 FFmpeg 时做「去前导静音 + 档位裁剪 + -16 LUFS / 44.1kHz」预处理，
      预处理不可用（没装 FFmpeg / 编码失败）时**安全直存原始文件**；
    * Patch v4.46：``profile`` 允许调用方显式指定包络档（用户在弹窗里选的
      「音效类型」），缺省才回落到曲库里该 key 的档位。
    """
    raw_name = Path(str(filename or "")).name
    suffix = Path(raw_name).suffix.lower() if raw_name else ".mp3"
    if suffix not in SFX_ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail=f"只支持 {', '.join(SFX_ALLOWED_SUFFIXES)} 音频",
        )
    raw_bytes = _decode_base64_audio(content_base64)
    if len(raw_bytes) > SFX_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"音效体积超过 {SFX_UPLOAD_MAX_BYTES // (1024 * 1024)}MB 上限",
        )

    directory = _sfx_custom_audio_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _remove_sfx_custom_audio(sfx_key)
    target = directory / f"{sfx_key}{suffix}"
    # 临时文件保留正确后缀，FFmpeg 才能识别容器格式。
    tmp = directory / f".tmp_{sfx_key}{suffix}"
    tmp.write_bytes(raw_bytes)
    if _sfx_preprocess_audio(
        tmp,
        target,
        ffmpeg_bin=ffmpeg_bin,
        profile=profile or _sfx_envelope_profile(sfx_key),
    ):
        try:
            tmp.unlink()
        except OSError:
            pass
    else:
        tmp.replace(target)
    _SFX_DURATION_CACHE.clear()
    return target


def _remember_sfx_envelope_profile(sfx_key: str, profile: str) -> None:
    """把用户选的包络档位记进自定义音效配置（Patch v4.46）。

    内置音效写 ``overrides``，自定义音效改自己的条目——两者都在
    ``get_effective_sfx_catalog`` 的合并链里生效，重复上传不会越写越多。
    """
    config = load_custom_sfx_config()
    for item in config["custom"]:
        if item.get("key") == sfx_key:
            item["envelope_profile"] = profile
            save_custom_sfx_config(config)
            return
    builtin_keys = {entry["key"] for entry in SFX_CUE_CATALOG}
    if sfx_key in builtin_keys:
        overrides = dict(config["overrides"])
        merged = dict(overrides.get(sfx_key) or {})
        merged["envelope_profile"] = profile
        overrides[sfx_key] = merged
        config["overrides"] = overrides
        save_custom_sfx_config(config)


def _sfx_library_payload() -> dict[str, Any]:
    """音效曲库清单（**动态生效曲库**：内置 24 条 + 用户自定义 − 停用）。

    每条包含：key / label / category（细类）/ group（一级大类）/
    available（盘面有没有真实素材）/ resolved_filename（实际会用的文件名）/
    fallback_key（兜底音效）/ url（前端试听地址）。

    Patch v4.42 追加：duration_ms（生效素材的实测时长）/
    source_type（``freesound_cc0`` = 采编工具下载的 CC0 素材，
    ``builtin_cc0`` = 仓库内置资产）/ cc0_source（溯源明细）。

    Patch v4.43 追加：is_builtin（是否内置条目）/ has_custom_audio
    （是否被用户上传的音频覆盖）/ source_type 新增 ``custom_upload``；
    顶层追加 hidden_builtin_keys（被停用的内置音效）与 custom_keys。

    Patch v4.63 追加：source_type 新增 ``elevenlabs``（官方扩展音包或
    ``SOURCES_ELEVENLABS.json`` 命中且盘面有音频 —— 内置键被 ElevenLabs
    覆写后不再误报 ``freesound_cc0``）；顶层追加 pack_keys。
    """
    sources = _sfx_sources_index()
    elevenlabs_sources = _sfx_elevenlabs_sources_index()
    config = load_custom_sfx_config()
    pack = load_elevenlabs_pack_manifest()
    pack_keys = {item["key"] for item in pack["items"]}
    builtin_keys = {entry["key"] for entry in SFX_CUE_CATALOG}
    custom_keys = {entry["key"] for entry in config["custom"]}
    items: list[dict[str, Any]] = []
    for entry in get_effective_sfx_catalog():
        key = entry["key"]
        fallback_key = entry.get("fallback_key") or ""
        custom_asset = _sfx_custom_audio_path(key)
        pack_asset = _sfx_pack_audio_path(key)
        resolved = custom_asset or s7_renderer.resolve_sfx_asset(key)
        resolved_name = resolved.name if resolved is not None else ""
        health = _sfx_health_report(resolved)

        source = sources.get(key)
        elevenlabs_source = elevenlabs_sources.get(key)
        duration_ms = _sfx_duration_ms(resolved)
        if duration_ms is None and source is not None:
            try:
                duration_ms = int(round(float(source.get("duration_s") or 0.0) * 1000))
            except (TypeError, ValueError):
                duration_ms = None

        cc0_source: dict[str, Any] | None = None
        if source is not None:
            cc0_source = {
                "sound_id": str(source.get("sound_id") or ""),
                "name": str(source.get("name") or ""),
                "author": str(source.get("author") or ""),
                "license": str(source.get("license") or ""),
                "license_url": str(source.get("license_url") or ""),
                "freesound_url": str(source.get("freesound_url") or ""),
                "fetched_at": str(source.get("fetched_at") or ""),
                "max_duration_s": source.get("max_duration_s"),
            }

        if custom_asset is not None:
            source_type = "custom_upload"
        elif (key in pack_keys or elevenlabs_source is not None) and resolved is not None:
            # Patch v4.63：官方扩展音包 / ElevenLabs 覆写内置素材 —— 溯源以
            # ElevenLabs 为准，CC0 明细置空（避免与已清理的 CC0 清单打架）。
            source_type = "elevenlabs"
            cc0_source = None
        elif key in custom_keys:
            # 已登记但还没上传音频的自定义条目。
            source_type = "custom"
        elif source is not None:
            source_type = "freesound_cc0"
        else:
            source_type = "builtin_cc0"

        items.append(
            {
                "key": key,
                "label": entry["label"],
                "category": entry["category"],
                "group": entry.get("group") or "",
                "available": resolved_name != "",
                "resolved_filename": resolved_name,
                "fallback_key": fallback_key,
                "url": f"/api/sfx-file/{key}",
                "duration_ms": duration_ms,
                "source_type": source_type,
                "cc0_source": cc0_source,
                # Patch v4.63：ElevenLabs 生成参数（前端暂不展示，保留给溯源用）。
                "elevenlabs_source": (
                    {
                        "dest": str(elevenlabs_source.get("dest") or ""),
                        "model_id": str(elevenlabs_source.get("model_id") or ""),
                        "prompt": str(elevenlabs_source.get("prompt") or ""),
                        "prompt_influence": elevenlabs_source.get("prompt_influence"),
                        "duration_seconds": elevenlabs_source.get("duration_seconds"),
                        "loop": bool(elevenlabs_source.get("loop")),
                        "generated_at": str(elevenlabs_source.get("generated_at") or ""),
                    }
                    if elevenlabs_source is not None
                    else None
                ),
                # Patch v4.43：内置 / 自定义归属与「是否被用户音频覆盖」。
                # Patch v4.63：官方扩展音包也归为内置官方素材。
                "is_builtin": key in builtin_keys or key in pack_keys,
                "in_pack": key in pack_keys,
                "pack_audio": pack_asset.name if pack_asset is not None else "",
                "has_custom_audio": custom_asset is not None,
                # Patch v4.46：包络档位 + 体检指标（前端据此标「偏长 / 音量偏低」）。
                "envelope_profile": entry.get("envelope_profile")
                or DEFAULT_ENVELOPE_PROFILE,
                "mean_volume_db": (health or {}).get("mean_volume_db"),
                "max_volume_db": (health or {}).get("max_volume_db"),
                "lufs": (health or {}).get("lufs"),
                "warnings": list((health or {}).get("warnings") or []),
            }
        )
    # Patch v4.63：生效隐藏集 = 扩展包 default_hidden ∪ 本机 hidden − 显式还原。
    default_hidden = set(pack["default_hidden"])
    effective_hidden = (default_hidden | set(config["hidden"])) - set(
        config["unhidden"]
    )
    return {
        "items": items,
        "aliases": dict(SFX_CUE_ALIASES),
        "allowed_suffixes": list(SFX_ALLOWED_SUFFIXES),
        "hidden_builtin_keys": sorted(
            key for key in effective_hidden if key in builtin_keys
        ),
        "custom_keys": sorted(custom_keys),
        "pack_keys": sorted(pack_keys),
        "pack_default_hidden": sorted(default_hidden),
        "unhidden_keys": sorted(config["unhidden"]),
    }


def _decode_base64_audio(content_base64: str) -> bytes:
    """兼容带/不带 ``data:audio/...;base64,`` 前缀的 Base64 音频解码。"""
    payload = content_base64.strip()
    if "," in payload and payload.lower().startswith("data:"):
        payload = payload.split(",", 1)[1]
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"音频 Base64 解码失败：{exc}") from exc
    if not raw:
        raise HTTPException(status_code=400, detail="音频内容为空")
    if len(raw) > BGM_UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=400, detail="音频体积超过 30MB 上限")
    return raw


# ---------------------------------------------------------------------------
# 工作区视图（磁盘状态 → 前端数据结构）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Patch v4.5：作品级封页 / 双结尾片包辅助
# ---------------------------------------------------------------------------
#: 上传槽位 → series_config.yaml 中的图片字段名。
#: Patch v4.71：新增横屏三槽位；旧竖屏槽位保留，配置/URL 结构向后兼容。
_BRANDING_SLOT_FIELDS: dict[str, str] = {
    "cover": "cover_image",
    "outro_continue": "outro_continue_image",
    "outro_final": "outro_final_image",
    "cover_landscape": "cover_landscape_image",
    "outro_continue_landscape": "outro_continue_landscape_image",
    "outro_final_landscape": "outro_final_landscape_image",
}
#: 槽位 → GET payload 中的静态 URL 字段名。
_BRANDING_URL_FIELDS: dict[str, str] = {
    "cover": "cover_url",
    "outro_continue": "outro_continue_url",
    "outro_final": "outro_final_url",
    "cover_landscape": "cover_landscape_url",
    "outro_continue_landscape": "outro_continue_landscape_url",
    "outro_final_landscape": "outro_final_landscape_url",
}


def _branding_image_url(series_id: str, series_dir: Path, rel_path: str | None) -> str | None:
    """把 branding 相对路径拼成带 mtime 防缓存参数的静态 URL；文件缺失返回 ``None``。"""
    if not rel_path:
        return None
    image_path = series_dir / rel_path
    if not image_path.is_file():
        return None
    return f"/workspace/{series_id}/{rel_path}?v={image_path.stat().st_mtime_ns}"


def _series_branding_payload(series_id: str, series_dir: Path) -> dict[str, Any]:
    """组装 GET /branding 的完整响应（配置 + 三个图片 URL + 可用字体）。"""
    branding = load_series_config(series_dir).branding
    payload: dict[str, Any] = {"series_id": series_id}
    payload.update(branding.model_dump())
    for slot, url_field in _BRANDING_URL_FIELDS.items():
        rel_path = getattr(branding, _BRANDING_SLOT_FIELDS[slot])
        payload[url_field] = _branding_image_url(series_id, series_dir, rel_path)
    payload["font_options"] = [
        {"name": name, "path": path}
        for name, path in FONT_CANDIDATES
        if Path(path).is_file()
    ]
    return payload


def _persist_branding(series_dir: Path, branding: SeriesBrandingConfig) -> None:
    """把 branding 配置安全合并写回 ``series_config.yaml``，保留其它顶层键。"""
    series_dir.mkdir(parents=True, exist_ok=True)
    path = series_dir / SERIES_CONFIG_FILENAME
    data: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    data["branding"] = branding.model_dump()
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def _resolve_episode_dir(view: "WorkspaceView", episode_id: str) -> tuple[str, Path, int]:
    """把 ``{series_id}_ep_{no:03d}`` 复合 ID 反解为（作品 ID、单话目录、话次）。"""
    if "_ep_" not in episode_id:
        raise HTTPException(status_code=404, detail=f"无法识别的单话 ID：{episode_id}")
    series_id, suffix = episode_id.rsplit("_ep_", 1)
    if not suffix.isdigit():
        raise HTTPException(status_code=404, detail=f"无法识别的单话 ID：{episode_id}")
    episode_no = int(suffix)
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    episode_dir = view.episode_dir(series_id, episode_no)
    if not episode_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"单话目录不存在：{episode_id}")
    return series_id, episode_dir, episode_no


#: audio_manifest.json 中可能承载音频条目的容器键（与 s6_timeline 解析口径一致）。
_MANIFEST_CONTAINER_KEYS = ("audios", "audio_clips", "clips", "items", "audio_manifest")


def _sync_pause_to_audio_manifest(
    episode_dir: Path, beats: Sequence[ScriptBeat] | Sequence[dict[str, Any]]
) -> int:
    """把剧本侧的 ``pause_after_ms`` 同步进 ``05_audio/audio_manifest.json``。

    Stage 6 的时间轴以 audio_manifest 的停顿为唯一来源，因此人工改稿或自动
    节奏留白后必须把新停顿回写到清单，用户才能只重跑 S6→S7 而无需重跑 S5。
    兼容清单为裸列表或 ``{"audios": [...]}`` 等容器结构；只更新匹配到的
    beat 的停顿字段，不动其它任何字段；原子写回。返回实际同步的条目数。
    """
    manifest_path = episode_dir / "05_audio" / "audio_manifest.json"
    if not manifest_path.is_file():
        return 0

    pause_map: dict[str, int] = {}
    for beat in beats:
        if isinstance(beat, dict):
            beat_id = str(beat.get("beat_id") or "")
            pause = int(beat.get("pause_after_ms") or 0)
        else:
            beat_id = str(getattr(beat, "beat_id", "") or "")
            pause = int(getattr(beat, "pause_after_ms", 0) or 0)
        if beat_id:
            pause_map[beat_id] = max(0, min(2000, pause))
    if not pause_map:
        return 0

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 清单损坏时不阻断剧本保存
        return 0

    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = next(
            (
                candidate
                for key in _MANIFEST_CONTAINER_KEYS
                if isinstance((candidate := data.get(key)), list)
            ),
            None,
        )
        if items is None:
            return 0
    else:
        return 0

    synced = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        beat_id = str(item.get("beat_id") or "")
        if beat_id in pause_map:
            item["pause_after_ms"] = pause_map[beat_id]
            synced += 1
    if synced == 0:
        return 0

    write_json_atomic(manifest_path, data)
    return synced


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------


def create_app(
    config: AppConfig | None = None,
    *,
    workspace: str | None = None,
    runner: JobRunner | None = None,
    client_factory: Any = None,
    tts_factory: Any = None,
) -> FastAPI:
    """构造 FastAPI 应用。

    ``workspace`` 覆盖配置里的工作区根目录（测试与多工作区场景）。
    """
    load_env_file()
    resolved = config or load_config()
    if workspace:
        resolved = resolved.model_copy(
            update={"workspace": WorkspaceConfig(root=Path(workspace))}
        )
    workspace_root = resolved.workspace_root()
    workspace_root.mkdir(parents=True, exist_ok=True)

    # Patch v4.64 收口：启动时恢复上一次成功同步的音色（克隆音色）结果。
    # 脏文件 / 结构异常静默忽略；文件不存在则保持空缓存，避免跨测试污染。
    clear_synced_minimax_voices()
    load_synced_minimax_voices(workspace_root)

    job_runner = runner or JobRunner(
        resolved, client_factory=client_factory, tts_factory=tts_factory
    )
    view = WorkspaceView(resolved, job_runner)

    app = FastAPI(title="Webtoon2Video 控制台", version="2.4")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.config = resolved
    app.state.runner = job_runner
    app.state.view = view
    # Patch v4.47c+d：AI 校正分幕进度（episode_id -> 进度 dict），内存态即可，
    # 进程重启后前端轮询拿不到记录会自然停止，不需要落盘。
    app.state.calibrate_progress = {}
    # 配置文件位置：优先既有配置，否则落在工作区根（便于多工作区与测试隔离）。
    # Patch v3.4 Patch 16：显式传入配置（测试 / 嵌入式场景）时写工作区自己的
    # config.yaml，避免覆盖仓库里的真实部署配置。
    if config is None:
        app.state.config_path = find_config_path() or (workspace_root / "config.yaml")
    else:
        app.state.config_path = workspace_root / "config.yaml"

    def _reload_config() -> AppConfig:
        """重新读取磁盘配置并刷新内存态（工作区根目录保持不变）。

        Patch v4.17：热重载必须**同步给后台调度器与工作区视图**。
        之前只更新 ``app.state.config``，而 ``JobRunner`` 在进程启动时把配置
        拍了一份快照（``self.config``），后台任务每次取模型都读这份快照——
        于是出现「界面显示新模型、后台仍用启动时的旧模型」，
        改完配置必须重启后端才生效。
        这里把新配置同时写回 ``job_runner.config`` 与 ``view.config``，
        保存后下一个后台任务就会用上新模型，无需重启。
        """
        path = app.state.config_path
        updated = app.state.config
        if path.is_file():
            try:
                updated = load_config(path)
            except ConfigError:  # 配置损坏时保留旧值，避免把服务打挂
                updated = app.state.config
        updated = updated.model_copy(
            update={"workspace": WorkspaceConfig(root=workspace_root)}
        )
        app.state.config = updated
        # Patch v4.17：同步给后台调度器（模型选择）与工作区视图（音色/渲染设置）。
        app.state.runner.config = updated
        app.state.view.config = updated
        return updated

    # 静态资源：前端通过 /workspace/... 直接取图片、字幕与成片。
    app.mount(
        "/workspace",
        StaticFiles(directory=str(workspace_root)),
        name="workspace",
    )

    # ------------------------------------------------------------------
    # 书架
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 配音设置（Patch v3.2 Patch 13 C2）
    # ------------------------------------------------------------------





    # ---- Patch v4.44：漫画风格预设（多风格引擎）----







    # ---- Patch v4.5：作品级封页写字 + 双结尾图片包 ----













    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------










    # ------------------------------------------------------------------
    # 单句重配 TTS（Patch v4.12）
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 镜头编排（Storyboard，Patch v4.0 Patch 20）
    # ------------------------------------------------------------------





    # ------------------------------------------------------------------
    # Patch v4.7：作品曲库管理 + 按幕 AI 配乐建议
    # ------------------------------------------------------------------


















    # ------------------------------------------------------------------
    # SSE
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 路由注册
    # ------------------------------------------------------------------
    # Patch v4.59：69 个端点已从本函数内搬迁到 ``web/routes/`` 下按业务域
    # 拆分的 APIRouter（series / storyboard / script / tts_media / memory /
    # jobs_export）。此处统一 include，注册顺序与原闭包顺序一致，避免路径
    # 匹配优先级变化。延迟导入是为了让 routes 模块能 ``from web.server
    # import ...`` 复用本文件的模块级符号而不成环。
    app.state.reload_config = _reload_config
    from web.routes import jobs_export as _routes_jobs_export
    from web.routes import memory as _routes_memory
    from web.routes import publish as _routes_publish
    from web.routes import script as _routes_script
    from web.routes import series as _routes_series
    from web.routes import storyboard as _routes_storyboard
    from web.routes import tts_media as _routes_tts_media

    for _route_module in (
        _routes_series,
        _routes_storyboard,
        _routes_script,
        _routes_tts_media,
        _routes_memory,
        _routes_jobs_export,
        # Patch v4.67：单话「AI 发布文案」读写路由（GET / POST generate / PUT）。
        _routes_publish,
    ):
        app.include_router(_route_module.router)

    return app


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Storyboard / BGM 视图组装（Patch v4.59：从 create_app 内提升为模块级）
# ---------------------------------------------------------------------------


def _storyboard_payload(
    view: WorkspaceView,
    storyboard: EpisodeStoryboard,
    episode_id: str,
    series_id: str,
    episode_no: int,
) -> dict[str, Any]:
    """组装镜头编排响应：storyboard 本体 + 每格缩略图/摘要/对白索引。

    Patch v4.76：逐格检视弹窗要在大图旁边显示尺寸、音效、时空标签、非剧情
    类型与核对状态，这些数据 ``_panels_bundle`` 一次就能全给出来，因此这里
    不再分别调用 ``panels()`` 与 ``_vision_panels()``（旧实现会把
    ``vision.json`` 解析两遍）。

    仍然以 Stage 3 的面板列表为主轴：编制上引用了某格但图片已被删掉时，
    前端还能看到它的摘要与对白（只是没有缩略图），不至于整格凭空消失。
    """
    panel_items, vision_panels = view._panels_bundle(series_id, episode_no)
    item_by_id: dict[str, dict[str, Any]] = {
        str(item["panel_id"]): item for item in panel_items
    }
    reviewed = reviewed_panel_ids(view.episode_dir(series_id, episode_no))
    # Patch v4.79：人工标注的「本格旁白」随编排一起下发（空串 = 没标注）。
    manual_narrations = load_panel_narration(
        view.episode_dir(series_id, episode_no)
    )
    panels_index: dict[str, dict[str, Any]] = {}
    for panel in vision_panels:
        item = item_by_id.get(panel.panel_id)
        if item is not None:
            # ``panels()`` 的 image_url 指向 /workspace 静态目录，带 ?v= 缓存击穿参数，
            # 但静态目录不认 ?w=（缩略图不会生效）。这里改回 /api 的缩略图端点，
            # 同时把 ?v= 原样带过去，裁剪/拆分/还原后浏览器缓存照样失效。
            raw_url = str(item.get("image_url") or "")
            base, _, query = raw_url.partition("?")
            filename = Path(base).name
            version = ""
            for pair in query.split("&"):
                if pair.startswith("v=") and len(pair) > 2:
                    version = pair[2:]
            image_url = f"/api/episodes/{episode_id}/panels/{filename}"
            if version:
                image_url = f"{image_url}?v={version}"
        else:
            filename = f"{panel.panel_id}.png"
            image_url = f"/api/episodes/{episode_id}/panels/{filename}"
        panels_index[panel.panel_id] = {
            "panel_id": panel.panel_id,
            "image_url": image_url,
            "scene_summary": panel.scene_summary,
            "dialogues": [item.model_dump() for item in panel.dialogues],
            # Patch v4.58：识图存疑告警随分幕编排一起下发，前端逐格标黄。
            "vision_warnings": list(getattr(panel, "vision_warnings", ()) or ()),
            # Patch v4.76：逐格检视所需字段（缺图时回落为 None / 默认值）。
            "width": int(item["width"]) if item else None,
            "height": int(item["height"]) if item else None,
            "is_tall_panel": bool(item.get("is_tall_panel")) if item else False,
            "has_vision": True,
            "is_transition_blank": bool(panel.is_transition_blank),
            "is_pure_text_card": bool(getattr(panel, "is_pure_text_card", False)),
            "non_story_type": str(getattr(panel, "non_story_type", "none") or "none"),
            "sfx_list": list(panel.sfx_list),
            # Patch v4.77：人工在检视器里标记的「画面出镜人物」，供角色区显示与
            # 弹窗内继续编辑（S4 的 [出镜：…] 标签读的是同一份数据）。
            "characters": list(getattr(panel, "characters", ()) or ()),
            "timeline_type": str(getattr(panel, "timeline_type", "present") or "present"),
            "source_slice_range": (
                list(item.get("source_slice_range") or []) if item else []
            ),
            "reviewed": panel.panel_id in reviewed,
        }
        if panel.panel_id in manual_narrations:
            # Patch v4.79：人工要求「这一格必须有旁白」时写的内容。**只有标注过
            # 的格子才带这个键**——空串表示「要讲，话由 AI 补」，而"没有这个键"
            # 才是"没标注"（S4 按 AI 判断走）。两者不能混为一谈。
            panels_index[panel.panel_id]["manual_narration"] = manual_narrations[
                panel.panel_id
            ]
    payload = storyboard.model_dump()
    payload["panels_index"] = panels_index
    return payload


BGM_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}


def _bgm_library_payload(view: WorkspaceView, series_id: str) -> dict[str, Any]:
    """组装曲库响应：五档情绪预设 + 作品/全局曲目（带试听 URL）。"""
    series_dir = view.registry.series_dir(series_id)
    tracks = []
    for item in s7_renderer.list_bgm_library(series_dir):
        tracks.append(
            {
                "filename": item["filename"],
                "scope": item["scope"],
                "size_bytes": item["size_bytes"],
                "url": (
                    f"/api/series/{series_id}/bgm-file/"
                    f"{item['scope']}/{quote(item['filename'])}"
                ),
            }
        )
    moods = [
        {"mood": mood, **preset}
        for mood, preset in s3b_scenes.BGM_MOOD_PRESETS.items()
    ]
    return {"series_id": series_id, "moods": moods, "tracks": tracks}


async def _resolve_catalog(source: str) -> SeriesCatalog:
    """把 URL / ``local://`` / 本地目录解析成作品目录。"""
    from core.http_client import build_client, local_path_from_url

    if source.startswith("local://"):
        return s0_catalog.import_local_catalog(local_path_from_url(source))
    path = Path(source).expanduser()
    if path.exists():
        return s0_catalog.import_local_catalog(path)
    async with build_client() as client:
        return await s0_catalog.fetch_series_catalog(client, source)


def _config_payload(config: AppConfig) -> dict[str, Any]:
    """把后端配置映射成前端 ``StudioConfig``（不返回 API Key 明文）。"""
    return {
        "bailianBaseUrl": config.api.base_url,
        "visionModel": config.models.vision,
        # Patch v4.22：识图模型下拉推荐项（前端「视觉模型」下拉）。
        "visionModelOptions": list(VISION_MODEL_OPTIONS),
        "scriptModel": config.models.script,
        # Patch v3.3 Patch 15：4A 故事模型与 Stage 4 模型下拉推荐项。
        "storyModel": config.models.story_model,
        "storyModelOptions": list(STORY_MODEL_OPTIONS),
        "scriptModelOptions": list(SCRIPT_MODEL_OPTIONS),
        # Patch v4.47：AI 校正模型（留空 = 沿用脚本模型）。
        "calibratorModel": config.models.calibrator,
        "calibratorModelOptions": list(CALIBRATOR_MODEL_OPTIONS),
        # Patch v4.47c：S4 出稿后是否自动跑 AI 校正（默认关）。
        "autoCalibrateAfterS4": config.auto_calibrate_after_s4,
        # Patch v4.57：跨话记忆确认门禁（默认开）。
        "requireMemoryConfirmation": bool(
            getattr(config, "require_memory_confirmation", True)
        ),
        # Patch v4.51：Stage 7 编码器策略 + 分段级增量缓存开关。
        "videoEncoder": config.render.video_encoder,
        "enableSegmentCache": config.render.enable_segment_cache,
        # Patch v4.60：FFmpeg 可执行文件路径（切 ffmpeg-full 才有 libass 烧录能力）。
        "ffmpegBin": config.render.ffmpeg_bin,
        # ---- Patch v4.60：画面 / 运镜 / 字幕表现力增强（默认关 = 历史行为不变）----
        # S3 本地轻量视觉：面部焦点精修 + 气泡检测（本地 ONNX 权重路径）。
        "enableLocalFaceFocus": config.render.enable_local_face_focus,
        "localFaceModelPath": config.render.local_face_model_path,
        "localTextDetectorModelPath": config.render.local_text_detector_model_path,
        # S7 幕间转场。
        "enableSceneTransitions": config.render.enable_scene_transitions,
        "sceneTransitionDefault": config.render.scene_transition_default,
        "sceneTransitionDurationMs": config.render.scene_transition_duration_ms,
        # S7 亚像素运镜 + 2.5D 景深视差。
        "enableSubpixelMotion": config.render.enable_subpixel_motion,
        "enableDepthParallax": config.render.enable_depth_parallax,
        "depthModelPath": config.render.depth_model_path,
        "depthParallaxStrength": config.render.depth_parallax_strength,
        # 动态逐字字幕。
        "enableDynamicSubtitles": config.render.enable_dynamic_subtitles,
        # Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发拆拍上限。
        "s4Chapters": config.concurrency.s4_chapters,
        "ttsModel": config.models.tts,
        # Patch v3.4 Patch 16：TTS 模型下拉（百炼 / MiniMax / Edge）。
        "ttsModelOptions": list(TTS_MODEL_OPTIONS),
        # Patch v3.1 Patch 11 A1/A2：默认音色来自 ``config.tts.default_voice``，
        # 没有配置时退回 provider 的系统默认音色（Patch v4.59 起为 MiniMax 默认旁白音色）。
        # Patch v3.4 Patch 16：回显按当前 TTS 模型做跨模型兜底（百炼音色发给
        # MiniMax 会直接 2013 invalid voice_id，这里提前换成 MiniMax 音色）。
        "ttsVoice": resolve_voice_for_tts_model(
            config.tts.default_voice or DEFAULT_TTS_VOICE,
            tts_model=config.models.tts,
        ),
        # Patch v3.1 Patch 11 A1：可选音色清单，供前端下拉展示。
        # Patch v3.4 Patch 16：改为完整条目（带 sample_url/sample_ready），
        # 前端才能在全局配置页直接试听百炼音色。
        "ttsVoiceOptions": voice_options_payload(),
        # Patch v3.4 Patch 16：MiniMax 音色清单单独下发，避免两套 provider 混用。
        "minimaxVoiceOptions": minimax_voice_options_payload(),
        "maxImageLongEdge": DEFAULT_MAX_IMAGE_LONG_EDGE,
        "aspectRatio": config.video.aspect_ratio,
        # Patch v4.71：画幅尺寸与免责水印口径一并下发，前端提示文案不再写死。
        "videoWidth": int(config.video.width),
        "videoHeight": int(config.video.height),
        "disclaimerEnabled": bool(config.video.disclaimer_enabled),
        "disclaimerText": str(config.video.disclaimer_text),
        "bgmDuckingDb": config.render.bgm_gain_db,
        "apiKeyEnv": config.api.api_key_env,
        "timeoutS": config.api.timeout_s,
        "maxRetries": config.api.max_retries,
        "workspaceRoot": str(config.workspace_root()),
    }


def _series_style_profile_payload(view: WorkspaceView, series_id: str) -> dict[str, Any]:
    """作品当前生效的漫画风格预设（Patch v4.44）。

    返回：预设 id、解析后的完整数值（预设 ← 作品覆盖 ← 临时覆盖三层合并）、
    作品级覆盖字典，以及全部可选预设列表。
    """
    if view.catalog(series_id) is None:
        raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    series_config = load_series_config(series_dir)
    resolved = resolve_series_style_profile(series_config)
    overrides = getattr(series_config, "style_overrides", {}) or {}
    return {
        "style_profile": resolved.id,
        "profile": resolved.to_dict(),
        "style_overrides": dict(overrides),
        "available": list_style_profiles(),
    }


def _series_tts_payload(
    config: AppConfig, view: WorkspaceView, series_id: str
) -> dict[str, Any]:
    """作品级配音设置 + 已识别角色清单（前端设置页用）。"""
    if view.catalog(series_id) is None:
        raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    series_config = load_series_config(series_dir)
    merged = merge_series_tts(config.tts, series_config.tts)

    characters: list[dict[str, Any]] = []
    bible_path = series_dir / "story_bible.json"
    if bible_path.is_file():
        try:
            bible = load_model(StoryBibleV2, bible_path)
        except Exception:  # noqa: BLE001 - 记忆体损坏时按「没有角色」处理
            bible = None
        if bible is not None:
            for character in bible.characters:
                characters.append(
                    {
                        "name": character.name,
                        "aliases": list(character.aliases or []),
                        "gender": character.gender or "unknown",
                        "traits": character.visual_traits,
                    }
                )

    return {
        "series_id": series_id,
        "narrator": merged.narrator.model_dump(),
        "default_male": merged.default_male.model_dump(),
        "default_female": merged.default_female.model_dump(),
        "character_voices": {
            name: spec.model_dump() for name, spec in merged.character_voices.items()
        },
        "characters": characters,
        "voices": voice_options_payload(),
        # Patch v3.4 Patch 16：MiniMax 28 音色一并下发，前端作品配音面板
        # 才能选到 MiniMax 音色并直接试听（百炼音色发给 MiniMax 会 2013）。
        "minimax_voices": minimax_voice_options_payload(),
    }


def _collect_rules(config: AppConfig, view: WorkspaceView) -> list[dict[str, Any]]:
    """收集全局 + 各作品级的多音字词典。"""
    rules: list[dict[str, Any]] = []
    for source, replacement in (config.pronunciation_overrides or {}).items():
        rules.append(
            {
                "id": f"global_{source}",
                "series_id": None,
                "source": source,
                "replacement": replacement,
                "note": "全局规则",
            }
        )
    for series_id in view.series_ids():
        series_config = load_series_config(view.registry.series_dir(series_id))
        for source, replacement in (series_config.pronunciation_overrides or {}).items():
            rules.append(
                {
                    "id": f"{series_id}_{source}",
                    "series_id": series_id,
                    "source": source,
                    "replacement": replacement,
                    "note": f"{series_id} 专属规则",
                }
            )
    return rules


def main() -> None:  # pragma: no cover - 手动启动入口
    """``python -m web.server``：启动控制台后端。

    监听地址与端口可用环境变量覆盖（默认 127.0.0.1:8123）：
    ``W2V_HOST`` / ``W2V_PORT``。前端 ``vite.config.ts`` 的 proxy 默认指向同一端口。
    工作区根目录可用 ``W2V_WORKSPACE`` 覆盖（默认取 ``config.yaml`` 的 ``workspace.root``）。
    """
    import os

    import uvicorn

    host = os.environ.get("W2V_HOST", "127.0.0.1")
    port = int(os.environ.get("W2V_PORT", "8123"))
    workspace = os.environ.get("W2V_WORKSPACE") or None
    uvicorn.run(create_app(workspace=workspace), host=host, port=port)


if __name__ == "__main__":  # pragma: no cover - 手动执行入口
    main()
