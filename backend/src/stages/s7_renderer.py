"""Stage 7：FFmpeg 成片渲染（画面合成 + 字幕烧录 + BGM 闪避 + 混音）。

输入是 Stage 6 的唯一产物 ``06_plan/timeline.json``（:class:`RenderTimeline`），
输出两份成片（规范 §4.3）::

    episodes/ep_XXX/07_out/{episode_id}.mp4
    exports/EP{话次:03d}_{title}.mp4   # Patch v2.5-3：可读文件名

画面方案（规范 §2 / §4.2）：**原图高斯模糊铺底 + 顶层居中保留完整分镜运镜**。
即每张面板图先放大裁切铺满 1080×1920 做高斯模糊与压暗当背景，
原图等比缩放（不裁内容）后居中叠在背景上，再叠加缓慢运镜（zoompan）。

**为什么分两次 ffmpeg 调用**（本模块最关键的一条取舍）：

``sidechaincompress`` 的两个输入是 *request pad*，**不能同时取自 filtergraph 内部的
label**——一旦两边都是图内 label，ffmpeg 会把 label 当成 *stream specifier* 去输入文件里
找，报 ``Stream specifier 'voice' ... matches no streams`` /
``Error binding filtergraph inputs/outputs: Invalid argument``。
因此人声轨必须先落盘成临时 wav，再作为**输入文件流**参与闪避：

* 调用 A「备音」：按时间轴拼人声 → ``voice.wav``；同时把 BGM 规范化并降音量 → ``bgm.wav``；
* 调用 B「成片」：画面（场景 concat + 字幕 overlay）+ BGM 闪避 + 混音 → mp4。

**为什么字幕走 PNG overlay 而不是 ``subtitles`` 滤镜**：本机 ffmpeg 编译时缺
``--enable-libass`` / ``--enable-libfreetype``，``subtitles`` / ``ass`` / ``drawtext``
滤镜全部不可用。Stage 6 因此额外产出每条字幕一张 1080×1920 的 RGBA 透明 PNG
（``06_plan/subtitles/{index:04d}.png``），本模块用 ``overlay`` + ``enable='between(t,…)'``
把它们按时间窗烧录进画面；``subtitles.ass`` 仍作为「外挂字幕交付物」保留。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from core.branding_render import (
    load_episode_render_options,
    render_cover_image,
    render_disclaimer_overlay,
    render_outro_image,
    resolve_effective_branding,
)
from core.config import (
    AppConfig as AppConfig,
    SeriesConfig as SeriesConfig,
    assets_root as assets_root,
    load_series_config,
)
from core.io_utils import write_json_atomic
from core.normalize import sfx_fallback_key as sfx_fallback_key
from core.memory_draft import compute_script_content_hash
from core.schemas import (
    EpisodeStoryboard as EpisodeStoryboard,
    NarrationScript,
    RenderTimeline,
    SfxEvent as SfxEvent,
    StoryboardScene as StoryboardScene,
    SubtitleLine,
    TimelineScene,
    WordTimestamp,
    load_model,
)
from stages.s3b_scenes import load_storyboard, storyboard_path_for

from stages.s7_parts.s7_audio_mix import (
    _AUDIO_RATE as _AUDIO_RATE,
    _AUDIO_LAYOUT as _AUDIO_LAYOUT,
    _SIDECHAIN_THRESHOLD as _SIDECHAIN_THRESHOLD,
    _SIDECHAIN_RATIO as _SIDECHAIN_RATIO,
    _SIDECHAIN_ATTACK_MS as _SIDECHAIN_ATTACK_MS,
    _SIDECHAIN_RELEASE_MS as _SIDECHAIN_RELEASE_MS,
    _SFX_TARGET_LUFS as _SFX_TARGET_LUFS,
    _SFX_CALIBRATION_LIMIT_DB as _SFX_CALIBRATION_LIMIT_DB,
    _VOICE_TARGET_LUFS as _VOICE_TARGET_LUFS,
    _VOICE_LUFS_TOLERANCE as _VOICE_LUFS_TOLERANCE,
    _VOICE_CORRECTION_LIMIT_DB as _VOICE_CORRECTION_LIMIT_DB,
    _MASTER_TARGET_LUFS as _MASTER_TARGET_LUFS,
    _MASTER_TRUE_PEAK as _MASTER_TRUE_PEAK,
    _MASTER_LRA as _MASTER_LRA,
    _MASTER_LIMIT as _MASTER_LIMIT,
    _SFX_LIMIT as _SFX_LIMIT,
    _SFX_MAX_PLAY_INLINE_MS as _SFX_MAX_PLAY_INLINE_MS,
    _SFX_MAX_PLAY_BEAT_MS as _SFX_MAX_PLAY_BEAT_MS,
    _SFX_PLAY_FADE_OUT_S as _SFX_PLAY_FADE_OUT_S,
    _DUCK_TRIGGER_SFX_BOOST_DB as _DUCK_TRIGGER_SFX_BOOST_DB,
    _DUCK_THRESHOLD as _DUCK_THRESHOLD,
    _DUCK_RATIO as _DUCK_RATIO,
    _DUCK_ATTACK_MS as _DUCK_ATTACK_MS,
    _DUCK_RELEASE_MS as _DUCK_RELEASE_MS,
    _EBUR128_FRAME_RE as _EBUR128_FRAME_RE,
    _EBUR128_SUMMARY_RE as _EBUR128_SUMMARY_RE,
    _LOUDNORM_JSON_RE as _LOUDNORM_JSON_RE,
    ASSET_SUFFIX_PRIORITY as ASSET_SUFFIX_PRIORITY,
    ASSETS_DIR_NAME as ASSETS_DIR_NAME,
    BGM_DIR_NAME as BGM_DIR_NAME,
    SFX_DIR_NAME as SFX_DIR_NAME,
    SFX_CUSTOM_AUDIO_DIRNAME as SFX_CUSTOM_AUDIO_DIRNAME,
    SFX_PACK_AUDIO_DIRNAME as SFX_PACK_AUDIO_DIRNAME,
    DEFAULT_SFX_GAIN_DB as DEFAULT_SFX_GAIN_DB,
    _SFX_EVENT_SCHEMA_DEFAULT_GAIN as _SFX_EVENT_SCHEMA_DEFAULT_GAIN,
    DEFAULT_INLINE_SFX_GAIN_DB as DEFAULT_INLINE_SFX_GAIN_DB,
    resolve_audio_asset as resolve_audio_asset,
    resolve_default_bgm as resolve_default_bgm,
    resolve_sfx_asset as resolve_sfx_asset,
    DEFAULT_BGM_CROSSFADE_MS as DEFAULT_BGM_CROSSFADE_MS,
    _BGM_SILENT_FADE_MS as _BGM_SILENT_FADE_MS,
    list_bgm_library as list_bgm_library,
    resolve_scene_bgm_path as resolve_scene_bgm_path,
    BgmSpan as BgmSpan,
    load_beat_scene_map as load_beat_scene_map,
    build_scene_bgm_spans as build_scene_bgm_spans,
    _bgm_span_neighbours as _bgm_span_neighbours,
    synthesize_multi_bgm_wav as synthesize_multi_bgm_wav,
    _beat_start_map as _beat_start_map,
    _measure_audio_lufs_impl,
    _parse_loudnorm_stats as _parse_loudnorm_stats,
    _prepare_audio as _prepare_audio,
    _mix_and_master_audio as _mix_and_master_audio,
)
from stages.s7_parts.s7_cache import (
    _SEG_CACHE_DIR_NAME as _SEG_CACHE_DIR_NAME,
    _SEG_CACHE_PREFIX as _SEG_CACHE_PREFIX,
    _SEG_CACHE_MAX_FILES as _SEG_CACHE_MAX_FILES,
    _SEG_HASH_VERSION as _SEG_HASH_VERSION,
    _sha256_file as _sha256_file,
    _compute_segment_hash as _compute_segment_hash,
    _segment_cache_dir as _segment_cache_dir,
    _prune_segment_cache as _prune_segment_cache,
)
from stages.s7_parts.s7_filters import (
    DEFAULT_WIDTH as DEFAULT_WIDTH,
    DEFAULT_HEIGHT as DEFAULT_HEIGHT,
    DEFAULT_FPS as DEFAULT_FPS,
    SAFE_WIDTH as SAFE_WIDTH,
    SAFE_BOX_HEIGHT as SAFE_BOX_HEIGHT,
    SAFE_TOP as SAFE_TOP,
    SAFE_ZONE_HEIGHT as SAFE_ZONE_HEIGHT,
    SAFE_BOTTOM_LIMIT as SAFE_BOTTOM_LIMIT,
    TALL_PANEL_RATIO as TALL_PANEL_RATIO,
    SS_WIDTH as SS_WIDTH,
    SS_HEIGHT as SS_HEIGHT,
    TALL_PAN_SS_MARGIN as TALL_PAN_SS_MARGIN,
    PAN_MARGIN as PAN_MARGIN,
    PAN_BANNER_RATIO as PAN_BANNER_RATIO,
    PAN_MAX_BANNER_SCALE as PAN_MAX_BANNER_SCALE,
    PAN_MAX_SPEED_Y_SS as PAN_MAX_SPEED_Y_SS,
    PAN_MAX_SPEED_X_SS as PAN_MAX_SPEED_X_SS,
    PAN_HOLD_SECONDS as PAN_HOLD_SECONDS,
    BACKGROUND_BLUR_FILTER as BACKGROUND_BLUR_FILTER,
    BACKGROUND_EQ_FILTER as BACKGROUND_EQ_FILTER,
    _MIX_GROUP_SIZE as _MIX_GROUP_SIZE,
    _VIDEO_MINRATE as _VIDEO_MINRATE,
    _ENCODER_FALLBACK as _ENCODER_FALLBACK,
    RenderError as RenderError,
    _motion_of as _motion_of,
    _smoothstep_expr as _smoothstep_expr,
    _motion_expressions as _motion_expressions,
    _focus_region_clamped as _focus_region_clamped,
    _focus_band_crop as _focus_band_crop,
    _even as _even,
    _layout_geometry as _layout_geometry,
    _effective_source_size as _effective_source_size,
    _pan_plan as _pan_plan,
    _pan_hold_frames as _pan_hold_frames,
    _pan_axis_expressions as _pan_axis_expressions,
    _pan_filter_chain as _pan_filter_chain,
    build_scene_filter as build_scene_filter,
    build_transition_chain as build_transition_chain,
    validate_transition_chain as validate_transition_chain,
    TRANSITION_KINDS as TRANSITION_KINDS,
    SUBPIXEL_MOTIONS as SUBPIXEL_MOTIONS,
    DEFAULT_DEPTH_STRENGTH as DEFAULT_DEPTH_STRENGTH,
    MAX_SCENE_FRAME_BYTES as MAX_SCENE_FRAME_BYTES,
    MAX_TOTAL_FRAME_BYTES as MAX_TOTAL_FRAME_BYTES,
    DepthEstimator as DepthEstimator,
    bake_motion_frames as bake_motion_frames,
    estimate_frame_bytes as estimate_frame_bytes,
    motion_transform as motion_transform,
    probe_libass_support as probe_libass_support,
    quintic_ease_in_out as quintic_ease_in_out,
    supports_subpixel as supports_subpixel,
    _mix_labels as _mix_labels,
    _build_video_encode_args as _build_video_encode_args,
)

# 门面兼容：``_measure_audio_lufs`` 的实现已搬到子模块，模块级别名保持旧引用可用。
_measure_audio_lufs = _measure_audio_lufs_impl

# 音频链路（含 ``sidechaincompress`` 闪避参数）已整体搬到
# ``stages/s7_parts/s7_audio_mix.py``；此处仅留说明，参数仍是毫秒直透传：
# ``attack={_DUCK_ATTACK_MS}`` / ``release={_DUCK_RELEASE_MS}``。

#: Stage 7 输出目录名（对应 ``core.manifest.STAGE_DIR_NAMES["s7_renderer"]``）。
OUT_DIR_NAME = "07_out"
#: 作品级成片导出目录名。
EXPORTS_DIR_NAME = "exports"
#: Stage 6 计划目录名。
PLAN_DIR_NAME = "06_plan"
#: Stage 6 字幕 PNG 子目录名。
SUBTITLE_DIR_NAME = "subtitles"
#: Stage 5 音频目录名。
AUDIO_DIR_NAME = "05_audio"
#: Stage 2 面板目录名。
PANEL_DIR_NAME = "02_panels"
#: 时间轴文件名。
TIMELINE_FILENAME = "timeline.json"


# --------------------------------------------------------------------------
# Patch v4.52：审片草稿（draft）极速出片档位
# --------------------------------------------------------------------------
#: 出片画质档位：``final`` = 正式高清 1080×1920；``draft`` = 审片草稿 540×960。
#:
#: **Stage 6 完全不动**：草稿复用同一份 ``timeline.json`` 与 1080×1920 字幕 PNG，
#: 因此草稿与正式版的**时间轴、换行、音效落点 100% 一致**——审完草稿只需重跑 S7。
RenderQuality = Literal["final", "draft"]

#: 草稿成片子目录名（``07_out/_draft/``）：草稿只落在这里，绝不进 ``exports/``。
_DRAFT_DIR_NAME = "_draft"
#: 出片元信息文件名（``07_out/render_meta.json``）：记录 final / draft 两版的产出情况。
_RENDER_META_FILENAME = "render_meta.json"
#: 草稿帧率（正式版 30fps）。
_DRAFT_FPS = 15
#: 草稿画幅缩放系数（1080×1920 → 540×960，像素吞吐降到 1/4，再叠加帧率 1/2 = 1/8）。
_DRAFT_SCALE = 0.5
#: 草稿 x264 预设（``ultrafast``：审片只求快，不追求压缩率）。
_DRAFT_VIDEO_PRESET = "ultrafast"
#: 草稿 x264 CRF（配合 ``ultrafast``，画质够看清字幕与运镜即可）。
_DRAFT_VIDEO_CRF = 26
#: 草稿码率三件套（900k / 1400k / 1800k）。
_DRAFT_VIDEO_BITRATE = "900k"
_DRAFT_VIDEO_MAXRATE = "1400k"
_DRAFT_VIDEO_BUFSIZE = "1800k"
#: 草稿背景模糊（正式版 ``boxblur=30:4`` 降级为 ``boxblur=10:2``，省掉高斯模糊开销）。
_DRAFT_BACKGROUND_BLUR_FILTER = "boxblur=10:2"


# --------------------------------------------------------------------------
# Patch v4.51：硬件编码器探测 + 分段级内容寻址增量缓存
# --------------------------------------------------------------------------
#: ``auto`` 模式下的硬件编码器探测顺序（首个通过空测的即采用）。
_ENCODER_AUTO_CANDIDATES: tuple[str, ...] = ("h264_videotoolbox", "h264_nvenc")
#: 编码器空测超时（秒）——硬件编码器驱动挂死时不能拖住整轮渲染。
_ENCODER_PROBE_TIMEOUT_S = 5
#: ``ffmpeg -encoders`` 列表查询超时（秒）。
_ENCODER_LIST_TIMEOUT_S = 30


#: 错误信息里保留的 stderr 末尾长度（够定位问题，又不会把整份 ffmpeg 日志塞进异常）。
_STDERR_TAIL_CHARS = 2000


#: 文件名里不允许出现的字符（Windows/macOS 通用安全集）。
_UNSAFE_NAME_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
def _episode_dir(series_dir: str | Path, episode_no: int) -> Path:
    """单话根目录：``{series_dir}/episodes/ep_{no:03d}``。"""
    return Path(series_dir) / "episodes" / f"ep_{int(episode_no):03d}"


def out_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 7 输出目录：``episodes/ep_XXX/07_out``。"""
    return _episode_dir(series_dir, episode_no) / OUT_DIR_NAME


def exports_dir_for(series_dir: str | Path) -> Path:
    """作品级导出目录：``{series_dir}/exports``。"""
    return Path(series_dir) / EXPORTS_DIR_NAME


def plan_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 6 计划目录：``episodes/ep_XXX/06_plan``。"""
    return _episode_dir(series_dir, episode_no) / PLAN_DIR_NAME


def _timeline_path(series_dir: str | Path, episode_no: int) -> Path:
    """时间轴文件路径：``episodes/ep_XXX/06_plan/timeline.json``。"""
    return plan_dir_for(series_dir, episode_no) / TIMELINE_FILENAME


def _safe_filename(name: str) -> str:
    """把标题清洗成可安全用作文件名的字符串。"""
    cleaned = _UNSAFE_NAME_CHARS.sub("_", str(name or "").strip())
    return cleaned.strip(". ") or "untitled"


def _link_or_copy(src: str | Path, dst: str | Path) -> Path:
    """把 ``src`` 落到 ``dst``：优先硬链接（同盘零额外占用），失败再复制。

    Patch v4.11：``07_out`` 与 ``exports`` 双份成片改用硬链接，两个目录项
    指向同一个 inode，只占一份体积。目标已存在时先移除，避免 ``os.link``
    触发 ``FileExistsError``；硬链接抛 OSError（典型为跨文件系统 EXDEV 或
    文件系统不支持）时回退 :func:`shutil.copy2`，保留复制元数据的旧行为。
    """
    src_path = Path(src)
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists() or dst_path.is_symlink():
        dst_path.unlink()
    try:
        os.link(src_path, dst_path)
    except OSError:
        shutil.copy2(src_path, dst_path)
    return dst_path


def dedupe_series_export_links(
    series_dir: str | Path,
    episode_no: int,
    *,
    episode_id: str | None = None,
) -> Path | None:
    """合并本话 ``07_out`` 成片与 ``exports/EP{no}_*.mp4`` 为同一硬链接。

    历史版本用复制双份落盘，同盘占两份体积。本函数以 ``07_out`` 成片为规范源，
    把作品级导出重建为指向它的硬链接；若 ``07_out`` 成片缺失而 exports 仍在，
    则反向恢复一份到 ``07_out``，保证清理过程文件后试看/导出入口不断。

    返回规范成片路径；两侧都没有成片时返回 ``None``。
    """
    series_dir = Path(series_dir)
    resolved_id = str(episode_id or f"ep_{int(episode_no):03d}")
    out_dir = out_dir_for(series_dir, episode_no)
    out_path = out_dir / f"{resolved_id}.mp4"
    exports_dir = exports_dir_for(series_dir)
    export_paths = sorted(exports_dir.glob(f"EP{int(episode_no):03d}_*.mp4"))

    out_ready = out_path.is_file() and out_path.stat().st_size > 0
    if not out_ready:
        candidates = [p for p in export_paths if p.is_file() and p.stat().st_size > 0]
        if not candidates:
            return None
        # 07_out 成片丢失：从 exports 反向恢复（优先硬链接，跨盘回退复制）。
        _link_or_copy(candidates[0], out_path)

    for export_path in export_paths:
        if not export_path.is_file() or export_path.stat().st_size <= 0:
            continue
        try:
            if os.path.samefile(out_path, export_path):
                continue
        except OSError:
            pass
        _link_or_copy(out_path, export_path)
    return out_path


# --------------------------------------------------------------------------
# ffmpeg 调用
# --------------------------------------------------------------------------
def _tail(text: str | None, limit: int = _STDERR_TAIL_CHARS) -> str:
    """取日志末尾若干字符（异常里只放尾部，够定位又不淹没 traceback）。"""
    value = (text or "").strip()
    if len(value) > limit:
        value = "…" + value[-limit:]
    return value


def run_ffmpeg(args: list[str], *, ffmpeg_bin: str = "ffmpeg", timeout_s: int = 3600) -> str:
    """同步执行 ffmpeg，返回 stdout。

    **为什么捕获 stderr 而不是直接抛**：ffmpeg 的进度与错误全在 stderr，
    只有失败时才需要把它并进异常；正常路径不制造噪声。

    失败时抛 :class:`RenderError`，异常里保留 stderr **末尾**若干字符——
    ffmpeg 的报错信息几乎总在日志尾部（前面是上百行滤镜参数回显）。

    **为什么默认超时是 3600s**：长话（74 场景 / 296 秒成片）渲染本身就要十几分钟，
    900s 会在渲染途中被砍断，留下一个没有 moov 的残缺 mp4。
    """
    command = [str(ffmpeg_bin), *[str(a) for a in args]]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RenderError(f"找不到 ffmpeg 可执行文件：{ffmpeg_bin}") from exc
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else exc.stderr
        raise RenderError(f"ffmpeg 执行超时（{timeout_s}s）：{_tail(stderr)}") from exc

    if completed.returncode != 0:
        raise RenderError(
            f"ffmpeg 执行失败（退出码 {completed.returncode}）：\n{_tail(completed.stderr)}"
        )
    return completed.stdout


def _ffprobe_bin(ffmpeg_bin: str = "ffmpeg") -> str | None:
    """找 ffprobe：优先与 ffmpeg 同目录，其次 PATH。"""
    candidate = Path(str(ffmpeg_bin)).parent / "ffprobe"
    if str(ffmpeg_bin) != "ffmpeg" and candidate.is_file():
        return str(candidate)
    found = shutil.which("ffprobe")
    return found


def probe_duration_ms(path: Path, *, ffmpeg_bin: str = "ffmpeg") -> int:
    """读取媒体时长（毫秒）。

    优先用 ``ffprobe``（准确）；没有 ffprobe 时退回解析 ``ffmpeg -i`` 的 stderr。
    """
    target = Path(path)
    if not target.exists():
        raise RenderError(f"待探测的文件不存在：{target}")

    ffprobe = _ffprobe_bin(ffmpeg_bin)
    if ffprobe:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(target),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            try:
                data = json.loads(completed.stdout or "{}")
                duration = float((data.get("format") or {}).get("duration", 0.0))
            except (ValueError, TypeError, json.JSONDecodeError):
                duration = 0.0
            if duration > 0:
                return int(round(duration * 1000))

    # 兜底：ffmpeg -i 会把时长打在 stderr 的 "Duration:" 行上。
    completed = subprocess.run(
        [str(ffmpeg_bin), "-i", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", completed.stderr or "")
    if match:
        hours, minutes, seconds = match.groups()
        total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        return int(round(total * 1000))
    raise RenderError(f"无法读取媒体时长：{target}")


# --------------------------------------------------------------------------
# 素材路径解析
# --------------------------------------------------------------------------
def _resolve_image_path(image_path: str, episode_dir: Path) -> Path | None:
    """解析面板图片路径：绝对路径直接用，相对路径按 ``episode_dir`` 解析。

    兼容两种相对写法：相对单话根目录（``02_panels/panel_001.png``）
    与只给文件名（``panel_001.png``，再回落到 ``02_panels/``）。
    """
    raw = str(image_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    for base in (episode_dir, episode_dir / PANEL_DIR_NAME):
        resolved = base / candidate
        if resolved.is_file():
            return resolved
    return None


def _resolve_audio_path(audio_path: str, episode_dir: Path) -> Path | None:
    """解析音频路径：绝对路径直接用，相对路径按 ``05_audio/`` 解析。"""
    raw = str(audio_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    audio_dir = episode_dir / AUDIO_DIR_NAME
    for base in (audio_dir, episode_dir):
        resolved = base / candidate
        if resolved.is_file():
            return resolved
    return None


def _subtitle_png_path(episode_dir: Path, index: int) -> Path | None:
    """字幕 PNG 路径：``06_plan/subtitles/{index:04d}.png``（Stage 6 的命名约定）。"""
    subtitle_dir = episode_dir / PLAN_DIR_NAME / SUBTITLE_DIR_NAME
    for name in (f"{int(index):04d}.png", f"{int(index)}.png"):
        candidate = subtitle_dir / name
        if candidate.is_file():
            return candidate
    return None


def _read_image_size(path: Path) -> tuple[int, int] | None:
    """读图片 ``(宽, 高)``；PIL 不可用或文件损坏时返回 ``None``（调用方走通用链路）。"""
    try:
        from PIL import Image

        with Image.open(path) as image:
            width, height = image.size
        return int(width), int(height)
    except Exception:
        return None


# --------------------------------------------------------------------------
# 渲染主流程
# --------------------------------------------------------------------------
_MAX_SCENES_PER_SEGMENT = 4
"""单个渲染分段最多包含多少个场景。

**为什么要分段**：整话一次性塞进一个 ``filter_complex`` 时，输入数 =
``2 × 场景数 + 字幕数``；长话（74 场景 / 73 字幕）会到 222 个输入，
每个输入各带一个解码线程与帧缓冲，滤镜图的 frame pool 随之膨胀——
实测 16GB 机器上 swscale 直接报
``Failed initializing scaling graph (Resource temporarily unavailable)``，
成片写出 0 字节（30 场景 / 91 输入尚可，74 场景必崩）。

分段之后每段的输入数恒定在 15 以内，内存峰值与话长无关；
段产物再由 concat demuxer 无损拼接（``-c copy``），画面与音轨无二次编码损失。

**为什么是 4 而不是 8**：2026-11-19 在 16GB 的 M3 Air 上实测，8 幕/段的设置
虽然能跑完前 10 段（每段约 7 秒），但滤镜图把内存推到换页（swap 已用
13.2/14.3GB、空闲内存仅 158MB），第 10 段的 ffmpeg 打开输出后 11 分钟
零字节进展而进程不死。降到 4 幕后每段滤镜输入降到 11~15 路，帧缓冲与
解码线程减半，可在同样内存下稳定跑完全部分段（97 场景 → 25 段）。
"""


# --------------------------------------------------------------------------
# Patch v4.51：硬件编码器探测（自动挑选 + 失败回退）
# --------------------------------------------------------------------------
#: 编码器探测结果缓存：``(ffmpeg_bin, preferred) -> 实际使用的编码器名``。
_ENCODER_CACHE: dict[tuple[str, str], str] = {}

#: ``ffmpeg -encoders`` 输出缓存：``ffmpeg_bin -> 列表文本``（``None``=机制失败）。
_ENCODER_LISTING_CACHE: dict[str, str | None] = {}


def reset_video_encoder_cache() -> None:
    """清空编码器探测缓存（含 ``-encoders`` 列表缓存）。

    测试里把 ``_encoder_probe`` 换成假的之后必须调一次，否则会拿到上一轮
    真实探测的结果。
    """
    _ENCODER_CACHE.clear()
    _ENCODER_LISTING_CACHE.clear()


def _ffmpeg_encoder_listing(ffmpeg_bin: str) -> str | None:
    """``ffmpeg -encoders`` 的输出。

    返回 ``None`` 表示**探测机制本身失败**（ffmpeg 不存在 / 起不来 / 超时），
    返回空串表示 ffmpeg 跑通了但没吐出编码器列表。

    **为什么不走 :func:`run_ffmpeg`**：探测是「环境能力体检」，必须问真正的
    ffmpeg；渲染路径上的 ``run_ffmpeg`` 会被单测替换成桩实现（写占位文件），
    走它会让渲染单测被编码器探测误伤。
    """
    key = str(ffmpeg_bin or "ffmpeg")
    if key in _ENCODER_LISTING_CACHE:
        return _ENCODER_LISTING_CACHE[key]
    try:
        completed = subprocess.run(
            [key, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=_ENCODER_LIST_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        _ENCODER_LISTING_CACHE[key] = None
        return None
    if completed.returncode != 0:
        _ENCODER_LISTING_CACHE[key] = None
        return None
    listing = completed.stdout or ""
    _ENCODER_LISTING_CACHE[key] = listing
    return listing


def _encoder_is_listed(listing: str, encoder: str) -> bool:
    """编码器名是否出现在 ``ffmpeg -encoders`` 列表里（全词匹配）。

    **为什么不能直接用 ``in``**："h264" 是 "h264_videotoolbox" 的子串，
    子串判断会把根本没装的编码器误判成可用。
    """
    if not listing:
        return False
    return re.search(rf"(?<![\w.]){re.escape(encoder)}(?![\w])", listing) is not None


def _encoder_probe(ffmpeg_bin: str, encoder: str) -> bool | None:
    """编码器可用性探测：先查列表，再跑 1 帧空测。

    空测命令（黑场 64×64、单帧、丢进 null muxer）::

        ffmpeg -hide_banner -loglevel error -f lavfi -i color=c=black:s=64x64:d=0.05 \\
               -frames:v 1 -c:v <encoder> -f null -

    **为什么光查列表不够**：``-encoders`` 只反映编译期带上的编码器，运行时
    驱动（CUDA / VideoToolbox）仍可能不可用；空测才能把驱动问题暴露出来。

    返回值三态：``True``=可用，``False``=明确不可用，``None``=**探测机制
    本身失败**（ffmpeg 起不来）。调用方据此区分「换编码器」与「没 ffmpeg」。
    """
    listing = _ffmpeg_encoder_listing(ffmpeg_bin)
    if listing is None:
        return None
    if not _encoder_is_listed(listing, encoder):
        return False
    try:
        completed = subprocess.run(
            [
                str(ffmpeg_bin),
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=64x64:d=0.05",
                "-frames:v",
                "1",
                "-c:v",
                encoder,
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=_ENCODER_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def detect_video_encoder(ffmpeg_bin: str = "ffmpeg", preferred: str = "auto") -> str:
    """探测本机可用的视频编码器，返回编码器名。

    * ``preferred="auto"``：依次探测 :data:`_ENCODER_AUTO_CANDIDATES`
      （``h264_videotoolbox`` → ``h264_nvenc``），首个通过空测即采用；
      都不通过则回退 ``libx264``。
    * ``preferred="libx264"``：直接返回，不做探测（显式指定即最高优先级）。
    * 显式指定其它编码器：探测通过则采用；失败则**打印一条告警**并回退
      ``libx264``。

    探测结果按 ``(ffmpeg_bin, preferred)`` 在进程内缓存，避免每话渲染都重跑
    subprocess；测试可用 :func:`reset_video_encoder_cache` 清缓存。

    **两种失败要分清**：ffmpeg 根本起不来（探测机制失败）→ 打印告警并回退
    ``libx264``，不抛异常；ffmpeg 正常但 ``libx264`` 空测也过不去（这台机器
    的 ffmpeg 没编 libx264）→ 抛 ``RuntimeError``，因为渲染必然失败，早点报错
    好过渲到一半炸掉。
    """
    resolved_bin = str(ffmpeg_bin or "ffmpeg")
    resolved_pref = str(preferred or "auto").strip() or "auto"
    cache_key = (resolved_bin, resolved_pref)
    cached = _ENCODER_CACHE.get(cache_key)
    if cached is not None:
        return cached

    resolved = _resolve_video_encoder(resolved_bin, resolved_pref)
    _ENCODER_CACHE[cache_key] = resolved
    return resolved


def _resolve_video_encoder(ffmpeg_bin: str, preferred: str) -> str:
    """``detect_video_encoder`` 的实际探测逻辑（不含缓存）。"""
    if preferred == _ENCODER_FALLBACK:
        return _ENCODER_FALLBACK
    # 探测机制本身失败（ffmpeg 不存在 / 起不来）→ 不抛异常，回退 libx264：
    # 「能不能探测」和「编码器能不能用」是两回事，前者失败不代表后者不可用。
    if _ffmpeg_encoder_listing(ffmpeg_bin) is None:
        print(
            f"[s7] 警告：ffmpeg 编码器探测失败（ffmpeg={ffmpeg_bin} 不可用），"
            f"回退 {_ENCODER_FALLBACK}",
            file=sys.stderr,
        )
        return _ENCODER_FALLBACK
    if preferred == "auto":
        for candidate in _ENCODER_AUTO_CANDIDATES:
            if _encoder_probe(ffmpeg_bin, candidate) is True:
                print(f"[s7] 使用硬件编码器：{candidate}", file=sys.stderr)
                return candidate
    else:
        if _encoder_probe(ffmpeg_bin, preferred) is True:
            return preferred
        print(
            f"[s7] 警告：编码器 {preferred} 不可用，回退 {_ENCODER_FALLBACK}",
            file=sys.stderr,
        )
    # 回退 libx264：ffmpeg 装好了、列表也拿到了，却连 libx264 都测不过
    # （没编 libx264 的机器）→ 渲染必然失败，早点报错好过渲到一半炸掉。
    if _encoder_probe(ffmpeg_bin, _ENCODER_FALLBACK) is not False:
        return _ENCODER_FALLBACK
    raise RuntimeError(
        f"ffmpeg 编码器探测失败：{preferred} 与 {_ENCODER_FALLBACK} 都不可用"
        f"（ffmpeg={ffmpeg_bin}）"
    )


def _prepare_background(
    image_path: Path,
    out_path: Path,
    *,
    width: int,
    height: int,
    background_blur: int,
    background_darken: float,
    ffmpeg_bin: str = "ffmpeg",
    fast_draft: bool = False,
    bg_color: str | None = None,
) -> Path:
    """把「放大裁切 + 高斯模糊 + 暗化降饱和」的背景一次性渲染成静态图。

    **为什么必须预渲染**：原滤镜链把模糊放在帧循环里，对同一张静态图
    每帧都重算一次 1080×1920 的高斯模糊。实测 74 场景 / 296 秒的成片渲染速度
    只有 0.065x，900 秒超时只渲出 58 秒内容——背景本该只算一次。
    预渲染用的是同一串滤镜，像素结果与滤镜图内逐帧计算等价。

    Patch v3.0-8：滤镜规格按抖音安全分区规范固定为
    ``boxblur=30:4,eq=brightness=-0.38:saturation=0.75``；
    ``background_blur`` / ``background_darken`` 参数仅为接口兼容保留，不再参与渲染。

    **Patch v4.52（草稿档）**：``fast_draft=True`` 时模糊降级为 ``boxblur=10:2``，
    背景只作氛围垫底，不必付出正式版的高斯模糊开销。

    **Patch v4.71（横屏纯黑底）**：``width > height`` 时不再对漫画图做
    放大 + 高斯模糊，直接产出一张 ``width×height`` 的纯色（默认 ``#000000``）
    RGB 底图——渲染更快、画面干净，且前景等比居中后左右留黑边也不刺眼。
    竖屏（``width <= height``）沿用原滤镜链，历史行为逐字不变。
    """
    if width > height:
        color = _normalize_hex_color(bg_color, "#000000")
        run_ffmpeg(
            [
                "-y",
                "-hide_banner",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s={int(width)}x{int(height)}:d=1",
                "-frames:v",
                "1",
                str(out_path),
            ],
            ffmpeg_bin=ffmpeg_bin,
            timeout_s=300,
        )
        return out_path

    blur_filter = _DRAFT_BACKGROUND_BLUR_FILTER if fast_draft else BACKGROUND_BLUR_FILTER
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},{blur_filter},{BACKGROUND_EQ_FILTER}"
    )
    run_ffmpeg(
        [
            "-y",
            "-hide_banner",
            "-i",
            str(image_path),
            "-vf",
            vf,
            "-frames:v",
            "1",
            str(out_path),
        ],
        ffmpeg_bin=ffmpeg_bin,
        timeout_s=300,
    )
    return out_path


def _normalize_hex_color(value: str | None, fallback: str = "#000000") -> str:
    """把 ``#RRGGBB`` / ``#RGB`` / ``0xRRGGBB`` 归一成 FFmpeg 的 ``0xRRGGBB``。

    非法值静默回退 ``fallback``（配置写错不该让整话渲染失败）。
    """
    raw = str(value or "").strip()
    if raw.startswith("0x") or raw.startswith("0X"):
        raw = "#" + raw[2:]
    if re.fullmatch(r"#[0-9a-fA-F]{3}", raw):
        raw = "#" + "".join(ch * 2 for ch in raw[1:])
    if re.fullmatch(r"#[0-9a-fA-F]{6}", raw):
        return "0x" + raw[1:]
    return "0x" + fallback.lstrip("#")


def _file_signature(path: Path | None) -> str:
    """把文件（mtime, size）压成短串，供分段缓存键做「素材已换」判定。

    文件不存在或路径为空时返回 ``"-"``——水印关闭与「水印图缺失」在视觉上
    等价（都不叠），共用 `"-"` 键是安全的；文件在但读不到 mtime 时同样降级，
    宁可少命中缓存也不复用错的画面。
    """
    if path is None:
        return "-"
    try:
        stat = Path(path).stat()
    except OSError:
        return "-"
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _prepare_subtitle_png(
    png_path: Path,
    out_path: Path,
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> tuple[int, int]:
    """把整帧字幕 PNG 裁成只含文字的最小矩形，返回它在整帧里的 ``(x, y)`` 偏移。

    **为什么裁**：Stage 6 产出的是整帧 1080×1920 RGBA，但实测文字只占 4.8% 面积。
    ``overlay`` 要对整帧做 alpha 混合，等于每帧白做 95% 的无用混合；
    73 条字幕串行叠加时，这项开销直接压垮渲染速度。
    裁剪后 overlay 只需混合文字那一小块。

    **Patch v4.52（草稿档）**：Stage 6 只产出一套 1080×1920 字幕 PNG，
    草稿（540×960）通过 ``scale_x`` / ``scale_y`` 把**裁剪后的文字块**等比缩放，
    再返回缩放后的坐标——排版与字号比例与正式版 1:1 一致，
    且草稿与正式版共用同一份时间轴（换行、落点完全相同）。
    """
    from PIL import Image

    sx = float(scale_x) if scale_x else 1.0
    sy = float(scale_y) if scale_y else 1.0
    needs_resize = abs(sx - 1.0) > 1e-6 or abs(sy - 1.0) > 1e-6

    with Image.open(png_path) as image:
        rgba = image.convert("RGBA")
        bbox = rgba.getbbox()
        if bbox is None:
            # 全透明字幕（理论上不该出现）：原样复制，交给上层处理。
            rgba.save(out_path)
            return 0, 0
        x0, y0, _x1, _y1 = bbox
        cropped = rgba.crop(bbox)
        if needs_resize:
            new_w = max(2, int(round(cropped.width * sx)))
            new_h = max(2, int(round(cropped.height * sy)))
            cropped = cropped.resize((new_w, new_h), Image.Resampling.BILINEAR)
        cropped.save(out_path)
    return int(round(x0 * sx)), int(round(y0 * sy))


def _is_depth_parallax_candidate(scene: TimelineScene) -> bool:
    """该场景是否值得做一次深度推理（2.5D 视差只给高潮 / 特写用）。

    判据：**推近镜头 + 有主体框**——也就是「镜头怼近一张有明确主体的画面」，
    正是视差最能加分的地方。其余场景（叙述、平扫、静帧）不值得花推理时间。
    """
    motion = str(getattr(scene.motion, "value", scene.motion) or "").strip().lower()
    if motion != "zoom_in":
        return False
    return _focus_region_clamped(scene) is not None


def _bake_subpixel_motion_frames(
    *,
    scenes: Sequence[TimelineScene],
    image_paths: Sequence[Path],
    background_paths: Sequence[Path],
    out_root: Path,
    fps: int,
    width: int,
    height: int,
    fast_draft: bool,
    depth_estimator: "DepthEstimator | None" = None,
    depth_strength: float = DEFAULT_DEPTH_STRENGTH,
) -> dict[int, Path]:
    """用 OpenCV 亚像素缓动引擎把场景动效烘焙成帧序列目录。

    返回 ``{scene_index: 帧目录}``。**任何一步失败都只是「这个场景不烘焙」**，
    该场景照旧走 FFmpeg ``zoompan`` 老链路——渲染永不因此中断。
    """
    result: dict[int, Path] = {}
    safe_w, safe_h, safe_top, safe_zone_h, _ss_w, _ss_h = _layout_geometry(
        int(width),
        int(height),
        fast_draft=fast_draft,
    )
    overlay_x = max(0, (int(width) - int(safe_w)) // 2)
    overlay_y = max(0, int(safe_top) + (int(safe_zone_h) - int(safe_h)) // 2)
    used_bytes = 0

    for scene, image_path, background_path in zip(
        scenes, image_paths, background_paths
    ):
        motion = str(getattr(scene.motion, "value", scene.motion) or "").strip().lower()
        if motion not in SUBPIXEL_MOTIONS:
            continue
        frames = max(1, int(round(float(scene.duration_ms) / 1000.0 * int(fps))))
        estimate = estimate_frame_bytes(safe_w, safe_h, frames)
        if estimate > MAX_SCENE_FRAME_BYTES or used_bytes + estimate > MAX_TOTAL_FRAME_BYTES:
            print(
                f"[s7_renderer] 亚像素帧预算不足，场景 {scene.scene_index} 回退 zoompan",
                file=sys.stderr,
            )
            continue
        depth_map = None
        if depth_estimator is not None and _is_depth_parallax_candidate(scene):
            depth_map = depth_estimator.estimate(image_path, scene.panel_id)
        out_dir = Path(out_root) / f"scene_{int(scene.scene_index):04d}"
        baked = bake_motion_frames(
            image_path=image_path,
            background_path=background_path,
            motion=motion,
            frames=frames,
            safe_w=safe_w,
            safe_h=safe_h,
            overlay_x=overlay_x,
            overlay_y=overlay_y,
            out_dir=out_dir,
            crop_ratio=_focus_region_clamped(scene),
            depth_map=depth_map,
            depth_strength=float(depth_strength),
        )
        if not baked:
            continue
        used_bytes += estimate
        result[int(scene.scene_index)] = out_dir
    return result


def _escape_filter_path(path: Path | str) -> str:
    """把文件路径转成能安全塞进 ``filter_complex`` 的字符串。

    FFmpeg 的 filtergraph 解析分两层：先用 ``,`` 切滤镜、再用 ``:`` 切选项；
    单引号可以保护路径里的 ``,`` 与 ``:``，但引号本身与反斜杠仍需转义。
    """
    text = str(path)
    text = text.replace("\\", "\\\\")
    text = text.replace("'", "\\'")
    return text


def _build_segment_dynamic_ass(
    *,
    timeline: RenderTimeline,
    subtitles: Sequence[tuple[SubtitleLine, Path, int, int]],
    seg_start_ms: int,
    subtitle_shift_ms: int,
    out_path: Path,
    width: int,
    height: int,
) -> Path | None:
    """生成**段内相对时间**的动态字幕 ASS（带 ``\\kf`` 逐字扫色）。

    为什么不用 Stage 6 落盘的那份全局 ``subtitles.ass`` 直接烧：
    全局 ASS 的时间轴是整话绝对时间，而分段渲染每段只跑自己那几秒——
    直接烧会整段错位。这里按 ``seg_start_ms`` 把字幕与字级时间戳整体平移，
    重新生成一份段内相对时间的 ASS（内容与全局版一致，只是时间轴平移）。

    **任何一步失败都返回 ``None``** → 调用方自动回退 PNG overlay 路径。
    """
    try:
        from core.subtitle_render import build_dynamic_ass, write_ass_file
    except Exception:  # pragma: no cover - 取决于是否装了可选依赖
        return None

    shift = int(subtitle_shift_ms) - int(seg_start_ms)
    lines: list[SubtitleLine] = []
    for line, _png, _x, _y in subtitles:
        start = max(0, int(line.start_ms) + shift)
        end = max(start + 200, int(line.end_ms) + shift)
        lines.append(line.model_copy(update={"start_ms": start, "end_ms": end}))
    if not lines:
        return None

    words: dict[str, list[WordTimestamp]] = {}
    for audio in getattr(timeline, "audios", None) or []:
        stamps = list(getattr(audio, "word_timestamps", None) or [])
        if not stamps:
            continue
        words[str(audio.beat_id)] = [
            stamp.model_copy(
                update={
                    "start_ms": max(0, int(stamp.start_ms) + shift),
                    "end_ms": max(0, int(stamp.end_ms) + shift),
                }
            )
            for stamp in stamps
        ]

    try:
        ass_text = build_dynamic_ass(
            lines,
            word_timestamps_by_beat=words,
            width=int(width),
            height=int(height),
        )
    except Exception as exc:  # pragma: no cover - 生成失败回退 PNG
        print(f"[s7] 动态字幕 ASS 生成失败，回退 PNG 字幕：{exc}", file=sys.stderr)
        return None
    try:
        return write_ass_file(ass_text, out_path)
    except Exception as exc:  # pragma: no cover - 写盘失败回退 PNG
        print(f"[s7] 动态字幕 ASS 写盘失败，回退 PNG 字幕：{exc}", file=sys.stderr)
        return None


def _render_segment(
    *,
    timeline: RenderTimeline,
    scenes: Sequence[TimelineScene],
    backgrounds: Sequence[Path],
    foregrounds: Sequence[Path],
    subtitles: Sequence[tuple[SubtitleLine, Path, int, int]],
    seg_start_ms: int,
    seg_len_ms: int,
    voice_path: Path,
    bgm_path: Path | None,
    sfx_path: Path | None = None,
    fps: int,
    width: int,
    height: int,
    background_blur: int,
    background_darken: float,
    out_path: Path,
    ffmpeg_bin: str,
    # ---- Patch v4.10：x264 编码参数（码率提质）----
    video_preset: str = "medium",
    video_crf: int = 17,
    video_bitrate: str | None = "3500k",
    video_maxrate: str | None = "5500k",
    video_bufsize: str | None = "7000k",
    # ---- Patch v4.5：作品级封页 / 双结尾片包（全默认 = 历史行为 100% 一致）----
    cover_png: Path | None = None,
    cover_duration_ms: int = 0,
    cover_fade_in_ms: int = 0,
    cover_fade_out_ms: int = 0,
    outro_png: Path | None = None,
    outro_duration_ms: int = 0,
    outro_fade_in_ms: int = 0,
    outro_fade_out_ms: int = 0,
    seg_audio_start_ms: int | None = None,
    seg_audio_len_ms: int | None = None,
    subtitle_shift_ms: int = 0,
    master_audio_path: Path | None = None,
    # ---- Patch v4.51：编码器选择 + 纯视频流模式（默认 = 历史行为）----
    video_encoder: str = "libx264",
    video_only: bool = False,
    # ---- Patch v4.52：草稿档（默认 = 历史行为）----
    fast_draft: bool = False,
    # ---- Patch v4.60：OpenCV 亚像素缓动引擎（帧序列直喂，默认 = 历史行为）----
    motion_frame_dirs: dict[int, Path] | None = None,
    # ---- Patch v4.60：动态字幕（libass 烧录 / PNG overlay 降级）----
    enable_dynamic_subtitles: bool = False,
    subtitle_ass_path: Path | None = None,
    # ---- Patch v4.71：正片免责水印（默认 None = 历史行为，画面逐帧不变）----
    disclaimer_png: Path | None = None,
) -> Path:
    """渲染一个分段，输出带音轨的独立 mp4。

    **分段的意义**：见 ``_MAX_SCENES_PER_SEGMENT`` 的说明——整话一个滤镜图会
    把内存峰值推到机器扛不住的量级（222 个输入时 swscale 直接失败）。

    段内时间一律相对 ``seg_start_ms``：字幕的 ``enable='between(t,…)'``
    用相对时间，音频用 ``-ss``/``-t`` 在输入端切片。

    Patch v4.5：封页只在第一段接入、结尾只在最后一段接入（单段时两者同段）。
    所有片包参数缺省时，输入列表、滤镜链与输出时长与历史链路逐字一致。
    """
    scene_count = len(scenes)
    seg_s = max(0.001, seg_len_ms / 1000.0)

    # ---- 封页时长数学（夹取保证 xfade/concat 的输入时长恒合法）----
    cover_active = cover_png is not None
    outro_active = outro_png is not None
    if cover_active:
        eff_cover_ms = max(200, int(cover_duration_ms))
        eff_cover_fade_out = min(
            max(0, int(cover_fade_out_ms)),
            max(0, eff_cover_ms - 100),
            max(0, seg_len_ms - 100),
        )
        eff_cover_fade_in = min(
            max(0, int(cover_fade_in_ms)),
            max(0, eff_cover_ms - eff_cover_fade_out),
        )
    else:
        eff_cover_ms = 0
        eff_cover_fade_in = 0
        eff_cover_fade_out = 0

    # ---- 结尾时长数学 ----
    if outro_active:
        eff_outro_ms = max(200, int(outro_duration_ms))
        eff_outro_fade_in = min(
            max(0, int(outro_fade_in_ms)),
            max(0, eff_outro_ms - 100),
            max(0, seg_len_ms - 100),
        )
        eff_outro_fade_out = min(
            max(0, int(outro_fade_out_ms)),
            max(0, eff_outro_ms - eff_outro_fade_in),
        )
    else:
        eff_outro_ms = 0
        eff_outro_fade_in = 0
        eff_outro_fade_out = 0

    #: 结尾起点 = 正文 + 封页（xfade offset 基准）。
    pre_outro_ms = seg_len_ms + eff_cover_ms
    seg_total_ms = seg_len_ms + eff_cover_ms + eff_outro_ms
    seg_total_s = max(0.001, seg_total_ms / 1000.0)

    # 音频切片窗口：不传片包参数时回退历史口径（seg_start / seg_len）。
    if seg_audio_start_ms is not None:
        audio_start_s = max(0.0, seg_audio_start_ms / 1000.0)
    else:
        audio_start_s = max(0.0, seg_start_ms / 1000.0)
    if seg_audio_len_ms is not None:
        audio_len_s = max(0.001, seg_audio_len_ms / 1000.0)
    else:
        audio_len_s = seg_s
    subtitle_shift_s = max(0.0, int(subtitle_shift_ms) / 1000.0)
    branding_active = cover_active or outro_active

    # ---- Patch v4.60：动态字幕可用性判定 ----
    # ffmpeg 带 libass 时用**单个** ass= 滤镜烧录整段动态字幕（省掉几十路 PNG
    # overlay 输入，16GB 内存机器的峰值大头）；不带 libass 则无感回退 PNG 路径。
    dynamic_ass_active = False
    dynamic_ass_file: Path | None = None
    if enable_dynamic_subtitles and subtitles:
        seg_ass = _build_segment_dynamic_ass(
            timeline=timeline,
            subtitles=subtitles,
            seg_start_ms=seg_start_ms,
            subtitle_shift_ms=subtitle_shift_ms,
            out_path=out_path.parent / f"{out_path.stem}.ass",
            width=width,
            height=height,
        )
        if seg_ass is not None and probe_libass_support(ffmpeg_bin):
            dynamic_ass_active = True
            dynamic_ass_file = seg_ass
        elif seg_ass is not None:
            print(
                "[s7] 当前 ffmpeg 不含 libass，动态字幕回退 PNG 叠加（仍交付带 \\kf 的 ASS）",
                file=sys.stderr,
            )

    # ---- 输入列表：背景 N → 前景 N → 字幕 M →（封页）→（结尾）→ BGM → 人声 → 音效 ----
    args: list[str] = ["-y", "-hide_banner"]
    for path, scene in zip(backgrounds, scenes):
        seconds = max(0.001, float(scene.duration_ms) / 1000.0)
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{seconds:.3f}", "-i", str(path)]
    for path, scene in zip(foregrounds, scenes):
        seconds = max(0.001, float(scene.duration_ms) / 1000.0)
        frame_dir = (motion_frame_dirs or {}).get(int(scene.scene_index))
        if frame_dir is not None:
            # Patch v4.60：OpenCV 亚像素缓动引擎已把该场景烘焙成逐帧 JPEG 序列，
            # 输入换成「帧序列」——输入数量与顺序完全不变，只是内容来源不同。
            args += ["-framerate", str(fps), "-i", str(Path(frame_dir) / "frame_%06d.jpg")]
            continue
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{seconds:.3f}", "-i", str(path)]
    if not dynamic_ass_active:
        for _line, png, _x, _y in subtitles:
            args += ["-loop", "1", "-framerate", str(fps), "-t", f"{seg_s:.3f}", "-i", str(png)]

    subtitle_base = scene_count * 2
    next_input = subtitle_base + (0 if dynamic_ass_active else len(subtitles))
    cover_index: int | None = None
    outro_index: int | None = None
    if cover_active:
        cover_index = next_input
        next_input += 1
        args += [
            "-loop", "1", "-framerate", str(fps),
            "-t", f"{eff_cover_ms / 1000.0:.3f}", "-i", str(cover_png),
        ]
    if outro_active:
        outro_index = next_input
        next_input += 1
        args += [
            "-loop", "1", "-framerate", str(fps),
            "-t", f"{eff_outro_ms / 1000.0:.3f}", "-i", str(outro_png),
        ]

    # ---- Patch v4.71：免责水印静态图输入（整段一张，overlay 一次）----
    disclaimer_index: int | None = None
    if disclaimer_png is not None:
        disclaimer_index = next_input
        next_input += 1
        args += [
            "-loop", "1", "-framerate", str(fps),
            "-t", f"{seg_total_s:.3f}", "-i", str(disclaimer_png),
        ]

    bgm_index = next_input
    voice_index = bgm_index
    sfx_index = voice_index + 1
    master_index: int | None = None
    if video_only:
        # Patch v4.51：纯视频流分段（分段缓存）——音频整片在最后一次性并入成片，
        # 分段里既不加音频输入，也不建音频链。
        master_index = None
    elif master_audio_path is not None:
        # Patch v4.37：整片母带已在母带阶段混好并做过两遍 loudnorm，
        # 分段只需按时间窗切片直接并入 [aout]——不再各跑一次 sidechaincompress
        # 与多路 amix，消除分段接缝处的动态跳变。
        master_index = next_input
        next_input += 1
        args += [
            "-ss", f"{audio_start_s:.3f}", "-t", f"{audio_len_s:.3f}",
            "-i", str(master_audio_path),
        ]
    else:
        if bgm_path is not None:
            args += [
                "-ss", f"{audio_start_s:.3f}", "-t", f"{audio_len_s:.3f}", "-i", str(bgm_path),
            ]
            voice_index = bgm_index + 1
        args += ["-ss", f"{audio_start_s:.3f}", "-t", f"{audio_len_s:.3f}", "-i", str(voice_path)]
        if sfx_path is not None:
            args += ["-ss", f"{audio_start_s:.3f}", "-t", f"{audio_len_s:.3f}", "-i", str(sfx_path)]

    # ---- 画面链 ----
    chains: list[str] = []
    for offset, scene in enumerate(scenes):
        chains.append(
            build_scene_filter(
                scene,
                timeline,
                work_dir=out_path.parent,
                fps=fps,
                background_blur=background_blur,
                background_darken=background_darken,
                background_index=offset,
                foreground_index=scene_count + offset,
                source_size=_read_image_size(foregrounds[offset]),
                # Patch v4.52：草稿档按 540×960 画布推导版式几何。
                fast_draft=fast_draft,
                out_width=width,
                out_height=height,
                # Patch v4.60：该场景已由 OpenCV 亚像素引擎烘焙成帧序列。
                prebaked_motion=int(scene.scene_index) in (motion_frame_dirs or {}),
            )
        )
    # Patch v4.60：转场感知拼接——有幕间转场时用 FFmpeg xfade 衔接并补偿重叠帧，
    # 一个转场都没有时逐字沿用历史的 concat。
    transition_chains, video_label = build_transition_chain(
        scenes,
        fps=fps,
        out_label="vcat",
    )
    # Patch v4.60：转场链自检——语法拼错时 FFmpeg 会在渲染那一刻才报错，
    # 整段片子直接废掉。这里提前拦下并降级成硬切 concat，绝不卡死渲染。
    chain_problems = validate_transition_chain(transition_chains)
    if chain_problems:
        print(
            f"[s7] 转场链语法自检未通过，降级为硬切拼接：{'；'.join(chain_problems)}",
            file=sys.stderr,
        )
        transition_chains, video_label = build_transition_chain(
            [scene.model_copy(update={"transition_in": "none", "transition_duration_ms": 0}) for scene in scenes],
            fps=fps,
            out_label="vcat",
        )
    chains.extend(transition_chains)

    if branding_active:
        # 统一帧率/时间基/像素格式，xfade 与 concat 都要求两侧输入参数一致。
        chains.append(f"[vcat]fps={fps},settb=AVTB,format=yuv420p[vbody]")
        video_label = "vbody"

        # ---- 封页：黑场淡入 → 停顿 → 叠化到正文第 1 帧 ----
        if cover_active:
            cover_chain = f"[{cover_index}:v]"
            if eff_cover_fade_in > 0:
                cover_chain += f"fade=t=in:st=0:d={eff_cover_fade_in / 1000.0:.3f},"
            cover_chain += f"fps={fps},settb=AVTB,format=yuv420p[vcover]"
            chains.append(cover_chain)
            if eff_cover_fade_out >= 50:
                # 正文头部 clone 出叠化区，xfade 后正文第 1 帧在 t=eff_cover_ms 精确全显。
                fade_out_s = eff_cover_fade_out / 1000.0
                chains.append(
                    f"[{video_label}]tpad=start_duration={fade_out_s:.3f}:start_mode=clone[vbodypre]"
                )
                offset_s = (eff_cover_ms - eff_cover_fade_out) / 1000.0
                chains.append(
                    f"[vcover][vbodypre]xfade=transition=fade:duration={fade_out_s:.3f}:"
                    f"offset={offset_s:.3f}[vwithcover]"
                )
            else:
                chains.append(f"[vcover][{video_label}]concat=n=2:v=1:a=0[vwithcover]")
            video_label = "vwithcover"

    # 字幕逐条 overlay：串行叠加（overlay 的副输入不能是图内 label 的多路并联）。
    # 第一段字幕整体后移 eff_cover_ms，封页停顿期间画面上绝对没有字幕。
    #
    # Patch v4.60：动态字幕分支——ffmpeg 带 libass 时用**单个** ass= 滤镜烧录
    # 整段动态字幕（一次输入替代几十路透明 PNG overlay，大幅降低内存峰值）；
    # 不带 libass 的机器自动回退下面的 PNG overlay 路径，观感不变。
    if dynamic_ass_active and dynamic_ass_file is not None:
        chains.append(
            f"[{video_label}]format=yuv420p,"
            f"ass=filename='{_escape_filter_path(dynamic_ass_file)}'[vsubass]"
        )
        video_label = "vsubass"
    else:
        for offset, (line, _png, offset_x, offset_y) in enumerate(subtitles):
            chains.append(f"[{subtitle_base + offset}:v]format=rgba[sub{offset}]")
            start = (
                max(0.0, (float(line.start_ms) - seg_start_ms) / 1000.0) + subtitle_shift_s
            )
            end_raw = (float(line.end_ms) - seg_start_ms) / 1000.0 + subtitle_shift_s
            end = min(seg_total_s, max(start + 0.05, end_raw))
            next_label = f"vsub{offset}"
            chains.append(
                f"[{video_label}][sub{offset}]overlay={offset_x}:{offset_y}:"
                f"enable='between(t,{start:.3f},{end:.3f})'[{next_label}]"
            )
            video_label = next_label

    # ---- Patch v4.71：正片免责水印（整段恒定，叠在字幕之上、结尾片包之下）----
    # 透明 PNG 以 overlay=0:0 贴在画面最上层：位于背景与前景之后，因此
    # 不随前景镜头的推拉/扫镜一起晃动，观感是「干净的一行小字」。
    if disclaimer_index is not None:
        chains.append(
            f"[{disclaimer_index}:v]format=yuva420p,scale={width}:{height}[vdisc]"
        )
        chains.append(f"[{video_label}][vdisc]overlay=0:0:repeatlast=1[vwatermark]")
        video_label = "vwatermark"

    # ---- 结尾：正文末帧之上叠化浮现 → 停留 → 随 fade out 淡出至黑场 ----
    if outro_active:
        chains.append(f"[{video_label}]fps={fps},settb=AVTB,format=yuv420p[vmain]")
        outro_chain = f"[{outro_index}:v]"
        if eff_outro_fade_out > 0:
            fade_out_start_s = (eff_outro_ms - eff_outro_fade_out) / 1000.0
            outro_chain += (
                f"fade=t=out:st={fade_out_start_s:.3f}:"
                f"d={eff_outro_fade_out / 1000.0:.3f},"
            )
        outro_chain += f"fps={fps},settb=AVTB,format=yuv420p[voutro]"
        chains.append(outro_chain)
        if eff_outro_fade_in >= 50:
            fade_in_s = eff_outro_fade_in / 1000.0
            chains.append(
                f"[vmain]tpad=stop_duration={fade_in_s:.3f}:stop_mode=clone[vmainpad]"
            )
            chains.append(
                f"[vmainpad][voutro]xfade=transition=fade:duration={fade_in_s:.3f}:"
                f"offset={pre_outro_ms / 1000.0:.3f}[vfinal]"
            )
        else:
            chains.append("[vmain][voutro]concat=n=2:v=1:a=0[vfinal]")
        video_label = "vfinal"

    # ---- 音频链（切片/补齐时长统一用 audio_len_s，无片包时等于 seg_s）----
    if video_only:
        # Patch v4.51：纯视频流分段——没有音频链，音频整片在最后一次性并入。
        pass
    elif master_audio_path is not None:
        # Patch v4.37：整片母带直切直并（母带阶段已完成闪避与母带处理）。
        chains.append(
            f"[{master_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},apad,atrim=0:{audio_len_s:.3f}[aout]"
        )
    elif bgm_path is not None:
        # 两个输入都写成「输入文件流」：sidechaincompress 的 request pad 不接受图内 label。
        chains.append(
            f"[{bgm_index}:a][{voice_index}:a]sidechaincompress="
            f"threshold={_SIDECHAIN_THRESHOLD}:ratio={_SIDECHAIN_RATIO}:"
            f"attack={_SIDECHAIN_ATTACK_MS}:release={_SIDECHAIN_RELEASE_MS}[duck]"
        )
        chains.append(f"[duck]apad,atrim=0:{audio_len_s:.3f}[bgmv]")
        chains.append(
            f"[{voice_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT}[vin]"
        )
        if sfx_path is not None:
            # 音效轨与人声、BGM 三路混音（音效本身已在备音阶段做了延迟与降音量）。
            chains.append(
                f"[{sfx_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT}[sfxv]"
            )
            chains.append(
                "[vin][bgmv][sfxv]amix=inputs=3:duration=first:normalize=0[aout]"
            )
        else:
            chains.append("[vin][bgmv]amix=inputs=2:duration=first:normalize=0[aout]")
    elif sfx_path is not None:
        chains.append(
            f"[{voice_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},apad,atrim=0:{audio_len_s:.3f}[vin]"
        )
        chains.append(
            f"[{sfx_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},apad,atrim=0:{audio_len_s:.3f}[sfxv]"
        )
        chains.append("[vin][sfxv]amix=inputs=2:duration=first:normalize=0[aout]")
    else:
        chains.append(
            f"[{voice_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},apad,atrim=0:{audio_len_s:.3f}[aout]"
        )

    args += ["-filter_complex", ";".join(chains)]
    args += ["-map", f"[{video_label}]"]
    if video_only:
        # Patch v4.51：纯视频流分段（分段缓存）——显式不带音频流。
        args += ["-an"]
    else:
        args += ["-map", "[aout]"]
    # Patch v4.51：编码参数按实际编码器拼装（libx264 分支与历史逐字一致）。
    args += _build_video_encode_args(
        video_encoder,
        video_preset=video_preset,
        video_bitrate=video_bitrate,
        video_maxrate=video_maxrate,
        video_bufsize=video_bufsize,
        video_crf=video_crf,
        fast_draft=fast_draft,
    )
    if not video_only:
        args += [
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", str(_AUDIO_RATE),
            "-ac", "2",
        ]
    args += [
        "-r", str(fps),
        "-s", f"{width}x{height}",
        "-t", f"{seg_total_s:.3f}",
        "-movflags", "+faststart",
        str(out_path),
    ]

    run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin)
    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise RenderError(f"分段未生成或为空文件：{out_path}")
    return out_path


def render_timeline(
    timeline: RenderTimeline,
    *,
    episode_dir: Path,
    out_path: Path,
    bgm_path: Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
    background_blur: int = 40,
    background_darken: float = 0.55,
    bgm_gain_db: float = -18.0,
    work_dir: Path | None = None,
    enable_sfx: bool = True,
    sfx_gain_db: float = DEFAULT_SFX_GAIN_DB,
    inline_sfx_gain_db: float = DEFAULT_INLINE_SFX_GAIN_DB,
    assets_dir: Path | None = None,
    # ---- Patch v4.10：x264 编码参数（码率提质）----
    video_preset: str = "medium",
    video_crf: int = 17,
    video_bitrate: str | None = "3500k",
    video_maxrate: str | None = "5500k",
    video_bufsize: str | None = "7000k",
    # ---- Patch v4.5：片包参数（全默认 = 历史行为 100% 一致）----
    cover_png: Path | None = None,
    cover_duration_ms: int = 0,
    cover_fade_in_ms: int = 0,
    cover_fade_out_ms: int = 0,
    outro_png: Path | None = None,
    outro_duration_ms: int = 0,
    outro_fade_in_ms: int = 0,
    outro_fade_out_ms: int = 0,
    bgm_fade_in_ms: int = 0,
    bgm_fade_out_ms: int = 0,
    #: Patch v4.81：出片体检出参（备音阶段把「无落点被静音」的条数写进来）。
    report: dict[str, Any] | None = None,
    bgm_pre_mixed: bool = False,
    # ---- Patch v4.51：编码器选择 + 分段级内容寻址缓存 ----
    video_encoder: str = "auto",
    enable_segment_cache: bool = True,
    # ---- Patch v4.52：出片画质档位（final = 1080×1920 正式；draft = 540×960 审片草稿）----
    quality: RenderQuality = "final",
    # ---- Patch v4.60：画面表现力增强（默认全关 = 历史行为逐字不变）----
    enable_subpixel_motion: bool = False,
    enable_depth_parallax: bool = False,
    depth_model_path: str = "",
    depth_cache_dir: str = "",
    depth_parallax_strength: float = DEFAULT_DEPTH_STRENGTH,
    enable_dynamic_subtitles: bool = False,
    # ---- Patch v4.71：正片免责水印 + 横屏纯黑底 ----
    disclaimer_png: Path | None = None,
    background_color: str = "#000000",
) -> Path:
    """按时间轴渲染成片，返回成片路径。

    流程：调用 A 备音（人声 + BGM + 音效）→ 调用 B 母带（整片混一次 +
    两遍 loudnorm）→ 调用 C 成片（画面 + 字幕 + 母带切片）。

    * 画面：每个场景一条滤镜片段 → ``concat`` 串成一条；
    * 字幕：``06_plan/subtitles/{index:04d}.png`` 逐条 ``overlay``，
      ``enable='between(t,start,end)'`` 控制显示窗口；
    * BGM：``sidechaincompress``（侧链 = 人声轨）做闪避，再与人声 ``amix`` 混合；
    * 音效：``timeline.sfx_events`` 里的事件已在备音阶段 ``adelay`` 对齐 + 降音量，
      这里再与人声、BGM 三路混音。

    Patch v4.5：``cover_png`` 只接到第一段、``outro_png`` 只接到最后一段；
    备音轨按封页时长整体后移人声/音效并加长到「封页 + 正文 + 结尾」，
    BGM 首尾可加 ``afade``。不传任何片包参数时与历史链路完全一致。

    Patch v4.37：新增整片母带——备音之后先 ``_mix_and_master_audio`` 把
    人声 / 闪避后 BGM / 音效混成一条 ``master.wav``（-14 LUFS 两遍 loudnorm），
    分段渲染只按时间窗切片并入，消除分段接缝的动态跳变。

    Patch v4.41：``inline_sfx_gain_db`` 是句内内联音效（``[sfx:key]`` 标签，
    ``SfxEvent.source == "inline"``）专用的增益档，比 ``sfx_gain_db`` 更轻——
    内联音效落在解说正文中间，与人声同段共存，整句级音效（句首/句末）不受影响。

    **Patch v4.52（草稿档）**：``quality="draft"`` 时输出降为
    540×960 / 15fps / ultrafast / 900k，背景模糊降级、取消 2x 超采样、
    母带跳过两遍 loudnorm——像素吞吐约为正式版的 1/8。
    **时间轴完全不动**：``timeline.json`` 与字幕 PNG 都还是 Stage 6 的原样，
    因此草稿与正式版的换行、音效落点 100% 一致。
    """
    episode_dir = Path(episode_dir).expanduser()
    out_path = Path(out_path).expanduser()
    work_dir = Path(work_dir).expanduser() if work_dir else out_path.parent / "_s7_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ---- Patch v4.52：画质档位 → 输出画布 / 帧率 / 编码参数 ----
    draft_mode = str(quality or "final").strip().lower() == "draft"
    fast_draft = draft_mode

    scenes = sorted(timeline.scenes or [], key=lambda s: int(s.scene_index))
    if not scenes:
        raise RenderError("时间轴里没有任何场景（scenes 为空），无法渲染")
    # 重新编号：滤镜片段用 scene_index 当输入索引，必须与输入顺序一致。
    scenes = [scene.model_copy(update={"scene_index": i}) for i, scene in enumerate(scenes)]

    fps = int(timeline.fps or DEFAULT_FPS) or DEFAULT_FPS
    width = int(timeline.width or DEFAULT_WIDTH) or DEFAULT_WIDTH
    height = int(timeline.height or DEFAULT_HEIGHT) or DEFAULT_HEIGHT

    # ---- Patch v4.52：草稿档输出画布 / 帧率（时间轴本身不动）----
    # 1080×1920 → 540×960（严格 9:16 偶数宽高），30fps → 15fps。
    # 像素吞吐降到约 1/8，字幕/音效落点与正式版完全一致。
    out_w = _even(max(270, round(width * _DRAFT_SCALE))) if fast_draft else width
    out_h = _even(max(480, round(height * _DRAFT_SCALE))) if fast_draft else height
    out_fps = min(fps, _DRAFT_FPS) if fast_draft else fps

    # ---- Patch v4.52：草稿档编码参数（ultrafast + 低码率）----
    if fast_draft:
        video_preset = _DRAFT_VIDEO_PRESET
        video_crf = _DRAFT_VIDEO_CRF
        video_bitrate = _DRAFT_VIDEO_BITRATE
        video_maxrate = _DRAFT_VIDEO_MAXRATE
        video_bufsize = _DRAFT_VIDEO_BUFSIZE
    total_ms = int(timeline.total_duration_ms or 0)
    if total_ms <= 0:
        raise RenderError(f"时间轴总时长非法：{total_ms} ms")

    # ---- Patch v4.5：片包生效时长（备音轨与分段切片都按扩展总时长对齐）----
    cover_active = cover_png is not None
    outro_active = outro_png is not None
    eff_cover_ms = max(200, int(cover_duration_ms)) if cover_active else 0
    eff_outro_ms = max(200, int(outro_duration_ms)) if outro_active else 0
    branding_on = cover_active or outro_active
    extended_total_ms = total_ms + eff_cover_ms + eff_outro_ms
    total_s = extended_total_ms / 1000.0

    image_paths: list[Path] = []
    for scene in scenes:
        resolved = _resolve_image_path(scene.image_path, episode_dir)
        if resolved is None:
            raise RenderError(
                f"场景 {scene.scene_index} 的图片不存在：{scene.image_path!r}"
                f"（已按 {episode_dir} 与 {episode_dir / PANEL_DIR_NAME} 解析）"
            )
        image_paths.append(resolved)

    bgm_input: Path | None = None
    if bgm_path is not None:
        candidate = Path(bgm_path).expanduser()
        if candidate.is_file():
            bgm_input = candidate
        else:
            print(f"[s7] 警告：BGM 不存在（{candidate}），本次不铺 BGM")

    # Patch v4.81：备音侧的体检结果（无落点被静音 / 缺文件）交给调用方写进 render_meta。
    voice_path, bgm_norm_path, sfx_norm_path = _prepare_audio(
        timeline,
        episode_dir=episode_dir,
        work_dir=work_dir,
        total_s=total_s,
        bgm_path=bgm_input,
        bgm_gain_db=bgm_gain_db,
        ffmpeg_bin=ffmpeg_bin,
        sfx_events=list(timeline.sfx_events or []),
        enable_sfx=enable_sfx,
        sfx_gain_db=sfx_gain_db,
        inline_sfx_gain_db=inline_sfx_gain_db,
        assets_dir=assets_dir,
        audio_offset_ms=eff_cover_ms,
        bgm_fade_in_ms=bgm_fade_in_ms if branding_on else 0,
        bgm_fade_out_ms=bgm_fade_out_ms if branding_on else 0,
        bgm_pre_mixed=bgm_pre_mixed,
        report=report,
    )

    # ---- Patch v4.37：整片母带（人声 + 闪避后 BGM + SFX → -14 LUFS 两遍母带）----
    master_audio_path = _mix_and_master_audio(
        voice_path=voice_path,
        bgm_path=bgm_norm_path,
        sfx_path=sfx_norm_path,
        total_s=total_s,
        work_dir=work_dir,
        ffmpeg_bin=ffmpeg_bin,
        fast_draft=fast_draft,
    )

    # ---- 字幕 PNG ----
    subtitle_lines = sorted(timeline.subtitles or [], key=lambda s: int(s.start_ms))
    subtitle_paths: list[tuple[SubtitleLine, Path]] = []
    for line in subtitle_lines:
        png = _subtitle_png_path(episode_dir, line.index)
        if png is None:
            raise RenderError(
                f"缺少字幕 PNG：{episode_dir / PLAN_DIR_NAME / SUBTITLE_DIR_NAME / f'{line.index:04d}.png'}"
                "（请先执行 Stage 6 生成字幕 PNG）"
            )
        subtitle_paths.append((line, png))

    # ---- Patch v4.60：Stage 6 产出的全局动态字幕 ASS（外挂交付 + 段内再生成）----
    global_ass = episode_dir / PLAN_DIR_NAME / "subtitles.ass"
    subtitle_ass_path: Path | None = global_ass if global_ass.is_file() else None

    # ---- 背景预渲染（静态图，高斯模糊只算一次）----
    background_paths: list[Path] = []
    background_cache: dict[Path, Path] = {}
    for index, path in enumerate(image_paths):
        cached = background_cache.get(path)
        if cached is None:
            cached = work_dir / f"bg_{index:04d}.png"
            _prepare_background(
                path,
                cached,
                width=out_w,
                height=out_h,
                background_blur=background_blur,
                background_darken=background_darken,
                ffmpeg_bin=ffmpeg_bin,
                fast_draft=fast_draft,
                bg_color=background_color,
            )
            background_cache[path] = cached
        background_paths.append(cached)

    # ---- Patch v4.60：OpenCV 亚像素缓动引擎（可选）----
    #
    # 开启后，``zoom_in`` / ``zoom_out`` / ``tilt_left`` / ``tilt_right`` /
    # ``breathing`` 这类动效不再走 FFmpeg ``zoompan``（整数坐标步进 = 微抖 + 锯齿），
    # 而是在 Python 侧用五次平滑曲线逐帧 ``cv2.warpAffine`` 烘焙成 JPEG 帧序列，
    # FFmpeg 侧只是把「单张图 + zoompan」换成「帧序列输入」——输入数量与顺序不变。
    #
    # **磁盘预算保护**：帧序列是实打实的磁盘占用，超预算就回退 zoompan，
    # 绝不让「表现力增强」把渲染机拖垮（16GB 内存的 Mac 上尤其重要）。
    motion_frame_dirs: dict[int, Path] = {}
    if enable_subpixel_motion:
        motion_frame_dirs = _bake_subpixel_motion_frames(
            scenes=scenes,
            image_paths=image_paths,
            background_paths=background_paths,
            out_root=work_dir / "motion_frames",
            fps=out_fps,
            width=out_w,
            height=out_h,
            fast_draft=fast_draft,
            depth_estimator=(
                DepthEstimator(
                    depth_model_path,
                    cache_dir=depth_cache_dir
                    or (episode_dir / "03_vision" / "depth_cache"),
                )
                if enable_depth_parallax
                else None
            ),
            depth_strength=float(depth_parallax_strength or DEFAULT_DEPTH_STRENGTH),
        )

    # ---- 字幕裁剪（只留文字区域，overlay 不再对整帧做 alpha 混合）----
    # Patch v4.52：草稿档把裁剪后的文字块按 540/1080 = 0.5 等比缩放，
    # 因此草稿与正式版的字号比例、换行、落点 100% 一致（Stage 6 只产一套 PNG）。
    subtitle_inputs: list[tuple[SubtitleLine, Path, int, int]] = []
    for line, png in subtitle_paths:
        cropped = work_dir / f"sub_{line.index:04d}.png"
        scale_x = 1.0
        scale_y = 1.0
        png_size = _read_image_size(png)
        if png_size and (png_size[0] != out_w or png_size[1] != out_h):
            scale_x = out_w / float(png_size[0])
            scale_y = out_h / float(png_size[1])
        offset_x, offset_y = _prepare_subtitle_png(
            png,
            cropped,
            scale_x=scale_x,
            scale_y=scale_y,
        )
        subtitle_inputs.append((line, cropped, offset_x, offset_y))

    # ---- Patch v4.51：编码器选择（auto = 探测硬件编码器，失败回退 libx264）----
    requested_encoder = str(video_encoder or "auto").strip() or "auto"
    resolved_encoder = _ENCODER_FALLBACK
    if requested_encoder != _ENCODER_FALLBACK:
        resolved_encoder = detect_video_encoder(
            ffmpeg_bin=ffmpeg_bin,
            preferred=requested_encoder,
        )

    # ---- 分段渲染 ----
    # 整话塞进一个滤镜图会因为输入数过多（74 场景 = 222 个输入）把内存打爆，
    # 详见 _MAX_SCENES_PER_SEGMENT 的说明。这里按场景数切段，段产物再无损拼接。
    segment_paths: list[Path] = []
    segment_count = (len(scenes) + _MAX_SCENES_PER_SEGMENT - 1) // _MAX_SCENES_PER_SEGMENT
    # Patch v4.51：分段缓存放在成片同级的 ``_seg_cache/``——**不能**放进 ``_work``：
    # ``render_episode`` 的 finally 会把 ``_work`` 整目录删掉，缓存放进去会被清空。
    cache_dir = _segment_cache_dir(out_path)
    if enable_segment_cache:
        cache_dir.mkdir(parents=True, exist_ok=True)

    def _encode_segments(encoder: str) -> list[tuple[str, Path]]:
        """把全部分段渲出来，返回 ``[(缓存键, 段产物路径), ...]``。

        缓存开启时每段只编码**纯视频流**并按内容寻址落盘到 ``_seg_cache``；
        命中缓存的段零次编码，直接复用。
        """
        produced: list[tuple[str, Path]] = []
        for seg_index, seg_start in enumerate(
            range(0, len(scenes), _MAX_SCENES_PER_SEGMENT)
        ):
            seg_scenes = scenes[seg_start : seg_start + _MAX_SCENES_PER_SEGMENT]
            seg_bg = background_paths[seg_start : seg_start + _MAX_SCENES_PER_SEGMENT]
            seg_fg = image_paths[seg_start : seg_start + _MAX_SCENES_PER_SEGMENT]
            seg_begin_ms = int(seg_scenes[0].start_ms)
            seg_end_ms = int(seg_scenes[-1].end_ms)
            seg_subs = [
                item
                for item in subtitle_inputs
                if int(item[0].start_ms) < seg_end_ms and int(item[0].end_ms) > seg_begin_ms
            ]
            seg_len_ms = sum(int(scene.duration_ms) for scene in seg_scenes)
            seg_out = work_dir / f"seg_{seg_index:04d}.mp4"
            seg_scene_indices = {int(scene.scene_index) for scene in seg_scenes}

            # Patch v4.5：封页只接第一段、结尾只接最后一段（单段时两者同段）。
            is_first_segment = seg_index == 0
            is_last_segment = seg_index == segment_count - 1
            seg_cover_ms = eff_cover_ms if is_first_segment else 0
            seg_outro_ms = eff_outro_ms if is_last_segment else 0
            if branding_on:
                seg_audio_start_ms = (
                    0 if is_first_segment else eff_cover_ms + seg_begin_ms
                )
                seg_audio_len_ms = seg_len_ms + seg_cover_ms + seg_outro_ms
            else:
                seg_audio_start_ms = None
                seg_audio_len_ms = None

            segment_kwargs: dict[str, Any] = {
                "timeline": timeline,
                "scenes": seg_scenes,
                "backgrounds": seg_bg,
                "foregrounds": seg_fg,
                "subtitles": seg_subs,
                "seg_start_ms": seg_begin_ms,
                "seg_len_ms": seg_len_ms,
                "voice_path": voice_path,
                "bgm_path": bgm_norm_path,
                "sfx_path": sfx_norm_path,
                "fps": out_fps,
                "width": out_w,
                "height": out_h,
                "background_blur": background_blur,
                "background_darken": background_darken,
                "ffmpeg_bin": ffmpeg_bin,
                "video_preset": video_preset,
                "video_crf": video_crf,
                "video_bitrate": video_bitrate,
                "video_maxrate": video_maxrate,
                "video_bufsize": video_bufsize,
                "cover_png": cover_png if cover_active and is_first_segment else None,
                "cover_duration_ms": cover_duration_ms,
                "cover_fade_in_ms": cover_fade_in_ms,
                "cover_fade_out_ms": cover_fade_out_ms,
                "outro_png": outro_png if outro_active and is_last_segment else None,
                "outro_duration_ms": outro_duration_ms,
                "outro_fade_in_ms": outro_fade_in_ms,
                "outro_fade_out_ms": outro_fade_out_ms,
                "seg_audio_start_ms": seg_audio_start_ms,
                "seg_audio_len_ms": seg_audio_len_ms,
                "subtitle_shift_ms": seg_cover_ms,
                "video_encoder": encoder,
                # Patch v4.52：草稿档版式几何与编码参数。
                "fast_draft": fast_draft,
                # Patch v4.60：亚像素帧序列（按 scene_index 索引）+ 动态字幕烧录。
                #
                # 注意：``motion_frame_dirs`` 的键是 **int（scene_index）**——
                # ``_bake_subpixel_motion_frames`` 返回 ``dict[int, Path]``，
                # ``_render_segment`` 也按 ``int(scene.scene_index)`` 取键。
                # 这里按 int 键切片，千万别把键当成 TimelineScene 对象解包。
                "motion_frame_dirs": {
                    int(scene_idx): path
                    for scene_idx, path in motion_frame_dirs.items()
                    if int(scene_idx) in seg_scene_indices
                },
                "enable_dynamic_subtitles": enable_dynamic_subtitles,
                "subtitle_ass_path": subtitle_ass_path,
                # Patch v4.71：免责水印整片恒定，所有分段都要叠。
                "disclaimer_png": disclaimer_png,
            }

            if not enable_segment_cache:
                # 老链路：每段自带音频，最后 concat -c copy 拼起来（行为零变化）。
                _render_segment(
                    **segment_kwargs,
                    out_path=seg_out,
                    master_audio_path=master_audio_path,
                )
                produced.append(("", seg_out))
                continue

            # ---- Patch v4.51：内容寻址缓存（纯视频流分段）----
            seg_hash = _compute_segment_hash(
                width=out_w,
                height=out_h,
                fps=out_fps,
                background_blur=background_blur,
                background_darken=background_darken,
                video_encoder=encoder,
                video_preset=video_preset,
                video_crf=video_crf,
                video_bitrate=video_bitrate,
                video_maxrate=video_maxrate,
                video_bufsize=video_bufsize,
                scenes=seg_scenes,
                scene_images=seg_fg,
                seg_begin_ms=seg_begin_ms,
                subtitles=seg_subs,
                subtitle_shift_ms=seg_cover_ms,
                cover_png=cover_png if cover_active and is_first_segment else None,
                cover_duration_ms=cover_duration_ms,
                cover_fade_in_ms=cover_fade_in_ms,
                cover_fade_out_ms=cover_fade_out_ms,
                outro_png=outro_png if outro_active and is_last_segment else None,
                outro_duration_ms=outro_duration_ms,
                outro_fade_in_ms=outro_fade_in_ms,
                outro_fade_out_ms=outro_fade_out_ms,
                quality="draft" if draft_mode else "final",
                fast_draft=fast_draft,
                # Patch v4.60：幕间转场 / 亚像素运镜 / 动态字幕不进 scene 数据，
                # 但会改画面——拼进哈希，缓存该失效时失效、该复用时复用。
                extra=(
                    "|".join(
                        [
                            "trans="
                            + ",".join(
                                f"{scene.transition_in}:{int(scene.transition_duration_ms)}"
                                for scene in seg_scenes
                            ),
                            f"subpix={int(bool(enable_subpixel_motion))}",
                            f"depth={int(bool(enable_depth_parallax))}",
                            f"dynsub={int(bool(enable_dynamic_subtitles))}",
                            f"baked={','.join(str(i) for i in sorted(seg_scene_indices & set(motion_frame_dirs)))}",
                            # Patch v4.71：水印图变了（文案/字号/画幅）缓存必须失效。
                            f"wm={_file_signature(disclaimer_png)}",
                            f"bg={background_color}",
                        ]
                    )
                ),
            )
            cache_file = cache_dir / f"{_SEG_CACHE_PREFIX}{seg_hash}.mp4"
            if cache_file.is_file() and cache_file.stat().st_size > 0:
                # 命中：零次视频编码，只刷新访问时间（淘汰按 atime 排序）。
                os.utime(cache_file, None)
            else:
                tmp_file = cache_dir / f"{seg_hash}.tmp.mp4"
                try:
                    _render_segment(
                        **segment_kwargs,
                        out_path=tmp_file,
                        master_audio_path=None,
                        video_only=True,
                    )
                    # 原子落盘：先写 .tmp 再 replace，避免半截文件被当成命中缓存。
                    os.replace(tmp_file, cache_file)
                except BaseException:
                    tmp_file.unlink(missing_ok=True)
                    raise
            # work_dir 里也留一份（硬链接优先）：老链路看到的段产物形态不变。
            _link_or_copy(cache_file, seg_out)
            produced.append((seg_hash, seg_out))
        return produced

    def _finalize(produced: list[tuple[str, Path]]) -> None:
        """把分段产物封装成成片。"""
        if not enable_segment_cache:
            # 老链路：段产物自带音频，concat -c copy 拼起来（无二次编码损失）。
            paths = [path for _name, path in produced]
            if len(paths) == 1:
                shutil.copyfile(paths[0], out_path)
                return
            list_path = work_dir / "segments.txt"
            list_path.write_text(
                "\n".join(f"file '{path.resolve()}'" for path in paths) + "\n",
                encoding="utf-8",
            )
            run_ffmpeg(
                [
                    "-y",
                    "-hide_banner",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(list_path),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(out_path),
                ],
                ffmpeg_bin=ffmpeg_bin,
            )
            return

        # Patch v4.51：缓存链路——视频分段一次性 concat，再并入整片母带音频。
        # 列表与分段缓存同目录，里面写相对文件名（``-safe 0`` 允许）。
        list_path = cache_dir / "v_list.txt"
        list_path.write_text(
            "\n".join(f"file '{_SEG_CACHE_PREFIX}{name}.mp4'" for name, _ in produced) + "\n",
            encoding="utf-8",
        )
        run_ffmpeg(
            [
                "-y",
                "-hide_banner",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_path),
                "-i",
                str(master_audio_path),
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(_AUDIO_RATE),
                "-ac",
                "2",
                "-t",
                f"{total_s:.3f}",
                "-movflags",
                "+faststart",
                str(out_path),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )

    try:
        produced = _encode_segments(resolved_encoder)
        _finalize(produced)
    except RenderError:
        if resolved_encoder == _ENCODER_FALLBACK:
            raise
        # Patch v4.51：硬件编码失败 → 整轮降级 libx264 重跑。
        # **必须整轮降级**：concat -c copy 要求同一轮所有分段的流参数完全同构，
        # 只降级个别分段会让拼接直接失败。
        print(
            f"[s7] 警告：编码器 {resolved_encoder} 分段渲染失败，"
            f"整轮降级 {_ENCODER_FALLBACK} 重跑",
            file=sys.stderr,
        )
        resolved_encoder = _ENCODER_FALLBACK
        produced = _encode_segments(resolved_encoder)
        _finalize(produced)

    segment_paths = [path for _name, path in produced]
    if enable_segment_cache:
        # 缓存淘汰：按最近访问时间排序，超出上限的先删最久未访问的。
        _prune_segment_cache(cache_dir, keep=segment_paths)
    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise RenderError(f"成片未生成或为空文件：{out_path}")
    return out_path


# --------------------------------------------------------------------------
# 单话入口
# --------------------------------------------------------------------------
def _series_title(series_dir: Path) -> str | None:
    """读 Stage 0 的作品标题（``catalog.json`` 的 ``series_title``）；读不到返回 ``None``。"""
    catalog = series_dir / "catalog.json"
    if not catalog.is_file():
        return None
    try:
        data = json.loads(catalog.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    title = str(data.get("series_title") or "").strip() if isinstance(data, dict) else ""
    return title or None


def _scale_composed_image(src: Path, dst: Path, *, width: int, height: int) -> None:
    """把已合成的静态图（封页 / 结尾）整图缩放到目标画布。

    **Patch v4.52**：片包在标准尺寸（1080×1920）合成后再整体缩放，
    这样草稿与正式版的排版、字号比例 1:1 一致（而不是重新按小画布排一遍版）。
    """
    from PIL import Image

    with Image.open(src) as image:
        resized = image.convert("RGBA").resize(
            (max(2, int(width)), max(2, int(height))),
            Image.Resampling.LANCZOS,
        )
        resized.save(dst)


def _assert_timeline_matches_script(timeline: RenderTimeline, episode_dir: Path) -> None:
    """时间轴与剧本必须同源，否则拒绝出片（Patch v4.81）。

    **为什么要有这道闸门**：``06_plan/timeline.json`` 是 Stage 6 的产物，
    而 Stage 7 只读它、不看剧本。人工在审核台改完剧本、重跑了 S5/S6 之后，
    只要时间轴还是**上一版剧本**写出来的那份，旧时间轴里的音频落点就会套到
    新剧本上——表现是成片里某句旁白凭空出现在片头（画面与字幕都没有）、
    它的原位置变成静音，而日志一句警告都没有。

    指纹由 Stage 6 写进时间轴（``script_hash``），出片前拿它与现盘
    ``04_script/script.json`` 现算的指纹比对：

    * 不一致 → 直接拒绝出片（``RenderError``），让人重跑 Stage 6；
    * 时间轴没有指纹（旧档）→ 只告警放行，历史产物照常能出片；
    * 剧本文件不存在 → 放行（没有可比对的对象）。
    """
    expected = str(getattr(timeline, "script_hash", "") or "")
    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        return
    if not expected:
        print(
            "[s7] 警告：时间轴没有 script_hash（旧版时间轴），"
            "无法校验它与现盘剧本是否同源；建议重跑 Stage 6 以免音画错位"
        )
        return
    try:
        script = load_model(NarrationScript, script_path)
    except Exception as exc:  # noqa: BLE001 - 剧本读不了就不拦，但要说一句
        print(f"[s7] 警告：剧本读取失败（{exc}），跳过时间轴同源校验")
        return
    actual = compute_script_content_hash(script)
    if actual != expected:
        raise RenderError(
            "时间轴与剧本不是同一版，拒绝出片："
            f"时间轴 script_hash={expected}，现盘剧本 script_hash={actual}。"
            "请重跑 Stage 6（时间轴）后再出片。"
        )


def render_episode(
    series_dir: str | Path,
    episode_no: int,
    *,
    episode_id: str | None = None,
    bgm_path: str | Path | None = None,
    # Patch v4.60：默认 **None** 而不是 "ffmpeg"——
    # 非空默认值会让 `ffmpeg_bin or settings.render.ffmpeg_bin` 恒取默认值，
    # 导致「只传 config、漏传 ffmpeg_bin」的调用方静默忽略配置里的 ffmpeg 路径
    # （例如用户配了 ffmpeg-full 想启用 libass 烧录，却悄悄走回系统 ffmpeg）。
    ffmpeg_bin: str | None = None,
    config: AppConfig | None = None,
    title: str | None = None,
    quality: RenderQuality = "final",
) -> Path:
    """渲染一话的成片，返回成片路径。

    ``quality="final"``（默认）：落到 ``07_out/{episode_id}.mp4``，
    并同步一份到 ``exports/EP{话次:03d}_{安全标题}.mp4``。

    **Patch v4.52（审片草稿）**：``quality="draft"`` 时落到
    ``07_out/_draft/{episode_id}_draft.mp4``——**绝不写入正式
    ``07_out/{episode_id}.mp4``，也绝不写入 ``exports/``**，
    避免审片草稿被当成正式交付物（或被批量导出打包）。
    两档共用同一份 ``06_plan/timeline.json`` 与字幕 PNG，
    因此时间轴、换行与音效落点完全一致。
    """
    series_dir = Path(series_dir).expanduser()
    episode_dir = _episode_dir(series_dir, episode_no)

    timeline_path = _timeline_path(series_dir, episode_no)
    if not timeline_path.is_file():
        raise RenderError(f"缺少时间轴文件：{timeline_path}（请先执行 Stage 6）")
    try:
        timeline = load_model(RenderTimeline, timeline_path)
    except Exception as exc:
        raise RenderError(f"时间轴解析失败：{timeline_path}（{exc}）") from exc
    # Patch v4.81：时间轴必须与现盘剧本同源，否则拒绝出片。
    _assert_timeline_matches_script(timeline, episode_dir)

    settings = config or AppConfig()
    # 显式传参优先 → 作品配置里的 ffmpeg 路径 → 默认 "ffmpeg"。
    # （`ffmpeg_bin` 默认值是 None，所以这里才轮得到 `settings.render.ffmpeg_bin`。）
    resolved_ffmpeg = str(ffmpeg_bin or settings.render.ffmpeg_bin or "ffmpeg")

    resolved_episode_id = str(episode_id or timeline.episode_id or f"ep_{int(episode_no):03d}")

    # ---- BGM：显式参数优先 → 作品级配置 → 默认素材（Patch v3.1 Patch 11 B4）----
    resolved_bgm: Path | None = None
    if bgm_path:
        resolved_bgm = Path(bgm_path).expanduser()
        if not resolved_bgm.is_absolute():
            resolved_bgm = series_dir / resolved_bgm
    else:
        configured = load_series_config(series_dir).bgm
        if configured:
            candidate = Path(configured).expanduser()
            resolved_bgm = candidate if candidate.is_absolute() else series_dir / candidate
        else:
            resolved_bgm = resolve_default_bgm(settings)
            if resolved_bgm is not None:
                print(f"[s7] 使用默认氛围音乐：{resolved_bgm}")

    out_dir = out_dir_for(series_dir, episode_no)
    out_dir.mkdir(parents=True, exist_ok=True)

    # ---- Patch v4.52：画质档位决定输出路径（草稿隔离在 _draft/ 子目录）----
    draft_mode = str(quality or "final").strip().lower() == "draft"
    base_w = int(getattr(settings.video, "width", DEFAULT_WIDTH) or DEFAULT_WIDTH)
    base_h = int(getattr(settings.video, "height", DEFAULT_HEIGHT) or DEFAULT_HEIGHT)
    out_w = _even(max(270, round(base_w * _DRAFT_SCALE))) if draft_mode else base_w
    out_h = _even(max(480, round(base_h * _DRAFT_SCALE))) if draft_mode else base_h
    if draft_mode:
        draft_dir = out_dir / _DRAFT_DIR_NAME
        draft_dir.mkdir(parents=True, exist_ok=True)
        out_path = draft_dir / f"{resolved_episode_id}_draft.mp4"
    else:
        out_path = out_dir / f"{resolved_episode_id}.mp4"
    work_dir = out_dir / "_work"
    # Patch v4.11：开跑前先清上轮崩溃残留的工作目录，避免旧分段/临时音轨混入本次渲染。
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        # ---- Patch v4.5：作品级封页写字 + 双结尾图片包（底图缺失只跳过、不中断）----
        series_config = load_series_config(series_dir)
        episode_options = load_episode_render_options(episode_dir)
        effective = resolve_effective_branding(
            series_config,
            episode_options,
            series_dir,
            # Patch v4.71：横屏只认横屏三槽位，绝不拿竖屏封面硬顶。
            is_landscape=bool(out_w > out_h),
        )

        # ---- Patch v4.71：正片免责水印（横屏 16:9 默认开；文案可作品级覆盖）----
        # 竖屏（out_w <= out_h）完全不生成、不叠加，历史成片逐帧不变。
        disclaimer_composed: Path | None = None
        if out_w > out_h:
            series_override = getattr(series_config, "disclaimer_text", None)
            if series_override is not None:
                disclaimer_text = str(series_override).strip()
            else:
                disclaimer_text = str(
                    getattr(settings.video, "disclaimer_text", "") or ""
                ).strip()
            if (
                bool(getattr(settings.video, "disclaimer_enabled", True))
                and disclaimer_text
            ):
                try:
                    disclaimer_composed = render_disclaimer_overlay(
                        disclaimer_text,
                        work_dir / "disclaimer.png",
                        width=out_w,
                        height=out_h,
                    )
                except Exception as exc:  # noqa: BLE001 - 水印是增强项，失败只降级
                    print(f"[s7] 警告：免责水印渲染失败，本话不叠水印：{exc}")
                    disclaimer_composed = None

        cover_composed: Path | None = None
        if effective.cover_enabled and effective.cover_image_path is not None:
            try:
                cover_composed = work_dir / "cover_composed.png"
                render_cover_image(
                    effective.cover_image_path,
                    cover_composed,
                    episode_no=int(episode_no),
                    cover_text=effective.cover_text,
                    override_text=effective.cover_text_override,
                    width=settings.video.width,
                    height=settings.video.height,
                )
            except Exception as exc:  # noqa: BLE001 - 片包是增强项，失败只降级不阻断
                print(f"[s7] 警告：封页渲染失败，本话跳过片头：{exc}")
                cover_composed = None
            # Patch v4.52：草稿档把片包整图缩放到 540×960（排版比例与正式版一致）。
            if cover_composed is not None and draft_mode:
                scaled_cover = work_dir / "cover_draft.png"
                _scale_composed_image(
                    cover_composed,
                    scaled_cover,
                    width=out_w,
                    height=out_h,
                )
                cover_composed = scaled_cover

        outro_composed: Path | None = None
        if effective.outro_mode != "none" and effective.outro_image_path is not None:
            try:
                outro_composed = work_dir / "outro_composed.png"
                render_outro_image(
                    effective.outro_image_path,
                    outro_composed,
                    width=settings.video.width,
                    height=settings.video.height,
                )
            except Exception as exc:  # noqa: BLE001 - 片包是增强项，失败只降级不阻断
                print(f"[s7] 警告：结尾图渲染失败，本话跳过片尾：{exc}")
                outro_composed = None
            # Patch v4.52：草稿档把片尾整图缩放到 540×960。
            if outro_composed is not None and draft_mode:
                scaled_outro = work_dir / "outro_draft.png"
                _scale_composed_image(
                    outro_composed,
                    scaled_outro,
                    width=out_w,
                    height=out_h,
                )
                outro_composed = scaled_outro

        # ---- Patch v4.7：按幕 BGM 多轨平滑混音（失败只降级，绝不阻断出片）----
        # 与 render_timeline 内部夹取口径保持一致：片包实际生效时长。
        eff_cover_ms = max(200, int(effective.cover_duration_ms)) if cover_composed else 0
        eff_outro_ms = max(200, int(effective.outro_duration_ms)) if outro_composed else 0
        bgm_pre_mixed = False
        mixed_bgm_path: Path | None = None
        mixed_bgm_gain = settings.render.bgm_gain_db
        try:
            if bgm_path:
                # 显式传入 bgm_path 时以用户指定为准，不进入按幕多轨逻辑。
                storyboard = None
            else:
                storyboard = load_storyboard(storyboard_path_for(episode_dir))
            if storyboard is not None:
                spans = build_scene_bgm_spans(
                    storyboard,
                    timeline,
                    series_dir=series_dir,
                    series_config=series_config,
                    settings=settings,
                    cover_duration_ms=eff_cover_ms,
                    outro_duration_ms=eff_outro_ms,
                    # Patch v4.13：BGM 归属幕优先按剧本里的 scene_id 判定。
                    beat_scene_map=load_beat_scene_map(episode_dir),
                )
                if spans:
                    distinct_keys = {
                        (span.bgm_path, round(span.gain_db, 1)) for span in spans
                    }
                    has_silent = any(span.bgm_path is None for span in spans)
                    if len(distinct_keys) >= 2 or has_silent:
                        extended_total_s = (
                            int(timeline.total_duration_ms or 0)
                            + eff_cover_ms
                            + eff_outro_ms
                        ) / 1000.0
                        mixed_bgm_path = work_dir / "multi_bgm.wav"
                        synthesized = synthesize_multi_bgm_wav(
                            spans,
                            total_s=extended_total_s,
                            out_path=mixed_bgm_path,
                            ffmpeg_bin=resolved_ffmpeg,
                        )
                        if synthesized is not None:
                            # 预合成轨已含各幕响度归一/增益/淡化，下游不再重复施加。
                            resolved_bgm = synthesized
                            mixed_bgm_gain = 0.0
                            bgm_pre_mixed = True
                            print(
                                f"[s7] 按幕 BGM 预合成：{len(spans)} 段、"
                                f"{len(distinct_keys)} 种曲目/增益，静音幕 "
                                f"{sum(1 for span in spans if span.bgm_path is None)}"
                            )
                        else:
                            # 全部幕都显式静音：本话不铺 BGM。
                            resolved_bgm = None
                    else:
                        # 单一曲目单一增益：直接复用单曲链路，零额外合成开销。
                        only = spans[0]
                        resolved_bgm = only.bgm_path
                        mixed_bgm_gain = only.gain_db
        except Exception as exc:  # noqa: BLE001 - 按幕配乐是增强项，失败回退单曲逻辑
            print(f"[s7] 警告：按幕 BGM 处理失败，回退单曲配乐：{exc}")
            bgm_pre_mixed = False

        # Patch v4.81：出片体检（无落点被静音等）随 render_meta 一起落盘。
        audio_report: dict[str, Any] = {}
        render_timeline(
            timeline,
            episode_dir=episode_dir,
            report=audio_report,
            out_path=out_path,
            bgm_path=resolved_bgm,
            ffmpeg_bin=resolved_ffmpeg,
            background_blur=settings.render.background_blur,
            background_darken=settings.render.background_darken,
            bgm_gain_db=mixed_bgm_gain,
            work_dir=work_dir,
            enable_sfx=settings.render.enable_sfx,
            sfx_gain_db=settings.render.sfx_gain_db,
            inline_sfx_gain_db=settings.render.inline_sfx_gain_db,
            video_preset=settings.render.video_preset,
            video_crf=settings.render.video_crf,
            video_bitrate=settings.render.video_bitrate,
            video_maxrate=settings.render.video_maxrate,
            video_bufsize=settings.render.video_bufsize,
            cover_png=cover_composed,
            cover_duration_ms=effective.cover_duration_ms,
            cover_fade_in_ms=effective.cover_fade_in_ms,
            cover_fade_out_ms=effective.cover_fade_out_ms,
            outro_png=outro_composed,
            outro_duration_ms=effective.outro_duration_ms,
            outro_fade_in_ms=effective.outro_fade_in_ms,
            outro_fade_out_ms=effective.outro_fade_out_ms,
            bgm_fade_in_ms=effective.cover_fade_in_ms if cover_composed is not None else 0,
            bgm_fade_out_ms=effective.outro_fade_out_ms if outro_composed is not None else 0,
            bgm_pre_mixed=bgm_pre_mixed,
            # Patch v4.51：编码器 + 分段缓存。用 getattr 读，配置项还没上线时
            # 也能安全跑（不会因为属性不存在而 import/调用崩溃）。
            video_encoder=str(getattr(settings.render, "video_encoder", "auto") or "auto"),
            enable_segment_cache=bool(
                getattr(settings.render, "enable_segment_cache", True)
            ),
            # Patch v4.52：画质档位（draft = 540×960 审片草稿）。
            quality="draft" if draft_mode else "final",
            # Patch v4.60：画面表现力增强（全部默认关 → 历史行为逐字不变）。
            enable_subpixel_motion=bool(
                getattr(settings.render, "enable_subpixel_motion", False)
            ),
            enable_depth_parallax=bool(
                getattr(settings.render, "enable_depth_parallax", False)
            ),
            depth_model_path=str(getattr(settings.render, "depth_model_path", "") or ""),
            depth_cache_dir=str(getattr(settings.render, "depth_cache_dir", "") or ""),
            depth_parallax_strength=float(
                getattr(settings.render, "depth_parallax_strength", DEFAULT_DEPTH_STRENGTH)
                or DEFAULT_DEPTH_STRENGTH
            ),
            enable_dynamic_subtitles=bool(
                getattr(settings.render, "enable_dynamic_subtitles", False)
            ),
            # Patch v4.71：免责水印（None = 不叠）+ 横屏纯黑背景色。
            disclaimer_png=disclaimer_composed,
            background_color=str(
                getattr(settings.video, "landscape_bg_color", "#000000") or "#000000"
            ),
        )

        # ---- Patch v4.52：出片登记（render_meta.json）----
        # 正式版与草稿版各记一段，互不覆盖；latest_quality 供前端判断当前可看哪一版。
        meta_path = out_dir / _RENDER_META_FILENAME
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, json.JSONDecodeError):
                meta = {}
        meta.setdefault("episode_id", resolved_episode_id)
        meta.setdefault("episode_no", int(episode_no))
        rendered_at = datetime.now().isoformat(timespec="seconds")
        info = {
            "width": int(out_w),
            "height": int(out_h),
            "fps": int(min(int(timeline.fps or DEFAULT_FPS), _DRAFT_FPS))
            if draft_mode
            else int(timeline.fps or DEFAULT_FPS),
            "size_bytes": int(out_path.stat().st_size) if out_path.is_file() else 0,
            "rendered_at": rendered_at,
            "duration_ms": int(timeline.total_duration_ms or 0),
            "path": str(out_path),
        }
        # Patch v4.81：把「没有画面落点而被静音」的旁白条数写进出片登记，
        # 让「成片开头凭空多一句」这类问题在产物里看得见。
        if audio_report.get("audio_without_scene"):
            info["audio_without_scene"] = int(audio_report["audio_without_scene"])
            info["audio_beats_without_scene"] = list(
                audio_report.get("audio_beats_without_scene") or []
            )
        if audio_report.get("audio_missing_file"):
            info["audio_missing_file"] = int(audio_report["audio_missing_file"])
        if draft_mode:
            meta["draft"] = info
            meta["latest_quality"] = "draft"
        else:
            meta["final"] = info
            meta["latest_quality"] = "final"
        # Patch v4.59：渲染元数据统一走 core.io_utils 的原子写盘（保持原有尾部换行）。
        write_json_atomic(meta_path, meta, newline=True)

        # ---- 双份落盘：07_out/ + exports/（Patch v2.5-3：EP{话次:03d}_{安全标题}.mp4） ----
        # Patch v4.52：草稿版**不写 exports/**——审片草稿不是交付物。
        if not draft_mode:
            resolved_title = title or _series_title(series_dir) or resolved_episode_id
            exports_dir = exports_dir_for(series_dir)
            exports_dir.mkdir(parents=True, exist_ok=True)
            export_path = exports_dir / f"EP{int(episode_no):03d}_{_safe_filename(resolved_title)}.mp4"
            _link_or_copy(out_path, export_path)
    finally:
        # Patch v4.11：成功或异常都清 07_out/_work，杜绝工作目录残留占盘。
        shutil.rmtree(work_dir, ignore_errors=True)
    return out_path


__all__ = [
    "ASSET_SUFFIX_PRIORITY",
    "ASSETS_DIR_NAME",
    "AUDIO_DIR_NAME",
    "BGM_DIR_NAME",
    "BgmSpan",
    "DEFAULT_BGM_CROSSFADE_MS",
    "DEFAULT_FPS",
    "DEFAULT_HEIGHT",
    "DEFAULT_SFX_GAIN_DB",
    "DEFAULT_WIDTH",
    "EXPORTS_DIR_NAME",
    "OUT_DIR_NAME",
    "PANEL_DIR_NAME",
    "PLAN_DIR_NAME",
    "SFX_DIR_NAME",
    "SFX_CUSTOM_AUDIO_DIRNAME",
    "SFX_PACK_AUDIO_DIRNAME",
    "SUBTITLE_DIR_NAME",
    "TIMELINE_FILENAME",
    "RenderError",
    "build_scene_bgm_spans",
    "build_scene_filter",
    "dedupe_series_export_links",
    "detect_video_encoder",
    "exports_dir_for",
    "list_bgm_library",
    "load_beat_scene_map",
    "out_dir_for",
    "plan_dir_for",
    "probe_duration_ms",
    "render_episode",
    "render_timeline",
    "reset_video_encoder_cache",
    "resolve_audio_asset",
    "resolve_default_bgm",
    "resolve_scene_bgm_path",
    "resolve_sfx_asset",
    "run_ffmpeg",
    "synthesize_multi_bgm_wav",
]
