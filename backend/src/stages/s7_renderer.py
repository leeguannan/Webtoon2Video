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

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from core.branding_render import (
    load_episode_render_options,
    render_cover_image,
    render_outro_image,
    resolve_effective_branding,
)
from core.config import AppConfig, SeriesConfig, assets_root, load_series_config
from core.normalize import sfx_fallback_key
from core.schemas import (
    EpisodeStoryboard,
    RenderTimeline,
    SfxEvent,
    StoryboardScene,
    SubtitleLine,
    TimelineScene,
    load_model,
)
from stages.s3b_scenes import load_storyboard, storyboard_path_for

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

#: 锁定的成片画幅（铁律：9:16 / 1080×1920 / 30fps）。
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30

# --------------------------------------------------------------------------
# Patch v3.0-8：抖音 9:16 安全分区版式（100% 杜绝字幕压脸与气泡遮挡）
# --------------------------------------------------------------------------
#: 主画面安全框尺寸：等比缩放进 1020×1220 的包围盒，绝不裁切内容。
SAFE_WIDTH = 1020
SAFE_BOX_HEIGHT = 1220
#: 安全框上沿（固定 y=180）；安全区纵向带总高 1260（y=180~1440）。
SAFE_TOP = 180
SAFE_ZONE_HEIGHT = 1260
#: 主画面下沿硬上限：overlay 纵向终点必须 <= 1440（实测最大 1420）。
SAFE_BOTTOM_LIMIT = 1440
#: Patch v3.0-8：高宽比超过该阈值视为「超长竖格」，pan_down 改为宽度铺满 + 视窗内扫底。
#:
#: Patch v4.28 起该阈值只保留给外部引用：平移运镜改用「2x 超采样 + 滑动 crop」，
#: 长竖格判定改为按超采样后的高度（``TALL_PAN_SS_MARGIN``）计算。
TALL_PANEL_RATIO = 1.5
#: Patch v4.28：平移运镜的 2x 超采样画布尺寸（安全框 1020×1220 的 2 倍）。
#:
#: 滑动取景在超采样画布上进行，最后一次性缩回安全框，滑动过程不出现锯齿抖动。
SS_WIDTH = SAFE_WIDTH * 2
SS_HEIGHT = SAFE_BOX_HEIGHT * 2
#: Patch v4.28：长竖格判定余量（按宽 2040 等比缩放后，高度 > 视窗高 × 该系数才算长竖格）。
TALL_PAN_SS_MARGIN = 1.06
#: Patch v4.28：非长竖格的运镜余量（等比适配安全框后额外放大该倍数，留出滑动空间）。
PAN_MARGIN = 1.16
#: Patch v4.28：超窄横幅判定阈值（宽高比超过该值即视为横幅）。
PAN_BANNER_RATIO = 2.8
#: Patch v4.28：超窄横幅的放大倍率上限（防止过度放大导致画面发糊）。
PAN_MAX_BANNER_SCALE = 2.2
#: Patch v4.30：平移运镜的舒适扫速上限（单位：2x 超采样画布像素/秒）。
#:
#: 取景窗最终缩回 1020×1220（超采样画布的 1/2），因此安全框等效速度分别是
#: <= 260 px/秒（竖扫）与 <= 300 px/秒（横扫）——漫画长图不该被「甩」过去。
#: 超过上限时只扫到舒适速度为止，绝不为了一次扫完而硬加速。
PAN_MAX_SPEED_Y_SS = 520.0
PAN_MAX_SPEED_X_SS = 600.0
#: Patch v4.30：镜头起止定格时长（秒）——起手与收尾各留一小段静止，
#: 消除运镜的生硬起停；同时按总帧数收敛，短句不会因为定格而完全不动。
PAN_HOLD_SECONDS = 0.18
#: 背景固定质感滤镜（规范明文）：同图放大铺满后高斯模糊 + 暗化降饱和，
#: 营造沉浸暗调，彻底消除黑/白边生硬感。
BACKGROUND_BLUR_FILTER = "boxblur=30:4"
BACKGROUND_EQ_FILTER = "eq=brightness=-0.38:saturation=0.75"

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

#: 内部音频统一参数：sidechaincompress 要求主/侧链采样率一致，所以先统一再闪避。
_AUDIO_RATE = 44100
_AUDIO_LAYOUT = "stereo"

#: ``amix`` 单次混合的最大输入数（超过就分组再混，避免滤镜 pad 上限）。
_MIX_GROUP_SIZE = 16

#: BGM 闪避（``sidechaincompress``）参数（Patch v4.0 Patch 18：更晚、更缓地退让）。
#:
#: **threshold=0.06 / ratio=2.0**：Patch 18 起 BGM 抬到 -8.0dB，基线更高，
#: 闪避阈值跟着抬一点、压缩比降下来，说话时 BGM 只温和退让，配乐不会忽大忽小。
#:
#: **attack=30ms / release=350ms**：30ms 起压避免音节开头的泵感；350ms 释放让句间停顿
#: （250~400ms）结束时 BGM 自然托底，长句尾音里也不会频繁起伏。
_SIDECHAIN_THRESHOLD = 0.06
_SIDECHAIN_RATIO = 2.0
_SIDECHAIN_ATTACK_MS = 30
_SIDECHAIN_RELEASE_MS = 350

# --------------------------------------------------------------------------
# Patch v4.37：第 1 次音频升级
#   ① SFX 瞬时响度对齐（先量有效响度再校准，取代 dynaudnorm）
#   ② 双源侧链避让（人声 + 音效都能压 BGM）
#   ③ 整片 -14 LUFS 两遍母带（消除分段接缝的动态跳变）
# --------------------------------------------------------------------------
#: SFX 校准目标响度（LUFS）：每条音效先被校准到这个响度基线，再叠加渲染
#: 配置 / 事件增益（默认 -2.0dB），最终落在人声基准下方 2 LU。
_SFX_TARGET_LUFS = -16.0
#: SFX 校准增益的夹取范围（dB）：素材响度再离谱也不会被拉爆。
_SFX_CALIBRATION_LIMIT_DB = 12.0
#: 人声总线目标响度（LUFS）与允许偏差（LU）。
_VOICE_TARGET_LUFS = -16.0
_VOICE_LUFS_TOLERANCE = 1.2
#: 人声总线线性修正的夹取范围（dB）。
_VOICE_CORRECTION_LIMIT_DB = 6.0
#: 母带目标：整片 -14 LUFS、真峰 -1.5 dBTP、响度范围 9 LU。
_MASTER_TARGET_LUFS = -14.0
_MASTER_TRUE_PEAK = -1.5
_MASTER_LRA = 9
#: 母带总线限幅（预混阶段）。
_MASTER_LIMIT = "-1.0dB"
#: 单条音效限幅（整形阶段，防止爆音）。
_SFX_LIMIT = "-1.5dB"
#: Patch v4.46：单次触发的最大可播时长（毫秒）——入库标准化只保证「素材本身
#: 不超档」，但用户上传 / 旧素材仍可能超长，渲染期再兜一刀。句内内联音效与
#: 人声同段共存，压得更短（1.5s）；整句 beat 触发给 2.4s（与 loop_cue 档对齐）。
_SFX_MAX_PLAY_INLINE_MS = 1500
_SFX_MAX_PLAY_BEAT_MS = 2400
#: 超长音效被裁断时的尾部淡出长度（秒）：硬切会「咔」一声。
_SFX_PLAY_FADE_OUT_S = 0.180
#: 双源侧链闪避：触发轨里音效额外抬升量（dB），让强音效也能压住 BGM。
_DUCK_TRIGGER_SFX_BOOST_DB = 3.0
#: 双源侧链闪避参数（比旧 _SIDECHAIN_* 略快略狠，因为触发源含音效）。
_DUCK_THRESHOLD = 0.06
_DUCK_RATIO = 2.4
_DUCK_ATTACK_MS = 25
_DUCK_RELEASE_MS = 350

#: ``ebur128`` 逐帧行：``t: 0.1  M: -16.0 S: -17.0  I: -16.0 LUFS ...``
_EBUR128_FRAME_RE = re.compile(
    r"M:\s*(-?\d+(?:\.\d+)?)\s+S:\s*(-?\d+(?:\.\d+)?)\s+I:\s*(-?\d+(?:\.\d+)?)\s*LUFS"
)
#: ``ebur128`` 汇总块里的积分响度 ``I:``。
_EBUR128_SUMMARY_RE = re.compile(
    r"Integrated loudness:\s*\n\s*I:\s*(-?\d+(?:\.\d+)?)\s*LUFS"
)
#: ``loudnorm=print_format=json`` 打到 stderr 的 JSON 块。
_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\}", re.S)

#: 视频编码参数（Patch v4.10：码率提质）。
#:
#: 旧链路是 ``-preset veryfast -crf 20``，1080×1920 竖屏实测只有 ~800kbps，
#: 字幕描边与漫画线条在成片里明显发糊。改为「medium 预设 + VBV 码率约束」后
#: 码率稳定在 3~4Mbps，清晰度提升明显，编码耗时增加有限。
#: ``aq-mode=3`` 让 x264 按帧的宏观复杂度分配码率，暗部噪点更少。
_VIDEO_MINRATE = "2500k"

# --------------------------------------------------------------------------
# Patch v4.51：硬件编码器探测 + 分段级内容寻址增量缓存
# --------------------------------------------------------------------------
#: ``auto`` 模式下的硬件编码器探测顺序（首个通过空测的即采用）。
_ENCODER_AUTO_CANDIDATES: tuple[str, ...] = ("h264_videotoolbox", "h264_nvenc")
#: 兜底软件编码器（任何机器都有 libx264）。
_ENCODER_FALLBACK = "libx264"
#: 编码器空测超时（秒）——硬件编码器驱动挂死时不能拖住整轮渲染。
_ENCODER_PROBE_TIMEOUT_S = 5
#: ``ffmpeg -encoders`` 列表查询超时（秒）。
_ENCODER_LIST_TIMEOUT_S = 30

#: 分段缓存目录名（相对成片所在目录，即 ``07_out/_seg_cache/``）。
#:
#: **为什么不能放进 ``07_out/_work``**：``render_episode`` 的 ``finally`` 会在
#: 渲染结束时（成功或失败）整目录删掉 ``_work``，缓存放进去会被一起清掉。
_SEG_CACHE_DIR_NAME = "_seg_cache"
#: 分段缓存文件名前缀（``seg_v_{seg_hash}.mp4``）。
_SEG_CACHE_PREFIX = "seg_v_"
#: 分段缓存上限（个分段文件）；超出后按最近访问时间淘汰最久未访问的。
_SEG_CACHE_MAX_FILES = 160
#: 缓存键版本号：任何影响画面的实现变更都要 bump，否则旧缓存会被误复用。
_SEG_HASH_VERSION = "s7-seg-cache-v1"

#: 错误信息里保留的 stderr 末尾长度（够定位问题，又不会把整份 ffmpeg 日志塞进异常）。
_STDERR_TAIL_CHARS = 2000

# --------------------------------------------------------------------------
# Patch v3.1 Patch 11 B：零版权素材（默认 BGM / 音效）
# --------------------------------------------------------------------------
#: 同名素材的解析优先级：压缩率高的格式优先（``.mp3`` > ``.m4a`` > ``.wav`` > ``.ogg``）。
ASSET_SUFFIX_PRIORITY: tuple[str, ...] = (".mp3", ".m4a", ".wav", ".ogg")

#: 素材根目录名（相对 ``backend/``）。
ASSETS_DIR_NAME = "assets"
#: 氛围音乐子目录名。
BGM_DIR_NAME = "bgm"
#: 音效子目录名。
SFX_DIR_NAME = "sfx"

#: Patch v4.43：用户上传 / 自定义音效的存放子目录（``<assets>/sfx/custom/``）。
#:
#: 命中顺序是「用户上传优先、仓库默认其次」：用户替换了某个内置音效的音频，
#: 成片里就应该响用户那一份；删掉 ``custom/`` 下的文件即可还原默认。
SFX_CUSTOM_AUDIO_DIRNAME = "custom"

#: 音效默认增益（dB）。Patch v3.2 Patch 14 从 -10dB 提升到 -3.5dB：
#: 旧值混入后心跳/甩门等音效几乎听不见；混入前另做 ``dynaudnorm`` 峰值归一防破音。
#: Patch v4.0 Patch 18 再抬到 -2.0dB：扇耳光 / 摔碎这类关键音效要听得见。
DEFAULT_SFX_GAIN_DB = -2.0

#: ``SfxEvent.gain_db`` 的 schema 默认值（``core/schemas.py`` 不在 Patch 14 的允许修改
#: 清单内，不能直接改它）。事件增益等于该值视为「未显式指定」，沿用渲染配置的
#: ``sfx_gain_db``；只有显式写成别的值才覆盖配置——否则 schema 默认的 -10.0 会让
#: 配置里的新默认值 -2.0dB 永远不生效。
_SFX_EVENT_SCHEMA_DEFAULT_GAIN = float(SfxEvent.model_fields["gain_db"].default)

#: Patch v4.41：句内内联音效（``tts_text`` 里的 ``[sfx:key]`` 标签）的默认增益（dB）。
#:
#: 为什么内联要更轻：内联音效落在解说正文**中间**，和这一句的人声同段共存；
#: 整句级音效落在句首/句末，前后是干净的空隙，可以给足音量。两者用同一档
#: 增益时，内联那声会压住正在念的字，听感「听不清词」。
DEFAULT_INLINE_SFX_GAIN_DB = -6.0

#: 文件名里不允许出现的字符（Windows/macOS 通用安全集）。
_UNSAFE_NAME_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


class RenderError(RuntimeError):
    """Stage 7 渲染失败（ffmpeg 调用失败、素材缺失、时间轴非法等）。"""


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
# 画面滤镜
# --------------------------------------------------------------------------
def _motion_of(scene: TimelineScene) -> str:
    """取运镜名（小写字符串；枚举与裸字符串都兼容）。"""
    raw = getattr(scene, "motion", "static")
    value = getattr(raw, "value", raw)
    return str(value or "static").strip().lower() or "static"


def _smoothstep_expr(progress: str) -> str:
    """把 0~1 的进度表达式转成 Smoothstep 缓动（``p*p*(3-2*p)``）。

    Smoothstep 的速度先增后减，起步与收尾自然减速，比线性推进耐看得多。
    """
    return f"({progress})*({progress})*(3-2*({progress}))"


def _motion_expressions(motion: str, frames: int) -> tuple[str, str, str]:
    """返回 ``zoompan`` 的 ``z`` / ``x`` / ``y`` 表达式。

    **为什么 x/y 要除以 zoom**：zoompan 的 x/y 是「从放大后的输入里取样的左上角坐标」，
    取 ``(iw-iw/zoom)/2`` 才是放大后的**居中**取样，否则画面会偏向左上角。
    ``shake`` 额外放大到 1.12 作为运镜余量，否则抖动会把画布边缘拉出空白。

    **Patch v4.28**：``pan_down`` / ``pan_up`` / ``pan_left`` / ``pan_right``
    已不再走 zoompan（它会把长图压扁并把 y 夹死），改由
    :func:`_pan_filter_chain` 处理，这里只保留缩放类与抖动类运镜。

    **Patch v4.30**：``zoom_in`` / ``zoom_out`` 改为**随句长自适应**的 Smoothstep 推拉。
    旧的「每帧 ±0.0008」写死步长，30 帧短句只能推到 1.024，肉眼几乎看不出推拉；
    现在无论多长多短的句子，都会在句内完整推到位，且速度先增后减、不再匀速生硬。

    **Patch v4.31**：推拉幅度由 1.10 **微收紧到 1.08**——推得太满会和静帧
    对比生硬，1.0 ↔ 1.08 的幅度更自然耐看。
    """
    center_x = "(iw-iw/zoom)/2"
    center_y = "(ih-ih/zoom)/2"
    span = max(1, int(frames) - 1)
    eased = _smoothstep_expr(f"clip(on/{span}.0,0,1)")
    if motion == "zoom_in":
        return (f"1.0+0.08*({eased})", center_x, center_y)
    if motion == "zoom_out":
        return (f"1.08-0.08*({eased})", center_x, center_y)
    if motion == "shake":
        return ("1.12", f"{center_x}+sin(on*1.7)*6", f"{center_y}+cos(on*2.3)*6")
    return ("1.0", center_x, center_y)


def _focus_region_clamped(
    scene: TimelineScene,
) -> tuple[float, float, float, float] | None:
    """返回**夹逼后**的 focus 取景带 ``(x, y, w, h)``；没有有效取景带时返回 ``None``。

    **为什么要夹逼**：``focus_region`` 可能越界（例如 ``(0, 0.5, 1, 1)`` 的
    下边界已经超出画面），ffmpeg 侧只会把取景带截进画面内（实际高度只剩 0.5），
    而 Python 侧若按原始值算比例，就会把「裁完其实很矮」的图误判成超长竖格，
    走 ``scale=2040:-2`` 后高度不足 2440，滑动 crop 直接越界报错。

    **Patch v4.28**：裁切（:func:`_focus_band_crop`）与比例判定
    (:func:`_effective_source_size`) 必须共用这一份夹逼结果，
    否则「判定用的比例」与「实际裁出来的画面」会对不上。
    """
    if not bool(getattr(scene, "focus_band", False)):
        return None
    region = getattr(scene, "focus_region", None)
    if not region or len(region) != 4:
        return None
    x, y, w, h = (float(value) for value in region)
    if w <= 0.01 or h <= 0.01:
        return None
    x = min(max(x, 0.0), 0.99)
    y = min(max(y, 0.0), 0.99)
    w = min(max(w, 0.01), 1.0 - x)
    h = min(max(h, 0.01), 1.0 - y)
    if w <= 0.01 or h <= 0.01:
        return None
    return (x, y, w, h)


def _focus_band_crop(scene: TimelineScene) -> str:
    """按 ``focus_hint`` 取景带生成 ``crop`` 滤镜（Patch v2.6-5）。

    只有 ``focus_band=True`` 的场景才裁切；其余场景保持「原图完整居中未裁切」，
    这是实机验收确认过的构图，不能因为加了对焦就破坏它。
    """
    clamped = _focus_region_clamped(scene)
    if clamped is None:
        return ""
    x, y, w, h = clamped
    return (
        f"crop=w='iw*{w:.4f}':h='ih*{h:.4f}':x='iw*{x:.4f}':y='ih*{y:.4f}'"
    )


# --------------------------------------------------------------------------
# Patch v4.28：平移运镜（上下扫 / 左右横扫）——2x 超采样 + 滑动 crop
# --------------------------------------------------------------------------
def _even(value: float) -> int:
    """把缩放尺寸对齐到偶数（``yuva420p`` 要求宽高均为偶数）。"""
    number = int(round(float(value)))
    if number % 2:
        number += 1
    return max(2, number)


def _layout_geometry(
    width: int,
    height: int,
    *,
    fast_draft: bool = False,
) -> tuple[int, int, int, int, int, int]:
    """按画布尺寸推导版式几何。

    返回 ``(safe_w, safe_h, safe_top, safe_zone_h, ss_w, ss_h)``：

    * ``safe_w`` / ``safe_h``：主画面安全框（前景等比缩放进这个包围盒，不裁内容）；
    * ``safe_top`` / ``safe_zone_h``：安全区上沿与纵向带总高（前景 overlay 的 y）；
    * ``ss_w`` / ``ss_h``：平移运镜的**超采样画布**（滑动取景窗所在画布）。

    **1080×1920 且非草稿**：严格返回现网常量
    ``(1020, 1220, 180, 1260, 2040, 2440)``，保证既有渲染与单测逐字不变。

    **其它尺寸**（含 540×960 草稿）：按 ``ratio = width / DEFAULT_WIDTH``
    等比缩放并对齐到偶数——540×960 得到 ``(510, 610, 90, 630)``。

    **草稿取消 2x 超采样**：``fast_draft=True`` 时 ``ss_w/ss_h`` 直接等于安全框，
    取景窗与输出同尺寸。配合 :func:`_pan_axis_expressions` 里按 ``ss_w / SS_WIDTH``
    等比缩放的 ``speed_cap``，扫镜的**视觉位移比例与 1080p 完全一致**
    （草稿在 510 画布上移动 130px/秒 = 归一化 0.255，1080p 在 2040 画布上
    移动 520px/秒、缩到 1020 输出后同样是 0.255）。
    """
    canvas_w = max(2, int(width or DEFAULT_WIDTH))
    canvas_h = max(2, int(height or DEFAULT_HEIGHT))
    if canvas_w == DEFAULT_WIDTH and canvas_h == DEFAULT_HEIGHT and not fast_draft:
        return (
            SAFE_WIDTH,
            SAFE_BOX_HEIGHT,
            SAFE_TOP,
            SAFE_ZONE_HEIGHT,
            SS_WIDTH,
            SS_HEIGHT,
        )

    ratio = canvas_w / float(DEFAULT_WIDTH)
    safe_w = _even(SAFE_WIDTH * ratio)
    safe_h = _even(SAFE_BOX_HEIGHT * ratio)
    safe_top = max(0, int(round(SAFE_TOP * ratio)))
    safe_zone_h = _even(SAFE_ZONE_HEIGHT * ratio)
    if fast_draft:
        # 草稿不做 2x 超采样：取景窗即输出尺寸。
        return (safe_w, safe_h, safe_top, safe_zone_h, safe_w, safe_h)
    return (safe_w, safe_h, safe_top, safe_zone_h, _even(safe_w * 2), _even(safe_h * 2))


def _effective_source_size(
    scene: TimelineScene,
    source_size: tuple[int, int] | None,
) -> tuple[int, int] | None:
    """返回 ``focus_band`` 裁切后的等效源尺寸。

    ``focus_band=True`` 时前景链会先按 ``focus_region`` 裁切，真正参与运镜的是
    裁切后的画面；运镜比例判定必须基于裁切后的宽高比，否则会把长条取景误判成
    普通竖格（进而走错缩放分支）。

    **Patch v4.28**：取景带必须按 :func:`_focus_region_clamped` 夹逼后再换算，
    否则「越界取景带」会让判定比例与实际裁切结果不一致，
    进而让 ``scale=2040:-2`` 缩出不足 2440 的画面，滑动 crop 直接越界报错。
    换算时向下取整，与 ffmpeg ``crop`` 的取整方向一致（判定偏保守，不会崩）。
    """
    if source_size is None:
        return None
    width = max(1, int(source_size[0]))
    height = max(1, int(source_size[1]))
    clamped = _focus_region_clamped(scene)
    if clamped is not None:
        _, _, region_w, region_h = clamped
        width = max(1, int(width * region_w))
        height = max(1, int(height * region_h))
    return (width, height)


def _pan_plan(
    motion: str,
    source_size: tuple[int, int] | None,
    *,
    safe_w: int = SAFE_WIDTH,
    safe_h: int = SAFE_BOX_HEIGHT,
    ss_w: int = SS_WIDTH,
    ss_h: int = SS_HEIGHT,
) -> tuple[str, str | None, int | None, int | None]:
    """计算平移运镜的「等比缩放 + 透明边补齐」方案。

    返回 ``(scale 片段, pad 片段, 画布宽, 画布高)``；
    画布尺寸为 ``None`` 表示运行期才能确定（此时 crop 用居中表达式自适应）。

    * **长竖格（纵向扫镜）**：按宽 ``ss_w`` 等比缩放，高度远超视窗，可全程匀速扫过；
    * **普通宽图（横向扫镜）**：按高 ``ss_h`` 等比缩放，宽度必然超过 ``ss_w``，
      可横向滑动；超窄横幅额外限制放大倍率（<= 2.2x）并补透明边，防止发糊；
    * **其余画面**：等比适配安全框后额外放大 ``1.16`` 倍，留出滑动余量。

    **所有分支都统一补 ``pad``**（画布至少 ``ss_w×ss_h``）：滑动 crop 要求输入
    不小于取景窗，一旦比例判定与实际画面有偏差（例如运行期才知道尺寸的兜底分支），
    少了这层保护就会直接报 ``Invalid too big or non positive size`` 让整条渲染失败。
    """
    vertical = motion in ("pan_down", "pan_up")
    fit_expr = f"min({ss_w}.0/iw,{ss_h}.0/ih)"
    fit_scale = (
        f"scale=w='trunc({fit_expr}*{PAN_MARGIN}*iw/2)*2'"
        f":h='trunc({fit_expr}*{PAN_MARGIN}*ih/2)*2':flags=lanczos"
    )
    fit_pad = (
        f"pad=w='max({ss_w},iw)':h='max({ss_h},ih)'"
        f":x='(ow-iw)/2':y='(oh-ih)/2':color=black@0.0"
    )

    if source_size is None:
        # 尺寸未知：退回「等比适配 + 1.16x 余量」的表达式方案（任何比例都不压扁）。
        return (fit_scale, fit_pad, None, None)

    src_w = max(1, int(source_size[0]))
    src_h = max(1, int(source_size[1]))
    ratio = src_w / src_h

    if vertical:
        scaled_h = ss_w * src_h / src_w
        if scaled_h > 2 * safe_h * TALL_PAN_SS_MARGIN:
            # 超长竖格：宽度铺满 ss_w，高度等比（必然远超 ss_h），纵向滑动取景。
            return (f"scale={ss_w}:-2:flags=lanczos", fit_pad, ss_w, _even(scaled_h))
        return (fit_scale, fit_pad, None, None)

    if ratio > safe_w / safe_h:
        if ratio > PAN_BANNER_RATIO:
            # 超窄横幅：放大倍率封顶 2.2x，避免过度放大发糊；高度不足时补透明边。
            banner_scale = (
                f"scale=w='trunc(min({ss_h}.0/ih,{PAN_MAX_BANNER_SCALE})*iw/2)*2'"
                f":h='trunc(min({ss_h}.0/ih,{PAN_MAX_BANNER_SCALE})*ih/2)*2'"
                ":flags=lanczos"
            )
            return (banner_scale, fit_pad, None, ss_h)
        # 普通宽图：按高 ss_h 等比放大，宽度必然 > ss_w，可横向滑动。
        return (f"scale=-2:{ss_h}:flags=lanczos", fit_pad, None, ss_h)

    return (fit_scale, fit_pad, None, None)


def _pan_hold_frames(frames: int, fps: int) -> int:
    """返回镜头起止的定格帧数（起手、收尾各一段静止）。

    定格让运镜有「起步」和「收势」，不再是生硬的匀速滑动；
    上限按总帧数收敛（``(frames - 2) // 6``），短句不会因为定格而完全不动。
    """
    total = max(1, int(frames))
    rate = max(1, int(fps))
    limit = max(0, (total - 2) // 6)
    return max(0, min(int(round(PAN_HOLD_SECONDS * rate)), limit))


def _pan_axis_expressions(
    motion: str,
    frames: int,
    fps: int,
    *,
    pan_start_ratio: float | None,
    pan_end_ratio: float | None,
    focus_centered: bool,
    canvas_w: int | None,
    canvas_h: int | None,
    ss_w: int = SS_WIDTH,
    ss_h: int = SS_HEIGHT,
) -> tuple[str, str]:
    """生成滑动取景窗的 ``x`` / ``y`` 位置表达式（Patch v4.30）。

    三条约束同时成立：

    1. **速度封顶**：本段行程 ``travel`` 不超过 ``舒适速度上限 × 有效运动时长``，
       再长的长图也只扫到「看得清」的速度，绝不为了一次扫完而硬加速；
    2. **起止定格**：运动只发生在中间的 ``active_frames`` 内，
       起手与收尾各留 ``hold_frames`` 静止；
    3. **Smoothstep 缓动**：位置按 ``p*p*(3-2*p)`` 过渡，速度先增后减。

    ``pan_start_ratio`` / ``pan_end_ratio`` 是接力扫镜区间（0~1 的相对行程），
    由 Stage 6 按「同格连续场景」的时长比例切分：给定后镜头从区间起点出发，
    只走区间内的行程（同样受速度封顶约束），从而与上一句首尾相接、不再割裂。

    **所有取值都被夹在合法区间内**：位置始终落在 ``[0, 全行程]``，
    因此 ``crop`` 的 ``x`` / ``y`` 绝不会越界（越界会让整条渲染直接失败）。
    """
    vertical = motion in ("pan_down", "pan_up")
    direction = 1 if motion in ("pan_down", "pan_right") else -1
    full = f"(ih-{ss_h})" if vertical else f"(iw-{ss_w})"
    speed_cap = PAN_MAX_SPEED_Y_SS if vertical else PAN_MAX_SPEED_X_SS
    # Patch v4.52：超采样画布变小（草稿取消 2x 超采样）→ 舒适速度同步等比缩放，
    # 保证扫镜的视觉位移比例与 1080p 完全一致。
    speed_cap *= max(0.0, float(ss_w) / float(SS_WIDTH))

    hold = _pan_hold_frames(frames, fps)
    active_frames = max(1, int(frames) - 2 * hold)
    active_span = max(1, active_frames - 1)
    active_sec = active_frames / max(1, int(fps))
    max_travel = speed_cap * active_sec
    eased = _smoothstep_expr(f"clip((n-{hold})/{active_span}.0,0,1)")

    start_ratio = pan_start_ratio
    end_ratio = pan_end_ratio
    has_ratio = (
        start_ratio is not None
        and end_ratio is not None
        and float(end_ratio) > float(start_ratio) + 1e-6
    )
    if has_ratio:
        low = min(float(start_ratio), float(end_ratio))
        high = max(float(start_ratio), float(end_ratio))
        # 接力区间：只走自己那一段行程，且不超过舒适速度上限。
        travel = f"min(({high:.6f}-{low:.6f})*{full},{max_travel:.4f})"
        base = f"{low:.6f}*{full}" if direction > 0 else f"{high:.6f}*{full}"
    else:
        travel = f"min({full},{max_travel:.4f})"
        if focus_centered:
            # 有取景带时优先围绕焦点范围居中，避免一头撞到底或停在边角。
            base = (
                f"({full}-{travel})/2"
                if direction > 0
                else f"{full}-({full}-{travel})/2"
            )
        else:
            base = "0" if direction > 0 else full

    axis_expr = f"{base}{'+' if direction > 0 else '-'}{travel}*{eased}"
    if vertical:
        x_expr = "0" if canvas_w == ss_w else f"(iw-{ss_w})/2"
        return (x_expr, axis_expr)
    x_expr = axis_expr
    y_expr = "0" if canvas_h == ss_h else f"(ih-{ss_h})/2"
    return (x_expr, y_expr)


def _pan_filter_chain(
    fg_label: str,
    motion: str,
    frames: int,
    fps: int,
    *,
    out_label: str,
    source_size: tuple[int, int] | None,
    pan_start_ratio: float | None = None,
    pan_end_ratio: float | None = None,
    focus_centered: bool = False,
    safe_w: int = SAFE_WIDTH,
    safe_h: int = SAFE_BOX_HEIGHT,
    ss_w: int = SS_WIDTH,
    ss_h: int = SS_HEIGHT,
) -> str:
    """生成平移运镜（上下扫 / 左右横扫）的前景滤镜链（Patch v4.28 / v4.30）。

    **为什么不再用 zoompan**：``zoompan`` 会把输入帧直接缩放到输出尺寸
    （``s=1020x1220``），超长竖格因此被**压扁**成 1020×1220；同时 ``x/y``
    用的是输入坐标（``ih`` 远大于输出高），越界后被**夹死**在 0，镜头几乎不动。

    **新链路（零压缩 + 2x 超采样）**::

        等比缩放 + setsar=1 → format=yuva420p → 单帧 loop 展开 → trim/setpts
        → crop=2040×2440 滑动取景 → scale=1020:1220:flags=lanczos,setsar=1

    滑动窗口在 2040×2440 的 2x 超采样画布上移动，最后一次性缩回安全框，
    因此画面既不会被压扁，滑动过程也不会出现锯齿抖动。

    ``pan_down`` 取样点自顶向下移动，``pan_up`` 自底向上；``pan_right`` 自左向右，
    ``pan_left`` 自右向左。

    **Patch v4.30**：位置表达式改由 :func:`_pan_axis_expressions` 生成——
    速度封顶 + 起止定格 + Smoothstep 缓动；``pan_start_ratio`` /
    ``pan_end_ratio`` 用于接力扫镜（同格连续多句首尾相接）。
    """
    scale, pad, canvas_w, canvas_h = _pan_plan(
        motion,
        source_size,
        safe_w=safe_w,
        safe_h=safe_h,
        ss_w=ss_w,
        ss_h=ss_h,
    )
    x_expr, y_expr = _pan_axis_expressions(
        motion,
        frames,
        fps,
        pan_start_ratio=pan_start_ratio,
        pan_end_ratio=pan_end_ratio,
        focus_centered=focus_centered,
        canvas_w=canvas_w,
        canvas_h=canvas_h,
        ss_w=ss_w,
        ss_h=ss_h,
    )

    parts: list[str] = [
        "trim=end_frame=1",
        "setpts=PTS-STARTPTS",
        scale,
        "setsar=1",
        "format=yuva420p",
    ]
    if pad:
        parts.append(pad)
    parts += [
        "loop=loop=-1:size=1:start=0",
        f"trim=end_frame={frames}",
        f"setpts=N/({fps}*TB)",
        f"crop=w={ss_w}:h={ss_h}:x='{x_expr}':y='{y_expr}'",
        f"scale={safe_w}:{safe_h}:flags=lanczos",
        "setsar=1",
        f"fps={fps}",
    ]
    return f"[{fg_label}]{','.join(parts)}[{out_label}]"


def build_scene_filter(
    scene: TimelineScene,
    timeline: RenderTimeline,
    *,
    work_dir: Path,
    fps: int = DEFAULT_FPS,
    background_blur: int = 40,
    background_darken: float = 0.55,
    background_index: int | None = None,
    foreground_index: int | None = None,
    source_size: tuple[int, int] | None = None,
    fast_draft: bool = False,
    out_width: int | None = None,
    out_height: int | None = None,
) -> str:
    """生成单个场景的 ``filter_complex`` 片段。

    片段结构（三条链，Patch v3.0-8 抖音安全分区版式）：

    1. **背景链**：``scale=…:force_original_aspect_ratio=increase`` 放大裁切铺满
       1080×1920，再 ``boxblur=30:4`` 模糊 + ``eq=brightness=-0.38:saturation=0.75``
       暗化降饱和——这一层只负责氛围，不承载信息；
    2. **前景链（主画面安全区）**：等比缩放进 ``1020×1220`` 安全框（**不裁内容**），
       ``format=yuva420p`` + ``pad=…:color=black@0.0`` 补透明边到安全框大小；
       缩放类运镜用 ``zoompan`` 完成，平移类运镜（Patch v4.28）改用
       「2x 超采样 + 滑动 crop」，运镜严格在安全框内完成，输出尺寸即 1020×1220；
    3. **合成链**：``overlay=x=(W-w)/2:y=180+(1260-h)/2`` 把前景叠到背景的
       居中偏上安全区，下沿最高只到 y=1420，**绝不越过 y=1440**。

    **``background_index`` 给了就用预渲染背景**：背景是静态图，模糊只需算一次；
    放在帧循环里逐帧重算 1080×1920 的高斯模糊，是长话渲染慢到超时的主因
    （实测 74 场景 / 296 秒成片只有 0.065x，900s 只渲出 58 秒内容）。
    传 ``None`` 则走旧的 split 路径（滤镜图内直接模糊），仅供单测与对照使用。

    **为什么前景先 trim 成单帧再喂 zoompan**：``zoompan`` 的 ``zoom`` 变量在**每个输入帧**
    开始时重置为 1.0，直接对循环图片流用 ``d=1`` 等于没有运镜；先 ``trim=end_frame=1``
    取一张静帧，再让 ``zoompan`` 用 ``d=<帧数>`` 把它展开成整段动画，zoom 才会逐帧累加。

    ``work_dir`` 是中间产物目录（``render_timeline`` 把人声轨等临时文件写在这里）；
    本函数把模糊与运镜全部放在 filtergraph 内完成，不需要额外磁盘文件，
    保留该参数是为了让调用方传入统一的工作目录、保持接口形状一致。

    ``background_blur`` / ``background_darken`` 自 Patch v3.0-8 起仅为接口兼容保留：
    背景滤镜规格已由规范固定为 ``boxblur=30:4`` 与 ``eq=brightness=-0.38:saturation=0.75``，
    不再受这两个参数驱动。

    ``source_size`` 为源分镜 ``(宽, 高)`` 像素尺寸。Patch v4.28 起，四个平移运镜
    （``pan_down`` / ``pan_up`` / ``pan_left`` / ``pan_right``）统一走
    :func:`_pan_filter_chain`：**等比缩放 + 2x 超采样（2040×2440）滑动 crop →
    缩回 1020×1220**，画面零压缩、滑动无抖动；``source_size`` 缺失时退回
    「等比适配安全框 + 1.16x 余量」的表达式方案，离线单测不传也能工作。
    """
    width = int(out_width or getattr(timeline, "width", DEFAULT_WIDTH) or DEFAULT_WIDTH)
    height = int(out_height or getattr(timeline, "height", DEFAULT_HEIGHT) or DEFAULT_HEIGHT)
    fps = int(fps or getattr(timeline, "fps", DEFAULT_FPS) or DEFAULT_FPS)
    # Patch v4.52：版式几何按实际输出画布推导（草稿 540×960 自动缩到 510×610）。
    safe_w, safe_h, safe_top, safe_zone_h, ss_w, ss_h = _layout_geometry(
        width,
        height,
        fast_draft=fast_draft,
    )
    index = int(scene.scene_index)
    frames = max(1, int(round(float(scene.duration_ms) / 1000.0 * fps)))
    motion = _motion_of(scene)

    chains: list[str] = []
    if background_index is None:
        # 旧路径：从前景 split 出背景，模糊在帧循环里逐帧计算。
        chains.append(f"[{index}:v]split=2[b{index}src][f{index}src]")
        chains.append(
            f"[b{index}src]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},{BACKGROUND_BLUR_FILTER},{BACKGROUND_EQ_FILTER}[b{index}]"
        )
        fg_label = f"f{index}src"
    else:
        # 新路径：背景是预渲染好的静态图（模糊只算一次），这里只做格式对齐。
        chains.append(f"[{int(background_index)}:v]format=yuva420p[b{index}]")
        fg_label = f"{int(foreground_index if foreground_index is not None else index)}:v"

    # Patch v2.6-5：focus_hint 为 top/bottom/center 时，镜头偏移到对应取景带。
    # 只在 ``focus_band=True`` 时裁切——默认仍保证「原图完整居中不裁切」。
    crop = _focus_band_crop(scene)
    if crop:
        chains.append(f"[{fg_label}]{crop}[c{index}]")
        fg_label = f"c{index}"

    # Patch v4.28：平移运镜（上下扫 / 左右横扫）统一走「2x 超采样 + 滑动 crop」链路。
    #
    # 旧链路用 ``zoompan=z='1.0':x=0:y='(ih-1220)*on/span':s=1020x1220``，
    # zoompan 会把整张长图直接缩放压扁到 1020×1220，且 y 取样坐标越界后被夹死，
    # 结果是「画面被压扁 + 镜头几乎不动」。新链路等比缩放后用 crop 滑动取景，
    # 画面零压缩，滑动过程也没有抖动。
    #
    # Patch v4.30：滑动位置改为「速度封顶 + 起止定格 + Smoothstep 缓动」，
    # 并支持接力扫镜区间（pan_start_ratio / pan_end_ratio）。
    if motion in ("pan_down", "pan_up", "pan_left", "pan_right"):
        chains.append(
            _pan_filter_chain(
                fg_label,
                motion,
                frames,
                fps,
                out_label=f"f{index}",
                source_size=_effective_source_size(scene, source_size),
                # Patch v4.30：接力扫镜区间（Stage 6 按同格连续场景时长切分）。
                pan_start_ratio=getattr(scene, "pan_start_ratio", None),
                pan_end_ratio=getattr(scene, "pan_end_ratio", None),
                # 有取景带时，围绕焦点范围居中扫，而不是一头撞到边角。
                focus_centered=bool(crop),
                safe_w=safe_w,
                safe_h=safe_h,
                ss_w=ss_w,
                ss_h=ss_h,
            )
        )
    elif motion == "static":
        # static 不加 zoompan：直接用输入的每一帧，保证长度与场景时长一致。
        chains.append(
            f"[{fg_label}]scale={safe_w}:{safe_h}:force_original_aspect_ratio=decrease,setsar=1,"
            f"format=yuva420p,pad={safe_w}:{safe_h}:(ow-iw)/2:(oh-ih)/2:color=black@0.0[f{index}]"
        )
    else:
        zoom, pan_x, pan_y = _motion_expressions(motion, frames)
        chains.append(
            f"[{fg_label}]trim=end_frame=1,setpts=PTS-STARTPTS,"
            f"scale={safe_w}:{safe_h}:force_original_aspect_ratio=decrease,setsar=1,"
            f"format=yuva420p,pad={safe_w}:{safe_h}:(ow-iw)/2:(oh-ih)/2:color=black@0.0,"
            f"zoompan=z='{zoom}':x='{pan_x}':y='{pan_y}':d={frames}:s={safe_w}x{safe_h}:fps={fps}[f{index}]"
        )

    # Patch v3.0-8：前景固定 1020×1220，在 y=180~1440 安全带内居中（h=1220 时 y=200、下沿 1420）。
    chains.append(
        f"[b{index}][f{index}]overlay=x=(W-w)/2:y={safe_top}+({safe_zone_h}-h)/2[s{index}]"
    )
    return ";".join(chains)


# --------------------------------------------------------------------------
# 音频混合
# --------------------------------------------------------------------------
def _mix_labels(labels: Sequence[str], *, prefix: str) -> tuple[str, list[str]]:
    """把多个音频 label 混合成一个 label，返回 ``(结果 label, 追加的滤镜链)``。

    **为什么要分组**：``amix`` 的输入 pad 数量有上限，
    一次混合几十路音频会直接报错；这里先组内混合、再混合组结果，
    任意数量的输入都能拼成一条轨。
    """
    if not labels:
        raise RenderError("没有可混合的音频输入")
    if len(labels) == 1:
        return labels[0], []

    chains: list[str] = []
    current = list(labels)
    level = 0
    while len(current) > _MIX_GROUP_SIZE:
        groups: list[str] = []
        for start in range(0, len(current), _MIX_GROUP_SIZE):
            chunk = current[start : start + _MIX_GROUP_SIZE]
            out = f"{prefix}g{level}_{start}"
            chains.append(
                "[" + "][".join(chunk) + f"]amix=inputs={len(chunk)}:duration=longest:normalize=0[{out}]"
            )
            groups.append(out)
        current = groups
        level += 1

    out = f"{prefix}mix"
    chains.append(
        "[" + "][".join(current) + f"]amix=inputs={len(current)}:duration=longest:normalize=0[{out}]"
    )
    return out, chains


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


def _build_video_encode_args(
    encoder: str,
    *,
    video_preset: str,
    video_bitrate: str | None,
    video_maxrate: str | None,
    video_bufsize: str | None,
    video_crf: int | None,
    fast_draft: bool = False,
) -> list[str]:
    """按编码器拼装视频编码参数。

    * ``libx264``（以及任何未知编码器）：**完全沿用历史参数**——
      ``-c:v libx264 -pix_fmt yuv420p -preset {video_preset}``，有码率时追加
      ``-b:v/-minrate/-maxrate/-bufsize/-x264-params aq-mode=3``，没码率才回落
      ``-crf``。
    * ``h264_videotoolbox``：``-c:v h264_videotoolbox -pix_fmt yuv420p
      -profile:v high -allow_sw 1``；有码率时追加 ``-b:v/-maxrate/-bufsize``，
      没码率用 ``-q:v 65``。**严禁**传 ``-preset`` / ``-x264-params`` / ``-crf``
      （前两个 x264 专属，``-crf`` 会让 VideoToolbox 直接报错）。
    * ``h264_nvenc``：``-c:v h264_nvenc -pix_fmt yuv420p -preset p4 -rc vbr
      -cq 19``（``-preset p4`` 是 NVENC 自己的档位，与 x264 的 preset 无关），
      有码率时追加 ``-b:v/-maxrate/-bufsize``。

    **Patch v4.52（草稿档）**：``fast_draft=True`` 时 libx264 分支**去掉**
    ``-x264-params aq-mode=3``（自适应量化在 ultrafast 下纯属浪费时间）。
    """
    name = str(encoder or _ENCODER_FALLBACK).strip() or _ENCODER_FALLBACK

    if name == "h264_videotoolbox":
        args = [
            "-c:v", "h264_videotoolbox",
            "-pix_fmt", "yuv420p",
            "-profile:v", "high",
            "-allow_sw", "1",
        ]
        if video_bitrate:
            args += [
                "-b:v", video_bitrate,
                "-maxrate", video_maxrate or video_bitrate,
                "-bufsize", video_bufsize or video_bitrate,
            ]
        else:
            args += ["-q:v", "65"]
        return args

    if name == "h264_nvenc":
        args = [
            "-c:v", "h264_nvenc",
            "-pix_fmt", "yuv420p",
            "-preset", "p4",
            "-rc", "vbr",
            "-cq", "19",
        ]
        if video_bitrate:
            args += [
                "-b:v", video_bitrate,
                "-maxrate", video_maxrate or video_bitrate,
                "-bufsize", video_bufsize or video_bitrate,
            ]
        return args

    # libx264 + 未知编码器：未知编码器按 libx264 处理（宁可慢也不出片）。
    args = [
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", video_preset,
    ]
    if video_bitrate:
        args += ["-b:v", video_bitrate]
        if not fast_draft:
            # Patch v4.52：草稿档码率低（900k），再带 ``-minrate 2500k`` 会自相矛盾，
            # 因此草稿只给目标码率 + 峰值码率 + 缓冲区，不给最小码率。
            args += ["-minrate", _VIDEO_MINRATE]
        args += [
            "-maxrate", video_maxrate or video_bitrate,
            "-bufsize", video_bufsize or video_bitrate,
        ]
        if not fast_draft:
            # 草稿档跳过自适应量化（ultrafast 下纯属浪费时间）。
            args += ["-x264-params", "aq-mode=3"]
    else:
        args += ["-crf", str(video_crf if video_crf is not None else 17)]
    return args


# --------------------------------------------------------------------------
# Patch v4.51：分段级内容寻址缓存（seg_hash / 落盘 / 淘汰）
# --------------------------------------------------------------------------
def _sha256_file(path: str | Path) -> str:
    """文件内容的 SHA-256（十六进制）。

    读不到文件时返回 ``"-"``：调用方已经校验过素材存在，这里再抛异常只会
    把「素材缺失」变成更难懂的编码错误。
    """
    target = Path(path)
    try:
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return "-"


def _compute_segment_hash(
    *,
    width: int,
    height: int,
    fps: int,
    background_blur: int,
    background_darken: float,
    video_encoder: str,
    video_preset: str,
    video_crf: int | None,
    video_bitrate: str | None,
    video_maxrate: str | None,
    video_bufsize: str | None,
    scenes: Sequence[TimelineScene],
    scene_images: Sequence[Path],
    seg_begin_ms: int,
    subtitles: Sequence[tuple[SubtitleLine, Path, int, int]],
    subtitle_shift_ms: int,
    cover_png: Path | None,
    cover_duration_ms: int,
    cover_fade_in_ms: int,
    cover_fade_out_ms: int,
    outro_png: Path | None,
    outro_duration_ms: int,
    outro_fade_in_ms: int,
    outro_fade_out_ms: int,
    quality: str = "final",
    fast_draft: bool = False,
) -> str:
    """算分段缓存键（内容寻址）。

    **覆盖清单**（任何一项变了，画面就可能变，必须进哈希）：

    1. 画幅与帧率：``width`` / ``height`` / ``fps``；
    2. 背景相关参数：``background_blur`` / ``background_darken``；
    3. 编码器与码率参数：``video_encoder`` / ``video_preset`` / ``video_crf`` /
       ``video_bitrate`` / ``video_maxrate`` / ``video_bufsize``；
    4. 段内每个场景：图片文件内容 SHA-256、``duration_ms``、运镜 ``motion``、
       ``focus_region``、``focus_band``、``pan_start_ratio`` / ``pan_end_ratio``、
       相对起点 ``start_ms - seg_begin_ms``；
    5. 段内每条字幕：相对起止 ``(start_ms - seg_begin_ms, end_ms - seg_begin_ms)``、
       overlay 位置 ``(x, y)``、字幕 PNG 内容 SHA-256；
    6. 字幕整体位移 ``subtitle_shift_ms``（片头时长）；
    7. 首段封页 / 末段片包：PNG 内容 SHA-256 + 时长 + 淡入淡出参数。

    段内相对时间用 ``seg_begin_ms`` 作基准，所以分段切分点变了哈希也会变。
    """
    parts: list[str] = [f"v={_SEG_HASH_VERSION}"]
    # Patch v4.52：画质档位进哈希——草稿分段缓存与正式高清分段缓存互不污染。
    parts.append(f"quality={str(quality or 'final')}|draft={int(bool(fast_draft))}")
    parts.append(f"canvas={int(width)}x{int(height)}@{int(fps)}")
    parts.append(f"bg={int(background_blur)}/{float(background_darken)}")
    parts.append(
        "enc={}|preset={}|crf={}|br={}|max={}|buf={}".format(
            video_encoder,
            video_preset,
            video_crf,
            video_bitrate,
            video_maxrate,
            video_bufsize,
        )
    )
    for scene, image in zip(scenes, scene_images):
        parts.append(
            "scene|{}|{}|{}|{}|{}|{}|{}|{}|{}".format(
                int(scene.scene_index),
                _sha256_file(image),
                int(scene.duration_ms),
                _motion_of(scene),
                repr(getattr(scene, "focus_region", None)),
                bool(getattr(scene, "focus_band", False)),
                repr(getattr(scene, "pan_start_ratio", None)),
                repr(getattr(scene, "pan_end_ratio", None)),
                int(scene.start_ms) - int(seg_begin_ms),
            )
        )
    for line, png, offset_x, offset_y in subtitles:
        parts.append(
            "sub|{}|{}|{}|{}|{}|{}".format(
                int(line.index),
                int(line.start_ms) - int(seg_begin_ms),
                int(line.end_ms) - int(seg_begin_ms),
                int(offset_x),
                int(offset_y),
                _sha256_file(png),
            )
        )
    parts.append(f"shift={int(subtitle_shift_ms)}")
    parts.append(
        "cover|{}|{}|{}|{}".format(
            _sha256_file(cover_png) if cover_png is not None else "-",
            int(cover_duration_ms),
            int(cover_fade_in_ms),
            int(cover_fade_out_ms),
        )
    )
    parts.append(
        "outro|{}|{}|{}|{}".format(
            _sha256_file(outro_png) if outro_png is not None else "-",
            int(outro_duration_ms),
            int(outro_fade_in_ms),
            int(outro_fade_out_ms),
        )
    )
    return hashlib.sha256(";".join(parts).encode("utf-8")).hexdigest()


def _segment_cache_dir(out_path: Path) -> Path:
    """分段缓存目录：``<成片所在目录>/_seg_cache``（在 ``_work`` 之外，不会被清）。"""
    return Path(out_path).parent / _SEG_CACHE_DIR_NAME


def _prune_segment_cache(
    cache_dir: Path,
    *,
    limit: int = _SEG_CACHE_MAX_FILES,
    keep: Sequence[Path] = (),
) -> list[Path]:
    """按最近访问时间淘汰分段缓存，返回被删掉的文件。

    排序键用 **atime**（访问时间）：命中缓存时 :func:`os.utime` 会刷新它，
    所以「最近真正用过的分段」会被留在最后。``keep`` 里的文件本轮正在用，
    永不淘汰。
    """
    directory = Path(cache_dir)
    if not directory.is_dir():
        return []
    protected = {Path(path).resolve() for path in keep}
    files = [
        path
        for path in directory.glob(f"{_SEG_CACHE_PREFIX}*.mp4")
        if path.is_file()
    ]
    if len(files) <= int(limit):
        return []
    files.sort(key=lambda path: path.stat().st_atime)
    excess = len(files) - int(limit)
    removed: list[Path] = []
    for path in files:
        if excess <= 0:
            break
        try:
            if path.resolve() in protected:
                continue
            path.unlink()
        except OSError:
            continue
        removed.append(path)
        excess -= 1
    return removed


def resolve_audio_asset(
    directory: str | Path,
    name: str,
    *,
    suffixes: Sequence[str] = ASSET_SUFFIX_PRIORITY,
) -> Path | None:
    """在目录里按优先级找同名素材，返回命中的文件；找不到返回 ``None``。

    **为什么按后缀优先级找**：同名素材可能同时存在 ``.mp3`` 与 ``.wav``，
    优先用压缩率高的格式（``.mp3`` > ``.m4a`` > ``.wav`` > ``.ogg``），
    渲染时下载/解码开销更小。
    """
    stem = Path(str(name)).stem
    if not stem:
        return None
    root = Path(directory).expanduser()
    for suffix in suffixes:
        candidate = root / f"{stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def resolve_default_bgm(
    config: AppConfig | None = None,
    *,
    assets_dir: str | Path | None = None,
) -> Path | None:
    """按 ``render.default_bgm`` 找默认氛围音乐；找不到返回 ``None``。

    找不到同名素材时回退到 ``bgm/`` 目录里的第一个音频文件——
    这样「装了素材但没配名字」也能出片。

    ``render.auto_bgm`` 为 ``False`` 时**不启用**默认音乐（返回 ``None``）：
    用户显式关掉自动配乐时，不能偷偷铺一层氛围垫底。
    """
    settings = config or AppConfig()
    if not settings.render.auto_bgm:
        return None
    root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    bgm_dir = root / BGM_DIR_NAME
    if not bgm_dir.is_dir():
        return None
    hit = resolve_audio_asset(bgm_dir, settings.render.default_bgm)
    if hit is not None:
        return hit
    for suffix in ASSET_SUFFIX_PRIORITY:
        for candidate in sorted(bgm_dir.glob(f"*{suffix}")):
            if candidate.is_file():
                return candidate
    return None


def resolve_sfx_asset(
    sfx_key: str,
    *,
    assets_dir: str | Path | None = None,
) -> Path | None:
    """按音效键找素材文件（``sfx/<key>.<ext>``）；找不到返回 ``None``。

    Patch v4.38：盘面暂时没有该 key 的真实素材时，按
    :data:`core.normalize.SFX_CUE_CATALOG` 里的 ``fallback_key`` **回源复用**
    通用音效（例如 ``slap`` 缺失 → 用 ``door_slam``；``punch`` 缺失 → 用
    ``crash``；``door_open`` 缺失 → 用 ``whoosh``）。

    Patch v4.43：兜底关系改查**动态生效曲库**，用户在全局音效资源库里给
    自定义音效配的兜底同样生效；自定义音效的素材文件就是
    ``sfx/<key>.<ext>``，按名字找的那一步天然支持。

    规则：

    * ``custom/<sfx_key>.*``（用户上传）有真实文件就**优先命中**；
    * 否则 ``<sfx_key>.*``（仓库默认 / 采编素材）命中；
    * 没有就按 catalog 的 ``fallback_key`` 回源，回源同样先找真实文件；
    * 回源链最多两级（``fallback`` 的 fallback 不再追），且不会成环；
    * 两者都没有 → 返回 ``None``（成片里这一条音效就没有，不静默换别的）。
    """
    root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    sfx_dir = root / SFX_DIR_NAME
    # Patch v4.43：用户上传的音频优先（可在资源库里替换内置音效的素材）。
    custom = resolve_audio_asset(sfx_dir / SFX_CUSTOM_AUDIO_DIRNAME, sfx_key)
    if custom is not None:
        return custom

    direct = resolve_audio_asset(sfx_dir, sfx_key)
    if direct is not None:
        return direct

    fallback = sfx_fallback_key(sfx_key, assets_dir=root)
    if not fallback:
        return None
    return resolve_audio_asset(sfx_dir / SFX_CUSTOM_AUDIO_DIRNAME, fallback) or (
        resolve_audio_asset(sfx_dir, fallback)
    )


# --------------------------------------------------------------------------
# Patch v4.7：按幕 BGM（曲库扫描 / 单幕解析 / 时间轴分幕 / 多轨平滑混音）
# --------------------------------------------------------------------------
#: 多幕 BGM 交叉淡化的默认重叠时长与静音侧的自身淡变上限（毫秒）。
DEFAULT_BGM_CROSSFADE_MS = 1400
_BGM_SILENT_FADE_MS = 700


def list_bgm_library(
    series_dir: str | Path | None,
    assets_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """扫描作品级与全局两个 BGM 曲库，返回曲目元数据列表。

    作品级目录 ``<series_dir>/assets/bgm`` 标记 ``scope="series"``，
    全局目录 ``<assets_dir>/bgm``（缺省取 :func:`assets_root`）标记
    ``scope="global"``；作品级排在前面，同名时前端可据此优先展示。
    只收 :data:`ASSET_SUFFIX_PRIORITY` 里的音频后缀。
    """
    tracks: list[dict[str, Any]] = []

    def _scan(root: Path, scope: str) -> None:
        if not root.is_dir():
            return
        for path in sorted(root.iterdir()):
            if not path.is_file() or path.suffix.lower() not in ASSET_SUFFIX_PRIORITY:
                continue
            tracks.append(
                {
                    "filename": path.name,
                    "scope": scope,
                    "path": path,
                    "size_bytes": path.stat().st_size,
                }
            )

    if series_dir is not None:
        _scan(Path(series_dir) / ASSETS_DIR_NAME / BGM_DIR_NAME, "series")
    global_root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    _scan(global_root / BGM_DIR_NAME, "global")
    return tracks


def resolve_scene_bgm_path(
    scene: StoryboardScene,
    *,
    series_dir: Path,
    series_config: SeriesConfig,
    settings: AppConfig,
    assets_dir: str | Path | None = None,
) -> tuple[Path | None, float]:
    """解析单幕 BGM 的实际文件与增益，返回 ``(path | None, gain_db)``。

    决策顺序：

    1. ``scene.bgm`` 为 ``none``/``silent`` → 本幕显式静音 ``(None, gain)``；
    2. ``scene.bgm`` 是具体文件名 → 作品曲库优先、全局曲库兜底，再按裸路径；
    3. ``scene.bgm`` 为空（自动）→ 先按 ``bgm_mood`` 同名命中（如
       ``sad_piano.mp3``），否则回退作品级配置与全局默认 BGM。

    增益优先取幕级 ``bgm_gain_db``，缺省用渲染配置 ``render.bgm_gain_db``。
    """
    gain = (
        float(scene.bgm_gain_db)
        if scene.bgm_gain_db is not None
        else float(settings.render.bgm_gain_db)
    )
    series_bgm_dir = series_dir / ASSETS_DIR_NAME / BGM_DIR_NAME
    global_root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    global_bgm_dir = global_root / BGM_DIR_NAME
    choice = (scene.bgm or "").strip()

    if choice.lower() in {"none", "silent"}:
        return None, gain

    if choice:
        hit = resolve_audio_asset(series_bgm_dir, choice)
        if hit is None:
            hit = resolve_audio_asset(global_bgm_dir, choice)
        if hit is None:
            candidate = Path(choice)
            hit = candidate if candidate.is_absolute() else series_dir / candidate
            if not hit.is_file():
                print(f"[s7] 警告：幕 {scene.scene_id} 指定的 BGM {choice!r} 不存在，回退自动配乐")
                hit = None
        if hit is not None:
            return hit, gain

    # 自动模式：先按情绪档同名命中（作品级优先，再全局）。
    mood = (scene.bgm_mood or "").strip()
    if mood:
        hit = resolve_audio_asset(series_bgm_dir, mood)
        if hit is None:
            hit = resolve_audio_asset(global_bgm_dir, mood)
        if hit is not None:
            return hit, gain

    configured = (series_config.bgm or "").strip() if series_config else ""
    if configured:
        candidate = Path(configured)
        hit = candidate if candidate.is_absolute() else series_dir / candidate
        if hit.is_file():
            return hit, gain
    default_hit = resolve_default_bgm(settings, assets_dir=assets_dir)
    return default_hit, gain


@dataclass(frozen=True, slots=True)
class BgmSpan:
    """正文时间轴上的一段 BGM（毫秒，相对正文 0 点；允许负起点覆盖封页）。"""

    start_ms: int
    end_ms: int
    bgm_path: Path | None
    gain_db: float


def load_beat_scene_map(episode_dir: Path) -> dict[str, str]:
    """读出「解说句 → 镜头组（幕）」映射（Patch v4.13）。

    幕编排与分句画面解耦后，同一格漫画可以被多句解说复用，BGM 归属幕必须
    以剧本显式记录的 ``scene_id`` 为准，否则改一下 ``target_panel_ids``
    就会让整幕的 BGM 串到隔壁去。读不到剧本时返回空表（上层回退按分镜归属）。
    """
    script_path = Path(episode_dir) / "04_script" / "script.json"
    if not script_path.is_file():
        return {}
    try:
        payload = json.loads(script_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    mapping: dict[str, str] = {}
    for beat in payload.get("beats") or []:
        if not isinstance(beat, dict):
            continue
        beat_id = str(beat.get("beat_id") or "").strip()
        scene_id = str(beat.get("scene_id") or "").strip()
        if beat_id and scene_id:
            mapping[beat_id] = scene_id
    return mapping


def build_scene_bgm_spans(
    storyboard: EpisodeStoryboard,
    timeline: RenderTimeline,
    *,
    series_dir: Path,
    series_config: SeriesConfig,
    settings: AppConfig,
    assets_dir: str | Path | None = None,
    cover_duration_ms: int = 0,
    outro_duration_ms: int = 0,
    beat_scene_map: dict[str, str] | None = None,
) -> list[BgmSpan]:
    """按启用幕把正文 ``[0, total_duration_ms]`` 连续切成若干 :class:`BgmSpan`。

    * ``timeline.scenes`` 的归属幕按 **beat → scene_id** 优先判定
      （Patch v4.13：幕与分句画面已解耦，同一分镜可被多句复用），
      没有 ``scene_id`` 时才回退到按 ``panel_id`` 命中幕；
    * 时间格对不上任何启用幕时归入相邻前幕（开头悬空归第一幕），保证区间无空洞；
    * 相邻幕若解析出同一文件且增益（保留 1 位小数）相同，自动合并；
    * 首段向前含封页时长（负起点）、末段向后含结尾时长，由混音环节夹取。
    """
    active_scenes = [
        scene
        for scene in storyboard.scenes
        if scene.enabled and scene.panel_ids
    ]
    if not active_scenes:
        return []

    panel_owner: dict[str, StoryboardScene] = {}
    for scene in active_scenes:
        for panel_id in scene.panel_ids:
            panel_owner.setdefault(panel_id, scene)

    scene_owner: dict[str, StoryboardScene] = {
        scene.scene_id: scene for scene in active_scenes
    }
    # Patch v4.13：解说句 → 幕（只保留真实存在的幕）。
    beat_owner: dict[str, StoryboardScene] = {}
    for beat_id, scene_id in (beat_scene_map or {}).items():
        scene = scene_owner.get(scene_id)
        if scene is not None:
            beat_owner[beat_id] = scene

    resolved: dict[str, tuple[Path | None, float]] = {
        scene.scene_id: resolve_scene_bgm_path(
            scene,
            series_dir=series_dir,
            series_config=series_config,
            settings=settings,
            assets_dir=assets_dir,
        )
        for scene in active_scenes
    }

    total_ms = max(0, int(timeline.total_duration_ms or 0))
    if total_ms <= 0:
        return []

    # 1) 时间格按出现顺序归组到 owner（None = 没对上任何启用幕）。
    raw: list[tuple[int, int, StoryboardScene | None]] = []
    for tl_scene in sorted(timeline.scenes or [], key=lambda item: int(item.start_ms)):
        owner = beat_owner.get(tl_scene.beat_id) or panel_owner.get(tl_scene.panel_id)
        start = max(0, int(tl_scene.start_ms))
        end = min(total_ms, int(tl_scene.end_ms))
        if end <= start:
            continue
        if raw and raw[-1][2] is owner:
            prev_start, _prev_end, prev_owner = raw[-1]
            raw[-1] = (prev_start, end, prev_owner)
        else:
            raw.append((start, end, owner))
    if not raw:
        return []

    # 2) 悬空段归并：开头的 None 归第一幕，其余 None 归前一幕。
    first_owner = next((owner for _, _, owner in raw if owner is not None), None)
    if first_owner is None:
        return []
    last_owner: StoryboardScene | None = None
    filled: list[tuple[int, int, StoryboardScene]] = []
    for start, end, owner in raw:
        if owner is None:
            owner = last_owner or first_owner
        filled.append((start, end, owner))
        last_owner = owner

    # 3) 用 owner 切换点把时间轴切成连续无空洞区间 [boundary[i], boundary[i+1])。
    boundaries: list[tuple[int, StoryboardScene]] = []
    current: StoryboardScene | None = None
    for start, _end, owner in filled:
        if owner is not current:
            boundaries.append((start, owner))
            current = owner

    spans: list[BgmSpan] = []
    for index, (start, owner) in enumerate(boundaries):
        end = boundaries[index + 1][0] if index + 1 < len(boundaries) else total_ms
        path, gain = resolved[owner.scene_id]
        spans.append(BgmSpan(start, end, path, gain))

    # 4) 相邻同曲同增益合并。
    merged: list[BgmSpan] = []
    for span in spans:
        if (
            merged
            and merged[-1].bgm_path == span.bgm_path
            and round(merged[-1].gain_db, 1) == round(span.gain_db, 1)
        ):
            prev = merged[-1]
            merged[-1] = BgmSpan(prev.start_ms, span.end_ms, prev.bgm_path, prev.gain_db)
        else:
            merged.append(span)

    # 5) 封页/结尾向外扩展。
    cover_ms = max(0, int(cover_duration_ms))
    outro_ms = max(0, int(outro_duration_ms))
    if merged:
        first = merged[0]
        merged[0] = BgmSpan(first.start_ms - cover_ms, first.end_ms, first.bgm_path, first.gain_db)
        last = merged[-1]
        merged[-1] = BgmSpan(last.start_ms, last.end_ms + outro_ms, last.bgm_path, last.gain_db)
    return merged


def _bgm_span_neighbours(
    spans: Sequence[BgmSpan], index: int
) -> tuple[BgmSpan | None, BgmSpan | None]:
    """取相邻 span（跳过不存在的索引）。"""
    prev_span = spans[index - 1] if index > 0 else None
    next_span = spans[index + 1] if index + 1 < len(spans) else None
    return prev_span, next_span


def synthesize_multi_bgm_wav(
    spans: Sequence[BgmSpan],
    *,
    total_s: float,
    out_path: Path,
    ffmpeg_bin: str = "ffmpeg",
    crossfade_ms: int = DEFAULT_BGM_CROSSFADE_MS,
) -> Path | None:
    """把多幕 BGM 按绝对时间轴预合成一条立体声 WAV。

    方案：每条非静音 :class:`BgmSpan` 独立成轨，在跨幕边界两侧各扩展半个
    重叠区并做 ``afade`` 淡入淡出，``adelay`` 落到绝对时间点后多路
    ``amix`` 混合；静音幕不生成轨道，混合后该时段自然无声。

    * 相邻都是非静音且曲目不同：单边扩展
      ``min(crossfade_ms, 邻段时长*0.35, 本段时长*0.35) // 2``；
    * 邻段是静音或位于片头片尾：本段做不超过 700ms 的自身淡变；
    * 全部 span 都静音时返回 ``None``，调用方按「无 BGM」处理。

    **响度归一为什么放在单文件预处理阶段**：``loudnorm`` 是「把整体响度拉到
    目标值」的滤镜，一旦放在多轨总线或各轨内部，各幕自己设的 ``volume``
    降增益会被重新拉回 -16 LUFS（实测 -14dB 被拉回 -15.3dB，直接盖过人声）；
    而放在轨内且其后紧跟 ``adelay`` 时，ffmpeg 9 收到有限流 EOF 会提前透传
    结束信号，导致大延迟轨的缓冲样本不被 flush（整轨丢失）。所以这里改为：
    每首曲目先**单独**做一次 ``loudnorm`` 预处理（无 ``adelay``，两个坑都避开），
    多轨阶段只做 ``volume`` / ``afade`` / ``adelay`` 成型，混合后不再归一化。
    """
    total_ms = max(1, int(round(total_s * 1000)))
    clipped: list[BgmSpan] = []
    for span in spans:
        start = max(0, int(span.start_ms))
        end = min(total_ms, int(span.end_ms))
        if end > start:
            clipped.append(BgmSpan(start, end, span.bgm_path, span.gain_db))
    if not clipped:
        return None
    if all(span.bgm_path is None for span in clipped):
        return None

    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ---- 步骤一：去重后的每首曲目单独做一次响度归一预处理 ----
    unique_paths: list[Path] = []
    for span in clipped:
        if span.bgm_path is not None and span.bgm_path not in unique_paths:
            unique_paths.append(span.bgm_path)

    norm_dir = Path(
        tempfile.mkdtemp(dir=str(out_path.parent), prefix=".bgm_norm_")
    )
    try:
        norm_map: dict[Path, Path] = {}
        for index, source in enumerate(unique_paths):
            norm_path = norm_dir / f"norm_{index}.wav"
            run_ffmpeg(
                [
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(source),
                    "-ar",
                    str(_AUDIO_RATE),
                    "-ac",
                    "2",
                    "-af",
                    "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-c:a",
                    "pcm_s16le",
                    str(norm_path),
                ],
                ffmpeg_bin=ffmpeg_bin,
            )
            norm_map[source] = norm_path

        # ---- 步骤二：多轨按绝对时间轴成型 ----
        args: list[str] = ["-y", "-hide_banner"]
        tracks: list[dict[str, float | int | str]] = []
        for index, span in enumerate(clipped):
            if span.bgm_path is None:
                continue
            prev_span, next_span = _bgm_span_neighbours(clipped, index)
            duration_ms = span.end_ms - span.start_ms

            def _half_extent(neighbour: BgmSpan | None) -> int:
                if neighbour is None or neighbour.bgm_path is None:
                    return 0
                neighbour_duration = max(1, neighbour.end_ms - neighbour.start_ms)
                return max(
                    0,
                    min(
                        int(crossfade_ms),
                        int(neighbour_duration * 0.35),
                        int(duration_ms * 0.35),
                    )
                    // 2,
                )

            left_ext = _half_extent(prev_span)
            right_ext = _half_extent(next_span)
            # 夹取到整片时间轴之内。
            left_ext = min(left_ext, span.start_ms)
            right_ext = min(right_ext, total_ms - span.end_ms)
            track_start = span.start_ms - left_ext
            track_end = span.end_ms + right_ext
            track_duration_ms = track_end - track_start

            # 淡变时长：跨曲重叠区两侧各 ext，总重叠 2*ext；静音/边界侧 <=700ms。
            fade_in_ms = (2 * left_ext) if left_ext > 0 else min(_BGM_SILENT_FADE_MS, duration_ms)
            fade_out_ms = (
                2 * right_ext if right_ext > 0 else min(_BGM_SILENT_FADE_MS, duration_ms)
            )
            fade_in_ms = min(fade_in_ms, track_duration_ms)
            fade_out_ms = min(fade_out_ms, track_duration_ms - fade_in_ms)

            args += ["-stream_loop", "-1", "-i", str(norm_map[span.bgm_path])]
            tracks.append(
                {
                    "index": len(tracks),
                    "delay": track_start,
                    "duration_s": track_duration_ms / 1000.0,
                    "fade_in_ms": fade_in_ms,
                    "fade_out_ms": fade_out_ms,
                    "gain_db": span.gain_db,
                }
            )

        chains: list[str] = []
        labels: list[str] = []
        for track in tracks:
            idx = int(track["index"])
            delay = int(track["delay"])
            duration_s = float(track["duration_s"])
            chain = (
                f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT},atrim=0:{duration_s:.3f},"
                f"volume={float(track['gain_db']):.1f}dB"
            )
            fade_in_ms = int(track["fade_in_ms"])
            fade_out_ms = int(track["fade_out_ms"])
            if fade_in_ms > 0:
                chain += f",afade=t=in:st=0:d={fade_in_ms / 1000.0:.3f}"
            if fade_out_ms > 0:
                out_start = max(0.0, duration_s - fade_out_ms / 1000.0)
                chain += f",afade=t=out:st={out_start:.3f}:d={fade_out_ms / 1000.0:.3f}"
            chain += f",adelay={delay}|{delay},apad,atrim=0:{total_s:.3f}[bm{idx}]"
            chains.append(chain)
            labels.append(f"bm{idx}")

        mixed, mix_chains = _mix_labels(labels, prefix="bm")
        chains.extend(mix_chains)
        # 总线上**不再**做 loudnorm：各幕的降增益必须原样保留。
        chains.append(f"[{mixed}]apad,atrim=0:{total_s:.3f}[bgmout]")
        args += ["-filter_complex", ";".join(chains)]
        args += [
            "-map",
            "[bgmout]",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(_AUDIO_RATE),
            "-ac",
            "2",
            str(out_path),
        ]
        run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin)
    finally:
        shutil.rmtree(norm_dir, ignore_errors=True)
    return out_path


def _beat_start_map(scenes: Sequence[TimelineScene], clips: Sequence[Any]) -> dict[str, int]:
    """beat_id → 音频起始毫秒。

    **为什么从场景反推**：``AudioClipMeta`` 里没有绝对时间，
    但 Stage 6 保证「一个 beat 的所有场景共享同一个起点」，
    所以用该 beat 第一个场景的 ``start_ms`` 作为音频落点；
    没有对应场景的 beat 退化成「上一句结束 + 停顿」的串行推算。
    """
    starts: dict[str, int] = {}
    for scene in scenes:
        starts.setdefault(str(scene.beat_id), int(scene.start_ms))
    cursor = 0
    for clip in clips:
        beat_id = str(getattr(clip, "beat_id", "") or "")
        if beat_id not in starts:
            starts[beat_id] = cursor
        cursor = max(cursor, starts.get(beat_id, cursor) + int(getattr(clip, "duration_ms", 0) or 0))
        cursor += max(0, int(getattr(clip, "pause_after_ms", 0) or 0))
    return starts


def _measure_audio_lufs(
    audio_path: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    cache: dict[str, float | None] | None = None,
) -> float | None:
    """测量音频的**有效响度**（LUFS）；完全测不出时返回 ``None``。

    **为什么必须先掐掉前导静音**：素材常带几百毫秒到几秒的静音，直接
    ``ebur128`` 会把静音算进积分窗口，响度被系统性拉低——于是「按目标
    响度校准」退化成「按静音占比乱校准」。长延迟的音效尤其明显：同一段
    素材落在不同时刻，电平会差出好几 dB。

    因此测量链固定为 ``silenceremove=start_periods=1:start_threshold=-45dB``
    + ``ebur128=peak=true``：先掐前导静音再量。

    * 优先取积分响度 ``I``；
    * 极短音频（积分窗口填不满）退回「最大瞬时响度 ``M``」；
    * **全静音 / 解析失败 / 文件缺失 → 返回 ``None``**（Patch v4.38 修正）。

    Patch v4.38 修正：以前这里回退 ``0.0``，而调用方把 ``0.0`` 当成「实测
    响度」去算校准增益，等于给一条**完全无声**的素材硬塞 ``-16dB`` 的偏置
    （等于把底噪放大）。现在改成返回 ``None``，调用方一律按「不校准」处理。

    ``cache`` 按文件路径缓存：同一次备音里同一条素材只测一次。
    """
    key = str(audio_path)
    if cache is not None and key in cache:
        return cache[key]

    measured: float | None = None
    try:
        completed = subprocess.run(
            [
                str(ffmpeg_bin), "-hide_banner", "-nostats",
                "-i", str(audio_path),
                "-af",
                "silenceremove=start_periods=1:start_threshold=-45dB,"
                "ebur128=peak=true",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        stderr = completed.stderr or ""
        summary = _EBUR128_SUMMARY_RE.search(stderr)
        integrated = float(summary.group(1)) if summary else None
        moments = [
            float(match.group(1))
            for match in _EBUR128_FRAME_RE.finditer(stderr)
        ]
        max_momentary = max(moments) if moments else None
        if integrated is not None and integrated > -60.0:
            measured = integrated
        elif max_momentary is not None and max_momentary > -60.0:
            measured = max_momentary
    except (OSError, subprocess.SubprocessError, ValueError):
        measured = None

    if cache is not None:
        cache[key] = measured
    return measured


def _parse_loudnorm_stats(text: str) -> dict[str, float] | None:
    """解析 ``loudnorm=print_format=json`` 打到 stderr 的实测数据。

    解析不出来就返回 ``None``（调用方据此降级为「直接用预混结果」）。
    """
    if not text:
        return None
    for match in _LOUDNORM_JSON_RE.findall(text):
        try:
            payload = json.loads(match)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        stats: dict[str, float] = {}
        for key, value in payload.items():
            try:
                stats[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        if stats:
            return stats
    return None


def _prepare_audio(
    timeline: RenderTimeline,
    *,
    episode_dir: Path,
    work_dir: Path,
    total_s: float,
    bgm_path: Path | None,
    bgm_gain_db: float,
    ffmpeg_bin: str,
    sfx_events: Sequence[SfxEvent] = (),
    enable_sfx: bool = True,
    sfx_gain_db: float = DEFAULT_SFX_GAIN_DB,
    inline_sfx_gain_db: float = DEFAULT_INLINE_SFX_GAIN_DB,
    assets_dir: Path | None = None,
    audio_offset_ms: int = 0,
    bgm_fade_in_ms: int = 0,
    bgm_fade_out_ms: int = 0,
    bgm_pre_mixed: bool = False,
) -> tuple[Path, Path | None, Path | None]:
    """调用 A「备音」：产出人声轨、BGM 轨与音效轨。

    返回 ``(voice.wav, bgm.wav | None, sfx.wav | None)``。

    **为什么先落盘再进成片调用**：``sidechaincompress`` 的侧链输入只能取自输入文件流，
    人声轨必须是真实文件才能作为闪避触发器。

    Patch v4.5：``audio_offset_ms`` 把所有人声/音效落点整体后移（给封页引导留白）；
    ``bgm_fade_in_ms`` / ``bgm_fade_out_ms`` 在 BGM 轨首尾加平滑 ``afade``。
    三个参数全为 0（默认）时滤镜链与历史行为完全一致。

    Patch v4.7：``bgm_pre_mixed=True`` 表示 ``bgm_path`` 已是多幕预合成的全长
    WAV（内含响度归一、分幕增益与交叉淡化），此时不再 ``-stream_loop``、
    不再重复施加 ``loudnorm`` / ``volume``，只保留格式规范与 v4.5 首尾淡变。
    """
    audio_offset_ms = max(0, int(audio_offset_ms))
    voice_path = work_dir / "voice.wav"
    bgm_norm_path = work_dir / "bgm.wav"
    sfx_norm_path = work_dir / "sfx.wav"

    clips = list(timeline.audios or [])
    starts = _beat_start_map(timeline.scenes or [], clips)

    usable: list[tuple[Path, int]] = []
    for clip in clips:
        resolved = _resolve_audio_path(getattr(clip, "audio_path", ""), episode_dir)
        if resolved is None:
            # 缺音频不阻断渲染：画面照常出片，只是这句没有配音。
            print(f"[s7] 警告：找不到音频 {getattr(clip, 'audio_path', '')!r}，该 beat 静音处理")
            continue
        usable.append(
            (
                resolved,
                int(starts.get(str(getattr(clip, "beat_id", "") or ""), 0))
                + audio_offset_ms,
            )
        )

    # ---- 音效轨（Patch v3.1 Patch 11 B4）----
    sfx_inputs: list[tuple[Path, int, float, str]] = []
    if enable_sfx:
        for event in sfx_events or []:
            key = str(getattr(event, "sfx_key", "") or "").strip()
            if not key:
                continue
            asset = resolve_sfx_asset(key, assets_dir=assets_dir)
            if asset is None:
                print(f"[s7] 警告：找不到音效素材 {key!r}，该音效跳过")
                continue
            source = str(getattr(event, "source", "beat") or "beat")
            gain = sfx_gain_db
            event_gain = getattr(event, "gain_db", None)
            if (
                event_gain is not None
                and float(event_gain) != _SFX_EVENT_SCHEMA_DEFAULT_GAIN
            ):
                # 事件显式给了不同于 schema 默认值的音量就用它，否则以渲染配置为准。
                gain = float(event_gain)
            elif source == "inline":
                # Patch v4.41：句内内联音效降一档——它和人声同段共存。
                gain = inline_sfx_gain_db
            sfx_inputs.append(
                (
                    asset,
                    max(0, int(getattr(event, "start_ms", 0) or 0)) + audio_offset_ms,
                    float(gain),
                    source,
                )
            )

    # Patch 14：显性混音日志——bgm 文件名/增益与 sfx 实际可用数/事件总数一眼可查，
    # 素材缺失或 enable_sfx=False 时 usable 会小于 total，配合上方警告定位漏播音效。
    bgm_label = bgm_path.name if bgm_path is not None else "NONE"
    inline_count = sum(
        1
        for event in (sfx_events or ())
        if str(getattr(event, "source", "beat") or "beat") == "inline"
    )
    print(
        f"[s7] 音频混合：bgm={bgm_label} ({float(bgm_gain_db):.1f}dB), "
        f"sfx={len(sfx_inputs)}/{len(tuple(sfx_events or ()))} 条"
        + (f"（其中内联 {inline_count} 条按 {float(inline_sfx_gain_db):.1f}dB 降档）" if inline_count else "")
    )

    args: list[str] = ["-y", "-hide_banner"]
    for path, _ in usable:
        args += ["-i", str(path)]
    bgm_index = len(usable)
    if bgm_path is not None:
        if bgm_pre_mixed:
            # Patch v4.7：预合成 WAV 已是整片全长，直接顺序读取即可。
            args += ["-i", str(bgm_path)]
        else:
            # -stream_loop -1 让短 BGM 循环铺满整条片，末尾由 atrim 精确截断。
            args += ["-stream_loop", "-1", "-i", str(bgm_path)]
    sfx_base = len(usable) + (1 if bgm_path is not None else 0)
    for path, _start, _gain, _source in sfx_inputs:
        args += ["-i", str(path)]

    chains: list[str] = []
    labels: list[str] = []
    for index, (_, start) in enumerate(usable):
        chains.append(
            f"[{index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},adelay={start}|{start},"
            f"apad,atrim=0:{total_s:.3f}[va{index}]"
        )
        labels.append(f"va{index}")

    if labels:
        mixed, mix_chains = _mix_labels(labels, prefix="v")
        chains.extend(mix_chains)
        chains.append(f"[{mixed}]apad,atrim=0:{total_s:.3f}[voice]")
    else:
        # 没有可用人声也要留一条静音轨，成片始终带 AAC 音轨。
        chains.append(f"anullsrc=r={_AUDIO_RATE}:cl={_AUDIO_LAYOUT}:d={total_s:.3f}[voice]")

    if bgm_path is not None:
        if bgm_pre_mixed:
            # Patch v4.7：多幕预合成轨已含 loudnorm/分幕增益/交叉淡化，
            # 这里只规范采样格式并截到整片时长，v4.5 首尾 afade 仍可叠加。
            bgm_filters = (
                f"[{bgm_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT},apad,atrim=0:{total_s:.3f}"
            )
        else:
            # Patch 14：先 loudnorm 响度归一（统一各来源 BGM 的音量基线）再降增益，
            # 顺序保持「loudnorm → volume=bgm_gain_db → sidechaincompress」。
            # Patch v4.5：atrim 之后按需追加首尾 afade（封页渐入 / 结尾随画面同步淡出）。
            bgm_filters = (
                f"[{bgm_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT},loudnorm=I=-16:TP=-1.5:LRA=11,"
                f"volume={float(bgm_gain_db):.1f}dB,"
                f"apad,atrim=0:{total_s:.3f}"
            )
        total_ms = max(1, int(round(total_s * 1000)))
        fade_in_ms = min(max(0, int(bgm_fade_in_ms)), total_ms // 2)
        fade_out_ms = min(max(0, int(bgm_fade_out_ms)), total_ms - fade_in_ms)
        if fade_in_ms > 0:
            bgm_filters += f",afade=t=in:st=0:d={fade_in_ms / 1000.0:.3f}"
        if fade_out_ms > 0:
            out_start_s = max(0.0, (total_ms - fade_out_ms) / 1000.0)
            bgm_filters += (
                f",afade=t=out:st={out_start_s:.3f}:d={fade_out_ms / 1000.0:.3f}"
            )
        bgm_filters += "[bgm]"
        chains.append(bgm_filters)

    sfx_labels: list[str] = []
    lufs_cache: dict[str, float | None] = {}
    for offset, (path, start, gain, source) in enumerate(sfx_inputs):
        # Patch v4.37：SFX 整形链改成「先量有效响度 → 校准 → 叠加配置增益
        # → 淡入保护 → 限幅防爆音 → 最后才 adelay 对齐事件时间点」。
        #
        # **为什么不再用 dynaudnorm**：旧链是「adelay → dynaudnorm → volume」，
        # dynaudnorm 会把前导静音当成「素材本身电平低」，于是越抬越响——同一条
        # 素材落在不同时刻的音量完全对不上（长延迟的音效能差出十几 dB）。
        # 现在改成「先量去静音后的有效响度再校准」，落点只影响时间、不影响电平。
        measured = _measure_audio_lufs(path, ffmpeg_bin=ffmpeg_bin, cache=lufs_cache)
        # Patch v4.38：测不出响度（无声素材 / 文件缺失）时**不做校准**，
        # 绝不能把 0.0 当成实测值去算 -16dB 的偏置（那等于放大底噪）。
        if measured is None:
            calibration = 0.0
        else:
            calibration = max(
                -_SFX_CALIBRATION_LIMIT_DB,
                min(_SFX_CALIBRATION_LIMIT_DB, _SFX_TARGET_LUFS - measured),
            )
        chain = (
            f"[{sfx_base + offset}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},"
            f"volume={calibration:.1f}dB,volume={gain:.1f}dB,"
        )
        try:
            material_ms = probe_duration_ms(path, ffmpeg_bin=ffmpeg_bin)
        except (RenderError, OSError, subprocess.SubprocessError):
            material_ms = 0
        if material_ms > 20:
            # 5ms 淡入：去掉数字采样首帧的咔哒声。
            chain += "afade=t=in:st=0:d=0.005,"
        # Patch v4.46：单次触发时长护栏——超长素材（旧库里的整段录音 /
        # 用户上传的环境音）在限幅之前先裁断并加尾淡出，避免一个音效播穿
        # 后面好几句台词、把 BGM 和人声一起压住。
        max_play_ms = (
            _SFX_MAX_PLAY_INLINE_MS if source == "inline" else _SFX_MAX_PLAY_BEAT_MS
        )
        if material_ms > max_play_ms:
            trim_s = max_play_ms / 1000.0
            fade_s = min(_SFX_PLAY_FADE_OUT_S, trim_s * 0.5)
            chain += (
                f"atrim=0:{trim_s:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=out:st={max(0.0, trim_s - fade_s):.3f}:d={fade_s:.3f},"
            )
        chain += (
            f"alimiter=limit={_SFX_LIMIT}:attack=2:release=40,"
            f"adelay={start}|{start},"
            f"apad,atrim=0:{total_s:.3f}[sx{offset}]"
        )
        chains.append(chain)
        sfx_labels.append(f"sx{offset}")
    if sfx_labels:
        mixed_sfx, sfx_chains = _mix_labels(sfx_labels, prefix="s")
        chains.extend(sfx_chains)
        chains.append(f"[{mixed_sfx}]apad,atrim=0:{total_s:.3f}[sfx]")

    args += ["-filter_complex", ";".join(chains)]
    args += ["-map", "[voice]", "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2", str(voice_path)]
    if bgm_path is not None:
        args += ["-map", "[bgm]", "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2", str(bgm_norm_path)]
    if sfx_labels:
        args += ["-map", "[sfx]", "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2", str(sfx_norm_path)]

    run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin)

    # Patch v4.37：人声总线偏差校验。整话人声偏离 _VOICE_TARGET_LUFS 超过
    # _VOICE_LUFS_TOLERANCE 时线性微调并过限幅；正常范围内**保持原样**，
    # 不做无谓的二次重算（全片重算一次人声轨并不便宜）。
    voice_lufs = _measure_audio_lufs(voice_path, ffmpeg_bin=ffmpeg_bin, cache=lufs_cache)
    if (
        voice_lufs is not None
        and abs(voice_lufs - _VOICE_TARGET_LUFS) > _VOICE_LUFS_TOLERANCE
    ):
        correction = max(
            -_VOICE_CORRECTION_LIMIT_DB,
            min(_VOICE_CORRECTION_LIMIT_DB, _VOICE_TARGET_LUFS - voice_lufs),
        )
        corrected = work_dir / "voice_corrected.wav"
        run_ffmpeg(
            [
                "-y", "-hide_banner",
                "-i", str(voice_path),
                "-af",
                f"volume={correction:.2f}dB,"
                f"alimiter=limit={_SFX_LIMIT}:attack=2:release=40",
                "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
                str(corrected),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )
        shutil.copyfile(corrected, voice_path)
        print(
            f"[s7] 人声总线校准：实测 {voice_lufs:.1f} LUFS → 目标 "
            f"{_VOICE_TARGET_LUFS:.1f} LUFS（修正 {correction:+.2f}dB）"
        )

    return (
        voice_path,
        (bgm_norm_path if bgm_path is not None else None),
        (sfx_norm_path if sfx_labels else None),
    )


def _mix_and_master_audio(
    *,
    voice_path: Path,
    bgm_path: Path | None,
    sfx_path: Path | None,
    total_s: float,
    work_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    fast_draft: bool = False,
) -> Path:
    """把三条备音轨混成**一条整片母带**，返回 ``master.wav``。

    **为什么要有整片母带**：旧链路是「每个分段各自跑一次 sidechaincompress
    + 多路 amix」，分段与分段之间的闪避深度会随各段自身响度轻微跳变，听感
    上像「一段一段的」。整片只混一次，闪避曲线与总线动态在整条时间轴上连续。

    **双源侧链闪避**：人声 + 音效两路都能压 BGM。做法是先合成一条触发控制轨
    ``duck_trigger.wav``（人声 + 放大 3dB 的音效），再用它去闪避 BGM；没有
    音效时直接用人声当侧链。

    **两遍 loudnorm**：Pass 1 量出实测值（``print_format=json``），Pass 2 带
    ``linear=true`` 线性归一到 -14 LUFS。Pass 2 必须显式指定 ``-ar 44100
    -ac 2 -c:a pcm_s16le``——否则 loudnorm 会把采样率抬到 192kHz，文件体积
    直接翻几倍。

    全静音 / 解析异常时**平滑降级**：直接复制 ``pre_master.wav`` 为
    ``master.wav``，绝不抛异常把整条渲染打断。

    **Patch v4.52（草稿档）**：``fast_draft=True`` 时**跳过两遍 loudnorm**
    （那是整条链路里最慢的一步），直接把 ``pre_master.wav`` 复制为
    ``master.wav``。混音本身（人声 + 双源侧链 BGM + SFX + alimiter）照旧执行，
    因此草稿里仍能听清真实的配音、音效与 BGM 平衡——审片要听的正是这个。
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    pre_master = work_dir / "pre_master.wav"
    master_path = work_dir / "master.wav"

    # ---- 1. 双源侧链：合成触发控制轨 ----
    trigger_path: Path | None = None
    bgm_source = bgm_path
    if bgm_path is not None:
        if sfx_path is not None:
            trigger_path = work_dir / "duck_trigger.wav"
            run_ffmpeg(
                [
                    "-y", "-hide_banner",
                    "-i", str(voice_path),
                    "-i", str(sfx_path),
                    "-filter_complex",
                    f"[0:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                    f"channel_layouts={_AUDIO_LAYOUT}[v];"
                    f"[1:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                    f"channel_layouts={_AUDIO_LAYOUT},"
                    f"volume={_DUCK_TRIGGER_SFX_BOOST_DB:.1f}dB[s];"
                    f"[v][s]amix=inputs=2:duration=first:normalize=0[dt]",
                    "-map", "[dt]",
                    "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
                    str(trigger_path),
                ],
                ffmpeg_bin=ffmpeg_bin,
            )
        else:
            trigger_path = voice_path

        # sidechaincompress 的侧链必须是**输入文件流**（图内 label 不接受），
        # 所以先把闪避结果落盘成真实 WAV。
        ducked = work_dir / "bgm_ducked.wav"
        run_ffmpeg(
            [
                "-y", "-hide_banner",
                "-i", str(bgm_path),
                "-i", str(trigger_path),
                "-filter_complex",
                f"[0:a][1:a]sidechaincompress=threshold={_DUCK_THRESHOLD}:"
                f"ratio={_DUCK_RATIO}:"
                # sidechaincompress 的 attack / release 单位是**毫秒**
                # （``ffmpeg -h filter=sidechaincompress``：attack 0.01~2000 默认 20，
                # release 0.01~9000 默认 250）。
                # Patch v4.38 修正：v4.37 误按「秒」换算传了 0.025 / 0.350，
                # 那是 25 微秒 / 0.35 毫秒——压得死但每个音节都在抽水。
                # 现在按毫秒原值传 25 / 350。
                f"attack={_DUCK_ATTACK_MS}:"
                f"release={_DUCK_RELEASE_MS}[out]",
                "-map", "[out]",
                "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
                str(ducked),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )
        bgm_source = ducked

    # ---- 2. 总线预混（人声 + 闪避后 BGM + SFX）+ 限幅 ----
    mix_args: list[str] = ["-y", "-hide_banner"]
    mix_labels: list[str] = []
    mix_args += ["-i", str(voice_path)]
    mix_labels.append("0:a")
    index = 1
    if bgm_source is not None:
        mix_args += ["-i", str(bgm_source)]
        mix_labels.append(f"{index}:a")
        index += 1
    if sfx_path is not None:
        mix_args += ["-i", str(sfx_path)]
        mix_labels.append(f"{index}:a")
        index += 1

    mix_chain = "".join(f"[{label}]" for label in mix_labels)
    mix_chain += f"amix=inputs={len(mix_labels)}:duration=first:normalize=0,"
    mix_chain += f"alimiter=limit={_MASTER_LIMIT}:attack=5:release=60[out]"
    mix_args += [
        "-filter_complex", mix_chain,
        "-map", "[out]",
        "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
        str(pre_master),
    ]
    run_ffmpeg(mix_args, ffmpeg_bin=ffmpeg_bin)

    # ---- Patch v4.52：草稿档跳过两遍 loudnorm（单遍快速混音）----
    if fast_draft:
        print("[s7] 母带（草稿档）：跳过两遍 loudnorm，直接使用预混结果")
        shutil.copyfile(pre_master, master_path)
        return master_path

    # ---- 3. 两遍 loudnorm 母带 ----
    loudnorm_base = (
        f"loudnorm=I={_MASTER_TARGET_LUFS}:TP={_MASTER_TRUE_PEAK}:LRA={_MASTER_LRA}"
    )
    stats: dict[str, float] | None = None
    try:
        completed = subprocess.run(
            [
                str(ffmpeg_bin), "-hide_banner", "-nostats",
                "-i", str(pre_master),
                "-af", f"{loudnorm_base}:print_format=json",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        stats = _parse_loudnorm_stats(completed.stderr or "")
    except (OSError, subprocess.SubprocessError):
        stats = None

    input_i = (stats or {}).get("input_i")
    if stats is None or input_i is None or input_i <= -60.0:
        # 全静音 / 解析失败：平滑降级，直接用预混结果当母带。
        print("[s7] 母带：实测响度不可用，退化为预混结果（不做 loudnorm 归一）")
        shutil.copyfile(pre_master, master_path)
        return master_path

    # measured_* 必须落在 loudnorm 允许的区间内，否则 ffmpeg 会直接报错。
    measured_i = max(-99.0, min(0.0, float(stats.get("input_i", _MASTER_TARGET_LUFS))))
    measured_tp = max(-99.0, min(0.0, float(stats.get("input_tp", _MASTER_TRUE_PEAK))))
    measured_lra = max(1.0, min(50.0, float(stats.get("input_lra", _MASTER_LRA))))
    measured_thresh = max(-99.0, min(0.0, float(stats.get("input_thresh", -70.0))))
    offset = float(stats.get("target_offset", 0.0))

    pass2 = (
        f"{loudnorm_base}"
        f":measured_I={measured_i:.2f}:measured_TP={measured_tp:.2f}"
        f":measured_LRA={measured_lra:.2f}:measured_thresh={measured_thresh:.2f}"
        f":offset={offset:.2f}:linear=true"
    )
    try:
        run_ffmpeg(
            [
                "-y", "-hide_banner",
                "-i", str(pre_master),
                "-af", pass2,
                # 关键：显式钉死采样率/声道/编码，避免 loudnorm 升频到 192kHz。
                "-ar", str(_AUDIO_RATE),
                "-ac", "2",
                "-c:a", "pcm_s16le",
                str(master_path),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )
    except RenderError:
        print("[s7] 母带：loudnorm 第二遍失败，退化为预混结果")
        shutil.copyfile(pre_master, master_path)
        return master_path

    print(
        f"[s7] 母带完成：{_MASTER_TARGET_LUFS:.1f} LUFS "
        f"（实测 {input_i:.1f} LUFS，修正 {offset:+.2f}dB）"
    )
    return master_path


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
    """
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

    # ---- 输入列表：背景 N → 前景 N → 字幕 M →（封页）→（结尾）→ BGM → 人声 → 音效 ----
    args: list[str] = ["-y", "-hide_banner"]
    for path, scene in zip(backgrounds, scenes):
        seconds = max(0.001, float(scene.duration_ms) / 1000.0)
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{seconds:.3f}", "-i", str(path)]
    for path, scene in zip(foregrounds, scenes):
        seconds = max(0.001, float(scene.duration_ms) / 1000.0)
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{seconds:.3f}", "-i", str(path)]
    for _line, png, _x, _y in subtitles:
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{seg_s:.3f}", "-i", str(png)]

    subtitle_base = scene_count * 2
    next_input = subtitle_base + len(subtitles)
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
            )
        )
    chains.append(
        "".join(f"[s{int(scene.scene_index)}]" for scene in scenes)
        + f"concat=n={len(scenes)}:v=1:a=0[vcat]"
    )

    video_label = "vcat"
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
    bgm_pre_mixed: bool = False,
    # ---- Patch v4.51：编码器选择 + 分段级内容寻址缓存 ----
    video_encoder: str = "auto",
    enable_segment_cache: bool = True,
    # ---- Patch v4.52：出片画质档位（final = 1080×1920 正式；draft = 540×960 审片草稿）----
    quality: RenderQuality = "final",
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
            )
            background_cache[path] = cached
        background_paths.append(cached)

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


def render_episode(
    series_dir: str | Path,
    episode_no: int,
    *,
    episode_id: str | None = None,
    bgm_path: str | Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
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

    settings = config or AppConfig()
    resolved_ffmpeg = str(ffmpeg_bin or settings.render.ffmpeg_bin)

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
        effective = resolve_effective_branding(series_config, episode_options, series_dir)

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

        render_timeline(
            timeline,
            episode_dir=episode_dir,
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
        if draft_mode:
            meta["draft"] = info
            meta["latest_quality"] = "draft"
        else:
            meta["final"] = info
            meta["latest_quality"] = "final"
        meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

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
