"""Stage 7 画面滤镜与编码参数：安全区几何、焦点裁切、pan/zoompan 运镜、视频编码参数拼装。

本模块从 ``stages.s7_renderer`` 拆出，函数体逐字搬移，行为与原单体文件完全一致；
``stages.s7_renderer`` 继续以门面方式重导出这里的全部符号。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from core.schemas import RenderTimeline, TimelineScene

# Patch v4.60：OpenCV 亚像素缓动引擎 / 2.5D 景深 / libass 探测（转发自 s7_motion，
# 上层只需 import s7_filters，不必跨模块知道 s7_motion 的存在）。
#
# 这些名字是**刻意转发**（门面模式）：``s7_renderer`` 从本模块统一取用，
# 免得每个调用方都要知道 s7_motion 的存在。
from stages.s7_parts.s7_motion import (  # noqa: F401
    DEFAULT_DEPTH_STRENGTH,
    MAX_SCENE_FRAME_BYTES,
    MAX_TOTAL_FRAME_BYTES,
    SUBPIXEL_MOTIONS,
    DepthEstimator,
    bake_motion_frames,
    clear_libass_probe_cache,
    estimate_frame_bytes,
    motion_transform,
    probe_libass_support,
    quintic_ease_in_out,
    supports_subpixel,
)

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
#: Patch v4.71 收口：横屏长竖格的「舒适阅读宽度」系数。
#:
#: 横屏安全框 1360×900 太宽：长竖格若按 ``ss_w`` 铺满，成片宽 1360px，
#: 而同段 static / zoom_in 里的普通画格等比适配后只有约 690px 宽，
#: 镜头一切过去就像「突然推近一倍」。这里把竖扫宽度收敛到
#: ``safe_h * 2 * 1.08``（1920×1080 下 = 1944 超采样 px → 成片约 972px），
#: 居中留黑，与相邻镜头的尺寸关系才协调。
LANDSCAPE_TALL_PAN_WIDTH_MARGIN = 1.08
#: 背景固定质感滤镜（规范明文）：同图放大铺满后高斯模糊 + 暗化降饱和，
#: 营造沉浸暗调，彻底消除黑/白边生硬感。
BACKGROUND_BLUR_FILTER = "boxblur=30:4"
BACKGROUND_EQ_FILTER = "eq=brightness=-0.38:saturation=0.75"

# --------------------------------------------------------------------------
# Patch v4.71：16:9 横屏版式基准（1920×1080）
# --------------------------------------------------------------------------
#: 横屏基准画布（默认成片尺寸；草稿档 960×540 按 0.5 等比缩放）。
LANDSCAPE_DEFAULT_WIDTH = 1920
LANDSCAPE_DEFAULT_HEIGHT = 1080
#: 横屏主画面安全框：等比缩进 1360×900 的包围盒，绝不为填满画面裁切内容。
LANDSCAPE_SAFE_WIDTH = 1360
LANDSCAPE_SAFE_BOX_HEIGHT = 900
#: 安全框上沿（y=36）；安全区纵向带总高 910（y=36~946）。
#:
#: 底部留给单行居中字幕的纯黑区约 134px（1080 - 946），
#: 与 9:16 竖屏「主画面下沿之上留纯暗区」的规范同源。
LANDSCAPE_SAFE_TOP = 36
LANDSCAPE_SAFE_ZONE_HEIGHT = 910
#: 横屏平移运镜的 2x 超采样画布（安全框的 2 倍）。
LANDSCAPE_SS_WIDTH = LANDSCAPE_SAFE_WIDTH * 2
LANDSCAPE_SS_HEIGHT = LANDSCAPE_SAFE_BOX_HEIGHT * 2

#: Patch v4.60：允许的镜头间转场类型（FFmpeg ``xfade`` 的原生 transition 名）。
#:
#: ``none`` = 硬切（历史行为）；其余由 Stage 6 分配、Stage 7 用 ``xfade`` 衔接。
TRANSITION_KINDS: tuple[str, ...] = (
    "none",
    "fade",
    "fadeblack",
    "fadewhite",
    "dissolve",
    "wipeleft",
    "wiperight",
)

#: Patch v4.60：参与 xfade / concat 的画面统一对齐参数（时基 / 帧率 / 像素格式）。
_TRANSITION_ALIGN = "settb=AVTB,fps={fps},format=yuv420p"

#: Patch v4.60：转场链允许出现的滤镜及其**输入数约束**（``(最少, 最多)``，``最多=None`` = 不限）。
#:
#: 用来给 :func:`validate_transition_chain` 做语法自检——转场链拼错（比如把
#: ``format=yuv420p`` 和 ``xfade=`` 粘在一起）时，FFmpeg 会在**渲染那一刻**
#: 才报 "Option not found" / "More input link labels" 然后整条链路失败。
#: 这里提前把错误拦在渲染之前。
_TRANSITION_FILTER_INPUTS: dict[str, tuple[int, int | None]] = {
    "settb": (1, 1),
    "fps": (1, 1),
    "format": (1, 1),
    "tpad": (1, 1),
    "null": (1, 1),
    "xfade": (2, 2),
    "concat": (2, None),
}

#: ``concat`` 的**实际输入数由 ``n=`` 决定**（``n=1`` 只接 1 个输入，FFmpeg 接受），
#: 所以不能套用固定的「至少 2 个输入」规则——否则单场景话次会被误判成非法链，
#: 白白打印降级告警并走一遍「降级为硬切」的无效分支。
#: 这里登记「滤镜名 → 决定输入数的参数名」，自检时按参数值动态计算。
_TRANSITION_DYNAMIC_INPUT_COUNT: dict[str, str] = {"concat": "n"}


#: ``amix`` 单次混合的最大输入数（超过就分组再混，避免滤镜 pad 上限）。
_MIX_GROUP_SIZE = 16


#: 视频编码参数（Patch v4.10：码率提质）。
#:
#: 旧链路是 ``-preset veryfast -crf 20``，1080×1920 竖屏实测只有 ~800kbps，
#: 字幕描边与漫画线条在成片里明显发糊。改为「medium 预设 + VBV 码率约束」后
#: 码率稳定在 3~4Mbps，清晰度提升明显，编码耗时增加有限。
#: ``aq-mode=3`` 让 x264 按帧的宏观复杂度分配码率，暗部噪点更少。
_VIDEO_MINRATE = "2500k"


#: 兜底软件编码器（任何机器都有 libx264）。
_ENCODER_FALLBACK = "libx264"



class RenderError(RuntimeError):
    """Stage 7 渲染失败（ffmpeg 调用失败、素材缺失、时间轴非法等）。"""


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

    **Patch v4.71（16:9 横屏）**：``canvas_w > canvas_h`` 时改走横屏基准
    ``LANDSCAPE_*``（按 ``ratio = canvas_w / 1920`` 等比缩放）：
    1920×1080 得到 ``(1360, 900, 36, 910, 2720, 1800)``、960×540 草稿得到
    ``(680, 450, 18, 456, 680, 450)``。竖屏分支（``canvas_w <= canvas_h``）
    **一字未改**，历史渲染与单测逐字不变。
    """
    canvas_w = max(2, int(width or DEFAULT_WIDTH))
    canvas_h = max(2, int(height or DEFAULT_HEIGHT))

    # ---- Patch v4.71：横屏分支（宽 > 高）----
    if canvas_w > canvas_h:
        ratio = canvas_w / float(LANDSCAPE_DEFAULT_WIDTH)
        safe_w = _even(LANDSCAPE_SAFE_WIDTH * ratio)
        safe_h = _even(LANDSCAPE_SAFE_BOX_HEIGHT * ratio)
        safe_top = max(0, int(round(LANDSCAPE_SAFE_TOP * ratio)))
        safe_zone_h = _even(LANDSCAPE_SAFE_ZONE_HEIGHT * ratio)
        if fast_draft:
            return (safe_w, safe_h, safe_top, safe_zone_h, safe_w, safe_h)
        return (
            safe_w,
            safe_h,
            safe_top,
            safe_zone_h,
            _even(safe_w * 2),
            _even(safe_h * 2),
        )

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
        if safe_w > safe_h:
            # Patch v4.71 收口：横屏的竖扫要单独判。
            #
            # 竖屏阈值 ``2 * safe_h * 1.06`` 在横屏下会失效：safe_h=900 时阈值只有
            # 1908 超采样 px，按 ss_w=2720 换算，**高宽比 0.70 以上的普通画格**
            # （如 690×900）都会被判成长竖格、铺满 1360px 成片宽，比同段 static
            # 镜头暴涨接近两倍。横屏改用物理比例判定（>= 1.5 才算长竖格），
            # 且竖扫宽度收敛到舒适阅读宽度。
            if src_h / src_w >= TALL_PANEL_RATIO:
                pan_w = _even(
                    min(ss_w, safe_h * 2 * LANDSCAPE_TALL_PAN_WIDTH_MARGIN)
                )
                scaled_h = pan_w * src_h / src_w
                return (f"scale={pan_w}:-2:flags=lanczos", fit_pad, pan_w, _even(scaled_h))
            # 普通画格：与 static / zoom_in 用同一套等比适配，尺寸自然衔接。
            return (fit_scale, fit_pad, None, None)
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
    #
    # Patch v4.71 收口：**必须按对应轴的尺度归一化**。横屏 ss_w=2720、ss_h=1800，
    # 竖扫若沿用宽度尺度就会被放大 1.33 倍（扫得过快）；竖扫用 ss_h / SS_HEIGHT、
    # 横扫用 ss_w / SS_WIDTH，两条轴各自对应自己的安全框尺度。
    # 草稿档无论横竖都是 0.5 倍，位移比例与正式版保持一致。
    speed_ref = SS_HEIGHT if vertical else SS_WIDTH
    speed_axis = ss_h if vertical else ss_w
    speed_cap *= max(0.0, float(speed_axis) / float(speed_ref))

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


def validate_transition_chain(chains: Sequence[str]) -> list[str]:
    """自检转场滤镜链的**语法**（返回问题列表，空列表 = 合法）。

    背景：转场链是拼字符串拼出来的，一旦少了分隔符或把两个滤镜名粘连，
    FFmpeg 会在渲染那一刻才报错，整条片子的最后一段直接废掉。这里提前拦。

    检查三件事：

    1. 片段的输入 label 数量不得超过该滤镜的输入上限
       （``[a][b]settb=...`` = 2 个输入喂给单输入滤镜 → FFmpeg 报
       ``More input link labels specified for filter 'settb' than it has inputs``）；
    2. 滤镜名必须在白名单里（``format=yuv420pxfade=...`` 这种粘连会在这里暴露）；
    3. 每个滤镜之间必须有逗号分隔（片段内用 ``,``，片段间由调用方用 ``;``）。
    """
    problems: list[str] = []
    for index, fragment in enumerate(chains):
        text = str(fragment or "").strip()
        if not text:
            problems.append(f"片段 {index} 为空")
            continue
        # 先剥掉末尾的输出 label（``...null[vcat]``）。
        match = re.search(r"\[([^\[\]]+)\]\s*$", text)
        if match:
            text = text[: match.start()].strip()
        labels: list[str] = []
        while text.startswith("["):
            end = text.find("]")
            if end < 0:
                problems.append(f"片段 {index} 的输入 label 缺少 ']'：{fragment}")
                text = ""
                break
            labels.append(text[1:end])
            text = text[end + 1 :]
        if not text:
            problems.append(f"片段 {index} 没有任何滤镜：{fragment}")
            continue
        first_filter = True
        for filter_text in text.split(","):
            name = filter_text.split("=", 1)[0].strip()
            if name not in _TRANSITION_FILTER_INPUTS:
                problems.append(
                    f"片段 {index} 出现未知滤镜 '{name}'（疑似两个滤镜名粘连）：{fragment}"
                )
                labels = []
                first_filter = False
                continue
            low, high = _TRANSITION_FILTER_INPUTS[name]
            # 参数部分（``concat=n=1:v=1:a=0`` → ``n=1:v=1:a=0``）。
            value = filter_text.split("=", 1)[1] if "=" in filter_text else ""
            if first_filter:
                # 片段的第一个滤镜直接吃前导的输入 label。
                dynamic_key = _TRANSITION_DYNAMIC_INPUT_COUNT.get(name)
                if dynamic_key:
                    dynamic = re.search(r"(?:^|:)%s=(\d+)" % dynamic_key, value)
                    if dynamic:
                        # concat 的输入数 = n（n=1 → 1 个输入；n=3 → 3 个）。
                        low = int(dynamic.group(1))
                if len(labels) < low:
                    problems.append(
                        f"片段 {index} 的滤镜 '{name}' 至少需要 {low} 个输入，"
                        f"却只收到 {len(labels)} 个：{fragment}"
                    )
                elif high is not None and len(labels) > high:
                    problems.append(
                        f"片段 {index} 的滤镜 '{name}' 只接受 {high} 个输入，"
                        f"却收到 {len(labels)} 个：{fragment}"
                    )
                first_filter = False
            elif low > 1:
                # 链式滤镜（逗号分隔）里，后面的滤镜只能吃上一个的输出，
                # 多输入滤镜（xfade / concat）必须单独起一段。
                problems.append(
                    f"片段 {index} 的链式滤镜 '{name}' 需要 {low} 个输入，"
                    f"不能写在逗号链里：{fragment}"
                )
            # 粘连检测：参数值里出现「已知滤镜名=」说明两个滤镜名被粘在了一起
            # （例如 ``format=yuv420pxfade=transition=...``）。
            if value:
                sticky = re.search(
                    r"(%s)=" % "|".join(sorted(_TRANSITION_FILTER_INPUTS)), value
                )
                if sticky:
                    problems.append(
                        f"片段 {index} 的滤镜 '{name}' 参数里混入了 '{sticky.group(1)}='"
                        f"（两个滤镜名粘连，缺逗号）：{fragment}"
                    )
            labels = []
    return problems


def build_transition_chain(
    scenes: Sequence[TimelineScene],
    *,
    fps: int = DEFAULT_FPS,
    out_label: str = "vcat",
) -> tuple[list[str], str]:
    """把场景链拼成「转场感知」的连续视频链。

    返回 ``(滤镜链片段, 末端 label)``。

    * **一个转场都没有** → 逐字沿用历史的 ``concat=n=N:v=1:a=0``（行为零变化）；
    * **有转场** → 相邻场景用 FFmpeg 原生 ``xfade`` 衔接（零新依赖）。

    **xfade 的时长补偿（本函数的核心）**：``xfade`` 把两段的重叠区融合掉，
    输出的总长会比「两段之和」**少**一个转场时长。本实现给左侧输入先补
    ``tpad=stop_duration=d:stop_mode=clone``（克隆末帧），
    让左侧总长变成 ``累计原始时长 + d``；xfade 之后输出恰好等于
    ``累计原始时长``——**一帧都不丢**，音画毫秒级对齐不漂移。

    硬切与转场混排时，硬切处仍走 ``concat=n=2``（时长直接相加）；
    参与 xfade / concat 的两侧统一补 ``settb=AVTB,fps=..,format=yuv420p``，
    保证时基、帧率与像素格式一致（xfade 对时基不一致会直接报错）。
    """
    total = len(scenes)
    if total == 0:
        return [], out_label

    kinds = [str(getattr(scene, "transition_in", "none") or "none") for scene in scenes]
    durations = [
        int(getattr(scene, "transition_duration_ms", 0) or 0) for scene in scenes
    ]
    has_transition = any(
        kind != "none" and duration > 0 for kind, duration in zip(kinds[1:], durations[1:])
    )
    if not has_transition:
        # 历史路径：逐字不变。
        chains = [
            "".join(f"[s{int(scene.scene_index)}]" for scene in scenes)
            + f"concat=n={total}:v=1:a=0[{out_label}]"
        ]
        return chains, out_label

    chains: list[str] = []
    align = _TRANSITION_ALIGN.format(fps=int(fps))
    acc_label = f"s{int(scenes[0].scene_index)}"
    acc_ms = int(scenes[0].duration_ms)
    for index in range(1, total):
        scene = scenes[index]
        scene_label = f"s{int(scene.scene_index)}"
        kind = kinds[index]
        duration_ms = durations[index]
        if kind == "none" or duration_ms <= 0:
            # 硬切：两路各自对齐后 concat（时长直接相加）。
            chains.append(f"[{acc_label}]{align}[acc{index}a]")
            chains.append(f"[{scene_label}]{align}[acc{index}b]")
            chains.append(
                f"[acc{index}a][acc{index}b]concat=n=2:v=1:a=0[acc{index}]"
            )
        else:
            duration_s = duration_ms / 1000.0
            offset_s = acc_ms / 1000.0
            # 左侧补长转场时长（克隆末帧），保证 xfade 的第一个输入
            # 满足「时长 >= offset + duration」。
            chains.append(
                f"[{acc_label}]{align},"
                f"tpad=stop_duration={duration_s:.3f}:stop_mode=clone[accpad{index}]"
            )
            # xfade 是双输入滤镜：两路必须各自先对齐到独立 label，
            # 直接写成 "[a][b]settb=...,xfade=..." 会被 FFmpeg 判成
            # 「settb 有 2 个输入」而直接报错（More input link labels
            # specified for filter 'settb' than it has inputs）。
            chains.append(f"[accpad{index}]{align}[acc{index}a]")
            chains.append(f"[{scene_label}]{align}[acc{index}b]")
            chains.append(
                f"[acc{index}a][acc{index}b]"
                f"xfade=transition={kind}:duration={duration_s:.3f}:"
                f"offset={offset_s:.3f}[acc{index}]"
            )
        acc_label = f"acc{index}"
        acc_ms += int(scene.duration_ms)
    chains.append(f"[{acc_label}]null[{out_label}]")
    return chains, out_label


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
    prebaked_motion: bool = False,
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
    if crop and not prebaked_motion:
        # Patch v4.60：亚像素引擎已在 Python 侧复刻了取景带裁切，
        # 这里不能再裁一次（否则裁两次）。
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
    if prebaked_motion:
        # Patch v4.60：OpenCV 亚像素缓动引擎已把这一场景逐帧烘焙成
        # 「安全框尺寸 + 已与背景合成」的 RGB 帧序列，输入直接用即可。
        # 这里只做像素格式对齐，交给 overlay 贴回安全框。
        chains.append(f"[{fg_label}]format=yuva420p[f{index}]")
    elif motion in ("pan_down", "pan_up", "pan_left", "pan_right"):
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
