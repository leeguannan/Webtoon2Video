"""字幕透明 PNG 渲染（Pillow）。

**为什么单独放在 core 而不是 stages**：Stage 6 负责产出逐条字幕的透明 PNG，
Stage 7 负责用 ffmpeg ``overlay`` 滤镜把这些 PNG 按时间烧录进成片。两端都要用
同一套「字体探测 + 换行 + 描边 + 底部居中」逻辑，放在 core 下可以避免 stages
之间互相 import（Stage 7 直接 ``from core.subtitle_render import ...`` 即可）。

**为什么不用 libass 烧字幕**：本机 ffmpeg 9.0.1 没有编译 libass，
``subtitles`` / ``ass`` / ``drawtext`` 滤镜全部不可用。因此字幕烧录走
「PNG overlay」路线：Stage 6 渲染好 PNG，Stage 7 只做像素合成，零字体依赖、
零滤镜依赖，中文渲染完全可控。ASS 文件仍然照常产出，作为外挂字幕交付物
（外挂播放器 / 剪辑软件 / 平台上传都用得上）。

**Patch v4.60：动态逐字高亮字幕（ASS）**——本模块同时提供
:func:`build_dynamic_ass`，把「一句话」按字级时间戳切成逐字点亮的 ASS
扫色字幕（``\\kf``），供 libass 烧录或外挂播放器播放。
"""

from __future__ import annotations

import inspect
import logging
import os
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from core.normalize import sanitize_narration_and_tts
from core.schemas import SubtitleLine, WordTimestamp

try:  # pragma: no cover - 取决于运行环境是否装了可选依赖
    import pysubs2
except ImportError:  # pragma: no cover - 取决于运行环境是否装了可选依赖
    pysubs2 = None

logger = logging.getLogger(__name__)

#: 字幕渲染异常。
class SubtitleRenderError(RuntimeError):
    """字幕 PNG 渲染失败（字体缺失、图片写入失败等）。"""


#: 默认字体名（macOS 自带简体中文字体）。
DEFAULT_FONT_NAME = "Hiragino Sans GB"

#: 字体候选（按顺序探测，第一个存在的即可用）。
#: macOS 覆盖较全；``Arial Unicode.ttf`` 作为最后兜底（覆盖中日韩）。
FONT_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("Hiragino Sans GB", "/System/Library/Fonts/Hiragino Sans GB.ttc"),
    ("STHeiti Light", "/System/Library/Fonts/STHeiti Light.ttc"),
    ("STHeiti Medium", "/System/Library/Fonts/STHeiti Medium.ttc"),
    ("Arial Unicode MS", "/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
)

#: 字体文件后缀（用于判定用户传入的是路径还是字体名）。
_FONT_SUFFIXES = frozenset({".ttf", ".ttc", ".otf", ".otc"})

#: 描边宽度（像素）：白字黑边是竖屏漫画解说最稳的可读性组合。
DEFAULT_STROKE_WIDTH = 4

#: 阴影偏移（像素）。
DEFAULT_SHADOW_OFFSET = 3

#: 避头尾禁则（kinsoku）：禁止出现在行首的字符——后置标点/闭引号/闭括号等。
_NO_LINE_START_CHARS = frozenset("，。、；：？！…—·’”）】》」』.,;:!?)]}%")

#: 避头尾禁则：禁止出现在行尾的字符——开引号/左括号等，必须随后续文字一起换行。
_NO_LINE_END_CHARS = frozenset("“‘（【《「『([")


def _iter_font_files() -> list[tuple[str, Path]]:
    """返回候选字体中**当前机器上真实存在**的 ``(名称, 路径)`` 列表。"""
    result: list[tuple[str, Path]] = []
    for name, raw_path in FONT_CANDIDATES:
        path = Path(raw_path)
        if path.is_file():
            result.append((name, path))
    return result


def resolve_font_path(font_name: str | Path = DEFAULT_FONT_NAME) -> Path:
    """解析出可用的字体文件路径。

    规则（按顺序）：

    1. ``font_name`` 本身就是存在的字体文件 → 直接用（允许 Stage 7 自定义字体）；
    2. ``font_name`` 与候选字体名匹配（忽略大小写）且文件存在 → 用它；
    3. 否则回退到候选列表里第一个存在的字体；
    4. 一个都不存在 → 抛 :class:`SubtitleRenderError`（宁可报错也不要画出方块）。

    为什么必须报错：中文字体缺失时 Pillow 会静默画成「豆腐块」，
    成品字幕全是方框却没有任何告警，属于最难排查的静默失败。
    """
    if font_name:
        raw = Path(str(font_name)).expanduser()
        if raw.is_file():
            return raw
        wanted = str(font_name).strip().lower()
        for name, path in _iter_font_files():
            if name.lower() == wanted or path.stem.lower() == wanted:
                return path
    available = _iter_font_files()
    if not available:
        raise SubtitleRenderError(
            "找不到任何可用的中文字体，请显式传入字体文件路径（可选字体："
            + "、".join(name for name, _ in FONT_CANDIDATES)
            + "）"
        )
    return available[0][1]


def load_font(font_path: str | Path, size: int) -> ImageFont.FreeTypeFont:
    """按字号加载 TrueType 字体（``.ttc`` 取第 0 号子字体）。"""
    path = Path(font_path)
    try:
        return ImageFont.truetype(str(path), int(size))
    except OSError as exc:  # pragma: no cover - 依赖具体系统错误文本
        raise SubtitleRenderError(f"字体加载失败：{path}（{exc}）") from exc


def _split_paragraphs(text: str) -> list[str]:
    """把文本按换行拆成段落（保留空行语义）。"""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return normalized.split("\n")


def strip_render_unsafe_chars(text: str) -> str:
    """渲染前的最后一道兜底：剔除任何可能变成方块的字符。

    Pillow 遇到字体里没有的字形会**静默**画成豆腐块「☒」——不报错、不留痕，
    只有看成片才能发现（成片 03:46 就这么翻车过一次）。字幕文本可能来自旧版
    ``script.json``（没经过 ``core.normalize`` 净化），所以这里在
    ``wrap_text`` / ``draw.text`` 之前再筛一遍：控制符、私用区字符
    （U+E000–U+F8FF）、Emoji 区段与各类装饰符号一律剔除。
    """
    return sanitize_narration_and_tts(text or "")


def _is_legal_cut(current: str, cut: int) -> bool:
    """切分下标是否满足避头尾：新行首字非后置标点，旧行末字非前置符号。"""
    return (
        1 <= cut < len(current)
        and current[cut] not in _NO_LINE_START_CHARS
        and current[cut - 1] not in _NO_LINE_END_CHARS
    )


def _find_kinsoku_cut(
    current: str,
    char: str,
    idx: int,
    paragraph: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
    stroke_width: int,
) -> int | None:
    """避头尾禁则下的回退切分下标；无禁则冲突或找不到合法切分时返回 ``None``。

    返回 ``None`` 时调用方按朴素位置安全折行（``current`` 整行落下、``char``
    起新行），保证极窄宽度下也不会死循环或丢字。
    """
    # 普通字符在普通位置超宽：没有禁则冲突，维持朴素折行位置。
    if char not in _NO_LINE_START_CHARS and current[-1] not in _NO_LINE_END_CHARS:
        return None

    tail_all_punct = idx == len(paragraph) - 1 or all(
        rest in _NO_LINE_START_CHARS for rest in paragraph[idx + 1 :]
    )

    def fits(cut: int) -> bool:
        return font.getlength(current[cut:] + char) + 2 * stroke_width <= max_width

    # 句末标点且已到段落尾部：优先让新行至少带回 2 个非标点字符，
    # 避免「单字+标点」孤尾（如「闪过。」被拆成「闪 / 过。」）。
    if char in _NO_LINE_START_CHARS and tail_all_punct:
        for cut in range(len(current) - 1, 1, -1):
            if not _is_legal_cut(current, cut) or not fits(cut):
                continue
            moved = current[cut:]
            normal_count = sum(
                c not in _NO_LINE_START_CHARS and c not in _NO_LINE_END_CHARS
                for c in moved
            )
            if normal_count >= 2:
                return cut

    # 常规避头/避尾：尽量少回退，取最大的合法切分（新行至少带 1 字）。
    for cut in range(len(current) - 1, 0, -1):
        if _is_legal_cut(current, cut):
            return cut
    return None


def wrap_text(
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
    *,
    stroke_width: int = 0,
) -> list[str]:
    """按像素宽度折行（中英混排安全：逐字符累积，不依赖空格）。

    为什么需要折行：竖屏 1080 宽的成片上，一句 30 字的解说按 64px 字号会顶满整行，
    烧录后几乎贴着左右边缘；折到 ``max_width`` 以内更符合竖屏排版习惯。

    折行同时执行中文避头尾禁则（kinsoku）：后置标点（``，。：`` 等）不许落到
    行首，前置符号（``“（《`` 等）不许留在行尾；句末长句在宽度允许时至少带
    2 个非标点字符换行，避免「单字+标点」孤尾。禁则只调整切分位置、不改字面，
    单段落始终满足 ``"".join(wrapped_lines) == paragraph``。
    """
    lines: list[str] = []
    for paragraph in _split_paragraphs(text):
        if not paragraph:
            lines.append("")
            continue
        current = ""
        for idx, char in enumerate(paragraph):
            if current and (
                font.getlength(current + char) + 2 * stroke_width > max_width
            ):
                cut = _find_kinsoku_cut(
                    current, char, idx, paragraph, font, max_width, stroke_width
                )
                if cut is None:
                    # 安全兜底：窄宽度/行首连续禁则字符时按原位置折行。
                    lines.append(current)
                    current = char
                else:
                    lines.append(current[:cut])
                    current = current[cut:] + char
            else:
                current += char
        lines.append(current)
    return lines or [""]


def _fit_font(
    font_path: Path,
    text: str,
    font_size: int,
    max_width: float,
    *,
    stroke_width: int,
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """选择「能塞进宽度」的字号与折行结果。

    先按目标字号折行；仍超宽则按比例缩小字号重试（最多 6 轮），
    缩到下限仍放不下就按最后一次结果输出（宁可多行也不丢字）。
    """
    size = max(8, int(font_size))
    font = load_font(font_path, size)
    lines = wrap_text(text, font, max_width, stroke_width=stroke_width)
    for _ in range(6):
        widest = max((font.getlength(line) for line in lines), default=0.0)
        if widest + 2 * stroke_width <= max_width or size <= 12:
            break
        size = max(12, int(size * (max_width / max(widest, 1.0))))
        font = load_font(font_path, size)
        lines = wrap_text(text, font, max_width, stroke_width=stroke_width)
    return font, lines


def render_subtitle_png(
    text: str,
    out_path: str | Path,
    *,
    width: int = 1080,
    height: int = 1920,
    font_name: str | Path = DEFAULT_FONT_NAME,
    font_size: int = 64,
    margin_v: int = 220,
    margin_h: int = 80,
    stroke_width: int = DEFAULT_STROKE_WIDTH,
    shadow_offset: int = DEFAULT_SHADOW_OFFSET,
    line_spacing: float = 1.25,
) -> Path:
    """渲染一张 **整幅画布尺寸** 的 RGBA 透明字幕 PNG。

    为什么画布是 1080×1920 而不是裁剪成文字大小：Stage 7 用 ffmpeg ``overlay``
    直接叠加时，素材尺寸必须与成片一致（1080×1920），否则 overlay 需要额外
    的缩放/定位参数；整幅透明画布 + 底部居中排版，Stage 7 只需
    ``overlay=0:0:enable='between(t,start,end)'`` 即可。

    样式：白字 + 黑色描边 + 轻微阴影，底部居中（对齐 ASS 里的 ``{\\an2}``）。
    """
    target = Path(out_path)
    font_path = resolve_font_path(font_name)
    # 兜底净化：保证永远不会画出「☒」方块。
    text = strip_render_unsafe_chars(text)
    max_width = float(max(1, int(width) - 2 * int(margin_h)))
    font, lines = _fit_font(
        font_path,
        text,
        font_size,
        max_width,
        stroke_width=int(stroke_width),
    )

    canvas = Image.new("RGBA", (int(width), int(height)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    line_height = int(font.size * float(line_spacing))
    total_height = line_height * len(lines)
    # 底部居中：整块文字的下沿距画面底部 margin_v。
    y = int(height) - int(margin_v) - total_height
    for line in lines:
        text_width = font.getlength(line)
        x = (int(width) - text_width) / 2.0
        if shadow_offset:
            # 阴影层：整体右下方偏移一点，制造「浮在画面之上」的立体感。
            draw.text(
                (x + shadow_offset, y + shadow_offset),
                line,
                font=font,
                fill=(0, 0, 0, 150),
                stroke_width=int(stroke_width),
                stroke_fill=(0, 0, 0, 150),
                anchor="lt",
            )
        draw.text(
            (x, y),
            line,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=int(stroke_width),
            stroke_fill=(0, 0, 0, 255),
            anchor="lt",
        )
        y += line_height

    target.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(target, format="PNG")
    return target


def subtitle_filename(index: int) -> str:
    """字幕 PNG 文件名（4 位补零，与 ``SubtitleLine.index`` 一一对应）。"""
    return f"{int(index):04d}.png"


# --------------------------------------------------------------------------
# 动态逐字高亮字幕（ASS）
# --------------------------------------------------------------------------
#: 动态字幕默认样式参数：淡入淡出时长（毫秒）。
ASS_DYNAMIC_FADE_MS: int = 80


def _ass_centiseconds(ms: float) -> int:
    """毫秒 → 厘秒（ASS 的最小时间单位，四舍五入）。"""
    return max(0, int(round(float(ms) / 10.0)))


def _ass_timestamp_cs(total_cs: int) -> str:
    """厘秒 → ASS 时间戳（``H:MM:SS.cc``）。"""
    total_cs = max(0, int(total_cs))
    hours, rest = divmod(total_cs, 360000)
    minutes, rest = divmod(rest, 6000)
    seconds, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


def _ass_timestamp_ms(ms: float) -> str:
    """毫秒 → ASS 时间戳（``H:MM:SS.cc``，厘秒精度）。"""
    return _ass_timestamp_cs(_ass_centiseconds(ms))


def escape_ass_text(text: str) -> str:
    """转义 ASS 正文。

    与 ``stages.s6_timeline.escape_ass_text`` 语义完全一致（花括号会被 ASS
    当成样式覆盖语法），但在 core 层**独立实现**——core 不能 import stages，
    否则 Stage 6 ↔ Stage 7 ↔ core 之间会形成循环依赖。

    * ``{`` / ``}`` → ``\\{`` / ``\\}``；
    * 真实换行 → ``\\N``（ASS 的强制换行）。
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.replace("{", r"\{").replace("}", r"\}")
    return normalized.replace("\n", r"\N")


def _fmt_ass_number(value: float) -> str:
    """数值 → ASS 字段字符串（整数去掉小数尾巴）。"""
    number = float(value)
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _parse_ass_colour(colour: str) -> tuple[int, int, int, int]:
    """``&HAABBGGRR&`` → ``(alpha, blue, green, red)``（ASS 是 BGR 顺序）。"""
    text = str(colour or "").strip().lstrip("&").rstrip("&").strip()
    if text[:1].upper() == "H":
        text = text[1:]
    text = text.zfill(8)
    try:
        value = int(text, 16)
    except ValueError:
        return (0, 0, 0, 0)
    return (
        (value >> 24) & 0xFF,
        (value >> 16) & 0xFF,
        (value >> 8) & 0xFF,
        value & 0xFF,
    )


def _wrap_for_ass(
    text: str,
    *,
    font_name: str,
    font_size: int,
    max_width: float,
    stroke_width: int,
) -> list[str]:
    """按像素宽度折行（复用 :func:`wrap_text` 的中文避头尾禁则）。

    字体不可用（抛 :class:`SubtitleRenderError`）时**降级为不折行**，
    绝不抛异常——ASS 字幕是交付物，宁可让整句话挤在一行，也不能让流水线崩掉。
    """
    try:
        font_path = resolve_font_path(font_name)
        font = load_font(font_path, font_size)
    except (SubtitleRenderError, OSError):
        return _split_paragraphs(text)
    try:
        return wrap_text(text, font, max_width, stroke_width=int(stroke_width))
    except Exception:  # pragma: no cover - 兜底：折行失败不影响交付
        logger.warning("ASS 字幕折行失败，降级为不折行", exc_info=True)
        return _split_paragraphs(text)


def _wrap_cut_positions(lines: Sequence[str]) -> list[int]:
    """折行结果里每个换行点对应的「原文字符数」（切点下标）。

    :func:`wrap_text` 只插入换行、不删字，所以「各行长度累加」就是原文中
    换行应该插入的位置；正文按这些位置插入 ``\\N`` 即可。
    """
    cuts: list[int] = []
    consumed = 0
    last_index = len(lines) - 1
    for index, line in enumerate(lines):
        consumed += len(line)
        if index < last_index:
            cuts.append(consumed)
    return cuts


def _insert_line_breaks(piece: str, cuts: Sequence[int], start: int) -> str:
    """在原文片段的折行切点处插入换行（随后由 :func:`escape_ass_text` 转成 ``\\N``）。"""
    if not cuts or not piece:
        return piece
    parts: list[str] = []
    cursor = start
    end = start + len(piece)
    for cut in cuts:
        if cut > end or cut < cursor:
            continue
        parts.append(piece[cursor - start : cut - start])
        parts.append("\n")
        cursor = cut
    parts.append(piece[cursor - start : end - start])
    return "".join(parts)


def _word_times_relative_to_event(
    words: Sequence[WordTimestamp],
    start_ms: int,
    end_ms: int,
) -> list[tuple[int, int]]:
    """把字级时间戳换算成「相对事件起点」的 ``(start_ms, end_ms)``。

    Stage 5 产出的 ``AudioClipMeta.word_timestamps`` 是 **beat 音频内部**的
    毫秒偏移，而一条字幕恰好覆盖一个 beat（``SubtitleLine.start_ms`` 就是该
    beat 的起点），所以绝大多数情况下字级时间戳本身就是相对偏移。这里再做
    一次兜底判断：若时间戳整体落在「时间轴绝对时间」区间
    （``[start_ms, end_ms]``）内，则按绝对时间减去事件起点换算。
    """
    if not words:
        return []
    starts = [int(word.start_ms) for word in words]
    ends = [int(word.end_ms) for word in words]
    duration = max(0, int(end_ms) - int(start_ms))
    if max(ends) <= duration and min(starts) >= 0:
        offset = 0  # 已经是相对事件起点的偏移
    elif min(starts) >= int(start_ms) and max(ends) <= int(end_ms):
        offset = -int(start_ms)  # 绝对时间轴时间
    else:
        offset = 0
    return [(start + offset, end + offset) for start, end in zip(starts, ends)]


def _word_ranges(
    text: str,
    words: Sequence[WordTimestamp],
) -> tuple[list[tuple[int, int]], tuple[int, int]]:
    """把整句文本按字级时间戳切成若干段，返回每段的原文区间。

    每段 = 「从上一段结束处到本词结束处」的原文，因此**所有段拼接起来与
    原文逐字相同**（不丢字、不改字）。字级文本在原句里找不到时（例如 TTS
    丢弃了标点），该词返回空区间——它的时间推进会并入下一段。
    """
    ranges: list[tuple[int, int]] = []
    cursor = 0
    for word in words:
        word_text = str(word.text or "")
        index = text.find(word_text, cursor) if word_text else -1
        if index < 0:
            ranges.append((cursor, cursor))
            continue
        ranges.append((cursor, index + len(word_text)))
        cursor = index + len(word_text)
    return ranges, (cursor, len(text))


def _karaoke_body(
    text: str,
    words: Sequence[WordTimestamp],
    *,
    start_ms: int,
    end_ms: int,
    cuts: Sequence[int],
    highlight_color: str,
    base_color: str,
) -> str:
    """构造逐字点亮的 ASS 正文（``\\kf`` 累积扫色）。

    写法：``{\\kf<厘秒>}<字>``——``\\kf`` 单位是**厘秒**。ASS 的 karaoke
    颜色由 Style 决定：``SecondaryColour`` = 基础色（未点亮），
    ``PrimaryColour`` = 高亮色（已点亮）；``\\kf`` 在给定时长内把该段的
    SecondaryColour 扫成 PrimaryColour，扫完**保持高亮**，于是整句从左到右
    逐字点亮。

    这里刻意**不在 karaoke 段内混用 ``\\c`` 颜色覆盖**：``\\c`` 与扫色叠加
    在不同渲染器（VSFilter / libass）上语义不一致，容易让「未点亮的字」提前
    变亮。``\\c`` 只在 karaoke 段**之外**使用（未覆盖到的尾部文字、整句普通
    事件），那里的语义是明确的「整段用某个颜色」。

    ``\\kf`` 的时长按「上一词结束 → 本词结束」推进（累积扫色，ASS 的
    karaoke 时间从事件起点累加），所以点亮时刻与真实字级时间戳对齐；
    ``Start`` / ``End`` 不受切分影响，仍等于字幕行本身的
    ``start_ms`` / ``end_ms``。
    """
    times = _word_times_relative_to_event(words, start_ms, end_ms)
    ranges, leftover_range = _word_ranges(text, words)
    parts: list[str] = []
    previous_end = 0
    pending = 0
    for (piece_start, piece_end), (rel_start, rel_end) in zip(ranges, times):
        advance = max(0, rel_end - previous_end)
        previous_end = max(previous_end, rel_end)
        if piece_end <= piece_start:
            # 该词没匹配到文本：时间推进并入下一段，避免扫色时钟错位。
            pending += advance
            continue
        piece = _insert_line_breaks(
            text[piece_start:piece_end], cuts, piece_start
        )
        duration_cs = max(1, _ass_centiseconds(pending + advance))
        pending = 0
        if rel_end <= 0:
            # 词完全落在事件开始之前：视为「已经点亮」，放在 karaoke 段外用
            # 颜色覆盖表达（此处没有扫色，语义无歧义）。
            parts.append("{\\c" + highlight_color + "}" + escape_ass_text(piece))
            continue
        parts.append("{\\kf" + str(duration_cs) + "}" + escape_ass_text(piece))
    leftover_start, leftover_end = leftover_range
    if leftover_end > leftover_start:
        leftover = _insert_line_breaks(
            text[leftover_start:leftover_end], cuts, leftover_start
        )
        parts.append("{\\c" + base_color + "}" + escape_ass_text(leftover))
    return "".join(parts)


def _event_body(
    text: str,
    words: Sequence[WordTimestamp],
    *,
    start_ms: int,
    end_ms: int,
    cuts: Sequence[int],
    highlight_color: str,
    base_color: str,
) -> str:
    """单条字幕的正文：有字级时间戳 → 逐字扫色；没有 → 整句基础色。

    两种情况都显式带上颜色：Style 的 ``PrimaryColour`` 是**高亮色**（karaoke
    扫色的目标色），所以「普通整句」必须用 ``\\c`` 覆盖回基础色，才能和旧的
    ``stages.s6_timeline.render_ass`` 视觉一致。

    两种情况都会把折行切点插进正文（``\\N``），保证多行排版不丢。
    """
    if not words:
        return (
            "{\\c"
            + base_color
            + "}"
            + escape_ass_text(_insert_line_breaks(text, cuts, 0))
        )
    return _karaoke_body(
        text,
        words,
        start_ms=start_ms,
        end_ms=end_ms,
        cuts=cuts,
        highlight_color=highlight_color,
        base_color=base_color,
    )


def _render_ass_pure_python(
    events: Sequence[tuple[int, int, str]],
    *,
    width: int,
    height: int,
    font_name: str,
    font_size: int,
    margin_v: int,
    margin_h: int,
    highlight_color: str,
    base_color: str,
    stroke_color: str,
    stroke_width: float,
    shadow: float,
    alignment: int,
    wrap_style: int,
) -> str:
    """纯 Python 生成标准 ASS 文本（``pysubs2`` 不可用时的等价实现）。

    Style 的 ``PrimaryColour`` = 高亮色（karaoke 扫色目标色），
    ``SecondaryColour`` = 基础色（未点亮色）。
    """
    lines = [
        "[Script Info]",
        "; 由 core.subtitle_render.build_dynamic_ass 自动生成，请勿手工编辑",
        "ScriptType: v4.00+",
        f"PlayResX: {int(width)}",
        f"PlayResY: {int(height)}",
        "ScaledBorderAndShadow: yes",
        f"WrapStyle: {int(wrap_style)}",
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
            f"Style: Default,{font_name},{int(font_size)},{highlight_color},"
            f"{base_color},{stroke_color},&H80000000,0,0,0,0,100,100,0,0,1,"
            f"{_fmt_ass_number(stroke_width)},{_fmt_ass_number(shadow)},"
            f"{int(alignment)},{int(margin_h)},{int(margin_h)},{int(margin_v)},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for start_cs, end_cs, body in events:
        lines.append(
            f"Dialogue: 0,{_ass_timestamp_cs(start_cs)},{_ass_timestamp_cs(end_cs)},"
            f"Default,,0,0,0,,{body}"
        )
    return "\n".join(lines) + "\n"


def _set_ssa_info(info: object, key: str, attr: str, value: object) -> None:
    """写 ``pysubs2`` 的 ``SSAInfo``（先试文件格式键，再试属性名）。"""
    try:
        info[key] = value  # type: ignore[index]
        return
    except Exception:  # pragma: no cover - 取决于 pysubs2 版本
        pass
    try:
        setattr(info, attr, value)
    except Exception:  # pragma: no cover - 取决于 pysubs2 版本
        logger.warning("pysubs2 无法写入 Script Info 字段 %s", key)


def _pysubs2_colour(module: object, colour: str) -> object:
    """ASS 颜色串 → pysubs2 颜色对象。

    pysubs2 1.x 的颜色类是 ``pysubs2.Color(r, g, b, a)``（顶层导出），
    旧版本/其它实现可能叫 ``ASSColor``；两种都试，都没有就抛错走纯 Python 兜底。
    """
    alpha, blue, green, red = _parse_ass_colour(colour)
    for attr in ("Color", "ASSColor"):
        factory = getattr(module, attr, None)
        if factory is None:
            continue
        return factory(red, green, blue, alpha)
    raise AttributeError("pysubs2 未提供 Color/ASSColor")


def _pysubs2_event_class(module: object) -> object:
    """取 pysubs2 的事件类（1.x 是 ``SSAEvent``，旧版是 ``Event``）。"""
    for attr in ("SSAEvent", "Event"):
        event_cls = getattr(module, attr, None)
        if event_cls is not None:
            return event_cls
    raise AttributeError("pysubs2 未提供 SSAEvent/Event")


def _pysubs2_alignment(module: object, alignment: int) -> object:
    """对齐方式 → pysubs2 的 ``Alignment`` 枚举（pysubs2 1.9+ 传 int 会告警）。"""
    enum_cls = getattr(module, "Alignment", None)
    if enum_cls is None:
        return int(alignment)
    try:
        return enum_cls(int(alignment))
    except Exception:  # pragma: no cover - 取决于 pysubs2 版本
        return int(alignment)


def _pysubs2_time_unit(event_cls: object) -> str:
    """探测 ``pysubs2`` 事件的时间单位。

    * pysubs2 0.x：``SSAEvent.start`` 是 **毫秒整数**；
    * pysubs2 1.x：``SSAEvent.start`` 是 **毫秒整数**（``timedelta`` 是更早期版本的行为）。

    用「构造函数的默认参数类型」来判定，比读版本号更稳。
    """
    try:
        parameters = inspect.signature(event_cls.__init__).parameters  # type: ignore[attr-defined]
        default = parameters["start"].default
    except Exception:  # pragma: no cover - 取决于 pysubs2 版本
        return "ms"
    if isinstance(default, timedelta):
        return "timedelta"
    return "ms"


def _pysubs2_event(
    module: object,
    start_cs: int,
    end_cs: int,
    body: str,
    style: str = "Default",
) -> object:
    """构造一个 ``pysubs2`` 事件（自动适配毫秒 / timedelta 两种时间单位）。"""
    start_ms = int(start_cs) * 10
    end_ms = int(end_cs) * 10
    event_cls = _pysubs2_event_class(module)
    if _pysubs2_time_unit(event_cls) == "timedelta":
        start: object = timedelta(milliseconds=start_ms)
        end: object = timedelta(milliseconds=end_ms)
    else:
        start = start_ms
        end = end_ms
    return event_cls(
        start=start,
        end=end,
        text=str(body),
        style=style,
    )


def _render_ass_with_pysubs2(
    events: Sequence[tuple[int, int, str]],
    *,
    width: int,
    height: int,
    font_name: str,
    font_size: int,
    margin_v: int,
    margin_h: int,
    highlight_color: str,
    base_color: str,
    stroke_color: str,
    stroke_width: float,
    shadow: float,
    alignment: int,
    wrap_style: int,
) -> str:
    """用 ``pysubs2`` 构造 ``SSAFile`` 并序列化成 ASS 文本。"""
    module = pysubs2
    subs = module.SSAFile()  # type: ignore[attr-defined]
    info = subs.info
    _set_ssa_info(info, "ScriptType", "script_type", "v4.00+")
    _set_ssa_info(info, "PlayResX", "play_res_x", int(width))
    _set_ssa_info(info, "PlayResY", "play_res_y", int(height))
    _set_ssa_info(info, "ScaledBorderAndShadow", "scaled_border_and_shadow", "yes")
    _set_ssa_info(info, "WrapStyle", "wrap_style", int(wrap_style))
    _set_ssa_info(info, "YCbCr Matrix", "ycbcr_matrix", "TV.709")

    try:
        style = subs.styles["Default"]
    except Exception:  # pragma: no cover - 取决于 pysubs2 版本
        style = module.SSAStyle()  # type: ignore[attr-defined]
    style.fontname = str(font_name)
    style.fontsize = int(font_size)
    style.primarycolor = _pysubs2_colour(module, highlight_color)
    style.secondarycolor = _pysubs2_colour(module, base_color)
    style.outlinecolor = _pysubs2_colour(module, stroke_color)
    style.backcolor = _pysubs2_colour(module, "&H80000000")
    style.outline = float(stroke_width)
    style.shadow = float(shadow)
    style.alignment = _pysubs2_alignment(module, int(alignment))
    style.marginl = int(margin_h)
    style.marginr = int(margin_h)
    style.marginv = int(margin_v)
    subs.styles["Default"] = style

    for start_cs, end_cs, body in events:
        subs.events.append(_pysubs2_event(module, start_cs, end_cs, body))
    # pysubs2 1.x 必须用 to_string("ass") 序列化；str(subs) 只返回对象摘要，
    # 直接写文件会得到一行 ``<SSAFile with ...>`` 的垃圾（静默失败）。
    for serializer in ("to_string",):
        method = getattr(subs, serializer, None)
        if method is None:
            continue
        try:
            return method("ass")
        except Exception:  # pragma: no cover - 取决于 pysubs2 版本
            continue
    return str(subs)


def build_dynamic_ass(
    subtitle_lines: Sequence[SubtitleLine],
    *,
    word_timestamps_by_beat: Mapping[str, Sequence[WordTimestamp]] | None = None,
    width: int = 1080,
    height: int = 1920,
    font_name: str = DEFAULT_FONT_NAME,
    font_size: int = 64,
    margin_v: int = 250,
    margin_h: int = 80,
    fade_ms: int = ASS_DYNAMIC_FADE_MS,
    highlight_color: str = "&H0000D7FF&",
    base_color: str = "&H00FFFFFF&",
    stroke_color: str = "&H00121216&",
    stroke_width: float = 4.0,
    shadow: float = 2.0,
    alignment: int = 2,
    wrap_style: int = 0,
) -> str:
    """生成「动态逐字高亮」的 ASS 字幕文本（完整 ASS 文件内容）。

    返回的是**可直接落盘**的 ASS 文件文本：``[Script Info]`` /
    ``[V4+ Styles]`` / ``[Events]`` 三段齐全，写成 ``subtitles.ass`` 即可供
    libass 烧录或外挂播放器播放。

    **逐字高亮**：某条字幕所属 ``beat_id`` 在 ``word_timestamps_by_beat``
    里有字级时间戳时，整句按字级时间戳切成若干段，每段写成
    ``{\\kf<厘秒>}<文字>``——``\\kf`` 是 ASS 的扫色标签（单位厘秒）。
    Style 里 ``PrimaryColour`` = 高亮色、``SecondaryColour`` = 基础色，
    libass / VSFilter 会把该段从基础色扫到高亮色、扫完保持高亮，于是整句
    从左到右逐字点亮；``\\kf`` 的时长按「上一词结束 → 本词结束」累加，
    因此点亮时刻与真实字级时间戳对齐。字级时间戳没覆盖到的尾部文字用
    ``\\c`` 覆盖成基础色。

    **没有字级时间戳时**退化成普通整句事件（``{\\fad(80,80)}`` + 基础色），
    **不产出 ``\\kf``**，行为与旧的 ``stages.s6_timeline.render_ass`` 兼容。

    **事件时长不受切分影响**：每条 Dialogue 的 ``Start`` / ``End`` 恒等于
    该字幕行的 ``start_ms`` / ``end_ms``（ASS 精度为厘秒）。

    **中文避头尾禁则**：多行文本用 ``\\N`` 分隔，折行复用
    :func:`wrap_text`（已实现禁则），绝不让标点孤立在行首；字体不可用时
    降级为不折行的单行文本，而不是抛异常。

    **pysubs2 是可选依赖**：环境里装了 ``pysubs2`` 时用它构造
    ``pysubs2.SSAFile``（``subs.styles["Default"]`` 设样式、
    ``subs.events`` 加事件、``str(subs)`` 序列化）；没装、或 pysubs2 调用
    异常时，自动回退到**等价的纯 Python 实现**（同样的三段结构、同样的
    ``\\kf`` / ``\\fad`` 标记、同样的 Style 行），保证功能与测试都不依赖
    这个库是否安装。
    """
    lines = list(subtitle_lines or [])
    words_by_beat = dict(word_timestamps_by_beat or {})
    max_width = float(max(1, int(width) - 2 * int(margin_h)))
    events: list[tuple[int, int, str]] = []
    for subtitle in lines:
        text = str(subtitle.text or "")
        wrapped = _wrap_for_ass(
            text,
            font_name=font_name,
            font_size=font_size,
            max_width=max_width,
            stroke_width=int(stroke_width),
        )
        cuts = _wrap_cut_positions(wrapped)
        if sum(len(line) for line in wrapped) != len(text):
            # 折行结果与原文对不上（理论上不会发生）：放弃折行，按原样输出。
            cuts = []
        words = list(words_by_beat.get(str(subtitle.beat_id), []) or [])
        body = _event_body(
            text,
            words,
            start_ms=int(subtitle.start_ms),
            end_ms=int(subtitle.end_ms),
            cuts=cuts,
            highlight_color=highlight_color,
            base_color=base_color,
        )
        fade = "{\\fad(%d,%d)}" % (int(fade_ms), int(fade_ms))
        events.append(
            (
                _ass_centiseconds(subtitle.start_ms),
                _ass_centiseconds(subtitle.end_ms),
                fade + body,
            )
        )

    if pysubs2 is not None:
        try:
            return _render_ass_with_pysubs2(
                events,
                width=width,
                height=height,
                font_name=font_name,
                font_size=font_size,
                margin_v=margin_v,
                margin_h=margin_h,
                highlight_color=highlight_color,
                base_color=base_color,
                stroke_color=stroke_color,
                stroke_width=stroke_width,
                shadow=shadow,
                alignment=alignment,
                wrap_style=wrap_style,
            )
        except Exception as exc:  # pragma: no cover - 取决于可选依赖
            logger.warning("pysubs2 生成 ASS 失败，回退到纯 Python 实现：%s", exc)
    return _render_ass_pure_python(
        events,
        width=width,
        height=height,
        font_name=font_name,
        font_size=font_size,
        margin_v=margin_v,
        margin_h=margin_h,
        highlight_color=highlight_color,
        base_color=base_color,
        stroke_color=stroke_color,
        stroke_width=stroke_width,
        shadow=shadow,
        alignment=alignment,
        wrap_style=wrap_style,
    )


def dynamic_ass_has_karaoke(ass_text: str) -> bool:
    """判断 ASS 文本是否包含 ``\\kf`` 逐字扫色标记。"""
    return "\\kf" in (ass_text or "")


def write_ass_file(ass_text: str, out_path: str | Path) -> Path:
    """把 ASS 文本原子写入文件（先写 ``*.tmp`` 再 ``os.replace``）。

    父目录自动创建；返回最终路径。
    """
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(target.name + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(ass_text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, target)
    return target


__all__ = [
    "ASS_DYNAMIC_FADE_MS",
    "DEFAULT_FONT_NAME",
    "DEFAULT_SHADOW_OFFSET",
    "DEFAULT_STROKE_WIDTH",
    "FONT_CANDIDATES",
    "SubtitleRenderError",
    "build_dynamic_ass",
    "dynamic_ass_has_karaoke",
    "escape_ass_text",
    "load_font",
    "render_subtitle_png",
    "resolve_font_path",
    "strip_render_unsafe_chars",
    "subtitle_filename",
    "wrap_text",
    "write_ass_file",
]
