"""Stage 6：Audio-First 时间轴编排 + 字幕产出。

规范要点（``WEBTOON2VIDEO_DEV_SPEC.md`` §4.2 / §4.3 + 铁律）：

* **Audio-First**：成片长度由**已合成的音频时长**决定，不由「预估每句几秒」决定。
  时间轴按 Stage 5 产出的音频顺序串行排布，每句之间保留该句的 ``pause_after_ms``。
* **画幅锁定 9:16 / 1080×1920 / 30fps**，本模块不提供其它画幅。
* **字幕用 ``narration_text`` 原样**（多音字替换只存在于 ``tts_text``，
  Stage 5 已保证分离；本模块绝不做任何文本替换）。

产物（``episodes/ep_XXX/06_plan/``）::

    timeline.json      # RenderTimeline（Stage 7 的唯一输入）
    subtitles.ass      # 外挂字幕（外挂播放器 / 剪辑软件 / 平台上传）
    subtitles/0001.png # 逐条字幕透明 PNG（Stage 7 用 overlay 烧录）

**为什么 ASS 与 PNG 双轨**：本机 ffmpeg 没有 libass，``subtitles`` 滤镜不可用，
所以成片字幕由 PNG overlay 完成；但 ASS 文件是「外挂字幕交付物」的正式形态
（平台上传、剪辑二次加工都用它），两条轨道互不依赖，缺一不影响另一条。
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.memory_draft import compute_script_content_hash
from core.panel_ids import PanelIdResolver, trailing_number
from core.panel_scope import PanelScope, load_panel_scope
from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    NarrationScript,
    PanelMeta,
    RenderTimeline,
    SfxEvent,
    SubtitleLine,
    TimelineScene,
    VisionWindowOutput,
    WordTimestamp,
    load_model,
    save_model,
)
from core.subtitle_render import (
    DEFAULT_FONT_NAME,
    SubtitleRenderError,
    render_subtitle_png,
    resolve_font_path,
    subtitle_filename,
)

#: Stage 6 的目录名（对应 ``core.manifest.STAGE_DIR_NAMES["s6_timeline"]``）。
PLAN_DIR_NAME = "06_plan"
#: 字幕 PNG 子目录（位于 ``06_plan/subtitles/``）。
SUBTITLE_DIR_NAME = "subtitles"
#: Stage 5 音频目录。
AUDIO_DIR_NAME = "05_audio"
#: Stage 2 面板目录。
PANEL_DIR_NAME = "02_panels"
#: Stage 4 解说稿目录。
SCRIPT_DIR_NAME = "04_script"
#: Stage 3 视觉结果目录。
VISION_DIR_NAME = "03_vision"

#: 时间轴文件名。
TIMELINE_FILENAME = "timeline.json"
#: 外挂字幕文件名。
ASS_FILENAME = "subtitles.ass"
#: Stage 5 音频清单文件名。
AUDIO_MANIFEST_FILENAME = "audio_manifest.json"
#: Stage 3 视觉结果文件名。
VISION_FILENAME = "vision.json"

#: 参与画面匹配的面板图片后缀。
PANEL_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})

#: 参与音频兜底扫描的音频后缀。
AUDIO_SUFFIXES = frozenset({".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"})

#: ``pause_after_ms`` 的缺省值（Stage 5 未写该字段时使用）。
DEFAULT_PAUSE_MS = 250

#: 锁定的成片画幅（铁律：只出 9:16）。
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30

#: ASS 样式里的默认边距（Patch v3.0-8：抖音安全分区，字幕锚定底部纯暗区）。
ASS_MARGIN_L = 65
ASS_MARGIN_R = 65
ASS_MARGIN_V = 250
#: Patch v3.0-8：字幕字号与 PNG 左右边距（与 ASS 的 MarginL/MarginR 对齐）。
ASS_FONT_SIZE = 56
PNG_MARGIN_H = 65

# --------------------------------------------------------------------------
# Patch v4.71：16:9 横屏字幕版式（1920×1080 标定）
# --------------------------------------------------------------------------
#: 横屏单行字幕必须压得比竖屏小：画面更宽，人眼离字幕更远。
LANDSCAPE_ASS_FONT_SIZE = 46
#: 横屏字幕左右留 160px——避开画面安全框（1360 居中）之外的纯黑区。
LANDSCAPE_ASS_MARGIN_L = 160
LANDSCAPE_ASS_MARGIN_R = 160
#: 横屏底部纯黑区约 134px，字幕贴底 48px，落在 y ≈ 986~1032。
LANDSCAPE_ASS_MARGIN_V = 48
LANDSCAPE_PNG_MARGIN_H = 160


def subtitle_layout(
    width: int,
    height: int,
    *,
    font_size: int | None = None,
    margin_v: int | None = None,
    margin_h: int | None = None,
) -> tuple[int, int, int, int, int]:
    """按画幅返回字幕版式 ``(font_size, margin_v, margin_h, margin_l, margin_r)``。

    竖屏（``width <= height``）返回 v3.0-8 的抖音安全分区常量——
    **历史行为逐字不变**；横屏（``width > height``）返回 1920×1080 基准的
    更小字号与更宽边距，让单行字幕稳定落在画面底部纯黑区。
    显式传入的 ``font_size`` / ``margin_v`` / ``margin_h`` 优先于默认值。
    """
    if int(width) > int(height):
        return (
            LANDSCAPE_ASS_FONT_SIZE if font_size is None else int(font_size),
            LANDSCAPE_ASS_MARGIN_V if margin_v is None else int(margin_v),
            LANDSCAPE_PNG_MARGIN_H if margin_h is None else int(margin_h),
            LANDSCAPE_ASS_MARGIN_L,
            LANDSCAPE_ASS_MARGIN_R,
        )
    return (
        ASS_FONT_SIZE if font_size is None else int(font_size),
        ASS_MARGIN_V if margin_v is None else int(margin_v),
        PNG_MARGIN_H if margin_h is None else int(margin_h),
        ASS_MARGIN_L,
        ASS_MARGIN_R,
    )

#: Patch v2.6-5：``focus_hint`` → 取景带（相对坐标 ``x, y, w, h``）。
#: ``full`` 不在此表中——它沿用 Stage 3 的主体框，渲染端不裁切。
FOCUS_BANDS: dict[str, tuple[float, float, float, float]] = {
    "top": (0.0, 0.0, 1.0, 0.5),
    "bottom": (0.0, 0.5, 1.0, 1.0),
    "center": (0.0, 0.25, 1.0, 0.75),
}

#: 尾部数字（``panel_001`` / ``ep_001_p001`` / ``p001`` → 1）。
#: 统一走 :mod:`core.panel_ids`，Stage 4 的顺位校验用同一套规则。
_TRAILING_NUMBER = re.compile(r"(\d+)\s*$")

# --------------------------------------------------------------------------
# 音效事件（Patch v3.1 Patch 11 B3）
# --------------------------------------------------------------------------
#: 任意两条音效事件之间的最小间隔（毫秒）。
#:
#: 为什么要有下限：音效是「点睛」，不是「背景」；一话里连着响会把解说压没。
SFX_MIN_GAP_MS = 6000

#: 单话音效事件数量上限。
SFX_MAX_EVENTS = 8

#: Patch v4.40：beat 级 ``sfx_position="end"`` 时的落点提前量（毫秒）。
#:
#: 音效落在音频结束前这么久的位置——提前一点才不会「话还没说完就响」，
#: 也避免和下一句的音效撞在一起。
SFX_POSITION_TAIL_OFFSET_MS = 150

#: Patch v4.41：两条**内联音效**之间的最小间隔（毫秒）。
#:
#: 为什么内联要单独一套间隔：内联音效是 ``tts_text`` 里 ``[sfx:key]`` 标签
#: 显式编排出来的落点，属于「作者明确想要的点睛」，不能被整句级音效那条
#: 6000ms 的节流规则连坐挤掉。但也不能同一声响起两次，所以给一条更宽松的
#: 独立间隔（1200ms）——只要不重叠即可。
SFX_INLINE_MIN_GAP_MS = 1200

#: Patch v4.83：**内联音效的独立额度**（整话最多多少条）。
#:
#: 为什么要独立额度：``SFX_MAX_EVENTS = 8`` 是 v3.1 Patch 11 给「模型自动挑的
#: 整句级音效」定的点睛上限（4~8 处），但 v4.40 之后的**内联音效性质完全不同**——
#: 它是作者在送音文本里用 ``[sfx:key]`` **显式编排**的落点，属于「我要这个音效」。
#: 两者共享额度时，人工在第 9 句之后加的任何内联音效都会被**静默丢弃**
#: （实测一话 28 条内联只排进 8 条，后面的全没了，而且日志一句都不吭）。
#: 现在额度分开：内联按自己的额度走（只受 1200ms 不重叠约束），整句级仍是 8 条。
SFX_INLINE_MAX_EVENTS = 64

#: Patch v4.41：整句级音效与内联音效之间的「让位」距离（毫秒）。
#:
#: 内联音效是显式编排出来的点睛，优先级高于整句级的 ``sfx_cue`` 兜底：
#: 整句级音效如果落在内联音效附近，就让给内联——否则同一句话里会出现
#: 两声几乎叠在一起的音效，听感浑浊。
SFX_INLINE_CROSS_GAP_MS = 2000

#: 保守关键词 → 音效键的兜底映射（只认 Stage 3 明确写出的音效描述）。
#:
#: 只在 beat 没写 ``sfx_cue`` 时启用，且必须命中关键词才触发，
#: 避免把普通画面描述（如「安静的走廊」）误判成音效。
#:
#: Patch v3.2 Patch 14：按规格扩充到 7 组（繁简双形都收），匹配为子串包含且
#: 按本字典插入顺序取第一个命中的组，故把最专属的词放在靠前位置。
#: 节流（``SFX_MIN_GAP_MS``=6000ms）与上限（``SFX_MAX_EVENTS``=8）不变。
#:
#: Patch v4.38：扩到 21 组，新增 14 类音效（开门、耳光、拳击、刀剑交击、
#: 衣料摩擦、轰击、掌声、玻璃碎裂、雷声、钟表滴答、翻页、快门、鸣笛、
#: 电话铃响 / 手机震动 / 通话接通 / 忙音）。
#:
#: **匹配顺序铁律**：命中取「插入顺序里第一个命中的组」，所以新组一律排在
#: 旧组前面；同时新组的词条**不得**包含旧组的单字词条（否则旧断言会被截胡）。
#: 例：``glass_shatter`` 放在 ``crash`` 前面（新词「玻璃碎」「碎裂」都含「碎」），
#: 但新词都比「碎」长，文本只有单个「碎」时不会命中新组 → 仍归 ``crash``。
#: 同理 ``phone_ringing`` / ``phone_vibrating`` 排在 ``phone_msg`` 前面，
#: 新词用「铃响」「来电」「嗡嗡震」而不是单字「铃」「嗡」。
SFX_KEYWORD_MAP: dict[str, tuple[str, ...]] = {
    # —— Patch v4.38 新增组（必须排在同名旧组之前）——
    "door_open": ("推门", "推開", "推开", "门推开", "門推開"),
    "slap": ("耳光", "巴掌", "掌掴", "掌摑"),
    "punch": ("拳头", "一拳", "拳击", "重击", "重擊"),
    "sword_clash": ("刀剑", "刀劍", "剑鸣", "劍鳴", "锵", "鏘", "铮", "錚"),
    "cloth_rustle": ("衣料", "布料", "窸窣", "窸窣声"),
    "boom_hit": ("轰击", "轟擊", "轰鸣", "轟鳴"),
    "applause": ("掌声", "掌聲", "鼓掌", "喝彩"),
    "glass_shatter": ("玻璃碎", "碎裂", "玻璃破"),
    "thunder": ("雷声", "雷聲", "雷鸣", "雷鳴", "霹雳", "霹靂", "打雷"),
    "clock_tick": ("滴答", "嘀嗒", "钟表", "鐘錶", "秒针"),
    "page_turn": ("翻页", "翻頁", "翻动书页"),
    "camera_shutter": ("快门", "快門", "咔嚓", "相機快門", "相机快门"),
    "car_horn": ("鸣笛", "鳴笛", "喇叭声", "汽车喇叭"),
    "phone_ringing": ("来电", "來電", "铃响", "鈴響", "电话铃", "電話鈴"),
    "phone_vibrating": ("震动", "震動", "嗡嗡震", "嗡嗡的震"),
    # —— 原有 7 组（顺序不变，保证既有断言 100% 命中）——
    "heart_thump": ("心驚", "心惊", "心跳", "心悸", "驚", "惊", "顫", "颤", "抖"),
    "door_slam": ("关门", "關門", "摔门", "砰", "啪", "甩開", "甩开", "撞"),
    "whoosh": ("嘎咿", "吱", "開門", "开门", "刷", "咻"),
    "phone_msg": (
        "短信",
        "消息",
        "叮",
        "鈴",
        "铃",
        "嘟",
        "嗡",
        "訊息",
        "讯息",
        "手機",
        "手机",
    ),
    "footstep": ("脚步", "腳步", "踏", "咚", "噠", "哒", "嗒"),
    "gasp": ("倒吸", "喘", "哈"),
    "crash": ("碎", "嘩啦", "哗啦", "爆"),
}


class TimelineError(RuntimeError):
    """Stage 6 时间轴编排失败。"""


# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
def _episode_dir(series_dir: str | Path, episode_no: int) -> Path:
    """单话根目录：``{series_dir}/episodes/ep_{no:03d}``。"""
    return Path(series_dir) / "episodes" / f"ep_{episode_no:03d}"


def plan_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 6 计划目录：``episodes/ep_XXX/06_plan``。"""
    return _episode_dir(series_dir, episode_no) / PLAN_DIR_NAME


def audio_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 5 音频目录：``episodes/ep_XXX/05_audio``。"""
    return _episode_dir(series_dir, episode_no) / AUDIO_DIR_NAME


def panel_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 2 面板目录：``episodes/ep_XXX/02_panels``。"""
    return _episode_dir(series_dir, episode_no) / PANEL_DIR_NAME


def script_path_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 4 解说稿路径：``episodes/ep_XXX/04_script/script.json``。"""
    return _episode_dir(series_dir, episode_no) / SCRIPT_DIR_NAME / "script.json"


def vision_path_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 3 视觉结果路径：``episodes/ep_XXX/03_vision/vision.json``。"""
    return _episode_dir(series_dir, episode_no) / VISION_DIR_NAME / VISION_FILENAME


def audio_manifest_path_for(series_dir: str | Path, episode_no: int) -> Path:
    """Stage 5 音频清单路径：``episodes/ep_XXX/05_audio/audio_manifest.json``。"""
    return audio_dir_for(series_dir, episode_no) / AUDIO_MANIFEST_FILENAME


def subtitle_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """字幕 PNG 目录：``episodes/ep_XXX/06_plan/subtitles``。"""
    return plan_dir_for(series_dir, episode_no) / SUBTITLE_DIR_NAME


def subtitle_png_path_for(series_dir: str | Path, episode_no: int, index: int) -> Path:
    """第 ``index`` 条字幕的 PNG 路径（``06_plan/subtitles/0001.png``）。

    给 Stage 7 用：拿到 ``SubtitleLine.index`` 就能直接定位对应的透明 PNG，
    不必再自己拼路径（避免两边对命名规则理解不一致）。
    """
    return subtitle_dir_for(series_dir, episode_no) / subtitle_filename(index)


# --------------------------------------------------------------------------
# 时间换算小工具
# --------------------------------------------------------------------------
def frame_ms(fps: int = DEFAULT_FPS) -> int:
    """一帧的毫秒栅格（``1000 // fps``；30fps → 33ms）。

    为什么用 ``1000 // fps`` 而不是 ``1000 / fps``：毫秒是整数时间戳，
    用整除栅格才能保证「相邻切点永远落在同一张时间栅格上」，
    Stage 7 用 ``round(ms * fps / 1000)`` 反算帧号时误差恒定。
    """
    return max(1, 1000 // max(1, int(fps)))


def ms_to_frames(ms: int | float, fps: int = DEFAULT_FPS) -> int:
    """毫秒 → 帧号（四舍五入）。"""
    return int(round(float(ms) * max(1, int(fps)) / 1000.0))


def frames_to_ms(frames: int | float, fps: int = DEFAULT_FPS) -> int:
    """帧号 → 毫秒（四舍五入）。"""
    return int(round(float(frames) * 1000.0 / max(1, int(fps))))


def frame_count(timeline: RenderTimeline, fps: int = DEFAULT_FPS) -> int:
    """时间轴总帧数（**向上取整**，保证尾帧不被截断）。"""
    if timeline is None:
        return 0
    fps = int(timeline.fps or fps)
    return int(math.ceil(float(timeline.total_duration_ms) * fps / 1000.0))


def align_up(ms: int, fps: int = DEFAULT_FPS) -> int:
    """向上对齐到帧栅格（保证不与上一段重叠）。"""
    grid = frame_ms(fps)
    return int(math.ceil(int(ms) / grid) * grid)


def align_down(ms: int, fps: int = DEFAULT_FPS) -> int:
    """向下对齐到帧栅格。"""
    grid = frame_ms(fps)
    return int(math.floor(int(ms) / grid) * grid)


# --------------------------------------------------------------------------
# 面板索引
# --------------------------------------------------------------------------
def _panel_stem(panel: PanelMeta) -> str:
    """面板的规范标识（图片文件名主干，如 ``p_001``）。

    为什么不用 ``PanelMeta.panel_id``：Stage 2 与 Stage 3 的 ID 历史上有过
    多套写法（``ep_001_p001`` / ``panel_001`` / ``p_001``），以**图片文件名
    主干**为准可以在两个阶段之间对齐，也是 Stage 7 找图的标准键。
    """
    image_path = getattr(panel, "image_path", "") or ""
    if image_path:
        return Path(image_path).stem
    return str(getattr(panel, "panel_id", "") or "")


class PanelIndex:
    """按多种 ID 形式查找面板（``p_001`` / ``panel_001`` / ``ep_001_p001``）。

    解析规则统一委托给 :mod:`core.panel_ids`，与 Stage 4 的顺位校验
    ``validate_beat_alignment`` 共用同一套归一化逻辑。
    """

    def __init__(self, panels: Sequence[PanelMeta]) -> None:
        self.panels: list[PanelMeta] = list(panels)
        self._by_stem: dict[str, PanelMeta] = {}
        for panel in self.panels:
            stem = _panel_stem(panel)
            if stem:
                self._by_stem.setdefault(stem, panel)
        self._resolver = PanelIdResolver(list(self._by_stem.keys()))

    def __bool__(self) -> bool:
        return bool(self.panels)

    def resolve(self, panel_id: str | None) -> PanelMeta | None:
        """按 ID 查面板；查不到返回 ``None``（调用方负责复用上一张）。"""
        if not panel_id:
            return None
        key = str(panel_id).strip()
        if not key:
            return None
        canonical = self._resolver.resolve(key)
        if canonical is None:
            return None
        return self._by_stem.get(canonical)

    def canonical_id(self, panel: PanelMeta) -> str:
        """面板的规范 ID（``p_001``）。"""
        return _panel_stem(panel)


# --------------------------------------------------------------------------
# 工作区读取
# --------------------------------------------------------------------------
def scan_panels(panel_dir: str | Path) -> list[PanelMeta]:
    """扫描 Stage 2 面板目录，返回 ``PanelMeta`` 列表（按文件名排序）。"""
    root = Path(panel_dir)
    if not root.is_dir():
        return []
    paths = sorted(
        (
            path
            for path in root.iterdir()
            if path.is_file() and path.suffix.lower() in PANEL_IMAGE_SUFFIXES
        ),
        key=lambda path: path.name,
    )
    panels: list[PanelMeta] = []
    for path in paths:
        width, height = _image_size(path)
        panels.append(
            PanelMeta(
                panel_id=path.stem,
                image_path=str(path.resolve()),
                width=width,
                height=height,
                aspect_ratio=(width / height) if height else 0.0,
                source_slice_range=(0, 0),
                is_tall_panel=bool(height and width and height >= 2 * width),
            )
        )
    return panels


def _image_size(path: Path) -> tuple[int, int]:
    """读取图片尺寸；失败时返回 ``(0, 0)``（不因尺寸问题中断流水线）。"""
    try:
        from PIL import Image  # 局部导入：仅在需要读尺寸时依赖 Pillow

        with Image.open(path) as image:
            return int(image.width), int(image.height)
    except Exception:  # pragma: no cover - 损坏图片属于极端情况
        return 0, 0


def wav_duration_ms(path: str | Path) -> int:
    """读取 WAV 文件头计算真实时长（毫秒）。

    **为什么需要它**：``audio_manifest.json`` 缺失时，仍可以从已合成的 wav
    反推真实时长，满足「Audio-First：时长由音频决定」的底线（宁可读头，也不要瞎估）。
    """
    target = Path(path)
    try:
        with target.open("rb") as handle:
            header = handle.read(12)
            if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                raise TimelineError(f"不是合法的 WAV 文件：{target}")
            byte_rate: int | None = None
            data_size: int | None = None
            while True:
                chunk_header = handle.read(8)
                if len(chunk_header) < 8:
                    break
                chunk_id = chunk_header[:4]
                chunk_size = int.from_bytes(chunk_header[4:8], "little")
                if chunk_id == b"fmt ":
                    fmt = handle.read(chunk_size)
                    if len(fmt) >= 16:
                        byte_rate = int.from_bytes(fmt[8:12], "little")
                elif chunk_id == b"data":
                    data_size = chunk_size
                    break
                else:
                    handle.seek(chunk_size + (chunk_size & 1), 1)
            if byte_rate and data_size is not None:
                return int(round(data_size * 1000.0 / byte_rate))
    except TimelineError:
        raise
    except OSError as exc:
        raise TimelineError(f"读取 WAV 头失败：{target}（{exc}）") from exc
    raise TimelineError(f"WAV 文件缺少 fmt/data 块，无法计算时长：{target}")


def _parse_audio_items(data: Any) -> list[dict[str, Any]]:
    """从音频清单 JSON 里取出音频条目列表（兼容多种外层结构）。"""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("audios", "audio_clips", "clips", "items", "audio_manifest"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    raise TimelineError(
        "音频清单结构无法识别（应为数组，或包含 audios 数组的对象）"
    )


def parse_audio_manifest(path: str | Path) -> list[AudioClipMeta]:
    """解析 ``audio_manifest.json`` 为 ``AudioClipMeta`` 列表。

    容错点：

    * 缺 ``pause_after_ms`` → 补 ``250``（Stage 5 的默认停顿）；
    * ``duration_ms`` 缺失或为 0 → 尝试用对应 wav 文件的头信息算真实时长。
    """
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise TimelineError(f"读取音频清单失败：{target}（{exc}）") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TimelineError(f"音频清单不是合法 JSON：{target}（{exc}）") from exc

    items = _parse_audio_items(data)
    clips: list[AudioClipMeta] = []
    for index, item in enumerate(items, start=1):
        payload = dict(item)
        payload.setdefault("beat_id", f"beat_{index:03d}")
        if payload.get("pause_after_ms") is None:
            payload["pause_after_ms"] = DEFAULT_PAUSE_MS
        try:
            clip = AudioClipMeta.model_validate(payload)
        except Exception as exc:
            raise TimelineError(f"音频清单条目非法（第 {index} 条）：{exc}") from exc
        if clip.duration_ms <= 0 and clip.audio_path:
            audio_path = Path(clip.audio_path)
            if not audio_path.is_absolute():
                audio_path = target.parent / audio_path
            if audio_path.is_file() and audio_path.suffix.lower() == ".wav":
                clip = clip.model_copy(update={"duration_ms": wav_duration_ms(audio_path)})
        clips.append(clip)
    return clips


def audio_clips_from_files(audio_dir: str | Path) -> list[AudioClipMeta]:
    """兜底：没有音频清单时，直接扫描目录里的音频文件算时长。

    只有 wav 能读到精确时长（无第三方解码库），所以 mp3 等格式会被跳过；
    找不到任何可用音频时返回空列表，由调用方抛 :class:`TimelineError`。
    """
    root = Path(audio_dir)
    if not root.is_dir():
        return []
    clips: list[AudioClipMeta] = []
    paths = sorted(
        (path for path in root.iterdir() if path.is_file() and path.suffix.lower() in AUDIO_SUFFIXES),
        key=lambda path: path.name,
    )
    for path in paths:
        if path.suffix.lower() != ".wav":
            continue
        try:
            duration = wav_duration_ms(path)
        except TimelineError:
            continue
        clips.append(
            AudioClipMeta(
                beat_id=path.stem,
                audio_path=str(path.resolve()),
                duration_ms=duration,
                pause_after_ms=DEFAULT_PAUSE_MS,
            )
        )
    return clips


def load_audio_manifest(series_dir: str | Path, episode_no: int) -> list[AudioClipMeta]:
    """加载本话的音频清单（缺失时尝试用 wav 头兜底，都没有则报错）。"""
    manifest_path = audio_manifest_path_for(series_dir, episode_no)
    if manifest_path.is_file():
        return parse_audio_manifest(manifest_path)
    clips = audio_clips_from_files(audio_dir_for(series_dir, episode_no))
    if clips:
        return clips
    raise TimelineError(
        f"缺少音频清单：{manifest_path}"
        f"（且 {audio_dir_for(series_dir, episode_no)} 下没有可用的 wav 音频文件，"
        "无法按 Audio-First 规则确定时间轴长度）"
    )


def load_focus_regions(
    series_dir: str | Path, episode_no: int
) -> dict[str, tuple[float, float, float, float]]:
    """读取 Stage 3 的 ``focus_region``（可选，缺失就返回空映射）。

    ``focus_region`` 描述画面里最值得停留的区域，Stage 7 做运镜时可据此微调；
    缺失不影响时间轴编排。
    """
    path = vision_path_for(series_dir, episode_no)
    if not path.is_file():
        return {}
    try:
        vision = load_model(VisionWindowOutput, path)
    except Exception:
        return {}
    regions: dict[str, tuple[float, float, float, float]] = {}
    for panel in vision.panels:
        if panel.focus_region:
            regions[str(panel.panel_id)] = tuple(float(v) for v in panel.focus_region)
    return regions


# --------------------------------------------------------------------------
# 音效事件（Patch v3.1 Patch 11 B3）
# --------------------------------------------------------------------------
def load_panel_sfx_lists(
    series_dir: str | Path, episode_no: int
) -> dict[str, list[str]]:
    """读取 Stage 3 的 ``sfx_list``（可选，缺失就返回空映射）。

    这是音效事件的**兜底**来源：beat 自己没写 ``sfx_cue`` 时，
    才来这里按保守关键词猜（Patch v3.1 Patch 11 B3）。
    """
    path = vision_path_for(series_dir, episode_no)
    if not path.is_file():
        return {}
    try:
        vision = load_model(VisionWindowOutput, path)
    except Exception:
        return {}
    result: dict[str, list[str]] = {}
    for panel in vision.panels:
        items = [
            str(item)
            for item in (getattr(panel, "sfx_list", None) or [])
            if str(item).strip()
        ]
        if items:
            result[str(panel.panel_id)] = items
    return result


def resolve_sfx_key(
    beat: Any,
    panel_sfx_map: Mapping[str, Sequence[str]] | None = None,
) -> str | None:
    """决定某条 beat 触发哪个音效（Patch v3.1 Patch 11 B3）。

    主来源是 beat 自己写的 ``sfx_cue``；没写（或写成 ``none``）时，
    才用画面 ``sfx_list`` 的关键词兜底，且必须命中关键词才触发。
    """
    cue = str(getattr(beat, "sfx_cue", "") or "").strip().lower()
    if cue and cue != "none":
        return cue
    if not panel_sfx_map:
        return None

    resolver = PanelIdResolver(panel_sfx_map.keys())
    for raw_id in getattr(beat, "target_panel_ids", []) or []:
        panel_id = str(raw_id)
        items = panel_sfx_map.get(panel_id)
        if items is None:
            canonical = resolver.resolve(panel_id)
            items = panel_sfx_map.get(canonical) if canonical else None
        if not items:
            continue
        for item in items:
            text = str(item)
            for key, keywords in SFX_KEYWORD_MAP.items():
                if any(keyword in text for keyword in keywords):
                    return key
    return None


def select_sfx_events(
    candidates: Sequence[tuple[int, str] | tuple[int, str, str]],
    *,
    min_gap_ms: int = SFX_MIN_GAP_MS,
    max_events: int = SFX_MAX_EVENTS,
    inline_min_gap_ms: int = SFX_INLINE_MIN_GAP_MS,
    inline_cross_gap_ms: int = SFX_INLINE_CROSS_GAP_MS,
    inline_max_events: int = SFX_INLINE_MAX_EVENTS,
    dropped: list[dict[str, Any]] | None = None,
) -> list[SfxEvent]:
    """把候选音效按时间排序后做节流（最小间隔 + 数量上限）。

    * 任意两条保留的**整句级**事件间隔必须 ``>= min_gap_ms``（默认 6000ms）；
    * 整句级整话最多 ``max_events`` 条（默认 8 条）——这条限制保证音效是
      「点睛」而不是「背景」，连着响会把解说压没。

    **Patch v4.41：区分来源，句内内联音效优先。**

    候选可以是 ``(start_ms, key)``（等价于 ``(start_ms, key, "beat")``）
    或 ``(start_ms, key, source)``，``source`` 取 ``"beat"`` / ``"inline"``。

    * ``inline``（``tts_text`` 里的 ``[sfx:key]`` 标签）是**显式编排**的精确落点，
      所以它**不与整句级音效共用 6000ms 节流**——否则它会被整句级音效挤掉
      （整句级落点通常更早，内联落点在句中，更容易被节流丢弃）。
      内联之间只需间隔 ``inline_min_gap_ms``（默认 1200ms，不重叠即可）。
    * ``beat``（整句级 ``sfx_cue`` / 关键词兜底）仍走原来的 6000ms 节流，
      但落在内联音效 ``inline_cross_gap_ms``（默认 2000ms）范围内时会让位——
      内联是作者明确要的点睛，优先级更高。

    **Patch v4.83：额度彻底分开 + 丢弃留痕。**

    * 以前两条规则**共享** ``max_events`` 这一个额度：作者在第 9 句之后写的
      ``[sfx:key]`` 会被整句级额度连坐砍掉，而且**日志一声不吭**——
      实测一话 28 条内联只排进 8 条，后面的作者编排的音效全部消失。
      现在内联有自己的额度 ``inline_max_events``（默认 64），整句级仍占
      ``max_events``，两者互不占用。
    * 被丢弃的条目会写进 ``dropped``（带原因），由调用方记进时间轴并打日志——
      「我加了音效但成片没有」必须立刻可见，不能靠猜。
    """
    inline_candidates: list[tuple[int, str]] = []
    beat_candidates: list[tuple[int, str]] = []
    for item in candidates:
        start = int(item[0])
        key = str(item[1] or "").strip().lower()
        source = str(item[2]).strip().lower() if len(item) > 2 else "beat"
        if not key or key == "none":
            continue
        if source == "inline":
            inline_candidates.append((start, key))
        else:
            beat_candidates.append((start, key))

    limit = max(0, int(max_events))
    inline_limit = max(0, int(inline_max_events))

    def _drop(start: int, key: str, source: str, reason: str) -> None:
        if dropped is None:
            return
        dropped.append(
            {
                "sfx_key": key,
                "start_ms": int(start),
                "source": source,
                "reason": reason,
            }
        )

    # ---- 第一轮：内联音效（作者显式编排，用自己的额度）----
    kept_inline: list[SfxEvent] = []
    last_inline: int | None = None
    for start, key in sorted(inline_candidates, key=lambda item: (item[0], item[1])):
        if len(kept_inline) >= inline_limit:
            # 不用 break：后面还有别的候选，要逐条留痕。
            _drop(start, key, "inline", "max_events")
            continue
        if last_inline is not None and start - last_inline < int(inline_min_gap_ms):
            _drop(start, key, "inline", "min_gap")
            continue
        kept_inline.append(SfxEvent(sfx_key=key, start_ms=start, source="inline"))
        last_inline = start

    # ---- 第二轮：整句级音效（原节流规则，遇到内联让位；额度与内联分开）----
    kept_beat: list[SfxEvent] = []
    last_beat: int | None = None
    for start, key in sorted(beat_candidates, key=lambda item: (item[0], item[1])):
        if len(kept_beat) >= limit:
            _drop(start, key, "beat", "max_events")
            continue
        if last_beat is not None and start - last_beat < int(min_gap_ms):
            _drop(start, key, "beat", "min_gap")
            continue
        if any(abs(start - event.start_ms) < int(inline_cross_gap_ms) for event in kept_inline):
            # 内联音效优先：这一处让给它。
            _drop(start, key, "beat", "yield_to_inline")
            continue
        kept_beat.append(SfxEvent(sfx_key=key, start_ms=start, source="beat"))
        last_beat = start

    events = kept_inline + kept_beat
    events.sort(key=lambda event: (int(event.start_ms), str(event.sfx_key)))
    return events


# --------------------------------------------------------------------------
# 时间轴编排
# --------------------------------------------------------------------------
def text_card_panel_ids(series_dir: str | Path, episode_no: int) -> set[str]:
    """判定本话哪些面板是「纯文字卡」（章节标题条 / 白底黑字 PPT）。

    读 Stage 3 的 ``03_vision/vision.json``，按**内容**判据识别（而不是模型
    自己打的 ``is_pure_text_card`` 标记——模型常常漏标）。

    读不到 / 解析失败一律返回空集合：宁可放过，也不要因为旧产物格式变化
    把整话的时间轴判废。
    """
    path = vision_path_for(series_dir, episode_no)
    if not path.is_file():
        return set()
    try:
        vision = load_model(VisionWindowOutput, path)
    except Exception:  # noqa: BLE001 - 视觉结果读不到就不过滤
        return set()
    try:
        from stages.s3_vision import is_text_only_card
    except Exception:  # noqa: BLE001 - 同上
        return set()
    return {
        panel.panel_id
        for panel in vision.panels
        if panel.panel_id and is_text_only_card(panel)
    }


def _nearest_scoped_panel(
    scope: PanelScope,
    index: PanelIndex,
    target_panel_ids: Sequence[str],
    scene_id: str | None = None,
) -> PanelMeta | None:
    """在编排范围内找出与目标分镜**序位最接近**、且磁盘上真实存在的一格。

    Patch v4.32：当一句解说的目标分镜全被剔除（编排范围外）时，不能默默
    换成上一句的画面（画面与解说对不上），而要换成编排范围内离原目标最近
    的那一格，保证「这句讲的就是这一格」。

    **与写回层保持同一口径**：先看这句归属的那一幕（``scene_id``）在编排里
    有哪些分镜，优先用同幕的（画面与这一幕的叙事一致）；同幕没有可用分镜时
    才退回「序位最近」的一格。
    """
    candidates: list[tuple[int, int, str, PanelMeta]] = []
    for allowed_id in scope.ordered_allowed():
        panel = index.resolve(allowed_id)
        if panel is None:
            continue
        number = trailing_number(panel.panel_id)
        if number is None:
            continue
        candidates.append((number, 0, str(panel.panel_id), panel))
    if not candidates:
        return None
    by_id = {item[2]: item for item in candidates}
    # 同幕优先：这一句本来就属于这一幕，画面与叙事才对得上。
    for scene_panel_id in scope.scene_panels(scene_id):
        hit = by_id.get(scene_panel_id)
        if hit is not None:
            return hit[3]
    targets = [trailing_number(pid) for pid in target_panel_ids]
    targets = [t for t in targets if t is not None]
    if not targets:
        return candidates[0][3]
    best = min(
        candidates,
        key=lambda item: (min(abs(item[0] - t) for t in targets), item[0]),
    )
    return best[3]


def build_timeline(
    *,
    episode_id: str,
    script: NarrationScript,
    audios: Sequence[AudioClipMeta],
    panels: Sequence[PanelMeta],
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    focus_regions: Mapping[str, tuple[float, float, float, float]] | None = None,
    panel_sfx_map: Mapping[str, Sequence[str]] | None = None,
    panel_scope: PanelScope | None = None,
    enable_scene_transitions: bool = False,
    scene_transition_default: str = "fadeblack",
    scene_transition_duration_ms: int = 250,
    scene_transition_memory: str = "fadewhite",
) -> RenderTimeline:
    """按 Audio-First 规则编排时间轴。

    **分配规则**

    1. 音频按 ``audios`` 的顺序串行排布（Stage 5 的产出顺序即成片播放顺序）；
    2. 第 i 段的起点 = 上一段终点 + 上一段 ``pause_after_ms``（停顿落在下一句之前），
       起点向上对齐到帧栅格（30fps → 33ms），保证串行且不重叠；
    3. 某条 beat 的 ``target_panel_ids`` 有多张面板时，该 beat 的画面时长**按面板数平均分**，
       每段画面至少 1 帧（``1000 // fps`` 毫秒）；面板不够分时自动减少画面数量；
    4. beat 匹配不到面板时**复用上一张面板**，保持画面连续，不产生空 scene；
    5. 字幕一条 beat 一条，文本取 ``narration_text`` **原样**，起止时间与该 beat 的音频一致。

    **帧对齐取舍**：只有「切点」（每句起点、每段画面边界）落在 33ms 栅格上，
    音频/字幕的**终点**保留真实毫秒（``start + 真实时长``），
    这样字幕与语音严格对齐，同时渲染端按帧切片不会抖动。

    **Patch v4.32：镜头编排范围收口**。``panel_scope`` 来自镜头编排页
    （``04_script/storyboard.json``）**启用幕**引用的分镜集合，是「用户在分镜里
    选过的画面」的唯一权威口径。传入后：

    * 指向编排范围外分镜的 target 会被丢弃（不再渲染用户没选过的画面）；
    * 一句的所有 target 都被丢弃时，回退到**编排范围内序位最接近**的一格
      （而不是上一句的画面），保证「这句讲的就是这一格」；
    * ``panel_scope`` 为 ``None`` 或空范围（没有编排文件 / 没有启用幕）时，
      行为与 Patch v4.32 之前完全一致（向后兼容）。
    """
    fps = max(1, int(fps))
    grid = frame_ms(fps)
    width = int(width)
    height = int(height)

    beats_by_id: dict[str, Any] = {}
    for beat in getattr(script, "beats", []) or []:
        beat_id = str(getattr(beat, "beat_id", "") or "")
        if beat_id:
            beats_by_id[beat_id] = beat

    index = PanelIndex(panels)
    if not index:
        raise TimelineError("没有可用面板，无法编排时间轴（Stage 2 面板目录为空）")

    # Patch v4.32：镜头编排范围（启用幕引用的分镜）是唯一权威口径。
    scope_active = panel_scope is not None and not panel_scope.is_empty

    regions: dict[str, tuple[float, float, float, float]] = {
        str(key): tuple(float(v) for v in value)  # type: ignore[misc]
        for key, value in (focus_regions or {}).items()
    }

    # ---- 第一轮：按音频串行规划每个 beat 的时间区间与画面分配 ----
    plans: list[dict[str, Any]] = []
    previous_panel: PanelMeta | None = None
    cursor = 0
    last_end = 0
    last_pause = 0

    for audio in audios:
        beat = beats_by_id.get(str(audio.beat_id))
        duration = max(0, int(audio.duration_ms))
        pause = max(0, int(audio.pause_after_ms or 0))
        if duration <= 0:
            # 没有真实时长的音频段无法排布（Audio-First 不允许用估值兜底）。
            cursor += pause
            continue

        beat_start = align_up(cursor, fps)
        beat_end = beat_start + duration

        # ---- 选画面 ----
        chosen: list[PanelMeta] = []
        dropped_out_of_scope: list[str] = []
        if beat is not None:
            for panel_id in getattr(beat, "target_panel_ids", []) or []:
                panel = index.resolve(panel_id)
                if panel is None:
                    continue
                # Patch v4.32：镜头编排页启用幕引用的分镜才是「用户选过的画面」，
                # 编排范围外的引用一律不渲染（成片里不该出现用户没选过的画面）。
                if scope_active and not panel_scope.allows(panel.panel_id):
                    dropped_out_of_scope.append(panel.panel_id)
                    continue
                chosen.append(panel)
        if not chosen and scope_active:
            # 这一句的目标全在编排范围外 → 换成编排范围内同幕（优先）或序位最近的一格，
            # 保证「这句讲的就是这一格」，而不是默默换成上一句的画面。
            replacement = _nearest_scoped_panel(
                panel_scope,
                index,
                list(getattr(beat, "target_panel_ids", []) or []) if beat is not None else [],
                scene_id=(
                    str(getattr(beat, "scene_id", "") or "") or None
                    if beat is not None
                    else None
                ),
            )
            if replacement is not None:
                chosen = [replacement]
        if not chosen:
            # 没有可用面板 → 复用上一张，保持画面连续（不产生空 scene）。
            chosen = [previous_panel] if previous_panel is not None else [index.panels[0]]
        if dropped_out_of_scope:
            print(
                f"[s6_timeline] {audio.beat_id} 的目标分镜 {sorted(set(dropped_out_of_scope))} "
                "不在镜头编排范围内，已剔除",
                file=sys.stderr,
            )

        # ---- 该 beat 内部按帧切分画面（每段至少 1 帧）----
        total_frames = max(1, duration // grid)
        count = max(1, min(len(chosen), total_frames))
        chosen = chosen[:count]
        base, remainder = divmod(total_frames, count)
        scene_frames = [base + (1 if i < remainder else 0) for i in range(count)]

        plans.append(
            {
                "audio": audio,
                "beat": beat,
                "start": beat_start,
                "end": beat_end,
                "panels": chosen,
                "frames": scene_frames,
            }
        )
        previous_panel = chosen[-1]
        last_end = beat_end
        last_pause = pause
        cursor = beat_end + pause

    # ---- 第二轮：生成 scene 与字幕 ----
    # 总时长 = 末段音频终点 + 末段停顿（停顿也是成片的一部分，不能凭空消失）。
    total_duration = last_end + last_pause if plans else 0
    scenes: list[TimelineScene] = []
    subtitles: list[SubtitleLine] = []
    for order, plan in enumerate(plans):
        beat_start = int(plan["start"])
        beat_end = int(plan["end"])
        audio = plan["audio"]
        beat = plan["beat"]
        panels_of_beat: list[PanelMeta] = plan["panels"]
        frames_of_beat: list[int] = plan["frames"]

        offset = 0
        for order_in_beat, (panel, frames) in enumerate(zip(panels_of_beat, frames_of_beat)):
            scene_start = beat_start + offset
            offset += int(frames) * grid
            if order_in_beat == len(frames_of_beat) - 1:
                # 最后一个画面延伸到「下一句的起点」：停顿期间画面不中断，避免黑屏；
                # 整条时间轴的最后一段延伸到总时长，保证画面覆盖到片尾。
                next_start = (
                    int(plans[order + 1]["start"])
                    if order + 1 < len(plans)
                    else total_duration
                )
                scene_end = max(next_start, scene_start + grid)
            else:
                scene_end = scene_start + int(frames) * grid
            focus_region, focus_band = _focus_for_beat(
                beat, regions, panel, index
            )
            scenes.append(
                TimelineScene(
                    scene_index=len(scenes),
                    beat_id=str(audio.beat_id),
                    panel_id=index.canonical_id(panel),
                    image_path=str(getattr(panel, "image_path", "") or ""),
                    start_ms=scene_start,
                    end_ms=scene_end,
                    duration_ms=scene_end - scene_start,
                    motion=_motion_of(beat),
                    focus_region=focus_region,
                    focus_band=focus_band,
                )
            )

        # ---- 字幕：一条 beat 一条，文本取 narration_text 原样 ----
        if beat is not None:
            narration = str(getattr(beat, "narration_text", "") or "")
            if narration:
                subtitles.append(
                    SubtitleLine(
                        index=len(subtitles) + 1,
                        beat_id=str(audio.beat_id),
                        text=narration,
                        start_ms=beat_start,
                        end_ms=beat_end,
                    )
                )

    total_duration = last_end + last_pause if plans else 0

    # Patch v4.30：同格连续平移场景按句长比例切分接力区间（首尾相接，不再一句一甩）。
    _assign_pan_relay(scenes)

    # Patch v4.60：幕间转场分配（开关关闭时**不做任何事**，历史行为逐字不变）。
    if enable_scene_transitions:
        _assign_scene_transitions(
            scenes,
            beats_by_id=beats_by_id,
            default_kind=scene_transition_default,
            duration_ms=scene_transition_duration_ms,
            memory_kind=scene_transition_memory,
            fps=fps,
        )

    # ---- 音效事件（Patch v3.1 Patch 11 B3）----
    # 主来源：beat.sfx_cue；兜底：画面 sfx_list 的保守关键词。
    #
    # Patch v4.40：句内内联音效（``[sfx:key]``）**优先**——它的落点按真实子段
    # 耗时算到了毫秒，比整句级的 ``sfx_position`` 粗锚点精确得多；
    # 一句只要带了内联音效，就不再重复触发 beat 级 ``sfx_cue`` 兜底
    # （否则同一声效会在同一句里响两次）。
    sfx_candidates: list[tuple[int, str, str]] = []
    for plan in plans:
        beat = plan["beat"]
        if beat is None:
            continue
        audio = plan["audio"]
        inline_sfx = list(getattr(audio, "inline_sfx", None) or [])
        if inline_sfx:
            for item in inline_sfx:
                key = str(getattr(item, "sfx_key", "") or "").strip()
                if not key:
                    continue
                offset = max(0, int(getattr(item, "offset_ms", 0) or 0))
                sfx_candidates.append((int(plan["start"]) + offset, key, "inline"))
            continue
        key = resolve_sfx_key(beat, panel_sfx_map)
        if key:
            position = str(getattr(beat, "sfx_position", "start") or "start")
            duration_ms = int(getattr(audio, "duration_ms", 0) or 0)
            if position == "mid":
                offset = duration_ms // 2
            elif position == "end":
                offset = max(0, duration_ms - SFX_POSITION_TAIL_OFFSET_MS)
            else:
                offset = 0
            sfx_candidates.append((int(plan["start"]) + offset, key, "beat"))
    # Patch v4.83：被丢弃的音效必须留痕——「作者写了 [sfx:key] 但成片没有」
    # 这件事要一眼可见，而不是靠猜。
    dropped_sfx: list[dict[str, Any]] = []
    sfx_events = select_sfx_events(sfx_candidates, dropped=dropped_sfx)
    if dropped_sfx:
        detail = "；".join(
            f"{item.get('sfx_key')}@{item.get('start_ms')}ms"
            f"（{item.get('source')}/{item.get('reason')}）"
            for item in dropped_sfx[:12]
        )
        print(
            f"[s6_timeline] {len(dropped_sfx)} 条音效未进成片（额度/间隔/让位）：{detail}"
            f"{' …' if len(dropped_sfx) > 12 else ''}",
            file=sys.stderr,
        )

    # Patch v4.81：零时长的音频片段**不进时间轴**。
    # 上面的排布循环对 ``duration_ms <= 0`` 的片段是直接 ``continue`` 的——它既没有
    # 画面落点也没有字幕，但它仍然留在 ``audios`` 列表里。Stage 7 拿到这种
    # 「有音频条目、没场景」的片段时，找不到落点就会兜底到 0 秒，于是它的声音
    # 被插到**片头**（画面与字幕都没有，位置还错位）。这里在源头把它剔掉，
    # 并打一条日志，让「少了一句配音」变成看得见的事实。
    playable: list[AudioClipMeta] = []
    dropped: list[str] = []
    for clip in audios:
        if int(getattr(clip, "duration_ms", 0) or 0) > 0:
            playable.append(clip)
        else:
            dropped.append(str(getattr(clip, "beat_id", "") or ""))
    if dropped:
        print(
            f"[s6_timeline] {len(dropped)} 条音频时长为 0（{', '.join(dropped[:8])}"
            f"{' …' if len(dropped) > 8 else ''}），不排布也不进时间轴",
            file=sys.stderr,
        )

    return RenderTimeline(
        episode_id=episode_id,
        width=width,
        height=height,
        fps=fps,
        total_duration_ms=total_duration,
        scenes=scenes,
        audios=list(playable),
        subtitles=subtitles,
        sfx_events=sfx_events,
        # Patch v4.83：落盘被丢弃的音效清单，供审核台/排查直接看。
        sfx_dropped=dropped_sfx,
        # Patch v4.81：落剧本指纹，供 Stage 7 出片前做「时间轴与剧本同源」校验。
        script_hash=compute_script_content_hash(script),
    )


def _motion_of(beat: Any) -> CameraMotion:
    """取 beat 的运镜；缺失时回退 ``static``。"""
    motion = getattr(beat, "motion", None) if beat is not None else None
    if isinstance(motion, CameraMotion):
        return motion
    if isinstance(motion, str) and motion:
        try:
            return CameraMotion(motion)
        except ValueError:
            return CameraMotion.STATIC
    return CameraMotion.STATIC


#: Patch v4.30：接力扫镜适用的平移运镜名单。
_PAN_MOTIONS = ("pan_down", "pan_up", "pan_left", "pan_right")
#: Patch v4.30：相邻接力段之间的衔接余量（两侧各留一半，避免切镜时硬跳）。
_PAN_RELAY_OVERLAP = 0.05
#: Patch v4.31：反向平移——行程方向与「0 → 1」相反，接力段必须倒序切分。
#:
#: ``pan_right`` / ``pan_down`` 从 0 走向 1；``pan_left`` / ``pan_up`` 从 1 走向 0，
#: 若仍按正序切段，镜头会在切句时「跳回开头」，观感是折返而不是接力。
_REVERSE_PAN_MOTIONS = ("pan_left", "pan_up")


def _scene_pan_motion(scene: TimelineScene) -> str:
    """取场景的平移运镜名（小写）；非平移返回空串。"""
    raw = getattr(scene.motion, "value", scene.motion)
    return str(raw or "").strip().lower()


def _assign_pan_relay(scenes: list[TimelineScene]) -> None:
    """为「连续共享同一分镜且**同一平移方向**」的相邻场景组切分接力区间。

    **为什么要接力**：同一张图连续讲两三句时，如果每句都从头顶重新扫一遍，
    观众看到的就是「一句一甩」，画面被割裂。这里把整条行程按各句时长比例切成
    若干段，逐句写入 ``pan_start_ratio`` / ``pan_end_ratio``；Stage 7 让每句
    从自己那一段的起点出发，于是镜头一路往下走，首尾相接。

    相邻段之间留 :data:`_PAN_RELAY_OVERLAP` 的衔接余量：下一段略微提前起手，
    切镜时画面是「接上」而不是「跳一下」。

    **Patch v4.31 的两条收紧**：

    1. 只对「同方向」的连续平移接力——``pan_right`` 接 ``pan_right`` 可以接，
       但 ``pan_right`` 后面接 ``pan_left`` 是折返，必须断开各自从整段开始。
    2. 反向运镜（``pan_left`` / ``pan_up``）按 ``1.0 → 0.0`` **倒序**切段，
       避免接力时镜头跳回开头。
    """
    group: list[TimelineScene] = []
    group_motion: str = ""

    def flush() -> None:
        if len(group) < 2:
            group.clear()
            return
        durations = [max(1, int(scene.duration_ms)) for scene in group]
        total = float(sum(durations)) or 1.0
        cursor = 0.0
        reverse = group_motion in _REVERSE_PAN_MOTIONS
        for scene, duration in zip(group, durations):
            start = cursor / total
            cursor += duration
            end = min(1.0, cursor / total)
            if reverse:
                # 反向运镜：整条行程是 1 → 0，接力段必须倒序切。
                start, end = 1.0 - end, 1.0 - start
            scene.pan_start_ratio = max(0.0, start - _PAN_RELAY_OVERLAP / 2)
            scene.pan_end_ratio = min(1.0, end + _PAN_RELAY_OVERLAP / 2)
        group.clear()

    for scene in scenes:
        motion = _scene_pan_motion(scene)
        if motion in _PAN_MOTIONS and (
            not group
            or (group[-1].panel_id == scene.panel_id and group_motion == motion)
        ):
            group.append(scene)
            group_motion = motion
            continue
        flush()
        if motion in _PAN_MOTIONS:
            group.append(scene)
            group_motion = motion
    flush()


# --------------------------------------------------------------------------
# Patch v4.60：幕间转场分配
# --------------------------------------------------------------------------
#: Patch v4.60：允许的幕间转场类型（与 FFmpeg xfade 的 transition 名对齐）。
TRANSITION_KINDS = ("none", "fade", "fadeblack", "fadewhite", "dissolve")
#: Patch v4.60：高燃动作连招的音效提示——命中就保持硬切（动作段不能被转场稀释）。
_ACTION_SFX_CUES = frozenset({"crash", "whoosh", "door_slam", "heart_thump", "footstep"})
#: Patch v4.60：回忆/独白转折的文本线索（命中给亮场转场）。
_MEMORY_HINTS = ("回忆", "想起", "记得", "当年", "曾经", "记忆")


def _scene_motion_name(scene: TimelineScene) -> str:
    """取场景运镜名（小写）；非枚举时退化为字符串本身。"""
    return str(getattr(scene.motion, "value", scene.motion) or "").strip().lower()


def _beat_scene_key(beat: Any, scene: TimelineScene) -> str:
    """幕归属键。

    优先用 beat 的 ``scene_id``（镜头组 / 幕）；剧本里没有幕信息时退回
    「面板 ID」——换面板即换幕，观感上等价。
    """
    scene_id = ""
    if beat is not None:
        scene_id = str(getattr(beat, "scene_id", "") or "").strip()
    if scene_id:
        return f"sc:{scene_id}"
    return f"panel:{scene.panel_id}"


def _is_memory_turn(beat: Any) -> bool:
    """判断这句是不是「回忆 / 内心独白」转折。

    * ``focus_hint="top"`` = 黑框内心独白（Stage 4 的既有语义）；
    * 解说词里出现「回忆 / 想起 / 当年 …」等回忆线索。
    """
    if beat is None:
        return False
    if str(getattr(beat, "focus_hint", "") or "") == "top":
        return True
    text = str(getattr(beat, "narration_text", "") or "")
    return any(hint in text for hint in _MEMORY_HINTS)


def _assign_scene_transitions(
    scenes: list[TimelineScene],
    *,
    beats_by_id: Mapping[str, Any] | None = None,
    default_kind: str = "fadeblack",
    duration_ms: int = 250,
    memory_kind: str = "fadewhite",
    fps: int = DEFAULT_FPS,
) -> None:
    """按「幕」为单位给场景分配幕间转场（Patch v4.60）。

    **规则**（Stage 6 只负责**决定**，Stage 7 只负责**执行**）：

    1. 同一 ``beat`` 内部（一句对应多格画面）→ 硬切 ``none``；
    2. 接力扫镜（同格连续平移，写了 ``pan_start_ratio`` / ``pan_end_ratio``）
       → 硬切 ``none``（转场会把接力行程打断）；
    3. 高燃动作连招（``shake`` 运镜或动作类 ``sfx_cue``）→ 硬切 ``none``；
    4. 跨幕（幕归属键变化）→ 默认 ``fadeblack``；
    5. 跨幕且本句是回忆 / 独白转折 → ``fadewhite``（亮场转场）。

    时长取 ``min(用户配置, 前一场时长, 后一场时长)`` 并向下对齐到帧栅格，
    保证 xfade 的重叠帧既不越界也不出现半帧。
    """
    if not scenes:
        return
    beats = dict(beats_by_id or {})
    grid = max(1, frame_ms(fps))
    kind_default = default_kind if default_kind in TRANSITION_KINDS else "fadeblack"
    kind_memory = memory_kind if memory_kind in TRANSITION_KINDS else "fadewhite"

    previous_key: str | None = None
    for index, scene in enumerate(scenes):
        beat = beats.get(scene.beat_id)
        if index == 0:
            scene.transition_in = "none"
            scene.transition_duration_ms = 0
            previous_key = _beat_scene_key(beat, scene)
            continue

        previous = scenes[index - 1]
        kind = "none"
        if scene.beat_id != previous.beat_id:
            pan_relay = any(
                value is not None
                for value in (
                    previous.pan_start_ratio,
                    previous.pan_end_ratio,
                    scene.pan_start_ratio,
                    scene.pan_end_ratio,
                )
            )
            action_beat = (
                _scene_motion_name(previous) == "shake"
                or _scene_motion_name(scene) == "shake"
                or str(getattr(beat, "sfx_cue", "") or "") in _ACTION_SFX_CUES
            )
            current_key = _beat_scene_key(beat, scene)
            if (
                not pan_relay
                and not action_beat
                and (previous_key is None or current_key != previous_key)
            ):
                kind = kind_memory if _is_memory_turn(beat) else kind_default

        scene.transition_in = kind
        if kind == "none":
            scene.transition_duration_ms = 0
        else:
            limit = min(
                max(0, int(duration_ms)),
                max(0, int(previous.duration_ms)),
                max(0, int(scene.duration_ms)),
            )
            aligned = (limit // grid) * grid
            if aligned >= grid:
                scene.transition_duration_ms = aligned
            else:
                scene.transition_in = "none"
                scene.transition_duration_ms = 0
        previous_key = _beat_scene_key(beat, scene)


def _focus_for(
    regions: Mapping[str, tuple[float, float, float, float]],
    panel: PanelMeta,
    index: PanelIndex,
) -> tuple[float, float, float, float] | None:
    """按「规范 ID → 原始 panel_id」的顺序查 ``focus_region``（查不到就 None）。"""
    for key in (
        index.canonical_id(panel),
        str(getattr(panel, "panel_id", "") or ""),
    ):
        if key and key in regions:
            return regions[key]
    return None


def _focus_for_beat(
    beat: Any,
    regions: Mapping[str, tuple[float, float, float, float]],
    panel: PanelMeta,
    index: PanelIndex,
) -> tuple[tuple[float, float, float, float] | None, bool]:
    """按 beat 的 ``focus_hint`` 决定镜头取景带（Patch v2.6-5）。

    * ``focus_hint="full"``：沿用 Stage 3 的主体框（``focus_region``），
      ``focus_band=False``，渲染端不做任何裁切（原图完整居中）；
    * ``focus_hint="top"/"bottom"/"center"``：改成对应的横向取景带，
      ``focus_band=True``，渲染端据此把镜头往上/往下/往中间偏移。

    一格多句时（黑框内心独白走 ``top``、人物口头对白走 ``bottom``），
    两条 beat 指向同一张面板但取景不同，时间轴因此可以一镜多景。
    """
    hint = str(getattr(beat, "focus_hint", "full") or "full").lower()
    band = FOCUS_BANDS.get(hint)
    if band is None:
        return _focus_for(regions, panel, index), False
    return band, True


def build_timeline_from_workspace(
    series_dir: str | Path,
    episode_no: int,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    enable_scene_transitions: bool = False,
    scene_transition_default: str = "fadeblack",
    scene_transition_duration_ms: int = 250,
    scene_transition_memory: str = "fadewhite",
) -> RenderTimeline:
    """从工作区读齐 Stage 2/3/4/5 的产物并编排时间轴。

    缺 ``04_script/script.json`` 或缺音频清单（且无 wav 可兜底）时抛
    :class:`TimelineError`，错误信息写清缺哪一个文件。
    """
    script_path = script_path_for(series_dir, episode_no)
    if not script_path.is_file():
        raise TimelineError(
            f"缺少解说稿：{script_path}（Stage 4 尚未产出，无法编排时间轴）"
        )
    try:
        script = load_model(NarrationScript, script_path)
    except Exception as exc:
        raise TimelineError(f"解说稿解析失败：{script_path}（{exc}）") from exc

    audios = load_audio_manifest(series_dir, episode_no)
    if not audios:
        raise TimelineError(
            f"音频清单为空：{audio_manifest_path_for(series_dir, episode_no)}"
            "（Stage 5 尚未产出任何音频，无法按 Audio-First 规则编排时间轴）"
        )

    panels = scan_panels(panel_dir_for(series_dir, episode_no))
    if not panels:
        raise TimelineError(
            f"没有可用面板：{panel_dir_for(series_dir, episode_no)}"
            "（Stage 2 尚未产出面板图，无法编排时间轴）"
        )

    # Patch v4.20：纯文字卡（章节标题条 / 白底黑字）永远不进成片。
    #
    # Stage 4 的候选池与分镜编排已经把它们剔掉，正常流程走不到这里；
    # 这一层是给「旧脚本里还留着对纯文字卡的引用」兜底——历史产物里
    # 出现过粉色标题条被当成画面插进 b9 与 b10 之间的情况。剔除后，
    # 那一拍会自动回退到上一张画面（build_timeline 的兜底规则），
    # 不会多出一帧文字条。
    text_card_ids = text_card_panel_ids(series_dir, episode_no)
    if text_card_ids:
        panels = [panel for panel in panels if panel.panel_id not in text_card_ids]
        print(
            f"[s6_timeline] 剔除纯文字卡面板：{sorted(text_card_ids)}",
            file=sys.stderr,
        )

    # Patch v4.23：出版方水印条 / 画格缝隙这类**超扁窄条**永远不进成片。
    #
    # 实测 wt_5081 第 5 话：``p_088`` 是 690×61 的出版方水印白条（只有
    # "IAFDAM MEDIA" 角标）。Stage 2 的装饰条判据因为水印 logo 顶高边缘密度
    # 而漏判，Stage 3 的多图批窗又把它串味成了相邻格的翻版，于是它混进
    # b80 的分镜列表，在 b80 与 b81 之间渲染成整整一帧灰底画面。这里按
    # **几何**兜底：旧脚本重跑时间轴也不会再多出那一帧。
    try:
        from stages.s3_vision import is_ultra_thin_panel_geometry
    except Exception:  # noqa: BLE001 - 判据读不到就不过滤
        is_ultra_thin_panel_geometry = None  # type: ignore[assignment]
    if is_ultra_thin_panel_geometry is not None:
        ultra_thin_ids = {
            panel.panel_id
            for panel in panels
            if is_ultra_thin_panel_geometry(panel.width, panel.height)
        }
        if ultra_thin_ids:
            panels = [panel for panel in panels if panel.panel_id not in ultra_thin_ids]
            print(
                f"[s6_timeline] 剔除超扁窄条面板：{sorted(ultra_thin_ids)}",
                file=sys.stderr,
            )

    focus_regions = load_focus_regions(series_dir, episode_no)
    # Patch v3.1 Patch 11 B3：画面音效描述（sfx_cue 缺失时的兜底来源）。
    panel_sfx_map = load_panel_sfx_lists(series_dir, episode_no)

    # Patch v4.32：镜头编排范围（启用幕引用的分镜）是「用户选过的画面」的唯一权威。
    # 这里在**渲染层**再兜一次底：即便剧本里有越界引用（历史文件 / 手工改盘），
    # 成片也不会出现用户没在分镜里选过的画面。
    panel_scope = load_panel_scope(_episode_dir(series_dir, episode_no))
    if panel_scope is not None and not panel_scope.is_empty:
        print(
            f"[s6_timeline] 镜头编排范围生效：允许 {len(panel_scope.allowed_panel_ids)} 格分镜",
            file=sys.stderr,
        )

    return build_timeline(
        episode_id=str(script.episode_id or f"ep_{episode_no:03d}"),
        script=script,
        audios=audios,
        panels=panels,
        width=width,
        height=height,
        fps=fps,
        focus_regions=focus_regions,
        panel_sfx_map=panel_sfx_map,
        panel_scope=panel_scope,
        enable_scene_transitions=enable_scene_transitions,
        scene_transition_default=scene_transition_default,
        scene_transition_duration_ms=scene_transition_duration_ms,
        scene_transition_memory=scene_transition_memory,
    )


# --------------------------------------------------------------------------
# ASS 外挂字幕
# --------------------------------------------------------------------------
def _ass_timestamp(ms: int) -> str:
    """毫秒 → ASS 时间戳（``H:MM:SS.cc``，厘秒精度）。"""
    total_cs = int(round(float(ms) / 10.0))
    total_cs = max(0, total_cs)
    hours, rest = divmod(total_cs, 360000)
    minutes, rest = divmod(rest, 6000)
    seconds, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


def escape_ass_text(text: str) -> str:
    """转义 ASS 正文。

    * ``{`` / ``}`` 是 ASS 的样式覆盖语法，必须转义成 ``\\{`` / ``\\}``，
      否则字幕里的花括号会把后面的文本当成命令解析掉；
    * 真实换行要写成 ``\\N``（ASS 的强制换行），否则多行字幕会挤成一行。
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.replace("{", r"\{").replace("}", r"\}")
    return normalized.replace("\n", r"\N")


def render_ass(
    timeline: RenderTimeline,
    *,
    font_name: str = DEFAULT_FONT_NAME,
    font_size: int | None = None,
    margin_v: int | None = None,
) -> str:
    """生成标准 ASS 字幕文本（外挂字幕交付物）。

    样式：底部居中（``{\\an2}``）+ 淡入淡出（``{\\fad(120,120)}``），
    分辨率按成片锁定为 1080×1920。

    Patch v3.0-8 起按抖音安全分区固定样式：``MarginV=250`` 把单行/双行字幕
    锚定在 ``y ≈ 1530~1670`` 的纯暗区（主画面下沿 1440 之下、抖音原生遮挡区
    1720 之上）；``WrapStyle=0`` 智能均分换行。

    **注意**：本机 ffmpeg 没有 libass，成片字幕由 Stage 7 用 PNG overlay 烧录；
    本文件供外挂播放器 / 剪辑软件 / 平台上传使用。

    **Patch v4.71**：``font_size`` / ``margin_v`` 默认 ``None``，由
    :func:`subtitle_layout` 按 ``timeline.width/height`` 自动选竖屏/横屏版式。
    """
    layout_font_size, layout_margin_v, _margin_h, margin_l, margin_r = subtitle_layout(
        int(timeline.width),
        int(timeline.height),
        font_size=font_size,
        margin_v=margin_v,
    )
    lines: list[str] = [
        "[Script Info]",
        "; 由 Stage 6（Audio-First 时间轴）自动生成，请勿手工编辑",
        "ScriptType: v4.00+",
        f"PlayResX: {int(timeline.width)}",
        f"PlayResY: {int(timeline.height)}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Default,{font_name},{int(layout_font_size)},&H00FFFFFF,&H000000FF,"
            f"&H00121216,&H80000000,0,0,0,0,100,100,0,0,1,4,2,2,"
            f"{margin_l},{margin_r},{int(layout_margin_v)},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for subtitle in timeline.subtitles:
        text = escape_ass_text(subtitle.text)
        lines.append(
            f"Dialogue: 0,{_ass_timestamp(subtitle.start_ms)},"
            f"{_ass_timestamp(subtitle.end_ms)},Default,,0,0,0,,"
            f"{{\\an2}}{{\\fad(120,120)}}{text}"
        )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# 字幕 PNG（供 Stage 7 用 overlay 烧录）
# --------------------------------------------------------------------------
def render_dynamic_ass(
    timeline: RenderTimeline,
    *,
    font_name: str = DEFAULT_FONT_NAME,
    font_size: int | None = None,
) -> str | None:
    """生成带 ``\\kf`` 逐字扫色的动态字幕 ASS（失败返回 ``None``）。

    复用 v4.54 沉淀的**字级时间戳**（``AudioClipMeta.word_timestamps``）：
    有字级时间戳的字幕行才会被拆成逐字 ``{\\kf}`` 扫色，其余行保持普通整行事件。
    任何异常都返回 ``None`` → 调用方回退 :func:`render_ass` 的静态 ASS，
    绝不让字幕交付物因此断档。
    """
    try:
        from core.subtitle_render import build_dynamic_ass
    except Exception:  # pragma: no cover - 取决于是否装了可选依赖
        return None

    words: dict[str, list[WordTimestamp]] = {}
    for audio in timeline.audios:
        stamps = list(getattr(audio, "word_timestamps", None) or [])
        if stamps:
            words[str(audio.beat_id)] = list(stamps)

    try:
        layout_font_size, _margin_v, _margin_h, _margin_l, _margin_r = subtitle_layout(
            int(timeline.width),
            int(timeline.height),
            font_size=font_size,
        )
        return build_dynamic_ass(
            list(timeline.subtitles),
            word_timestamps_by_beat=words,
            width=int(timeline.width),
            height=int(timeline.height),
            font_name=font_name,
            font_size=int(layout_font_size),
        )
    except Exception as exc:  # pragma: no cover - 生成失败回退静态 ASS
        print(f"[s6] 动态字幕 ASS 生成失败，回退静态 ASS：{exc}", file=sys.stderr)
        return None


def render_subtitle_pngs(
    timeline: RenderTimeline,
    out_dir: str | Path,
    *,
    font_name: str = DEFAULT_FONT_NAME,
    font_size: int | None = None,
    margin_v: int | None = None,
    margin_h: int | None = None,
    stroke_width: int = 4,
) -> list[Path]:
    """为每条字幕渲染一张 **1080×1920 RGBA 透明 PNG**。

    文件名 = ``SubtitleLine.index`` 的 4 位补零（``0001.png``），
    Stage 7 用 ``overlay`` 按 ``SubtitleLine.start_ms/end_ms`` 烧录即可。

    Patch v3.0-8：``margin_v=250`` 让文字块下沿落在 ``y=1670``，
    与外挂 ASS 的 ``MarginV`` 保持同一安全分区。

    **Patch v4.71**：三个版式参数默认 ``None``，由 :func:`subtitle_layout`
    按 ``timeline.width/height`` 自动选竖屏 / 横屏基准。
    """
    layout_font_size, layout_margin_v, layout_margin_h, _l, _r = subtitle_layout(
        int(timeline.width),
        int(timeline.height),
        font_size=font_size,
        margin_v=margin_v,
        margin_h=margin_h,
    )
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for subtitle in timeline.subtitles:
        path = target_dir / subtitle_filename(subtitle.index)
        try:
            render_subtitle_png(
                subtitle.text,
                path,
                width=int(timeline.width),
                height=int(timeline.height),
                font_name=font_name,
                font_size=int(layout_font_size),
                margin_v=int(layout_margin_v),
                margin_h=int(layout_margin_h),
                stroke_width=int(stroke_width),
            )
        except SubtitleRenderError as exc:
            raise TimelineError(f"字幕 PNG 渲染失败（第 {subtitle.index} 条）：{exc}") from exc
        paths.append(path)
    return paths


# --------------------------------------------------------------------------
# Stage 6 主流程
# --------------------------------------------------------------------------
def run_stage6(
    series_dir: str | Path,
    episode_no: int,
    *,
    episode_id: str | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    font_name: str = DEFAULT_FONT_NAME,
    font_size: int | None = None,
    enable_scene_transitions: bool = False,
    scene_transition_default: str = "fadeblack",
    scene_transition_duration_ms: int = 250,
    scene_transition_memory: str = "fadewhite",
    enable_dynamic_subtitles: bool = False,
) -> RenderTimeline:
    """执行 Stage 6：编排时间轴 → 落盘 → 产出 ASS 与字幕 PNG。

    落盘内容（``episodes/ep_XXX/06_plan/``）::

        timeline.json
        subtitles.ass
        subtitles/0001.png ...

    返回编排好的 :class:`RenderTimeline`。
    """
    timeline = build_timeline_from_workspace(
        series_dir,
        episode_no,
        width=width,
        height=height,
        fps=fps,
        enable_scene_transitions=enable_scene_transitions,
        scene_transition_default=scene_transition_default,
        scene_transition_duration_ms=scene_transition_duration_ms,
        scene_transition_memory=scene_transition_memory,
    )
    if episode_id:
        timeline = timeline.model_copy(update={"episode_id": str(episode_id)})

    plan_dir = plan_dir_for(series_dir, episode_no)
    plan_dir.mkdir(parents=True, exist_ok=True)

    # 字体前置校验：缺中文字体时立刻报错，而不是先落盘一堆「豆腐块」PNG。
    try:
        resolve_font_path(font_name)
    except SubtitleRenderError as exc:
        raise TimelineError(f"字幕字体不可用：{exc}") from exc

    save_model(timeline, plan_dir / TIMELINE_FILENAME)
    # Patch v4.60：动态字幕开启时，外挂 ASS 改为带 \kf 逐字扫色的版本；
    # 失败则回退静态 ASS（字幕交付物绝不断档）。
    ass_text = render_ass(timeline, font_name=font_name, font_size=font_size)
    if enable_dynamic_subtitles:
        dynamic_ass = render_dynamic_ass(
            timeline, font_name=font_name, font_size=font_size
        )
        if dynamic_ass:
            ass_text = dynamic_ass
    (plan_dir / ASS_FILENAME).write_text(ass_text, encoding="utf-8")
    # 把 ASS 路径挂到时间轴上，Stage 7 渲染时可直接复用（不必再猜目录）。
    timeline = timeline.model_copy(update={"subtitle_ass_path": str(plan_dir / ASS_FILENAME)})
    save_model(timeline, plan_dir / TIMELINE_FILENAME)
    render_subtitle_pngs(
        timeline,
        plan_dir / SUBTITLE_DIR_NAME,
        font_name=font_name,
        font_size=font_size,
    )
    return timeline


__all__ = [
    "ASS_FILENAME",
    "AUDIO_MANIFEST_FILENAME",
    "PLAN_DIR_NAME",
    "SFX_KEYWORD_MAP",
    "SFX_INLINE_CROSS_GAP_MS",
    "SFX_INLINE_MIN_GAP_MS",
    "SFX_MAX_EVENTS",
    "SFX_MIN_GAP_MS",
    "SUBTITLE_DIR_NAME",
    "TIMELINE_FILENAME",
    "TRANSITION_KINDS",
    "TimelineError",
    "align_down",
    "align_up",
    "audio_clips_from_files",
    "audio_dir_for",
    "audio_manifest_path_for",
    "build_timeline",
    "build_timeline_from_workspace",
    "escape_ass_text",
    "frame_count",
    "frame_ms",
    "frames_to_ms",
    "load_audio_manifest",
    "load_focus_regions",
    "load_panel_sfx_lists",
    "ms_to_frames",
    "panel_dir_for",
    "parse_audio_manifest",
    "plan_dir_for",
    "render_ass",
    "render_subtitle_pngs",
    "resolve_sfx_key",
    "run_stage6",
    "scan_panels",
    "script_path_for",
    "select_sfx_events",
    "subtitle_dir_for",
    "subtitle_layout",
    "subtitle_png_path_for",
    "vision_path_for",
    "wav_duration_ms",
]
