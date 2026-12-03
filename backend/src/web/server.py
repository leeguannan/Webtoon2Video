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
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import quote

import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from sse_starlette.sse import EventSourceResponse

from core.branding_render import (
    BRANDING_SLOTS,
    EpisodeRenderOptions,
    decode_base64_image,
    load_episode_render_options,
    render_cover_image,
    save_branding_image,
    save_episode_render_options,
)
from core.config import (
    AppConfig,
    ConfigError,
    SERIES_CONFIG_FILENAME,
    SeriesBrandingConfig,
    SeriesTTSConfig,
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
    ARCHIVE_INTERMEDIATE_DIRS,
    SEG_CACHE_DIR_NAME,
    ManifestManager,
    dir_size,
    infer_stage_artifacts,
    infer_stage_status,
    utc_now,
)
from core.panel_ids import panel_sort_key
from core.memory import StoryBibleManager
from core.memory_draft import (
    EpisodeMemoryDraft,
    apply_draft_to_script,
    build_draft_from_script,
    compute_script_memory_hash,
    load_memory_draft,
    resolve_episode_memory_status,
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
from core.schemas import (
    ArcSummary,
    CharacterProfile,
    DialogueBubble,
    EpisodeDigest,
    EpisodeStoryboard,
    NarrationScript,
    PlotThread,
    ScriptBeat,
    SeriesCatalog,
    StageStatus,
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
from stages import s0_catalog, s3b_scenes, s5_tts, s6_timeline, s7_renderer
from web.job_runner import (
    STAGE_DEFS,
    STAGE_IDS,
    EpisodeState,
    JobError,
    JobRunner,
    MemoryGateError,
)

#: 面板图片后缀。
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


def minimax_voice_options_payload() -> list[dict[str, Any]]:
    """MiniMax 音色清单（Patch v3.4 Patch 16，28 条）。

    与百炼清单分开暴露，避免前端把两套 provider 的音色混在一起
    （百炼音色发给 MiniMax 会直接 2013 invalid voice_id）。
    """
    payload: list[dict[str, Any]] = []
    for item in MINIMAX_VOICES:
        voice_id = str(item["id"])
        payload.append(
            {
                "voice_id": voice_id,
                "display_name": str(item["name"]),
                "gender": str(item["gender"]),
                "style": str(item["style"]),
                "recommended_for": str(item["recommended_for"]),
                # Patch v3.4 Patch 16：与百炼条目同构的分类/描述字段，
                # 前端一套渲染逻辑即可同时渲染两套清单。
                "category": _minimax_voice_category(voice_id),
                "age_group": "adult",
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
            }
        )
    return payload


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


class SeriesCreateRequest(BaseModel):
    """``POST /api/series`` 请求体。"""

    url: str
    title: str = ""
    #: Patch v4.44：漫画风格预设 id（空串 = 用默认 drama_suspense）。
    style_profile: str = ""


class CharacterRenameSync(BaseModel):
    """Patch v4.26：角色主名改动的同步描述。"""

    #: 改名前的角色主名。
    from_name: str
    #: 改名后的角色主名。
    to_name: str


class MemoryUpdateRequest(BaseModel):
    """``PUT /api/series/{series_id}/memory`` 请求体。"""

    narration_style: str | None = None
    characters: list[dict[str, Any]] | None = None
    plot_threads: list[dict[str, Any]] | None = None
    arc_summaries: list[dict[str, Any]] | None = None
    #: Patch v4.26：本次提交里发生的角色主名改动。用于迁移专属音色键
    #: （``series_config.yaml`` 的 ``tts.character_voices``）并同步按话快照。
    character_renames: list[CharacterRenameSync] = Field(default_factory=list)
    #: Patch v4.26：本次提交里被删除的角色主名（快照同步时一并剔除）。
    deleted_character_names: list[str] = Field(default_factory=list)
    #: Patch v4.26：是否把改动同步到 ``bible_snapshots/ep_*.json``。
    sync_snapshots: bool = True
    #: Patch v4.56：分集详摘整表（与 view.story_bible 的 recent_digests 同构）。
    episodes_index: list[dict[str, Any]] | None = None
    #: Patch v4.56：分集详摘的别名入参（与 episodes_index 同传时后者优先）。
    recent_digests: list[dict[str, Any]] | None = None


class MemoryRefreshRequest(BaseModel):
    """``POST /api/episodes/{episode_id}/memory/refresh`` 请求体（Patch v4.56）。"""

    #: True 时调用 LLM 基于定稿重归纳记忆五字段；False 只跑零 LLM 确定性收口。
    use_llm: bool = True
    #: Patch v4.57：默认 False——刷新只更新待确认草稿，不绕过门禁直接写库；
    #: 显式传 True 时才经 StoryBibleManager 回写 story_bible.json 与按话快照。
    apply_to_bible: bool = False


class MemoryDraftUpdateRequest(BaseModel):
    """``PUT /memory-draft`` 请求体：单话记忆草稿的内联微调字段（均可选）。"""

    hook_title: str | None = None
    episode_digest: dict[str, Any] | None = None
    character_updates: list[dict[str, Any]] | None = None
    new_plot_threads: list[dict[str, Any]] | None = None
    resolved_thread_ids: list[str] | None = None


class MemoryConfirmRequest(MemoryDraftUpdateRequest):
    """``POST /memory/confirm`` 请求体：草稿编辑字段 + 是否忽略错误强制入库。"""

    force_ignore_errors: bool = False


def _apply_memory_draft_edits(
    draft: EpisodeMemoryDraft,
    payload: MemoryDraftUpdateRequest,
    *,
    episode_no: int,
) -> tuple[EpisodeMemoryDraft, bool]:
    """把内联编辑合入草稿，返回（新草稿, 是否发生过编辑）。

    纯函数：不改写入参，非法字段交给 pydantic 校验直接抛 ValidationError，
    由 HTTP 层转 400。``episode_digest.episode_no`` 强制钉回本话防错位。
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
        updated.new_plot_threads = [
            PlotThread.model_validate(item) for item in payload.new_plot_threads
        ]
        edited = True
    if payload.resolved_thread_ids is not None:
        updated.resolved_thread_ids = [
            str(item).strip() for item in payload.resolved_thread_ids if str(item).strip()
        ]
        edited = True
    return updated, edited


def _write_json_atomic(path: Path, data: Any) -> None:
    """原子写 JSON：先写临时文件再 ``os.replace``（Patch v4.58）。

    ``vision.json`` 会被前端「改认人 / 改摘要」直接回写，中途失败留下半截文件
    会让整话视觉结果不可用——故一律走临时文件 + 原子替换。
    """
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp_path, path)


def _probe_video_geometry(path: Path) -> dict[str, Any]:
    """探测成片的分辨率与帧率（Patch v4.52）。

    ``render_meta.json`` 缺失的历史成片需要现场兜底；ffprobe 不可用或
    文件不是合法视频时返回空字典（调用方按 0 处理）。
    """
    if not path.is_file() or shutil.which("ffprobe") is None:
        return {}
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,r_frame_rate",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if completed.returncode != 0:
            return {}
        streams = (json.loads(completed.stdout or "{}") or {}).get("streams") or []
        if not streams:
            return {}
        stream = streams[0]
        rate = str(stream.get("r_frame_rate") or "")
        fps = 0.0
        if "/" in rate:
            num, _, den = rate.partition("/")
            try:
                fps = float(num) / float(den or 1)
            except ValueError:
                fps = 0.0
        return {
            "width": int(stream.get("width") or 0),
            "height": int(stream.get("height") or 0),
            "fps": round(fps, 3),
        }
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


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


class JobBatchRequest(BaseModel):
    """``POST /api/jobs/batch`` 请求体。"""

    items: list[dict[str, Any]] = Field(default_factory=list)
    mode: str = "phase1_only"
    #: Patch v4.52：出片画质（final = 正式高清；draft = 540×960 审片草稿）。
    quality: Literal["final", "draft"] = "final"


class RerunRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/rerun`` 请求体。"""

    from_stage: str = "s1_crawler"
    mode: str = "phase1_only"
    #: Patch v4.52：出片画质（final = 正式高清；draft = 540×960 审片草稿）。
    quality: Literal["final", "draft"] = "final"
    #: Patch v4.53：可选终点阶段 —— 跑到这一阶段就停（如 s5_tts → s5_tts 只重跑配音）。
    to_stage: str | None = None


class EpisodeResetRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/reset`` 请求体（Patch v4.1 Patch 21）。"""

    from_stage: str
    include_human_storyboard: bool = False


class BeatRegenerateTTSRequest(BaseModel):
    """``POST /api/episodes/{eid}/beats/{bid}/regenerate-tts`` 请求体（Patch v4.12）。"""

    #: 当前编辑的单条 beat（可选）：给出时先按 PUT /script 同款合并策略落盘再重配。
    beat: dict[str, Any] | None = None
    #: 重配成功后是否顺带从 S6 提交整条重跑出片任务。
    rerun_from_s6: bool = False


class BeatAuditionRequest(BaseModel):
    """``POST /api/episodes/{eid}/beats/{bid}/audition`` 请求体（Patch v4.49）。"""

    #: 前端表格当前草稿 beat（可选）；仅内存覆盖试听，不写回 script.json。
    beat: dict[str, Any] | None = None


class ScriptUpdateRequest(BaseModel):
    """``PUT /api/episodes/{ep_id}/script`` 请求体。"""

    beats: list[dict[str, Any]] = Field(default_factory=list)
    from_stage: str | None = None
    #: Patch v4.53：可选终点阶段（保存后重跑只跑到这一阶段）。
    to_stage: str | None = None
    mode: str = "full_video"
    #: Patch v4.52：保存后重跑出片的画质（final = 正式高清；draft = 审片草稿）。
    quality: Literal["final", "draft"] = "final"
    #: Patch v4.23：人工保存**默认不**强制恢复角色名（用户改的写法原样落盘）；
    #: 只有显式打开这个开关才按规范名归一。
    auto_unify_characters: bool = False
    #: Patch v4.25：用户勾选的「角色档案同步」动作。**默认为空 = 绝不动档案**。
    #: 每项形如 ``{"action": "add_alias"|"promote_canonical"|"register_character",
    #: "found_name": "南道振", "target_canonical": "道振"}``。
    sync_character_updates: list[dict[str, Any]] = Field(default_factory=list)


class CharacterCheckRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/script/check-characters`` 请求体（Patch v4.23）。"""

    #: 待检查的草稿句子；缺省时检查已落盘的 ``script.json``。
    beats: list[dict[str, Any]] | None = None


# ---------------------------------------------------------------------------
# Patch v4.0 Patch 20：镜头编排（Storyboard）接口
# ---------------------------------------------------------------------------
class StoryboardUpdateRequest(BaseModel):
    """``PUT /api/episodes/{ep_id}/storyboard`` 请求体。"""

    scenes: list[dict[str, Any]] = Field(default_factory=list)


class StoryboardGenerateRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/storyboard/generate`` 请求体。"""

    scenes: list[dict[str, Any]] | None = None
    mode: str = "phase1_only"


class CalibrateRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/calibrate`` 请求体（Patch v4.47）。"""

    #: 只校正这些字段；缺省 = 全部 6 项。
    fields: list[str] | None = None
    #: 是否尊重人工锁定（``manual_locks``）。默认尊重。
    respect_locks: bool = True
    #: 临时指定校正模型；缺省用配置的「AI 校正模型」（再缺省沿用脚本模型）。
    model: str | None = None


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


class PanelDialoguePatch(BaseModel):
    """``PATCH /api/episodes/{ep_id}/panels/{panel_id}`` 单条对白补丁（Patch v4.58）。"""

    speaker_guess: str
    text: str
    emotion: Literal[
        "calm", "happy", "angry", "sad", "shocked", "whisper", "tense"
    ] = "calm"


class PanelFlagRequest(BaseModel):
    """``PATCH /api/episodes/{ep_id}/panels/{panel_id}`` 请求体（Patch v4.58 扩展）。"""

    is_transition_blank: bool | None = None
    scene_summary: str | None = None
    dialogues: list[PanelDialoguePatch] | None = None
    clear_warnings: bool = False


class VisionReplaceSpeakerRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/vision/replace-speaker`` 请求体（Patch v4.58）。"""

    from_name: str = Field(..., min_length=1)
    to_name: str = Field(..., min_length=1)
    panel_ids: list[str] = Field(default_factory=list)
    replace_in_summary: bool = True

class VoiceSpecRequest(BaseModel):
    """作品级配音设置里的一项（音色 + 语速）。"""

    voice: str = "Elias"
    speed: float = 1.08


class SeriesTTSConfigRequest(BaseModel):
    """``PUT /api/series/{sid}/tts-config`` 请求体（字段均可选）。"""

    narrator: VoiceSpecRequest | None = None
    default_male: VoiceSpecRequest | None = None
    default_female: VoiceSpecRequest | None = None
    character_voices: dict[str, VoiceSpecRequest] | None = None


class StyleProfileRequest(BaseModel):
    """``PUT /api/series/{sid}/style-profile`` 请求体（字段均可选）。"""

    style_profile: str | None = None
    style_overrides: dict[str, Any] | None = None


class ConfigUpdateRequest(BaseModel):
    """``PUT /api/config`` 请求体（字段均可选）。"""

    bailianBaseUrl: str | None = None
    visionModel: str | None = None
    scriptModel: str | None = None
    #: Patch v4.47：AI 校正模型（留空则回退 Stage 4 的脚本模型）。
    calibratorModel: str | None = None
    #: Patch v4.47c：S4 出稿后是否自动跑 AI 校正（默认关，人工改完再手动触发）。
    autoCalibrateAfterS4: bool | None = None
    #: Patch v4.57：跨话推进前是否要求人工确认上一话记忆（默认开）。
    requireMemoryConfirmation: bool | None = None
    #: Patch v4.51：Stage 7 视频编码器（auto / libx264 / h264_videotoolbox / h264_nvenc）。
    videoEncoder: str | None = None
    #: Patch v4.51：Stage 7 分段级内容寻址增量缓存开关（07_out/_seg_cache/）。
    enableSegmentCache: bool | None = None
    #: Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发拆拍上限（1~16，默认 4）。
    s4Chapters: int | None = None
    #: Patch v3.3 Patch 15：Stage 4A 说书体模型（qwen4-max / qwen3.8-max …）。
    storyModel: str | None = None
    ttsModel: str | None = None
    ttsVoice: str | None = None
    maxImageLongEdge: int | None = None
    aspectRatio: str | None = None
    bgmDuckingDb: float | None = None
    timeoutS: float | None = None
    maxRetries: int | None = None


class PronunciationRulesRequest(BaseModel):
    """``PUT /api/pronunciation-rules`` 请求体。"""

    scope: str = "global"
    rules: list[dict[str, Any]] = Field(default_factory=list)


# ---- Patch v4.5：作品级封页 / 双结尾片包 ----
class BrandingUpdateRequest(BaseModel):
    """``PUT /api/series/{sid}/branding`` 请求体（字段均可选，只改传入项）。"""

    cover_text: dict[str, Any] | None = None
    cover_duration_ms: int | None = None
    cover_fade_in_ms: int | None = None
    cover_fade_out_ms: int | None = None
    outro_duration_ms: int | None = None
    outro_fade_in_ms: int | None = None
    outro_fade_out_ms: int | None = None
    default_outro_mode: Literal["none", "continue", "final"] | None = None


class BrandingUploadRequest(BaseModel):
    """``POST /api/series/{sid}/branding/upload`` 请求体。"""

    slot: str
    content_base64: str
    filename: str | None = None


class CoverPreviewRequest(BaseModel):
    """``POST /api/series/{sid}/branding/cover-preview`` 请求体。"""

    episode_no: int | None = None
    cover_text: dict[str, Any] | None = None
    cover_text_override: str | None = None


class BgmUploadRequest(BaseModel):
    """``POST /api/series/{sid}/bgm-library/upload`` 请求体（JSON+Base64）。"""

    filename: str
    content_base64: str
    mood_slot: str | None = None


#: Patch v4.7 曲库上传限制：30MB、仅四种音频后缀（与 s7 ASSET_SUFFIX_PRIORITY 对齐）。
BGM_UPLOAD_MAX_BYTES = 30 * 1024 * 1024
class SfxUploadRequest(BaseModel):
    """音效素材上传（Patch v4.38 / v4.46 加包络档）。"""

    sfx_key: str
    filename: str = ""
    content_base64: str
    # Patch v4.46：用户在弹窗里选的「音效类型」，决定入库裁剪上限。
    envelope_profile: str = ""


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

#: Patch v4.43：全局音效资源库的请求体。
class SfxCreateRequest(BaseModel):
    """新增一个自定义音效（Patch v4.43）。"""

    key: str
    label: str = ""
    group: str = ""
    category: str = ""
    fallback_key: str = ""
    filename: str = ""
    content_base64: str = ""
    # Patch v4.46：包络档位（瞬态打击 / 节奏信号 / 转场）。
    envelope_profile: str = ""


class SfxUpdateRequest(BaseModel):
    """修改音效元数据（Patch v4.43）。"""

    label: str | None = None
    group: str | None = None
    category: str | None = None
    fallback_key: str | None = None
    # Patch v4.46：包络档位。
    envelope_profile: str | None = None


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


def _sfx_sources_index() -> dict[str, dict[str, Any]]:
    """读取 CC0 采编工具写的溯源清单 ``<assets>/sfx/SOURCES_CC0.json``。

    文件缺失 / 不是合法 JSON / 结构不是字典 —— 一律回退成空字典，
    **绝不抛异常**：溯源信息只是锦上添花，不能让它把整个曲库接口打挂。
    """
    path = assets_root() / s7_renderer.SFX_DIR_NAME / SFX_SOURCES_FILENAME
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
    """
    sources = _sfx_sources_index()
    config = load_custom_sfx_config()
    builtin_keys = {entry["key"] for entry in SFX_CUE_CATALOG}
    custom_keys = {entry["key"] for entry in config["custom"]}
    items: list[dict[str, Any]] = []
    for entry in get_effective_sfx_catalog():
        key = entry["key"]
        fallback_key = entry.get("fallback_key") or ""
        custom_asset = _sfx_custom_audio_path(key)
        resolved = custom_asset or s7_renderer.resolve_sfx_asset(key)
        resolved_name = resolved.name if resolved is not None else ""
        health = _sfx_health_report(resolved)

        source = sources.get(key)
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
                # Patch v4.43：内置 / 自定义归属与「是否被用户音频覆盖」。
                "is_builtin": key in builtin_keys,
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
    return {
        "items": items,
        "aliases": dict(SFX_CUE_ALIASES),
        "allowed_suffixes": list(SFX_ALLOWED_SUFFIXES),
        "hidden_builtin_keys": [
            key for key in config["hidden"] if key in builtin_keys
        ],
        "custom_keys": sorted(custom_keys),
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


class WorkspaceView:
    """把工作区磁盘状态拼装成前端 ``SeriesItem`` 结构。"""

    def __init__(self, config: AppConfig, runner: JobRunner | None = None) -> None:
        self.config = config
        self.runner = runner
        self.registry = s0_catalog.CatalogRegistry(config.workspace_root())

    # ---- 作品级 ----
    def series_ids(self) -> list[str]:
        return [item.series_id for item in self.registry.load_index()]

    def catalog(self, series_id: str) -> SeriesCatalog | None:
        return self.registry.load_catalog(series_id)

    def series_item(self, series_id: str) -> dict[str, Any]:
        catalog = self.catalog(series_id)
        if catalog is None:
            raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
        series_dir = self.registry.series_dir(series_id)
        series_config = load_series_config(series_dir)
        return {
            "series_id": catalog.series_id,
            "series_title": catalog.series_title,
            "list_url": catalog.list_url,
            "narration_voice_override": series_config.voice,
            "story_bible": self.story_bible(series_id),
            "episodes": [
                self.episode_item(series_id, episode.episode_no) for episode in catalog.episodes
            ],
        }

    # ---- 记忆体 ----
    def story_bible(self, series_id: str) -> dict[str, Any]:
        series_dir = self.registry.series_dir(series_id)
        path = series_dir / "story_bible.json"
        bible: StoryBibleV2 | None = None
        if path.is_file():
            try:
                bible = load_model(StoryBibleV2, path)
            except Exception:  # noqa: BLE001 - 记忆体损坏时退回空结构
                bible = None
        if bible is None:
            bible = StoryBibleV2(series_id=series_id, series_title="")
        return {
            "series_id": bible.series_id,
            "narration_style": bible.narration_style,
            "characters": [item.model_dump() for item in bible.characters],
            "plot_threads": [item.model_dump() for item in bible.plot_threads],
            "arc_summaries": [item.model_dump() for item in bible.arc_summaries],
            "recent_digests": [item.model_dump() for item in bible.episodes_index],
            "snapshots_ep_nos": list(bible.snapshots_ep_nos),
        }

    # ---- 单话 ----
    def episode_dir(self, series_id: str, episode_no: int) -> Path:
        return self.registry.series_dir(series_id) / "episodes" / f"ep_{episode_no:03d}"

    def episode_viewer_url(self, series_id: str, episode_no: int, episode: Any = None) -> str:
        """话次的「原漫链接」（Patch v4.13）。

        主来源是作品目录里的 ``catalog.json``（``episodes[].viewer_url``）；
        缺失时按顺序回退：

        1. ``episodes_catalog.json``（历史命名，部分作品目录里仍有）；
        2. 话次目录里落盘的 ``episode.json`` 的 ``source_url``（``EpisodeMeta``）。

        三处都没有就返回空串——前端据此隐藏「查看原漫」入口，而不是给出坏链接。
        """
        url = str(getattr(episode, "viewer_url", "") or "").strip()
        if url:
            return url
        series_dir = self.registry.series_dir(series_id)
        for filename in ("catalog.json", "episodes_catalog.json"):
            path = series_dir / filename
            if not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            for item in payload.get("episodes") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    item_no = int(item.get("episode_no") or 0)
                except (TypeError, ValueError):
                    continue
                if item_no != episode_no:
                    continue
                url = str(item.get("viewer_url") or "").strip()
                if url:
                    return url
        meta_path = self.episode_dir(series_id, episode_no) / "episode.json"
        if meta_path.is_file():
            try:
                payload = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict):
                url = str(payload.get("source_url") or "").strip()
                if url:
                    return url
        return ""

    def episode_item(self, series_id: str, episode_no: int) -> dict[str, Any]:
        catalog = self.catalog(series_id)
        episode = next(
            (item for item in (catalog.episodes if catalog else []) if item.episode_no == episode_no),
            None,
        )
        episode_id = f"{series_id}_ep_{episode_no:03d}"
        state = self.runner.state(episode_id) if self.runner else None
        episode_dir = self.episode_dir(series_id, episode_no)

        stages = self.stage_progress(series_id, episode_no, state)
        panels = self.panels(series_id, episode_no)
        beats = self.beats(series_id, episode_no)
        status = self.episode_status(stages, state)
        manager = ManifestManager(
            self.registry.series_dir(series_id), series_id=series_id
        )
        manifest = manager.load(episode_no)
        archived = bool(manifest.archived)
        # Patch v4.11：归档后过程目录已清空，infer 会把 S1~S6 判成 pending；
        # 只要成片还在，话次状态就保持 done，试看/导出入口不退化成 idle。
        if archived and self._episode_video_path(series_id, episode_no, episode_dir):
            status = "done"
        disk_bytes, reclaimable_bytes = self.episode_disk_metrics(
            series_id, episode_no
        )
        current_stage = state.current_stage if state and state.current_stage else ""
        if not current_stage:
            for item in stages:
                if item["status"] == "running":
                    current_stage = item["id"]
                    break
                if item["status"] == "done":
                    current_stage = item["id"]
        logs = list(state.logs) if state else []

        return {
            "episode_no": episode_no,
            "episode_id": episode_id,
            "title": episode.title if episode else f"第 {episode_no} 话",
            "publish_date": episode.publish_date if episode else "",
            "viewer_url": self.episode_viewer_url(series_id, episode_no, episode),
            "is_locked": bool(episode.is_locked) if episode else False,
            "selected": False,
            "current_stage": current_stage or "s0_catalog",
            "status": status,
            "archived": archived,
            "disk_bytes": disk_bytes,
            "reclaimable_bytes": 0 if archived else reclaimable_bytes,
            "video_duration_ms": self.video_duration_ms(
                series_id, episode_no, episode_dir
            ),
            "stages": stages,
            "panels": panels,
            "beats": beats,
            "render_options": load_episode_render_options(episode_dir).model_dump(),
            # Patch v4.52：正式高清 / 审片草稿的出片状态（前端据此显示徽章与按钮）。
            "render_status": self.episode_render_status(
                series_id, episode_no, episode_dir
            ),
            # Patch v4.57：单话记忆确认状态 + 体检摘要 + 闸门阻断话次。
            "memory_status": self.episode_memory_status(series_id, episode_no),
            "memory_audit_summary": self.episode_memory_audit_summary(
                series_id, episode_no
            ),
            "blocked_by_episode_no": (
                getattr(state, "blocked_by_episode_no", None) if state else None
            ),
            "logs": logs,
        }

    def episode_memory_status(self, series_id: str, episode_no: int) -> str:
        """读取单话记忆确认状态（none/pending/confirmed），坏档兜底 none。"""
        try:
            status, _ = resolve_episode_memory_status(
                self.registry.series_dir(series_id), episode_no
            )
            return status
        except Exception:  # noqa: BLE001 - 列表接口不因草稿异常而整体失败
            return "none"

    def episode_memory_audit_summary(
        self, series_id: str, episode_no: int
    ) -> dict[str, Any] | None:
        """轻量读取 memory_audit.json 的通过/告警计数，不存在返回 None。"""
        from core.memory_audit import MemoryAuditReport

        audit_path = (
            self.episode_dir(series_id, episode_no)
            / "04_script"
            / "memory_audit.json"
        )
        if not audit_path.is_file():
            return None
        try:
            report = load_model(MemoryAuditReport, audit_path)
        except Exception:  # noqa: BLE001 - 坏体检文件不拖垮话次列表
            return None
        return {
            "passed": bool(report.passed),
            "error_count": int(report.error_count),
            "warning_count": int(report.warning_count),
        }

    def stage_progress(
        self, series_id: str, episode_no: int, state: EpisodeState | None
    ) -> list[dict[str, Any]]:
        """合并磁盘 manifest 与内存运行态，产出前端 ``StageProgress[]``。

        **三方合并**：manifest（执行记录）→ 内存运行态（本次会话）→ 磁盘产物（事实）。
        磁盘产物是最后一道兜底：早期由 CLI 直接产出的章节根本没有 manifest，
        若只看前两者，界面对着真实存在的成片显示「待执行」。
        """
        manager = ManifestManager(
            self.registry.series_dir(series_id), series_id=series_id
        )
        manifest = manager.load(episode_no)
        episode_dir = self.episode_dir(series_id, episode_no)
        inferred = infer_stage_status(episode_dir)
        inferred_artifacts = infer_stage_artifacts(episode_dir)
        result: list[dict[str, Any]] = []
        for definition in STAGE_DEFS:
            stage_id = str(definition["id"])
            status = "pending"
            duration: float | None = None
            summary = ""
            entry = manifest.stages.get(stage_id)
            if entry is not None:
                status = str(entry.status.value)
                if entry.artifact:
                    summary = Path(entry.artifact).name
                if entry.error:
                    summary = entry.error
            elif stage_id in inferred:
                # manifest 没记录 → 看磁盘上有没有产物（CLI 产出的章节走这条路）
                if inferred[stage_id] is StageStatus.DONE:
                    status = "done"
                    summary = inferred_artifacts.get(stage_id, "")
            if not summary:
                # 磁盘产物摘要兜底：manifest 只记了状态没记产物时，
                # 「事实」（磁盘上真有什么）比「记录」更可信。
                summary = inferred_artifacts.get(stage_id, "")
            if stage_id == "s0_catalog" and status == "pending":
                # S0 是作品级阶段（目录索引），判定看作品目录而不是话次目录。
                catalog_path = self.registry.series_dir(series_id) / "catalog.json"
                if catalog_path.is_file():
                    status = "done"
                    summary = "catalog.json"
            if state is not None:
                runtime = state.stages.get(stage_id)
                if runtime is not None:
                    status = str(runtime.get("status") or status)
                    if runtime.get("duration_sec") is not None:
                        duration = float(runtime["duration_sec"])
                    if runtime.get("summary"):
                        # Patch v4.52：S7 的出片画质摘要（审片草稿 / 正式高清）。
                        summary = str(runtime["summary"])
                    elif status == "done" and not summary:
                        summary = f"{definition['label']}已完成"
            item: dict[str, Any] = {
                "id": stage_id,
                "code": definition["code"],
                "label": definition["label"],
                "phase": definition["phase"],
                "status": status,
            }
            if duration is not None:
                item["durationSec"] = duration
            if summary:
                item["summary"] = summary
            result.append(item)
        return result

    def episode_status(
        self, stages: list[dict[str, Any]], state: EpisodeState | None
    ) -> str:
        if state is not None and state.status in {"queued", "running", "failed", "done"}:
            return state.status
        statuses = [item["status"] for item in stages]
        if "failed" in statuses:
            return "failed"
        if "running" in statuses:
            return "running"
        if statuses and all(status == "done" for status in statuses[1:]):
            return "done"
        return "idle"

    def _episode_video_path(
        self, series_id: str, episode_no: int, episode_dir: Path | None = None
    ) -> Path | None:
        """定位本话规范成片：优先 ``07_out`` 下非空 mp4，其次 exports 导出。"""
        base = episode_dir or self.episode_dir(series_id, episode_no)
        out_dir = base / "07_out"
        candidates = (
            sorted(
                p
                for p in out_dir.glob("*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if out_dir.is_dir()
            else []
        )
        if candidates:
            return candidates[0]
        exports_dir = self.registry.series_dir(series_id) / "exports"
        if exports_dir.is_dir():
            exports = sorted(
                p
                for p in exports_dir.glob(f"EP{episode_no:03d}_*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if exports:
                return exports[0]
        return None

    def episode_render_status(
        self, series_id: str, episode_no: int, episode_dir: Path | None = None
    ) -> dict[str, Any]:
        """返回本话的出片画质状态（Patch v4.52）。

        正式高清（``07_out/{ep}.mp4`` 或 ``exports/EP{no}_*.mp4``）与
        审片草稿（``07_out/_draft/{ep}_draft.mp4``）分开统计，
        前端据此决定显示「正式成片」还是「审片草稿」徽章与按钮。
        """
        base = episode_dir or self.episode_dir(series_id, episode_no)
        out_dir = base / "07_out"
        meta_path = out_dir / "render_meta.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}

        final_path = out_dir / f"ep_{episode_no:03d}.mp4"
        if not final_path.is_file():
            final_path = out_dir / f"{base.name}.mp4"
        # 兼容非标准命名的历史成片：07_out 下任意非空 mp4（_draft 在子目录，不会被匹配）。
        if not final_path.is_file() and out_dir.is_dir():
            candidates = sorted(
                p for p in out_dir.glob("*.mp4") if p.is_file() and p.stat().st_size > 0
            )
            if candidates:
                final_path = candidates[0]
        exports_dir = self.registry.series_dir(series_id) / "exports"
        export_candidates = (
            sorted(
                p
                for p in exports_dir.glob(f"EP{episode_no:03d}_*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if exports_dir.is_dir()
            else []
        )
        final_ready = (final_path.is_file() and final_path.stat().st_size > 0) or bool(
            export_candidates
        )

        draft_path = out_dir / "_draft" / f"{final_path.stem}_draft.mp4"
        if not draft_path.is_file():
            draft_dir = out_dir / "_draft"
            draft_candidates = (
                sorted(
                    p
                    for p in draft_dir.glob("*.mp4")
                    if p.is_file() and p.stat().st_size > 0
                )
                if draft_dir.is_dir()
                else []
            )
            draft_path = draft_candidates[0] if draft_candidates else draft_path
        draft_ready = draft_path.is_file() and draft_path.stat().st_size > 0

        latest_quality = str(meta.get("latest_quality") or "")
        if latest_quality not in ("draft", "final"):
            if draft_ready and final_ready:
                latest_quality = "final"
            elif draft_ready:
                latest_quality = "draft"
            elif final_ready:
                latest_quality = "final"

        def _info(payload: Any, path: Path) -> dict[str, Any] | None:
            info = dict(payload) if isinstance(payload, dict) else {}
            info.setdefault("width", 0)
            info.setdefault("height", 0)
            info.setdefault("fps", 0)
            info.setdefault("size_bytes", path.stat().st_size if path.is_file() else 0)
            info.setdefault("rendered_at", "")
            if not info.get("width") or not info.get("height"):
                # 历史成片没有 render_meta.json：现场探测一次分辨率与帧率。
                geometry = _probe_video_geometry(path)
                info["width"] = int(geometry.get("width") or 0)
                info["height"] = int(geometry.get("height") or 0)
                info["fps"] = int(geometry.get("fps") or 0)
            info["path"] = str(path)
            return info

        return {
            "draft_ready": draft_ready,
            "final_ready": final_ready,
            "latest_quality": latest_quality,
            "draft_info": _info(meta.get("draft"), draft_path) if draft_ready else None,
            "final_info": _info(meta.get("final"), final_path) if final_ready else None,
        }

    def episode_disk_metrics(
        self, series_id: str, episode_no: int
    ) -> tuple[int, int]:
        """返回（当前占用字节、可回收字节）。

        可回收口径与 ``ManifestManager.archive_episode_keep_video`` 的删除
        范围严格一致：过程目录（含 ``03b_scenes``）、``07_out/_work``、
        ``07_out/_seg_cache``、本话 bible 快照；成片与 ``manifest.json``
        不算可回收。

        Patch v4.51 收尾：``07_out/_seg_cache``（Stage 7 分段级增量缓存）
        位于单话目录、无法跨话复用，归档时与 ``_work`` 一并删除，因此
        **计入可回收字节**，与前后端口径一致。

        Patch v4.52：``07_out/_draft``（审片草稿）同样在归档时一并删除，
        因此也计入可回收字节。
        """
        episode_dir = self.episode_dir(series_id, episode_no)
        disk_bytes = dir_size(episode_dir)
        reclaimable = 0
        for dirname in ARCHIVE_INTERMEDIATE_DIRS:
            reclaimable += dir_size(episode_dir / dirname)
        reclaimable += dir_size(episode_dir / "07_out" / "_work")
        reclaimable += dir_size(episode_dir / "07_out" / SEG_CACHE_DIR_NAME)
        reclaimable += dir_size(episode_dir / "07_out" / "_draft")
        snapshot = (
            self.registry.series_dir(series_id)
            / "bible_snapshots"
            / f"ep_{episode_no:03d}.json"
        )
        if snapshot.is_file():
            try:
                reclaimable += snapshot.stat().st_size
            except OSError:  # pragma: no cover - 竞态删除不应阻断列表加载
                pass
        return disk_bytes, reclaimable

    def video_duration_ms(
        self, series_id: str, episode_no: int, episode_dir: Path
    ) -> int:
        """成片时长（毫秒），三级兜底。

        1. ``06_plan/timeline.json`` 的 ``total_duration_ms``（正常链路）；
        2. 归档后 timeline 已清，读 manifest 的 ``archived_duration_ms``；
        3. 都没有时直接 ffprobe 成片真实时长。
        """
        timeline_path = episode_dir / "06_plan" / "timeline.json"
        if timeline_path.is_file():
            try:
                data = json.loads(timeline_path.read_text(encoding="utf-8"))
                duration = int(data.get("total_duration_ms") or 0)
                if duration > 0:
                    return duration
            except Exception:  # noqa: BLE001 - 时间轴损坏时走下级兜底
                pass
        manager = ManifestManager(
            self.registry.series_dir(series_id), series_id=series_id
        )
        manifest = manager.load(episode_no)
        if int(manifest.archived_duration_ms or 0) > 0:
            return int(manifest.archived_duration_ms)
        video_path = self._episode_video_path(series_id, episode_no, episode_dir)
        if video_path is not None:
            try:
                return s7_renderer.probe_duration_ms(
                    video_path, ffmpeg_bin=self.config.render.ffmpeg_bin
                )
            except Exception:  # noqa: BLE001 - 探测失败按 0 处理，不阻断列表加载
                return 0
        return 0

    # ---- 面板 ----
    def panels(self, series_id: str, episode_no: int) -> list[dict[str, Any]]:
        episode_dir = self.episode_dir(series_id, episode_no)
        panels_dir = episode_dir / "02_panels"
        metas = s6_timeline.scan_panels(panels_dir)
        if not metas:
            return []
        vision_panels = self._vision_panels(episode_dir)
        used: set[int] = set()
        result: list[dict[str, Any]] = []
        for index, meta in enumerate(metas):
            stem = Path(meta.image_path).stem
            vision = self._match_vision(vision_panels, stem, index, used)
            if vision is not None:
                used.add(index)
            focus = list(vision.focus_region) if vision and vision.focus_region else [0.0, 0.0, 1.0, 1.0]
            result.append(
                {
                    "panel_id": stem,
                    "image_url": (
                        f"/workspace/{series_id}/episodes/ep_{episode_no:03d}"
                        f"/02_panels/{Path(meta.image_path).name}"
                    ),
                    "width": meta.width,
                    "height": meta.height,
                    "source_slice_range": list(meta.source_slice_range),
                    "is_tall_panel": bool(meta.is_tall_panel),
                    "is_transition_blank": bool(vision.is_transition_blank) if vision else False,
                    "scene_summary": vision.scene_summary if vision else "",
                    "dialogues": (
                        [item.model_dump() for item in vision.dialogues] if vision else []
                    ),
                    "sfx_list": list(vision.sfx_list) if vision else [],
                    "focus_region": focus,
                    # Patch v4.58：时空类型 + Stage 3 后置核查告警下发给前端。
                    "timeline_type": (
                        str(getattr(vision, "timeline_type", "present") or "present")
                        if vision
                        else "present"
                    ),
                    "vision_warnings": (
                        list(getattr(vision, "vision_warnings", ()) or ()) if vision else []
                    ),
                }
            )
        return result

    def _vision_panels(self, episode_dir: Path) -> list[Any]:
        path = episode_dir / "03_vision" / "vision.json"
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 视觉结果损坏时按无面板处理
            return []
        panels = data.get("panels") or []
        return [_VisionPayload.model_validate(item) for item in panels]

    @staticmethod
    def _match_vision(
        vision_panels: list[Any], stem: str, index: int, used: set[int]
    ) -> Any | None:
        """按 ID / 尾部数字 / 顺序三种方式关联 Stage 3 的面板信息。"""
        for item in vision_panels:
            if item.panel_id == stem:
                return item
        digits = "".join(ch for ch in stem if ch.isdigit())
        if digits:
            for item in vision_panels:
                item_digits = "".join(ch for ch in item.panel_id if ch.isdigit())
                if item_digits and item_digits == digits:
                    return item
        if index not in used and index < len(vision_panels):
            return vision_panels[index]
        return None

    # ---- 解说稿 ----
    def beats(self, series_id: str, episode_no: int) -> list[dict[str, Any]]:
        episode_dir = self.episode_dir(series_id, episode_no)
        script_path = episode_dir / "04_script" / "script.json"
        if not script_path.is_file():
            return []
        try:
            script = load_model(NarrationScript, script_path)
        except Exception:  # noqa: BLE001 - 剧本损坏时按无解说处理
            return []
        durations = self._audio_durations(episode_dir)
        assignment_ctx = self._voice_assignment_context(series_id)
        result: list[dict[str, Any]] = []
        for beat in script.beats:
            item: dict[str, Any] = {
                "beat_id": beat.beat_id,
                "narration_text": beat.narration_text,
                "tts_text": beat.tts_text or "",
                "emotion_instruction": beat.emotion_instruction,
                "target_panel_ids": list(beat.target_panel_ids),
                "motion": getattr(beat.motion, "value", beat.motion),
                "pause_after_ms": beat.pause_after_ms,
                "audio_duration_ms": durations.get(beat.beat_id, 0),
                "speaker_role": beat.speaker_role,
                "speaker_gender": str(getattr(beat, "speaker_gender", "") or ""),
                # Patch v4.2：逐句指定音色（空串 = 跟随角色解析）。
                "voice_override": str(getattr(beat, "voice_override", "") or ""),
                # Patch v4.4：单句语速微调（None = 跟随角色默认语速）。
                "speed_override": getattr(beat, "speed_override", None),
                "sfx_cue": beat.sfx_cue,
                "focus_hint": beat.focus_hint,
                # Patch v4.13：这条解说归属的镜头组（幕）；空 = 尚未归属。
                "scene_id": getattr(beat, "scene_id", None),
                # Patch v4.47c+d：表现力字段必须随 beats() 完整回传，
                # 否则前端保存/轮询刷新后情绪/声场/力度/音高/锁定会静默回退。
                "emotion": getattr(beat, "emotion", None),
                "emotion_source": getattr(beat, "emotion_source", "auto"),
                "tts_sound_effect": getattr(beat, "tts_sound_effect", None),
                "tts_intensity": getattr(beat, "tts_intensity", None),
                "tts_pitch": getattr(beat, "tts_pitch", None),
                "manual_locks": list(getattr(beat, "manual_locks", None) or []),
                "sfx_position": getattr(beat, "sfx_position", "auto"),
                "sfx_suggestions": [
                    s.model_dump(mode="json")
                    for s in (getattr(beat, "sfx_suggestions", None) or [])
                ],
            }
            if assignment_ctx is not None:
                item["resolved_voice"] = self._resolved_voice(beat, assignment_ctx)
            result.append(item)
        return result

    def _voice_assignment_context(
        self, series_id: str
    ) -> tuple[SeriesTTSConfig, list[CharacterProfile], dict[str, str]] | None:
        """解析「这条 beat 用哪个音色」所需的上下文。

        与 Stage 5 保持同一份输入：作品级配音模板（合并全局）+ StoryBible 角色表
        + 旧槽位音色表。这样审核台显示的「本句配音」就是 Stage 5 真正会用的音色。
        """
        try:
            series_dir = self.registry.series_dir(series_id)
        except Exception:  # noqa: BLE001 - 作品目录缺失时按「无法解析」处理
            return None
        try:
            series_config = load_series_config(series_dir)
        except Exception:  # noqa: BLE001 - 作品级配置损坏时退回全局模板
            series_config = None
        merged = merge_series_tts(self.config.tts, series_config.tts)
        characters = s5_tts.load_bible_characters(series_dir)
        return merged, characters, dict(self.config.tts.voice_cast)

    def _resolved_voice(
        self,
        beat: ScriptBeat,
        assignment_ctx: tuple[SeriesTTSConfig, list[CharacterProfile], dict[str, str]],
    ) -> dict[str, Any]:
        """算出这条 beat 的「音色 + 语速 + 来源」，供审核台显示与核对。"""
        series_tts, characters, voice_cast = assignment_ctx
        assignment = s5_tts.resolve_beat_voice_assignment(
            beat,
            series_tts=series_tts,
            characters=characters,
            default_voice=self.config.tts.default_voice,
            voice_cast=voice_cast,
        )
        # Patch v4.4：角色默认语速始终一并下发（未微调时与 speed 相等；微调后
        # speed 是本句生效语速，role_speed 仍是按角色解析出的默认语速）。
        base = s5_tts.resolve_beat_voice_assignment_without_override(
            beat,
            series_tts=series_tts,
            characters=characters,
            default_voice=self.config.tts.default_voice,
            voice_cast=voice_cast,
        )
        payload: dict[str, Any] = {
            "voice": assignment.spec.voice,
            "speed": assignment.spec.speed,
            "role_speed": base.spec.speed,
            "source": assignment.source,
            "label": assignment.label,
            "role": assignment.role,
            "gender": assignment.gender,
        }
        if assignment.source == "voice_override":
            # 逐句指定音色时，同时给出「清空指定后按角色会用哪个音色」。
            payload["role_voice"] = {
                "voice": base.spec.voice,
                "speed": base.spec.speed,
                "source": base.source,
                "label": base.label,
                "role": base.role,
                "gender": base.gender,
            }
        return payload

    @staticmethod
    def _audio_durations(episode_dir: Path) -> dict[str, int]:
        manifest_path = episode_dir / "05_audio" / "audio_manifest.json"
        if not manifest_path.is_file():
            return {}
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 清单损坏时按无时长处理
            return {}
        items = data if isinstance(data, list) else (data.get("audios") or [])
        durations: dict[str, int] = {}
        for item in items:
            beat_id = str(item.get("beat_id") or "")
            if beat_id:
                durations[beat_id] = int(item.get("duration_ms") or 0)
        return durations

    # ---- 反查 ----
    def find_episode(self, episode_id: str) -> tuple[str, int] | None:
        """由 ``episode_id`` 反查 ``(series_id, episode_no)``。"""
        for series_id in self.series_ids():
            catalog = self.catalog(series_id)
            if catalog is None:
                continue
            for episode in catalog.episodes:
                if episode.episode_id == episode_id:
                    return series_id, episode.episode_no
            prefix = f"{series_id}_ep_"
            if episode_id.startswith(prefix):
                try:
                    return series_id, int(episode_id[len(prefix) :])
                except ValueError:
                    continue
        return None


# ---------------------------------------------------------------------------
# Patch v4.5：作品级封页 / 双结尾片包辅助
# ---------------------------------------------------------------------------
#: 上传槽位 → series_config.yaml 中的图片字段名。
_BRANDING_SLOT_FIELDS: dict[str, str] = {
    "cover": "cover_image",
    "outro_continue": "outro_continue_image",
    "outro_final": "outro_final_image",
}
#: 槽位 → GET payload 中的静态 URL 字段名。
_BRANDING_URL_FIELDS: dict[str, str] = {
    "cover": "cover_url",
    "outro_continue": "outro_continue_url",
    "outro_final": "outro_final_url",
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

    tmp_path = manifest_path.with_name(f"{manifest_path.name}.tmp")
    tmp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp_path, manifest_path)
    return synced


class _VisionPayload(BaseModel):
    """Stage 3 面板结果的最小读取模型。"""

    panel_id: str
    scene_summary: str = ""
    dialogues: list[DialogueBubble] = Field(default_factory=list)
    sfx_list: list[str] = Field(default_factory=list)
    focus_region: list[float] | None = None
    is_transition_blank: bool = False
    #: Patch v4.58：时空类型（回忆/闪回/梦境），旧 vision.json 缺省为 present。
    timeline_type: str = "present"
    #: Patch v4.58：Stage 3 后置核查告警（性别/外貌冲突、未出场说话人等）。
    vision_warnings: list[str] = Field(default_factory=list)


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
    @app.get("/api/series")
    async def list_series() -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for series_id in view.series_ids():
            try:
                items.append(view.series_item(series_id))
            except HTTPException:
                continue
        return items

    @app.post("/api/series")
    async def create_series(payload: SeriesCreateRequest) -> dict[str, Any]:
        source = payload.url.strip()
        if not source:
            raise HTTPException(status_code=400, detail="请填写漫画目录 URL 或本地目录")
        try:
            catalog = await _resolve_catalog(source)
        except Exception as exc:  # noqa: BLE001 - 抓取失败要回给前端
            raise HTTPException(status_code=502, detail=f"目录抓取失败：{exc}") from exc
        if payload.title:
            catalog = catalog.model_copy(update={"series_title": payload.title})
        view.registry.register(catalog, done_episodes=0)
        view.registry.save_catalog(catalog)
        # Patch v4.44：新建作品时一并落定风格预设（未知 id 直接忽略，
        # 严格校验在 PUT /api/series/{sid}/style-profile）。
        profile_id = str(payload.style_profile or "").strip()
        known = {str(item["id"]) for item in list_style_profiles()}
        if profile_id and profile_id in known:
            series_dir = view.registry.series_dir(catalog.series_id)
            series_dir.mkdir(parents=True, exist_ok=True)
            config_path = series_dir / "series_config.yaml"
            config_data: dict[str, Any] = {}
            if config_path.is_file():
                loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    config_data = loaded
            config_data["style_profile"] = profile_id
            config_path.write_text(
                yaml.safe_dump(config_data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
        return view.series_item(catalog.series_id)

    @app.get("/api/series/{series_id}")
    async def get_series(series_id: str) -> dict[str, Any]:
        return view.series_item(series_id)

    # ------------------------------------------------------------------
    # 配音设置（Patch v3.2 Patch 13 C2）
    # ------------------------------------------------------------------
    @app.get("/api/tts/voices")
    async def list_tts_voices() -> dict[str, Any]:
        """百炼官方音色 + 试听样例是否就绪 + MiniMax 音色清单（Patch v3.4 Patch 16）。"""
        return {
            "voices": voice_options_payload(),
            "minimax_voices": minimax_voice_options_payload(),
        }

    @app.get("/api/tts/samples/{voice_id}")
    async def get_tts_sample(voice_id: str) -> FileResponse:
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

    @app.get("/api/tts/samples/{provider}/{voice_id}")
    async def get_tts_provider_sample(provider: str, voice_id: str) -> FileResponse:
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

    @app.get("/api/series/{series_id}/tts-config")
    async def get_series_tts_config(series_id: str) -> dict[str, Any]:
        """作品级配音设置 + 已识别角色清单。"""
        return _series_tts_payload(app.state.config, view, series_id)

    @app.put("/api/series/{series_id}/tts-config")
    async def put_series_tts_config(
        series_id: str, payload: SeriesTTSConfigRequest
    ) -> dict[str, Any]:
        """保存作品级配音设置（写 ``series_config.yaml``）。"""
        series_dir = view.registry.series_dir(series_id)
        series_dir.mkdir(parents=True, exist_ok=True)
        path = series_dir / "series_config.yaml"
        data: dict[str, Any] = {}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        tts: dict[str, Any] = {}
        if payload.narrator is not None:
            tts["narrator"] = payload.narrator.model_dump()
        if payload.default_male is not None:
            tts["default_male"] = payload.default_male.model_dump()
        if payload.default_female is not None:
            tts["default_female"] = payload.default_female.model_dump()
        if payload.character_voices is not None:
            tts["character_voices"] = {
                str(name): spec.model_dump() for name, spec in payload.character_voices.items()
            }
        if tts:
            data["tts"] = tts
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        return _series_tts_payload(app.state.config, view, series_id)

    # ---- Patch v4.44：漫画风格预设（多风格引擎）----
    @app.get("/api/style-profiles")
    async def get_style_profiles() -> dict[str, Any]:
        """列出全部漫画风格预设（前端作品设置区下拉用）。"""
        return {"profiles": list_style_profiles()}

    @app.get("/api/style-profiles/suggest")
    async def suggest_style_profile(url_or_genre: str = "") -> dict[str, Any]:
        """按来源 URL / 类型标签推荐风格预设（新建作品时自动预选）。"""
        return {
            "style_profile": suggest_style_profile_from_url_or_genre(url_or_genre)
        }

    @app.get("/api/series/{series_id}/style-profile")
    async def get_series_style_profile(series_id: str) -> dict[str, Any]:
        """作品当前生效的风格预设（含解析后的完整数值）。"""
        return _series_style_profile_payload(view, series_id)

    @app.put("/api/series/{series_id}/style-profile")
    async def put_series_style_profile(
        series_id: str, payload: StyleProfileRequest
    ) -> dict[str, Any]:
        """保存作品级风格预设（写 ``series_config.yaml``）。

        未知预设直接 400 —— 绝不把拼错的 id 静默存进配置。
        """
        series_dir = view.registry.series_dir(series_id)
        series_dir.mkdir(parents=True, exist_ok=True)
        path = series_dir / "series_config.yaml"
        data: dict[str, Any] = {}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        if payload.style_profile is not None:
            profile_id = str(payload.style_profile).strip()
            known = {str(item["id"]) for item in list_style_profiles()}
            if profile_id not in known:
                raise HTTPException(
                    status_code=400, detail=f"未知的漫画风格预设：{profile_id}"
                )
            data["style_profile"] = profile_id
        if payload.style_overrides is not None:
            data["style_overrides"] = dict(payload.style_overrides)
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        return _series_style_profile_payload(view, series_id)

    @app.post("/api/episodes/{episode_id}/scenes/{scene_id}/compress-montage")
    async def compress_scene_montage_endpoint(
        episode_id: str, scene_id: str
    ) -> dict[str, Any]:
        """把某一幕内连续的动作解说压成多镜蒙太奇（Patch v4.44）。

        * **只动这一幕**：其它幕的 Beat 一字不改，绝不跨幕；
        * 有 LLM 就让 LLM 改写成短促总括句，没有就用确定性规则兜底；
        * 写回 ``04_script/script.json`` 与 ``script_readable.md``，
          音频清单与 S5/S6 **不触发**（配音需从 S5 重跑）。
        """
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

            client = BailianClient(config=app.state.config)
            model = str(getattr(app.state.config.models, "script", "") or "")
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

    @app.post("/api/episodes/{episode_id}/calibrate")
    async def calibrate_episode(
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

            client = BailianClient(config=app.state.config)
            model = str(body.model or "").strip() or resolve_calibrator_model(
                app.state.config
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
        app.state.calibrate_progress[episode_id] = progress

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

    @app.get("/api/episodes/{episode_id}/calibrate/progress")
    async def get_calibrate_progress(episode_id: str) -> dict[str, Any]:
        """AI 校正分幕进度（Patch v4.47c+d）。

        从未发起过校正时返回空进度（200），前端据此自然停轮询，不做 404。
        """
        progress = getattr(app.state, "calibrate_progress", {}).get(episode_id)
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

    # ---- Patch v4.5：作品级封页写字 + 双结尾图片包 ----
    @app.get("/api/series/{series_id}/branding")
    async def get_series_branding(series_id: str) -> dict[str, Any]:
        """读取作品片包配置 + 三张图片的静态 URL + 可用字体清单。"""
        if series_id not in view.series_ids():
            raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
        series_dir = view.registry.series_dir(series_id)
        return _series_branding_payload(series_id, series_dir)

    @app.put("/api/series/{series_id}/branding")
    async def put_series_branding(
        series_id: str, payload: BrandingUpdateRequest
    ) -> dict[str, Any]:
        """更新片包配置（不含图片上传）；``*_image`` 字段不受影响。"""
        if series_id not in view.series_ids():
            raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
        series_dir = view.registry.series_dir(series_id)
        branding = load_series_config(series_dir).branding
        updates = payload.model_dump(exclude_unset=True, exclude_none=True)
        cover_text_patch = updates.pop("cover_text", None)
        if cover_text_patch is not None:
            try:
                branding.cover_text = branding.cover_text.model_copy(
                    update=cover_text_patch
                )
            except ValidationError as exc:
                raise HTTPException(
                    status_code=400, detail=f"封页文字参数不合法：{exc.errors()}"
                ) from exc
        try:
            branding = branding.model_copy(update=updates)
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"片包配置不合法：{exc.errors()}"
            ) from exc
        _persist_branding(series_dir, branding)
        return _series_branding_payload(series_id, series_dir)

    @app.post("/api/series/{series_id}/branding/upload")
    async def upload_series_branding_image(
        series_id: str, payload: BrandingUploadRequest
    ) -> dict[str, Any]:
        """解码 Base64 图片，规范化为 PNG 存入 ``assets/branding/{slot}.png``。"""
        if series_id not in view.series_ids():
            raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
        if payload.slot not in BRANDING_SLOTS:
            raise HTTPException(
                status_code=400,
                detail=f"非法图片槽位：{payload.slot}（可选：{', '.join(BRANDING_SLOTS)}）",
            )
        try:
            raw_bytes = decode_base64_image(payload.content_base64)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"图片解码失败：{exc}") from exc
        series_dir = view.registry.series_dir(series_id)
        branding_dir = series_dir / "assets" / "branding"
        branding_dir.mkdir(parents=True, exist_ok=True)
        out_path = branding_dir / f"{payload.slot}.png"
        try:
            save_branding_image(raw_bytes, out_path)
        except Exception as exc:  # noqa: BLE001 - Pillow 打开失败等统一转 400
            raise HTTPException(status_code=400, detail=f"图片无法识别：{exc}") from exc

        branding = load_series_config(series_dir).branding
        rel_path = f"assets/branding/{payload.slot}.png"
        setattr(branding, _BRANDING_SLOT_FIELDS[payload.slot], rel_path)
        _persist_branding(series_dir, branding)
        return _series_branding_payload(series_id, series_dir)

    @app.delete("/api/series/{series_id}/branding/{slot}")
    async def delete_series_branding_image(series_id: str, slot: str) -> dict[str, Any]:
        """删除槽位 PNG 并把配置中的对应字段置空。"""
        if series_id not in view.series_ids():
            raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
        if slot not in BRANDING_SLOTS:
            raise HTTPException(
                status_code=400,
                detail=f"非法图片槽位：{slot}（可选：{', '.join(BRANDING_SLOTS)}）",
            )
        series_dir = view.registry.series_dir(series_id)
        image_path = series_dir / "assets" / "branding" / f"{slot}.png"
        image_path.unlink(missing_ok=True)
        branding = load_series_config(series_dir).branding
        setattr(branding, _BRANDING_SLOT_FIELDS[slot], None)
        _persist_branding(series_dir, branding)
        return _series_branding_payload(series_id, series_dir)

    @app.post("/api/series/{series_id}/branding/cover-preview")
    async def preview_series_cover(
        series_id: str, payload: CoverPreviewRequest
    ) -> Response:
        """用已上传封面底图 + Pillow 实时渲染一张含真实文字的 PNG。"""
        if series_id not in view.series_ids():
            raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
        series_dir = view.registry.series_dir(series_id)
        branding = load_series_config(series_dir).branding
        if not branding.cover_image:
            raise HTTPException(status_code=404, detail="尚未上传通用封页底图")
        cover_path = series_dir / branding.cover_image
        if not cover_path.is_file():
            raise HTTPException(status_code=404, detail="封页底图文件缺失，请重新上传")

        cover_text = branding.cover_text
        if payload.cover_text is not None:
            try:
                cover_text = cover_text.model_copy(update=payload.cover_text)
            except ValidationError as exc:
                raise HTTPException(
                    status_code=400, detail=f"封页文字参数不合法：{exc.errors()}"
                ) from exc

        with tempfile.NamedTemporaryFile(prefix="cover_preview_", suffix=".png", delete=False) as handle:
            tmp_path = Path(handle.name)
        try:
            render_cover_image(
                cover_path,
                tmp_path,
                episode_no=int(payload.episode_no or 1),
                cover_text=cover_text,
                override_text=payload.cover_text_override,
                width=app.state.config.video.width,
                height=app.state.config.video.height,
            )
            return Response(content=tmp_path.read_bytes(), media_type="image/png")
        finally:
            tmp_path.unlink(missing_ok=True)

    @app.put("/api/episodes/{episode_id}/render-options")
    async def put_episode_render_options(
        episode_id: str, options: EpisodeRenderOptions
    ) -> dict[str, Any]:
        """保存单话片包选项到 ``episodes/ep_XXX/render_options.json``。"""
        _series_id, episode_dir, _episode_no = _resolve_episode_dir(view, episode_id)
        save_episode_render_options(episode_dir, options)
        return {"episode_id": episode_id, "render_options": options.model_dump()}

    @app.put("/api/series/{series_id}/memory")
    async def update_memory(series_id: str, payload: MemoryUpdateRequest) -> dict[str, Any]:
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
                    _reload_config()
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

    @app.post("/api/series/{series_id}/memory/backfill-characters")
    async def backfill_memory_characters(series_id: str) -> dict[str, Any]:
        """从已生成剧本补扫漏记的新具名角色（Patch v4.48，零 LLM 成本）。

        Stage 4A 的概览产出**早于** 4B 的剧本，4B 才冒出来的新说话人永远
        没进过 ``story_bible.json`` 与按话快照，于是第 2 话起新角色持续漏记。
        这里按话次升序重扫已落盘的 ``script.json``，把漏记的具名角色补进
        档案，并同步对齐按话快照（防剧透规则仍由 ``_sync_bible_snapshots`` 负责）。
        """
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

    @app.post("/api/episodes/{episode_id}/memory/refresh")
    async def refresh_episode_memory(
        episode_id: str, payload: MemoryRefreshRequest
    ) -> dict[str, Any]:
        """基于 4B 定稿重算单话记忆（Patch v4.56）。

        读取该话 ``04_script/script.json``（缺失返回 404），``use_llm=True`` 且
        LLM 可用时走后置归纳重写五个记忆字段，否则（以及归纳失败时）只跑零 LLM 的
        确定性收口；随后重算体检报告并落盘，``apply_to_bible=True`` 时经
        :class:`StoryBibleManager` 回写 live 记忆体与按话快照。
        """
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

                client = BailianClient(config=app.state.config)
                model = str(getattr(app.state.config.models, "script", "") or "")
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

    @app.get("/api/episodes/{episode_id}/memory-audit")
    async def get_episode_memory_audit(episode_id: str) -> dict[str, Any]:
        """读取单话记忆体检报告；报告缺失时基于剧本与基线即时计算（Patch v4.56）。"""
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

    @app.get("/api/episodes/{episode_id}/memory-draft")
    async def get_episode_memory_draft(episode_id: str) -> dict[str, Any]:
        """读取单话记忆确认卡数据（Patch v4.57）。

        草稿缺失时按 ``script.json`` 即时构建；历史已入库话次自动标记
        ``confirmed/legacy``。同时回传剧本改后提醒、体检报告、开放伏笔与下一话 id。
        """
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
        open_threads = [
            thread.model_dump()
            for thread in manager.bible.plot_threads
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

    @app.put("/api/episodes/{episode_id}/memory-draft")
    async def put_episode_memory_draft(
        episode_id: str, payload: MemoryDraftUpdateRequest
    ) -> dict[str, Any]:
        """暂存单话记忆草稿的人工编辑并重算体检（Patch v4.57）。

        只写 ``memory_draft.json`` 与 ``memory_audit.json``，不动 ``script.json``、
        ``story_bible.json`` 与快照；已确认草稿被改动时自动退回 ``pending``。
        """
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
        draft, edited = _apply_memory_draft_edits(
            existing, payload, episode_no=episode_no
        )
        if edited and draft.status == "confirmed":
            # 已入库记忆又被人工改动：退回待确认，提醒重新走一次入库闸门。
            draft.status = "pending"
            draft.confirmed_by = ""
            draft.confirmed_at = ""

        # 用合回后的临时剧本重算体检（不落 script.json，beats 保持原样）。
        preview_script = apply_draft_to_script(script, draft)
        vision = _load_episode_vision(episode_dir)
        manager = StoryBibleManager(series_dir, series_id=series_id)
        base, _ = manager.resolve_base_bible(episode_no)
        audit_report = audit_episode_memory(
            preview_script, base_bible=base, vision=vision
        )
        save_model(audit_report, episode_dir / "04_script" / MEMORY_AUDIT_FILENAME)
        save_memory_draft(series_dir, draft)
        return {
            "draft": draft.model_dump(),
            "memory_audit": audit_report.model_dump(),
        }

    @app.post("/api/episodes/{episode_id}/memory/confirm")
    async def confirm_episode_memory(
        episode_id: str, payload: MemoryConfirmRequest
    ) -> dict[str, Any]:
        """确认单话记忆并正式入库（Patch v4.57）。

        合并草稿编辑 → 合回剧本 → 体检阻断（error 未放行返回 422）→ 写回
        ``script.json`` / 可读稿 / 体检 → ``apply_episode_result`` 入库 →
        正向级联同步后续快照 → 落 ``confirmed/human`` 草稿。
        """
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
            existing, payload, episode_no=episode_no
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

            arc_client = BailianClient(config=app.state.config)
            arc_model = str(getattr(app.state.config.models, "script", "") or "")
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

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------
    @app.post("/api/jobs/batch")
    async def submit_jobs(payload: JobBatchRequest) -> dict[str, Any]:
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

    @app.post("/api/episodes/{episode_id}/rerun")
    async def rerun_episode(episode_id: str, payload: RerunRequest) -> dict[str, Any]:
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

    @app.post("/api/episodes/{episode_id}/reset")
    async def reset_episode(
        episode_id: str, payload: EpisodeResetRequest
    ) -> dict[str, Any]:
        """清空该话指定阶段及其下游的产物与完成标记（Patch v4.1 Patch 21）。"""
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

    @app.post("/api/episodes/{episode_id}/cleanup-intermediates")
    async def cleanup_episode_intermediates(episode_id: str) -> dict[str, Any]:
        """一键清理本话过程文件，只保留最终成片（Patch v4.11）。"""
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

    @app.post("/api/series/{series_id}/cleanup-intermediates")
    async def cleanup_series_intermediates(series_id: str) -> dict[str, Any]:
        """批量清理作品下所有已出片话次的过程文件（Patch v4.11）。"""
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

    @app.put("/api/episodes/{episode_id}/script")
    async def update_script(episode_id: str, payload: ScriptUpdateRequest) -> dict[str, Any]:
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
                _reload_config()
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

    @app.post("/api/episodes/{episode_id}/script/check-characters")
    async def check_script_characters(
        episode_id: str, payload: CharacterCheckRequest
    ) -> dict[str, Any]:
        """只读检查剧本里的角色名写法（Patch v4.23）。

        **不落盘、不改写**：只返回结构化告警，前端据此弹应用内确认框，
        由用户决定「原样保存」还是「统一成规范名」。
        """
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


    @app.post("/api/episodes/{episode_id}/script/auto-pacing")
    async def auto_pace_episode_script(episode_id: str) -> dict[str, Any]:
        """Patch v4.6：对已保存剧本执行叙事节奏自动留白，并同步 audio_manifest。"""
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

    @app.post("/api/episodes/{episode_id}/auto-motions")
    async def auto_assign_episode_motions(episode_id: str) -> dict[str, Any]:
        """Patch v4.28：按分镜几何与情绪自动分配画面动效（不碰音频清单、不触发 S5）。"""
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

    # ------------------------------------------------------------------
    # 单句重配 TTS（Patch v4.12）
    # ------------------------------------------------------------------
    @app.get("/api/episodes/{episode_id}/audio/{beat_id}")
    async def get_episode_beat_audio(episode_id: str, beat_id: str) -> FileResponse:
        """流式回源单句配音 WAV（真实试听）；找不到返回 404，响应不进浏览器缓存。"""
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

    @app.post("/api/episodes/{episode_id}/beats/{beat_id}/regenerate-tts")
    async def regenerate_beat_tts(
        episode_id: str, beat_id: str, payload: BeatRegenerateTTSRequest
    ) -> dict[str, Any]:
        """只重配一个 beat 的 TTS（Patch v4.12），不重跑整话 Stage 5。"""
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

    @app.post("/api/episodes/{episode_id}/beats/{beat_id}/audition")
    async def audition_beat_tts(
        episode_id: str, beat_id: str, payload: BeatAuditionRequest
    ) -> FileResponse:
        """Stage 5 之前的单句即时试听（Patch v4.49）。

        不要求该话跑过 Stage 5：临时合成一句，成品直接落进 ``05_audio/_cache/``，
        后续整话 S5 会命中这份缓存（不重复计费）。**不写盘**剧本 / 音频清单。
        """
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

    # ------------------------------------------------------------------
    # 镜头编排（Storyboard，Patch v4.0 Patch 20）
    # ------------------------------------------------------------------
    def _storyboard_payload(
        storyboard: EpisodeStoryboard,
        episode_id: str,
        series_id: str,
        episode_no: int,
    ) -> dict[str, Any]:
        """组装镜头编排响应：storyboard 本体 + 每格缩略图/摘要/对白索引。"""
        panels_index: dict[str, dict[str, Any]] = {}
        file_by_id = {
            item["panel_id"]: Path(item["image_url"]).name
            for item in view.panels(series_id, episode_no)
        }
        for panel in view._vision_panels(view.episode_dir(series_id, episode_no)):
            filename = file_by_id.get(panel.panel_id, f"{panel.panel_id}.png")
            panels_index[panel.panel_id] = {
                "panel_id": panel.panel_id,
                "image_url": f"/api/episodes/{episode_id}/panels/{filename}",
                "scene_summary": panel.scene_summary,
                "dialogues": [item.model_dump() for item in panel.dialogues],
                # Patch v4.58：识图存疑告警随分幕编排一起下发，前端逐格标黄。
                "vision_warnings": list(getattr(panel, "vision_warnings", ()) or ()),
            }
        payload = storyboard.model_dump()
        payload["panels_index"] = panels_index
        return payload

    @app.get("/api/episodes/{episode_id}/storyboard")
    async def get_storyboard(episode_id: str) -> dict[str, Any]:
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
        return _storyboard_payload(storyboard, episode_id, series_id, episode_no)

    @app.put("/api/episodes/{episode_id}/storyboard")
    async def save_storyboard(
        episode_id: str, payload: StoryboardUpdateRequest
    ) -> dict[str, Any]:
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
        return _storyboard_payload(storyboard, episode_id, series_id, episode_no)

    @app.post("/api/episodes/{episode_id}/storyboard/reset")
    async def reset_storyboard(episode_id: str) -> dict[str, Any]:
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
        return _storyboard_payload(storyboard, episode_id, series_id, episode_no)

    @app.post("/api/episodes/{episode_id}/storyboard/generate")
    async def generate_from_storyboard(
        episode_id: str, payload: StoryboardGenerateRequest
    ) -> dict[str, Any]:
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
                storyboard, episode_id, series_id, episode_no
            ),
        }

    # ------------------------------------------------------------------
    # Patch v4.7：作品曲库管理 + 按幕 AI 配乐建议
    # ------------------------------------------------------------------
    BGM_MEDIA_TYPES = {
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
    }

    def _bgm_library_payload(series_id: str) -> dict[str, Any]:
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

    @app.get("/api/series/{series_id}/bgm-library")
    def get_bgm_library(series_id: str) -> dict[str, Any]:
        if series_id not in view.series_ids():
            raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
        return _bgm_library_payload(series_id)

    @app.get("/api/series/{series_id}/bgm-file/{scope}/{filename}")
    def get_bgm_file(series_id: str, scope: str, filename: str) -> FileResponse:
        """流式回源一首曲库音频（试听用），scope 仅允许 series/global。"""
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

    @app.post("/api/series/{series_id}/bgm-library/upload")
    def upload_bgm_track(series_id: str, payload: BgmUploadRequest) -> dict[str, Any]:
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
        return _bgm_library_payload(series_id)

    @app.get("/api/sfx-library")
    def get_sfx_library() -> dict[str, Any]:
        """音效曲库清单（Patch v4.43）。

        动态生效曲库 = 内置 24 条 + 用户自定义 − 已停用；
        每条带 is_builtin / has_custom_audio / source_type 等归属信息。
        """
        return _sfx_library_payload()

    @app.get("/api/sfx-file/{sfx_key}")
    def get_sfx_file(sfx_key: str) -> FileResponse:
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

    @app.post("/api/sfx-library")
    def create_sfx_asset(payload: SfxCreateRequest) -> dict[str, Any]:
        """新增一个自定义音效（Patch v4.43）。

        key 必须是 ``^[a-z][a-z0-9_]{1,39}$`` 且不与已有生效条目冲突；
        可同时上传音频（``filename`` + ``content_base64``），音频落在
        ``assets/sfx/custom/<key>.<ext>``，有 FFmpeg 时顺手做
        「去首尾静音 + -16 LUFS / 44.1kHz」预处理。
        """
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

    @app.patch("/api/sfx-library/{sfx_key}")
    def update_sfx_asset(sfx_key: str, payload: SfxUpdateRequest) -> dict[str, Any]:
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

    @app.post("/api/sfx-library/upload")
    def upload_sfx_asset(payload: SfxUploadRequest) -> dict[str, Any]:
        """上传（替换）一个音效素材（Patch v4.38 / v4.43 放开自定义与内置）。

        音频落在 ``assets/sfx/custom/<key>.<ext>``，**用户上传优先于仓库默认**；
        替换前先删掉同 key 的旧扩展名文件，避免留下两份同名素材。
        """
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

    @app.delete("/api/sfx-library/{sfx_key}")
    def delete_sfx_asset(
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
            if key not in builtin_keys and not is_custom:
                raise HTTPException(status_code=404, detail=f"音效不存在：{key}")
            hidden = list(config["hidden"])
            if key not in hidden:
                hidden.append(key)
            config["hidden"] = hidden
            save_custom_sfx_config(config)
            return {**_sfx_library_payload(), "message": f"已停用音效：{key}"}

        if not is_custom:
            if key in builtin_keys:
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

    @app.post("/api/sfx-library/{sfx_key}/restore")
    def restore_sfx_asset(sfx_key: str) -> dict[str, Any]:
        """把已停用的内置音效重新启用（Patch v4.43）。"""
        key = Path(str(sfx_key or "")).name.strip().lower()
        config = load_custom_sfx_config()
        if key not in config["hidden"]:
            raise HTTPException(status_code=404, detail=f"音效没有被停用：{key}")
        config["hidden"] = [item for item in config["hidden"] if item != key]
        save_custom_sfx_config(config)
        return {**_sfx_library_payload(), "message": f"已恢复音效：{key}"}

    @app.post("/api/sfx-library/{sfx_key}/normalize")
    def normalize_sfx_asset(sfx_key: str) -> dict[str, Any]:
        """按包络档位重新标准化一个（或全部）音效素材（Patch v4.46）。

        ``sfx_key="all"`` 时对当前生效曲库里**盘面有素材**的条目逐条重整：
        去前导静音 → 档位裁剪 + 尾淡出 → ``-16 LUFS`` / ``TP=-1.5`` /
        ``44.1kHz``。直接覆盖原文件，返回里带 ``normalized`` 明细方便前端提示。
        """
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

    @app.delete("/api/series/{series_id}/bgm-library/{filename}")
    def delete_bgm_track(series_id: str, filename: str) -> dict[str, Any]:
        """只允许删除作品专属曲目，全局曲库受保护。"""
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
        return _bgm_library_payload(series_id)

    @app.post("/api/episodes/{episode_id}/storyboard/suggest-bgm")
    def suggest_episode_bgm(episode_id: str) -> dict[str, Any]:
        """对存量话次一键补全各幕 AI 配乐建议（只写 mood/suggestion，不动人工 bgm）。"""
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
        return _storyboard_payload(storyboard, episode_id, series_id, episode_no)

    @app.get("/api/episodes/{episode_id}/panels/{filename}")
    async def get_episode_panel_file(
        episode_id: str,
        filename: str,
        w: int | None = Query(default=None, ge=64, le=800),
    ) -> FileResponse:
        """按文件名回源一话的分镜图（Storyboard 缩略图与识图复核共用）。

        Patch v4.25：可选查询参数 ``w``（64~800）——带上就返回按该宽度
        等比缩小的 JPEG 缩略图（只缩不放，缓存在 ``02_panels/.thumbs/``），
        不带则原样返回高清原图。
        """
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

    @app.patch("/api/episodes/{episode_id}/panels/{panel_id}")
    async def flag_panel(
        episode_id: str, panel_id: str, payload: PanelFlagRequest
    ) -> dict[str, Any]:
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
        _write_json_atomic(vision_path, data)
        if not updated:
            updated = {
                "panel_id": panel_id,
                "is_transition_blank": False,
                "scene_summary": "",
                "dialogues": [],
                "vision_warnings": [],
            }
        return updated

    @app.post("/api/episodes/{episode_id}/vision/replace-speaker")
    async def replace_vision_speaker(
        episode_id: str, payload: VisionReplaceSpeakerRequest
    ) -> dict[str, Any]:
        """本幕 / 整话一键替换错认名字（Patch v4.58）。

        ``panel_ids`` 为空表示整话所有格；非空则只处理指定格（例如当前幕）。
        对白说话人支持 ``X(内心独白)`` / ``X（回忆）`` 等后缀的自动兼容替换。
        """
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
            _write_json_atomic(vision_path, data)
        return {
            "episode_id": episode_id,
            "updated_panels": updated_panels,
            "replaced_dialogues": replaced_dialogues,
            "replaced_summaries": replaced_summaries,
        }

    # ------------------------------------------------------------------
    # SSE
    # ------------------------------------------------------------------
    @app.get("/api/episodes/{episode_id}/events")
    async def episode_events(episode_id: str) -> EventSourceResponse:
        async def _generator() -> Iterator[dict[str, Any]]:
            async for event in job_runner.bus.stream(episode_id):
                yield {
                    "event": str(event.get("type") or "message"),
                    "data": json.dumps(event, ensure_ascii=False),
                }

        return EventSourceResponse(_generator())

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    @app.get("/api/episodes/{episode_id}/video")
    async def episode_video(
        episode_id: str,
        quality: Literal["auto", "draft", "final"] = Query("auto"),
    ):
        """内联播放成片（Patch v4.52）。

        ``auto``：优先 ``render_status.latest_quality`` 指向的那一版，
        两版都在时取修改时间较新的；``draft`` / ``final``：严格指定那一版。

        返回 ``FileResponse``（**不带 attachment**），浏览器 ``<video>`` 可直接
        播放并支持 Range 拖动进度条。
        """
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

    @app.get("/api/episodes/{episode_id}/export")
    async def export_episode(
        episode_id: str,
        format: str = Query("mp4"),
        quality: Literal["auto", "draft", "final"] = Query("auto"),
    ):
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
        else:
            raise HTTPException(status_code=400, detail="format 只支持 mp4 / ass / script")
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"文件尚未生成：{path.name}")
        return FileResponse(
            path, media_type=media_type, filename=filename, content_disposition_type="attachment"
        )

    @app.get("/api/series/{series_id}/export-zip")
    async def export_series_zip(series_id: str) -> StreamingResponse:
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

    # ------------------------------------------------------------------
    # 配置与词典
    # ------------------------------------------------------------------
    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return _config_payload(app.state.config)

    @app.put("/api/config")
    async def put_config(payload: ConfigUpdateRequest) -> dict[str, Any]:
        path = app.state.config_path
        data: dict[str, Any] = {}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        api = dict(data.get("api") or {})
        models = dict(data.get("models") or {})
        render = dict(data.get("render") or {})
        tts = dict(data.get("tts") or {})
        concurrency = dict(data.get("concurrency") or {})
        if payload.bailianBaseUrl:
            api["base_url"] = payload.bailianBaseUrl
        if payload.timeoutS is not None:
            api["timeout_s"] = float(payload.timeoutS)
        if payload.maxRetries is not None:
            api["max_retries"] = int(payload.maxRetries)
        if payload.visionModel:
            models["vision"] = payload.visionModel
        if payload.scriptModel:
            models["script"] = payload.scriptModel
        if payload.calibratorModel is not None:
            # Patch v4.47：AI 校正模型。留空字符串 = 显式「沿用脚本模型」，
            # 所以这里用 ``is not None`` 而不是真值判断。
            models["calibrator"] = payload.calibratorModel
        if payload.autoCalibrateAfterS4 is not None:
            # Patch v4.47c：S4 出稿后自动校正开关，落在 config.yaml 根键。
            data["auto_calibrate_after_s4"] = bool(payload.autoCalibrateAfterS4)
        if payload.requireMemoryConfirmation is not None:
            # Patch v4.57：跨话记忆确认门禁开关，落在 config.yaml 根键。
            data["require_memory_confirmation"] = bool(
                payload.requireMemoryConfirmation
            )
        if payload.videoEncoder is not None:
            # Patch v4.51：Stage 7 编码器策略（auto = 自动探测硬件编码并回退 libx264）。
            render["video_encoder"] = str(payload.videoEncoder).strip() or "auto"
        if payload.enableSegmentCache is not None:
            # Patch v4.51：分段级内容寻址增量缓存开关。
            render["enable_segment_cache"] = bool(payload.enableSegmentCache)
        if payload.s4Chapters is not None:
            # Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发拆拍上限。
            # 越界值直接 400，避免把单话并发开过猛拖垮模型端限流。
            chapters = int(payload.s4Chapters)
            if not 1 <= chapters <= 16:
                raise HTTPException(
                    status_code=400,
                    detail="s4Chapters 必须在 1~16 之间（默认 4）",
                )
            concurrency["s4_chapters"] = chapters
        if payload.storyModel:
            # Patch v3.3 Patch 15：4A 故事模型可在 Web 端切换（留空则回退 script）。
            models["story_model"] = payload.storyModel
        if payload.ttsModel:
            models["tts"] = payload.ttsModel
            # Patch v3.4 Patch 16：切换 TTS provider 时原音色可能属于另一家
            # （百炼音色发给 MiniMax 会直接 2013 invalid voice_id），不兼容时
            # 自动换成新模型的推荐旁白音色。
            if not payload.ttsVoice:
                # Patch v4.59：兜底音色来源改为「文件里没写就取当前生效配置」，
                # 再退到最后一级 provider 默认值。切模型前先判断旧音色是否兼容，
                # 不兼容才换成新模型推荐旁白（v3.4 契约不变）。
                current_voice = str(
                    tts.get("default_voice")
                    or app.state.config.tts.default_voice
                    or DEFAULT_TTS_VOICE
                ).strip()
                if (
                    current_voice
                    and resolve_voice_for_tts_model(
                        current_voice, tts_model=payload.ttsModel
                    )
                    != current_voice
                ):
                    tts["default_voice"] = recommended_voice_for_tts_model(payload.ttsModel)
        if payload.bgmDuckingDb is not None:
            render["bgm_gain_db"] = float(payload.bgmDuckingDb)
        if payload.ttsVoice:
            # Patch v3.1 Patch 11 A2：默认音色落在 ``tts.default_voice``，
            # 与 ``GET /api/config`` 的回显口径保持一致（保留已有 voice_cast）。
            tts["default_voice"] = payload.ttsVoice
        if api:
            data["api"] = api
        if models:
            data["models"] = models
        if render:
            data["render"] = render
        if tts:
            data["tts"] = tts
        if concurrency:
            data["concurrency"] = concurrency
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        updated = _reload_config()
        return _config_payload(updated)

    @app.get("/api/pronunciation-rules")
    async def get_pronunciation_rules() -> dict[str, Any]:
        return {"rules": _collect_rules(app.state.config, view)}

    @app.put("/api/pronunciation-rules")
    async def put_pronunciation_rules(payload: PronunciationRulesRequest) -> dict[str, Any]:
        mapping = {
            str(item.get("source") or ""): str(item.get("replacement") or "")
            for item in payload.rules
            if str(item.get("source") or "").strip()
        }
        if payload.scope == "global":
            path = app.state.config_path
            data: dict[str, Any] = {}
            if path.is_file():
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            data["pronunciation_overrides"] = mapping
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
            )
            # 全局词典写在配置文件里，刷新内存配置后才能立刻回显。
            _reload_config()
        else:
            series_dir = view.registry.series_dir(payload.scope)
            series_dir.mkdir(parents=True, exist_ok=True)
            path = series_dir / "series_config.yaml"
            data = {}
            if path.is_file():
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            data["pronunciation_overrides"] = mapping
            path.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
            )
        return {"rules": _collect_rules(app.state.config, view)}

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "workspace": str(app.state.config.workspace_root()),
            "series": len(view.series_ids()),
            "time": time.time(),
        }

    return app


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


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
