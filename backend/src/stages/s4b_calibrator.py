"""Stage 4B+：AI 校正模型（Patch v4.47）。

这一层是「**统一上下文精修**」：Stage 4 产出的是一条条独立的解说句，
语气词、停顿、句中音效、留白动效此前各跑各的硬规则，彼此看不见对方。

本模块把整幕的分句与前后文交给**云端校正模型**（可在配置里单独指定，
默认沿用脚本模型），让它一次性给出**受限**的表现力建议：

* ``emotion``       —— 离散情绪（8 选 1）
* ``voice_effect``  —— 声场特效（电话音 / 回忆回声 / 礼堂回声 / 机械音）
* ``tts_text``      —— 语气微停顿（语气标签 + 小停顿）
* ``sfx``           —— 句中音效落位
* ``pause_after_ms``—— 句后留白
* ``motion``        —— 运镜张力

模型只负责「提建议」，**所有写回都要过本模块的安全收敛**：

1. **绝不允许改写字幕正文**（``narration_text`` 一个字都不动）；
2. **尊重人工锁定**（``manual_locks`` 命中即整项跳过）；
3. **送音文本只允许加标签**（正文必须逐字一致，标签还要过白名单）；
4. **运镜必须过状态机安全闸门**（禁竖扫 / 同图连拍第 2 拍静 / 禁连震 /
   动态连拍上限），违规的运镜被丢弃；
5. **音效密度有上限**（全话最多 :data:`SFX_TARGET_MAX` 个）；
6. **留白钳位**在 ``[0, 2000]`` 毫秒并保留跨幕 / 跨格的节奏下限。

模块内的落码分成两层：

* :func:`apply_calibration_decisions` —— **纯函数**，吃「模型给出的决定」，
  吐「收敛后的分句 + 校正报告」；单测直接喂假决定即可覆盖全部安全契约。
* :func:`calibrate_episode_script` —— 负责分批、拼提示词、调用云端模型，
  再把决定交给上面那层收敛。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import Mapping, Sequence
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from core.normalize import (
    get_effective_sfx_catalog,
    is_known_sfx_key,
    sfx_fallback_key,
)
from core.schemas import (
    MANUAL_LOCK_FIELDS,
    MINIMAX_SOUND_EFFECTS,
    MINIMAX_STABLE_EMOTIONS,
    CameraMotion,
    PanelMeta,
    StoryboardScene,
)
from core.style_profiles import StyleProfileSpec, get_style_profile
from providers.llm_base import ChatMessage, LLMClient, parse_json_response
from stages.s4_scriptwriter import (
    MOTION_AUTO_ALLOWED,
    _index_panel_metas,
    apply_auto_motions,
    load_prompt_template,
    render_prompt,
    run_with_model_fallback,
)
from utils.tts_tags import MINIMAX_INTERJECTION_TAGS

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 校正器可改写的字段（前端 ``CalibrationField`` 与之一一对应）。
CALIBRATION_FIELDS: tuple[str, ...] = (
    "emotion",
    "voice_effect",
    "tts_text",
    "sfx",
    "pause_after_ms",
    "motion",
)

#: 校正提示词模板。
CALIBRATE_PROMPT_FILENAME = "calibrate.md"

#: Patch v4.49：AI 校正的分批并发上限。
#:
#: 校正按幕分批，每批是一次独立的云端请求。串行跑时总耗时 = 各批耗时之和，
#: 一话十几幕就是十几分钟；这里用有界并发把墙钟时间压到约 ``批数 / 上限``，
#: 同时用信号量挡住「一次打太多请求」被云端限流。
CALIBRATE_MAX_CONCURRENCY = 3

#: AI 允许**新增**的语气标签（Speech 2.8 风格，稀疏使用）。
ALLOWED_INTERJECTIONS: tuple[str, ...] = (
    "(sighs)",
    "(chuckle)",
    "(gasps)",
    "(inhale)",
    "(breath)",
    "(emm)",
    "(snorts)",
    "(pant)",
)

#: AI 允许新增的停顿区间（秒）。
PAUSE_TAG_MIN_SECONDS = 0.3
PAUSE_TAG_MAX_SECONDS = 0.8

#: Patch v4.47f：AI 单句最多新增的句中停顿标签数（<#0.3#>~<#0.8#>）。
PAUSE_TAG_MAX_PER_BEAT = 1
#: Patch v4.47f：AI 单次整话校正最多新增的句中停顿标签数（宁缺毋滥）。
PAUSE_TAG_EPISODE_MAX = 5
#: Patch v4.47f：去掉标签后的正文纯字数不足该值时，禁止 AI 新增 <#...#>。
#: 短对白交由标点自然停顿，硬塞停顿只会显得结巴。
PAUSE_TAG_MIN_CORE_LEN = 10
#: Patch v4.47f：自带强停顿感的标点 —— 紧邻其前/后不重复叠加 <#...#>。
_HEAVY_PAUSE_PUNCT: frozenset[str] = frozenset("…—。！？；!?")
#: Patch v4.47f：重锤级留白阈值（毫秒），达到该值的主动拉长按「重锤」口径管控。
HEAVY_PAUSE_AFTER_MS = 700
#: Patch v4.47f：每幕内 AI 最多主动拉长几处重锤级留白。
MAX_HEAVY_PAUSE_PER_SCENE = 2

#: 全话句中音效的目标密度（条）。
SFX_TARGET_MIN = 4
SFX_TARGET_MAX = 9

#: 留白钳位区间（毫秒）。
PAUSE_MIN_MS = 0
PAUSE_MAX_MS = 2000

#: 跨分镜切换 / 跨幕结尾的留白下限（毫秒）——与 Stage 4 节奏规则保持一致。
PAUSE_CROSS_PANEL_FLOOR_MS = 400
PAUSE_CROSS_SCENE_FLOOR_MS = 1150

#: 情绪 / 声场的白名单（与 MiniMax 请求体一致）。
EMOTION_WHITELIST: frozenset[str] = frozenset(MINIMAX_STABLE_EMOTIONS)
VOICE_EFFECT_WHITELIST: frozenset[str] = frozenset(MINIMAX_SOUND_EFFECTS)

#: 声场力度 / 音高的取值范围。
INTENSITY_MIN = -100
INTENSITY_MAX = 100

#: 提示词里给出的音效曲库精简条目上限。
SFX_CATALOG_LIMIT = 40

#: 旁白类说话人（Patch v4.47e）：空串也按旁白处理。
#: 旁白只作客观叙述，**禁止**配置情绪与声场 —— 历史残留会在校正时被清掉。
_NARRATOR_ROLES: frozenset[str] = frozenset(
    {"", "narrator", "旁白", "解说", "讲解者"}
)

#: 角色开口对白的引号标记（中文弯引号 / 英文直引号 / 直角引号）。
_DIALOGUE_QUOTE_CHARS: tuple[str, ...] = ("\u201c", "\u201d", '"', "「", "」")

#: 分句三分类取值（与提示词 ``speech_kind`` 字段一一对应）。
SPEECH_KIND_NARRATOR = "narrator"
SPEECH_KIND_DIALOGUE = "dialogue"
SPEECH_KIND_FLASHBACK = "flashback_or_thought"


def is_narrator_role(speaker_role: Any) -> bool:
    """判定一个 ``speaker_role`` 是否属于旁白（空串 / 中英文旁白称呼）。"""
    role = str(speaker_role or "").strip().lower()
    return role in _NARRATOR_ROLES


def classify_beat_speech_kind(
    beat: Mapping[str, Any],
) -> Literal["narrator", "dialogue", "flashback_or_thought"]:
    """把分句分成旁白 / 对白 / 回忆或内心独白三类（Patch v4.47e）。

    * ``narrator``：``speaker_role`` 是旁白类（含空串）；
    * ``dialogue``：非旁白且字幕正文含引号（角色明确开口）；
    * ``flashback_or_thought``：其余非旁白句，按回忆 / 内心独白处理。
    """
    if is_narrator_role(beat.get("speaker_role")):
        return SPEECH_KIND_NARRATOR
    text = str(beat.get("narration_text") or "")
    if any(mark in text for mark in _DIALOGUE_QUOTE_CHARS):
        return SPEECH_KIND_DIALOGUE
    return SPEECH_KIND_FLASHBACK


_INTERJECTION_ALT = "|".join(re.escape(tag) for tag in MINIMAX_INTERJECTION_TAGS)
_TAG_SPLIT_RE = re.compile(
    rf"(?:{_INTERJECTION_ALT})"
    r"|<#\d+(?:\.\d{1,2})?#>"
    r"|\[\s*sfx\s*:\s*[a-zA-Z0-9_\-]+\s*\]"
)
_PAUSE_TAG_RE = re.compile(r"<#(\d+(?:\.\d{1,2})?)#>")
_INLINE_SFX_RE = re.compile(r"\[\s*sfx\s*:\s*([a-zA-Z0-9_\-]+)\s*\]")


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


@dataclass
class CalibrationReport:
    """一次 AI 校正的执行报告（字段与前端 ``CalibrateReport`` 对齐）。"""

    updated_beats: list[str] = field(default_factory=list)
    field_counts: dict[str, int] = field(default_factory=dict)
    sfx_inserted: int = 0
    skipped_locked: int = 0
    model: str = ""
    batches: int = 0
    #: Patch v4.53：失败批次数（以前单批失败只写 stderr，界面完全看不见）。
    failed_batches: int = 0
    #: Patch v4.53：失败批次的原因摘要（最多保留 5 条）。
    batch_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """转成 JSON 友好的字典。"""
        return {
            "updated_beats": list(self.updated_beats),
            "field_counts": dict(self.field_counts),
            "sfx_inserted": int(self.sfx_inserted),
            "skipped_locked": int(self.skipped_locked),
            "model": self.model,
            "batches": int(self.batches),
            "failed_batches": int(self.failed_batches),
            "batch_errors": list(self.batch_errors),
        }


@dataclass
class CalibrationBatch:
    """一个校正批次（一幕的连续分句 + 前后各若干句的衔接上下文）。"""

    index: int
    scene_id: str
    beat_indices: list[int]
    context_before: list[int] = field(default_factory=list)
    context_after: list[int] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 文本标签工具
# ---------------------------------------------------------------------------


def _strip_tags(text: str) -> tuple[str, list[tuple[int, str]]]:
    """把文本拆成「正文 + 标签位置」。

    返回 ``(正文, [(正文偏移, 标签)])``；正文偏移指标签**插入前**的正文长度。
    """
    core_parts: list[str] = []
    tags: list[tuple[int, str]] = []
    core_len = 0
    pos = 0
    for match in _TAG_SPLIT_RE.finditer(text):
        literal = text[pos : match.start()]
        core_parts.append(literal)
        core_len += len(literal)
        tags.append((core_len, match.group(0)))
        pos = match.end()
    core_parts.append(text[pos:])
    return "".join(core_parts), tags


def _rebuild(core: str, tags: Sequence[tuple[int, str]]) -> str:
    """把正文与标签按偏移重新拼回一句话。"""
    out: list[str] = []
    pos = 0
    for offset, tag in sorted(tags, key=lambda item: item[0]):
        index = max(pos, min(int(offset), len(core)))
        out.append(core[pos:index])
        out.append(tag)
        pos = index
    out.append(core[pos:])
    return "".join(out)


def _is_inline_sfx(tag: str) -> bool:
    """标签是否是行内音效标签。"""
    return bool(_INLINE_SFX_RE.fullmatch(tag))


def _is_valid_new_tag(tag: str) -> bool:
    """新增标签是否合规（只允许白名单语气标签与 0.3~0.8 秒停顿）。"""
    if tag in ALLOWED_INTERJECTIONS:
        return True
    match = _PAUSE_TAG_RE.fullmatch(tag)
    if not match:
        return False
    seconds = float(match.group(1))
    return (
        PAUSE_TAG_MIN_SECONDS - 1e-9 <= seconds <= PAUSE_TAG_MAX_SECONDS + 1e-9
    )


def _tag_touching(text: str, index: int) -> bool:
    """插入点前后是否紧挨着已有标签（防止连续堆叠）。"""
    before = text[max(0, index - 32) : index]
    for match in _TAG_SPLIT_RE.finditer(before):
        if match.end() == len(before):
            return True
    return bool(_TAG_SPLIT_RE.match(text[index : index + 32]))


def _tags_touching(text: str, index: int) -> list[str]:
    """列出插入点前后紧挨着的标签（Patch v4.53）。

    用来区分「音效标签 vs 音效标签」（真堆叠，必须跳过）与
    「音效标签 vs 语气词 / 停顿标签」（送音阶段会先摘掉音效标签，
    TTS 引擎不会看到两个标签相连，可以放行）。
    """
    touching: list[str] = []
    before = text[max(0, index - 32) : index]
    for match in _TAG_SPLIT_RE.finditer(before):
        if match.end() == len(before):
            touching.append(match.group(0))
            break
    after = _TAG_SPLIT_RE.match(text[index : index + 32])
    if after is not None:
        touching.append(after.group(0))
    return touching


def _find_anchor_insert_pos(text: str, anchor: str) -> int:
    """在带标签的文本里定位锚点词组的**起始位置**（Patch v4.53）。

    先在原文里直接找；找不到时（标签恰好插在词组中间，例如通道 3 先给
    ``他推开门`` 插了 ``(sighs)``，模型给的锚点仍是 ``推开门``）改为在剥掉
    标签的纯正文里找，再把正文偏移映射回带标签字符串的精确位置，
    避免同句「既插标签又插音效」时音效被静默丢弃。

    返回 -1 表示锚点不存在。
    """
    if not text or not anchor:
        return -1
    found = text.find(anchor)
    if found >= 0:
        return found
    core, tags = _strip_tags(text)
    core_pos = core.find(anchor)
    if core_pos < 0:
        return -1
    # 正文偏移 → 带标签文本偏移：跳过所有插在它之前（或正好在它处）的标签。
    shift = 0
    for tag_offset, tag in tags:
        if tag_offset <= core_pos:
            shift += len(tag)
    return core_pos + shift


# ---------------------------------------------------------------------------
# Patch v4.50：脱敏字的同音词改写（Stage 4 不再预填 tts_text 后的补偿通道）
# ---------------------------------------------------------------------------

#: 字幕里的脱敏字占位符（紧跟汉字的拉丁字母 X）。
_MASKED_PLACEHOLDER_CHARS: tuple[str, ...] = ("X", "x")


def _is_cjk_char(char: str) -> bool:
    """是否是常用汉字（用于校验脱敏占位符的替换结果）。"""
    return "\u4e00" <= char <= "\u9fff"


def _only_masked_placeholders_differ(original: str, proposal: str) -> bool:
    """两次正文的差异是否只发生在脱敏占位符（``汉字 + X``）上。

    Patch v4.50：Stage 4 起不再预填 ``tts_text``，脱敏字的同音词改写改由
    「AI 一键校正」阶段负责。字幕里脱敏字写作「混X」「靠X」，送音文本要念成
    「混蛋」「靠北」——正文长度不变，只有那个占位符被换成标准汉字；
    除此以外的任何正文改写依然一律拒绝（字幕与送音必须只做标签级微调）。
    """
    if not original or len(original) != len(proposal):
        return False
    changed = False
    for index, (old, new) in enumerate(zip(original, proposal)):
        if old == new:
            continue
        if old not in _MASKED_PLACEHOLDER_CHARS or not _is_cjk_char(new):
            return False
        # 占位符必须紧跟一个汉字（「混X」），避免误伤正常英文单词。
        if index == 0 or not _is_cjk_char(original[index - 1]):
            return False
        changed = True
    return changed


def _apply_narrator_masked_replacement(original: str, proposal: Any) -> str | None:
    """旁白句的脱敏字同音词改写（只换占位符，**不加任何标签**）。

    Patch v4.50：旁白仍然禁止语气词标签与句中停顿（Patch v4.48 契约不变），
    但脱敏字必须念对，因此单独开一条「只换字、不加标签」的窄通道。
    """
    if not isinstance(proposal, str):
        return None
    proposed = proposal.strip()
    if not proposed:
        return None
    orig_core, _orig_tags = _strip_tags(original.strip())
    prop_core, prop_tags = _strip_tags(proposed)
    if prop_tags:
        # 旁白不接受任何新增标签（语气词 / 停顿 / 音效都走别的通道）。
        return None
    orig_text = orig_core.strip()
    prop_text = prop_core.strip()
    if not orig_text or orig_text == prop_text:
        return None
    if not _only_masked_placeholders_differ(orig_text, prop_text):
        return None
    return prop_text


# ---------------------------------------------------------------------------
# Patch v4.48：旁白净化（禁语气词 / 句中停顿，保留 [sfx:key]）
# ---------------------------------------------------------------------------


def _strip_narrator_performance_tags(text: str) -> str:
    """剥掉旁白句里的语气词与句中停顿标签，**保留** ``[sfx:key]`` 句中音效。

    旁白是客观叙述，不该带 ``(sighs)`` 这类表演性语气词，也不该带
    ``<#0.5#>`` 这种刻意的戏剧停顿；但句中动作 / 环境音效 ``[sfx:key]``
    是**画面事实**，必须原样保留——S5 靠它切分句内音效时段。
    """
    if not text:
        return text
    core, tags = _strip_tags(text)
    if not tags:
        return text
    kept = [(offset, tag) for offset, tag in tags if _is_inline_sfx(tag)]
    if len(kept) == len(tags):
        return text
    return _rebuild(core, kept)


# ---------------------------------------------------------------------------
# Patch v4.47f：句中停顿 / 句后留白的收敛护栏
# ---------------------------------------------------------------------------


def _is_pause_tag(tag: str) -> bool:
    """标签是否是句中停顿标签 ``<#0.3#>``~``<#0.8#>``。"""
    return bool(_PAUSE_TAG_RE.fullmatch(tag))


def _masked_core(text: str) -> str:
    """把标签替换成等长空格，得到与原文索引对齐的「纯正文视图」。"""
    parts: list[str] = []
    pos = 0
    for match in _TAG_SPLIT_RE.finditer(text):
        parts.append(text[pos : match.start()])
        parts.append(" " * (match.end() - match.start()))
        pos = match.end()
    parts.append(text[pos:])
    return "".join(parts)


def _core_len_without_tags(text: str) -> int:
    """去掉全部标签后的正文纯字数（空白不计）。"""
    core, _ = _strip_tags(text)
    return len(core.strip())


def _near_heavy_punct(masked: str, index: int) -> bool:
    """插入点前后是否紧挨自带强停顿感的标点（``……`` / ``—`` / ``。`` 等）。

    ``masked`` 必须是与原文等长的纯正文视图（标签已被空格占位）。
    """
    left = index - 1
    while left >= 0 and masked[left].isspace():
        left -= 1
    if left >= 0 and masked[left] in _HEAVY_PAUSE_PUNCT:
        return True
    right = index
    while right < len(masked) and masked[right].isspace():
        right += 1
    if right < len(masked) and masked[right] in _HEAVY_PAUSE_PUNCT:
        return True
    return False


class _PauseTagBudget:
    """AI 本轮可新增的句中停顿标签配额（整话级，宁缺毋滥）。"""

    __slots__ = ("remaining",)

    def __init__(self, total: int) -> None:
        self.remaining = max(0, int(total))

    def take(self) -> bool:
        """尝试占用一个名额；配额耗尽返回 ``False``。"""
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


def _apply_tts_text_patch(
    original: str,
    proposal: Mapping[str, Any],
    *,
    budget: _PauseTagBudget | None = None,
    sfx_locked: bool = False,
    sfx_catalog_keys: set[str] | None = None,
    sfx_remaining: int | None = None,
) -> str | None:
    """按「插入补丁」改写送音文本（推荐用法：只加标签，不改正文）。

    Patch v4.47f：AI 新增的句中停顿标签 ``<#...#>`` 走收敛护栏
    （短句禁插 / 强标点不叠加 / 单句与整话配额）；被护栏拦下的停顿标签
    只丢这一条插入，**不影响同句合法的语气标签**。用户或原剧本里已有的
    停顿标签与语气词一律原样保留。

    Patch v4.53：补丁里出现 ``[sfx:key]`` 时**不再整句拒绝**——音效未锁
    且 key 在曲库里就照常插入；否则只忽略这一条 ``[sfx:...]``，同句合法的
    语气词 / 停顿 / 脱敏字替换照常落地，不再被连带误杀。
    """
    inserts = proposal.get("insert") or proposal.get("insertions")
    if not isinstance(inserts, (list, tuple)):
        return None
    text = original
    added_pause = 0
    sfx_left = sfx_remaining
    core_len = _core_len_without_tags(original)
    for item in inserts:
        if not isinstance(item, Mapping):
            return None
        tag = str(item.get("tag") or "").strip()
        is_inline_sfx = _is_inline_sfx(tag)
        if is_inline_sfx:
            # Patch v4.53：模型把 [sfx:key] 写进 tts_text 补丁时，不再整句拒绝。
            # 音效未锁且 key 合法 → 照常插入；否则只忽略这一条，
            # 同句合法的语气词 / 停顿 / 脱敏字替换照常落地。
            key = _inline_sfx_key(tag)
            if sfx_locked or (
                sfx_catalog_keys is not None and key not in sfx_catalog_keys
            ):
                continue
            if sfx_left is not None and sfx_left <= 0:
                # 全话音效额度已满：只忽略这一条音效，不牵连同句其它标签。
                continue
            sfx_left = (sfx_left - 1) if sfx_left is not None else None
        elif not _is_valid_new_tag(tag):
            return None
        anchor = str(item.get("after") or item.get("anchor") or "").strip()
        before = str(item.get("before") or "").strip()
        if anchor:
            found = text.find(anchor)
            if found < 0:
                if is_inline_sfx:
                    continue
                return None
            insert_at = found + len(anchor)
        elif before:
            found = text.find(before)
            if found < 0:
                if is_inline_sfx:
                    continue
                return None
            insert_at = found
        else:
            if is_inline_sfx:
                continue
            return None
        stripped = text.strip()
        if insert_at <= 0 or insert_at >= len(stripped):
            # 严禁贴在句首或句尾（句中音效例外：S5 原生支持句首边缘音效）。
            if _is_pause_tag(tag) or is_inline_sfx:
                continue
            return None
        if _tag_touching(text, insert_at):
            # 严禁连续堆叠标签。
            if is_inline_sfx:
                # Patch v4.53：音效标签允许与语气词 / 停顿标签相邻——送音阶段
                # 会先把 [sfx:...] 摘掉再送 TTS，引擎不会看到两个标签相连；
                # 但两个音效标签叠在一起仍然跳过这一条（送音阶段只能留一个）。
                if any(_is_inline_sfx(touching) for touching in _tags_touching(text, insert_at)):
                    continue
            elif _is_pause_tag(tag):
                continue
            else:
                return None
        if _is_pause_tag(tag):
            # Patch v4.47f：AI 本轮新增的句中停顿标签收敛。
            if core_len < PAUSE_TAG_MIN_CORE_LEN:
                continue
            if added_pause >= PAUSE_TAG_MAX_PER_BEAT:
                continue
            if _near_heavy_punct(_masked_core(text), insert_at):
                continue
            if budget is not None and not budget.take():
                continue
            added_pause += 1
        text = text[:insert_at] + tag + text[insert_at:]
    return text if text != original else None


def _inline_sfx_key(tag: str) -> str:
    """取出 ``[sfx:key]`` 里的 key（小写）。"""
    match = _INLINE_SFX_RE.fullmatch(tag.strip())
    if not match:
        return ""
    return match.group(1).strip().lower()


def _inline_sfx_keys(text: str) -> list[str]:
    """列出文本里全部行内音效标签的 key（小写）。"""
    return [m.group(1).strip().lower() for m in _INLINE_SFX_RE.finditer(text or "")]


def _apply_tts_text_proposal(
    original: str,
    proposal: Any,
    *,
    sfx_locked: bool,
    budget: _PauseTagBudget | None = None,
    sfx_catalog_keys: set[str] | None = None,
    sfx_remaining: int | None = None,
) -> str | None:
    """校验并采纳模型给出的送音文本；不合格返回 ``None``（保持原样）。

    Patch v4.47f：AI 本轮新增的句中停顿标签走收敛护栏；原剧本里已有的
    停顿标签与语气词原样保留，不受收敛影响。

    Patch v4.53：模型把合法的 ``[sfx:key]`` 错写进 ``tts_text`` 时，
    **不再整句拒绝**——音效未锁、key 在曲库里、且全话音效额度未满时保留
    （通道 4 会按同一标签去重），否则只忽略这一条 ``[sfx:...]``，同句合法的
    语气词 / 停顿 / 脱敏字替换照常落地。
    """
    if isinstance(proposal, Mapping):
        return _apply_tts_text_patch(
            original,
            proposal,
            budget=budget,
            sfx_locked=sfx_locked,
            sfx_catalog_keys=sfx_catalog_keys,
            sfx_remaining=sfx_remaining,
        )
    if not isinstance(proposal, str):
        return None
    proposed = proposal.strip()
    if not proposed:
        return None

    orig_core, orig_tags = _strip_tags(original.strip())
    prop_core, prop_tags = _strip_tags(proposed)
    if orig_core.strip() != prop_core.strip():
        # 正文被改写 —— 只接受「脱敏占位符」级别的替换（Patch v4.50）：
        # 字幕里的「混X」要在送音文本里念成「混蛋」，其余一字不改。
        if not _only_masked_placeholders_differ(
            orig_core.strip(), prop_core.strip()
        ):
            # 正文被改写 —— 一律拒绝（字幕与送音必须只做标签级微调）。
            return None

    orig_inline = [(off, tag) for off, tag in orig_tags if _is_inline_sfx(tag)]
    prop_non_sfx = [(off, tag) for off, tag in prop_tags if not _is_inline_sfx(tag)]
    # Patch v4.53：模型可能把合法的 [sfx:key] 直接写进 tts_text 字段。
    # 这类标签不再让整句被拒 —— 音效未锁、key 在曲库里、且全话音效额度未满时
    # 保留（通道 4 会按同一标签去重并计入 sfx_inserted）；否则只忽略这一条
    # [sfx:...]，同句的语气词 / 停顿照常落地。
    prop_inline: list[tuple[int, str]] = []
    seen_inline: set[str] = {_inline_sfx_key(tag) for _, tag in orig_inline}
    inline_offsets: set[int] = {off for off, _ in orig_inline}
    sfx_left = sfx_remaining
    if not sfx_locked:
        for offset, tag in prop_tags:
            if not _is_inline_sfx(tag):
                continue
            key = _inline_sfx_key(tag)
            if sfx_catalog_keys is not None and key not in sfx_catalog_keys:
                # 曲库里没有这个 key → 只忽略这一条音效标签。
                continue
            if sfx_left is not None and sfx_left <= 0:
                # 全话音效额度已满 → 只忽略这一条音效标签。
                continue
            if key in seen_inline:
                # 同一句里同一个音效只保留一次（原句已有的也不重复插）。
                continue
            if offset in inline_offsets:
                # 同一位置已经有音效标签 → 只忽略这一条音效标签。
                continue
            seen_inline.add(key)
            inline_offsets.add(offset)
            if sfx_left is not None:
                sfx_left -= 1
            prop_inline.append((offset, tag))
    orig_tag_texts = {tag for _, tag in orig_tags}

    core = prop_core.strip()
    core_len = len(core)
    prop_core_len = len(prop_core.strip())
    added_pause = 0
    kept_tags: list[tuple[int, str]] = []
    for offset, tag in prop_non_sfx:
        if tag in orig_tag_texts:
            # 原剧本 / 人工已有的标签：原样保留，不受收敛护栏影响。
            kept_tags.append((offset, tag))
            continue
        if not _is_valid_new_tag(tag):
            return None
        if _is_pause_tag(tag):
            # Patch v4.47f：AI 本轮新增的句中停顿标签收敛。
            if prop_core_len < PAUSE_TAG_MIN_CORE_LEN:
                continue
            if offset <= 0 or offset >= core_len:
                continue
            if added_pause >= PAUSE_TAG_MAX_PER_BEAT:
                continue
            if _near_heavy_punct(prop_core, offset):
                continue
            if budget is not None and not budget.take():
                continue
            added_pause += 1
        elif offset <= 0 or offset >= core_len:
            # 严禁句首句尾（语气标签沿用既有硬拒绝）。
            return None
        kept_tags.append((offset, tag))

    # Patch v4.53：按模型给出的原始顺序合并标签——音效标签与语气词 / 停顿
    # 标签落在同一位置时**不再整句拒绝**（送音阶段会先摘掉 [sfx:...]，
    # TTS 引擎不会看到两个标签相连）；只有两个音效标签叠在一起才丢这一条
    # 音效，不牵连同句合法的语气词 / 停顿 / 脱敏字替换。
    kept_set = {(off, tag) for off, tag in kept_tags}
    inline_set = {(off, tag) for off, tag in prop_inline}
    final_tags: list[tuple[int, str]] = []
    for offset, tag in prop_tags:
        if (offset, tag) in inline_set:
            final_tags.append((offset, tag))
        elif (offset, tag) in kept_set:
            final_tags.append((offset, tag))
    final_tags.extend(orig_inline)
    sorted_tags = sorted(final_tags, key=lambda item: item[0])
    for (off_a, tag_a), (off_b, tag_b) in zip(sorted_tags, sorted_tags[1:]):
        if off_a != off_b:
            continue
        if _is_inline_sfx(tag_a) or _is_inline_sfx(tag_b):
            # 音效标签与语气词 / 停顿标签同位：不算连续堆叠。
            continue
        # 连续堆叠。
        return None
    rebuilt = _rebuild(core, final_tags)
    if sfx_locked and _INLINE_SFX_RE.search(rebuilt) and not orig_inline:
        # 音效被锁定时不允许凭空新增行内音效。
        return None
    return rebuilt if rebuilt != original else None


# ---------------------------------------------------------------------------
# 分批与提示词
# ---------------------------------------------------------------------------


def build_calibration_batches(
    beats: Sequence[Mapping[str, Any]],
    *,
    context_before: int = 2,
    context_after: int = 2,
) -> list[CalibrationBatch]:
    """按幕把分句切成校正批次（每批带前后各若干句衔接上下文）。"""
    groups: list[tuple[str, list[int]]] = []
    for index, beat in enumerate(beats):
        scene_id = str(beat.get("scene_id") or "")
        if groups and groups[-1][0] == scene_id:
            groups[-1][1].append(index)
        else:
            groups.append((scene_id, [index]))

    batches: list[CalibrationBatch] = []
    for scene_id, indices in groups:
        start = indices[0]
        end = indices[-1]
        batches.append(
            CalibrationBatch(
                index=len(batches),
                scene_id=scene_id,
                beat_indices=list(indices),
                context_before=list(range(max(0, start - context_before), start)),
                context_after=list(
                    range(end + 1, min(len(beats), end + 1 + context_after))
                ),
            )
        )
    return batches


def _beat_first_panel_id(beat: Mapping[str, Any]) -> str:
    """取分句绑定的第一张分镜 ID。"""
    panels = beat.get("target_panel_ids")
    if isinstance(panels, (list, tuple)) and panels:
        return str(panels[0])
    return ""


def _is_wide_panel(
    beat: Mapping[str, Any],
    panel_metas: Mapping[str, PanelMeta] | None,
    wide_ratio: float,
) -> bool:
    """判断该分句绑定的分镜是否为宽格（宽 / 高 >= 阈值）。"""
    if not panel_metas:
        return False
    panel_id = _beat_first_panel_id(beat)
    meta = panel_metas.get(panel_id)
    if meta is None:
        return False
    width = float(getattr(meta, "width", 0) or 0)
    height = float(getattr(meta, "height", 0) or 0)
    if width <= 0 or height <= 0:
        return False
    return width / height >= wide_ratio


def _scene_info(
    scene_id: str,
    scenes: Sequence[StoryboardScene] | None,
    beats: Sequence[Mapping[str, Any]],
    indices: Sequence[int],
) -> dict[str, Any]:
    """汇总当前幕的背景信息（BGM 情绪 / 画面梗概 / 概述）。"""
    scene = None
    for candidate in scenes or ():
        if str(candidate.scene_id) == scene_id:
            scene = candidate
            break
    summary = ""
    if scene is not None:
        summary = str(getattr(scene, "visual_recap", "") or "")
    if not summary:
        for index in indices:
            text = str(beats[index].get("narration_text") or "").strip()
            if text:
                summary = text[:60]
                break
    return {
        "scene_id": scene_id,
        "title": str(getattr(scene, "title", "") or "") if scene else "",
        "location": str(getattr(scene, "location", "") or "") if scene else "",
        "bgm_mood": str(getattr(scene, "bgm_mood", "") or "") if scene else "",
        "summary": summary,
    }


def render_calibration_prompt(
    batch: CalibrationBatch,
    *,
    beats: Sequence[Mapping[str, Any]],
    scenes: Sequence[StoryboardScene] | None = None,
    style_profile: StyleProfileSpec | None = None,
    sfx_catalog: Sequence[Mapping[str, Any]] | None = None,
    fields: Sequence[str] | None = None,
    panel_metas: Sequence[PanelMeta] | Mapping[str, PanelMeta] | None = None,
    assets_dir: str | None = None,
) -> str:
    """渲染一个批次的校正提示词。

    Patch v4.47b：``panel_metas`` 由调用方透传（与
    :func:`apply_calibration_decisions` 同源），让提示词里的 ``is_wide``
    反映真实分镜宽高比；``sfx_catalog`` 为 ``None`` 时回退当前生效曲库，
    不再把空曲库喂给 ``{{SFX_CATALOG}}``。
    """
    profile = style_profile if style_profile is not None else get_style_profile(None)
    wanted = [name for name in (fields or CALIBRATION_FIELDS) if name in CALIBRATION_FIELDS]

    wide_ratio = float(profile.motion.wide_pan_ratio) if profile else 1.35
    panel_index = _index_panel_metas(panel_metas)
    payload_beats: list[dict[str, Any]] = []
    for index, is_context in [
        *[(i, False) for i in batch.beat_indices],
        *[(i, True) for i in batch.context_before],
        *[(i, True) for i in batch.context_after],
    ]:
        beat = beats[index]
        payload_beats.append(
            {
                "beat_id": str(beat.get("beat_id") or ""),
                "context": is_context,
                "speaker_role": str(beat.get("speaker_role") or "narrator"),
                # Patch v4.47e：三分类提示，旁白禁配情绪 / 声场，回忆句优先回声。
                "speech_kind": classify_beat_speech_kind(beat),
                "narration_text": str(beat.get("narration_text") or ""),
                "tts_text": str(beat.get("tts_text") or ""),
                "pause_after_ms": int(beat.get("pause_after_ms") or 0),
                "motion": str(beat.get("motion") or ""),
                "is_wide": _is_wide_panel(beat, panel_index, wide_ratio),
            }
        )

    # Patch v4.47b：未显式传曲库时回退当前生效曲库（内置 + 自定义），
    # 与 apply_calibration_decisions 的回退口径保持一致。
    effective_catalog = (
        list(sfx_catalog)
        if sfx_catalog is not None
        else get_effective_sfx_catalog(assets_dir)
    )
    catalog = effective_catalog[:SFX_CATALOG_LIMIT]
    scene = _scene_info(batch.scene_id, scenes, beats, batch.beat_indices)

    return render_prompt(
        load_prompt_template(CALIBRATE_PROMPT_FILENAME),
        {
            "FIELDS": ", ".join(wanted),
            "SCENE_INFO": "\n".join(f"- {key}: {value}" for key, value in scene.items() if value),
            "STYLE_PROFILE": "\n".join(
                f"- {key}: {value}" for key, value in profile.to_dict().items() if value
            ),
            "SFX_CATALOG": "\n".join(
                f"- {entry.get('key')}: {entry.get('label')}（{entry.get('group')}）"
                for entry in catalog
            ),
            "BEATS": "\n".join(
                f"- {json_line(beat)}" for beat in payload_beats
            ),
        },
    )


def json_line(payload: Mapping[str, Any]) -> str:
    """把一个分句渲染成单行 JSON（提示词里比 YAML 更省 token 也更好解析）。"""
    return json.dumps(payload, ensure_ascii=False)


def _extract_decisions(payload: Any) -> list[dict[str, Any]]:
    """从模型返回里抽出「每个 beat 的字段建议」。"""
    items: list[Any] = []
    if isinstance(payload, Mapping):
        raw = payload.get("beats")
        if isinstance(raw, (list, tuple)):
            items = list(raw)
        elif isinstance(payload.get("results"), (list, tuple)):
            items = list(payload["results"])
        else:
            items = [payload]
    elif isinstance(payload, (list, tuple)):
        items = list(payload)

    decisions: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        beat_id = str(item.get("beat_id") or item.get("id") or "").strip()
        if not beat_id:
            continue
        fields = item.get("fields")
        if not isinstance(fields, Mapping):
            fields = {
                key: value
                for key, value in item.items()
                if key not in {"beat_id", "id", "fields"}
            }
        decisions.append({"beat_id": beat_id, "fields": dict(fields)})
    return decisions


async def _request_batch(
    client: LLMClient,
    *,
    model: str,
    prompt: str,
) -> tuple[list[dict[str, Any]], str]:
    """调用一次云端校正模型，返回（决定列表, 实际使用的模型）。"""
    used_model = {"name": model}

    async def _call(chosen: str):
        used_model["name"] = chosen
        return await client.chat(
            [ChatMessage(role="user", content=prompt)],
            model=chosen,
            temperature=0.2,
            max_tokens=4000,
            enable_thinking=False,
        )

    response = await run_with_model_fallback(model, _call, label="Stage 4B AI 校正")
    payload = parse_json_response(
        response.content, finish_reason=response.finish_reason
    )
    return _extract_decisions(payload), used_model["name"]


# ---------------------------------------------------------------------------
# 收敛（纯函数，安全契约都在这里）
# ---------------------------------------------------------------------------


def _normalize_fields(fields: Sequence[str] | None) -> set[str]:
    """归一化「允许改写哪些字段」。"""
    if not fields:
        return set(CALIBRATION_FIELDS)
    return {name for name in fields if name in CALIBRATION_FIELDS}


def _locks_of(beat: Mapping[str, Any]) -> set[str]:
    """取该分句的人工锁定字段。"""
    raw = beat.get("manual_locks")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(item) for item in raw if str(item) in MANUAL_LOCK_FIELDS}


def _clamp_int(value: Any, low: int, high: int) -> int | None:
    """安全取整并钳位；非法值返回 ``None``。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return max(low, min(high, number))


def _pause_floor(
    index: int,
    beats: Sequence[Mapping[str, Any]],
    scenes: Sequence[StoryboardScene] | None,
) -> int:
    """跨分镜 / 跨幕的留白下限（与 Stage 4 节奏规则一致）。"""
    if index + 1 >= len(beats):
        return 0
    current = beats[index]
    following = beats[index + 1]
    current_scene = str(current.get("scene_id") or "")
    next_scene = str(following.get("scene_id") or "")
    if current_scene and next_scene and current_scene != next_scene:
        return PAUSE_CROSS_SCENE_FLOOR_MS
    current_panel = _beat_first_panel_id(current)
    next_panel = _beat_first_panel_id(following)
    if current_panel and next_panel and current_panel != next_panel:
        return PAUSE_CROSS_PANEL_FLOOR_MS
    return 0


def _append_sfx_suggestion(beat: dict[str, Any], key: str, anchor: str) -> None:
    """同步刷新该分句的音效建议（最多 3 条）。"""
    raw = beat.get("sfx_suggestions")
    items: list[dict[str, Any]] = []
    if isinstance(raw, (list, tuple)):
        for entry in raw:
            if isinstance(entry, Mapping):
                items.append(dict(entry))
    filtered = [entry for entry in items if str(entry.get("key") or "") != key]
    filtered.append(
        {
            "key": key,
            "reason": "AI 校正：情绪与画面高度契合",
            "source": "llm",
            "anchor_text": anchor,
        }
    )
    beat["sfx_suggestions"] = filtered[-3:]


def apply_calibration_decisions(
    beats: Sequence[Mapping[str, Any]],
    decisions: Sequence[Mapping[str, Any]],
    *,
    fields: Sequence[str] | None = None,
    respect_locks: bool = True,
    panel_metas: Sequence[PanelMeta] | Mapping[str, PanelMeta] | None = None,
    scenes: Sequence[StoryboardScene] | None = None,
    style_profile: StyleProfileSpec | None = None,
    sfx_catalog: Sequence[Mapping[str, Any]] | None = None,
    assets_dir: str | None = None,
) -> tuple[list[dict[str, Any]], CalibrationReport]:
    """把模型给出的决定**收敛**成安全的剧本改动（纯函数）。

    返回 ``(新分句列表, 校正报告)``；入参不被修改。
    """
    working: list[dict[str, Any]] = [dict(beat) for beat in beats]
    by_id: dict[str, dict[str, Any]] = {
        str(beat.get("beat_id") or ""): beat
        for beat in working
        if beat.get("beat_id")
    }
    index_by_id: dict[str, int] = {
        str(beat.get("beat_id") or ""): index
        for index, beat in enumerate(working)
        if beat.get("beat_id")
    }
    wanted = _normalize_fields(fields)
    report = CalibrationReport()

    catalog = (
        list(sfx_catalog)
        if sfx_catalog is not None
        else get_effective_sfx_catalog(assets_dir)
    )
    catalog_keys = {str(entry.get("key") or "") for entry in catalog}

    preferred_motions: dict[str, str] = {}
    locked_motion_ids: set[str] = set()
    changed_ids: list[str] = []
    #: 本轮通道 1 确实改写了情绪的分句 —— 它们的运镜交回状态机按新情绪重推。
    emotion_updated_ids: set[str] = set()
    #: Patch v4.47f：整话级句中停顿标签配额（AI 新增才消耗）。
    pause_tag_budget = _PauseTagBudget(PAUSE_TAG_EPISODE_MAX)
    #: Patch v4.47f：各幕内 AI 主动拉长重锤级留白的处数。
    heavy_pause_by_scene: dict[str, int] = {}
    #: Patch v4.47f：按分句序号记录「本轮被 AI 主动拉长到重锤级」的标记。
    heavy_pause_flags: list[bool] = [False] * len(working)

    for decision in decisions:
        beat_id = str(decision.get("beat_id") or "")
        beat = by_id.get(beat_id)
        if beat is None:
            continue
        raw_fields = decision.get("fields")
        if not isinstance(raw_fields, Mapping):
            raw_fields = {
                key: value
                for key, value in decision.items()
                if key not in {"beat_id", "id", "fields"}
            }
        locks = _locks_of(beat)
        changed = False
        # Patch v4.47e：旁白句不接受 AI 情绪 / 声场建议，未锁定的历史残留统一清理；
        # tts_text / sfx / pause / motion 四条通道对旁白照常生效，不受影响。
        narrator_beat = is_narrator_role(beat.get("speaker_role"))

        def _skip(field_name: str) -> bool:
            if field_name not in wanted:
                return True
            if respect_locks and field_name in locks:
                report.skipped_locked += 1
                return True
            return False

        # ---- 1) 情绪 ----------------------------------------------------
        if narrator_beat:
            # 旁白禁配情绪：本次建议直接丢弃；字段开放且未锁定时清掉历史残留。
            if "emotion" in wanted:
                if respect_locks and "emotion" in locks:
                    # 人工锁定优先：保持原值，并计入锁定跳过（与普通通道同口径）。
                    report.skipped_locked += 1
                elif beat.get("emotion") not in (None, "") or beat.get(
                    "emotion_source"
                ) not in (None, "auto"):
                    beat["emotion"] = None
                    beat["emotion_source"] = "auto"
                    report.field_counts["emotion"] = (
                        report.field_counts.get("emotion", 0) + 1
                    )
                    changed = True
        elif "emotion" in raw_fields and not _skip("emotion"):
            emotion = str(raw_fields.get("emotion") or "").strip().lower()
            if emotion in EMOTION_WHITELIST and beat.get("emotion") != emotion:
                beat["emotion"] = emotion
                beat["emotion_source"] = "llm"
                emotion_updated_ids.add(beat_id)
                report.field_counts["emotion"] = report.field_counts.get("emotion", 0) + 1
                changed = True

        # ---- 2) 声场特效（含力度） --------------------------------------
        if narrator_beat:
            # 旁白禁配音效场：字段开放且未锁定时，连力度一起清回 None。
            if "voice_effect" in wanted:
                if respect_locks and "voice_effect" in locks:
                    report.skipped_locked += 1
                elif beat.get("tts_sound_effect") not in (None, "") or beat.get(
                    "tts_intensity"
                ) is not None:
                    beat["tts_sound_effect"] = None
                    beat["tts_intensity"] = None
                    report.field_counts["voice_effect"] = (
                        report.field_counts.get("voice_effect", 0) + 1
                    )
                    changed = True
        elif "voice_effect" in raw_fields and not _skip("voice_effect"):
            proposal = raw_fields.get("voice_effect")
            effect = proposal
            intensity: Any = None
            if isinstance(proposal, Mapping):
                effect = proposal.get("effect") or proposal.get("value")
                intensity = proposal.get("intensity")
            effect_name = str(effect or "").strip().lower()
            if effect_name in VOICE_EFFECT_WHITELIST:
                if beat.get("tts_sound_effect") != effect_name:
                    beat["tts_sound_effect"] = effect_name
                    report.field_counts["voice_effect"] = (
                        report.field_counts.get("voice_effect", 0) + 1
                    )
                    changed = True
                if intensity is not None:
                    clamped = _clamp_int(intensity, INTENSITY_MIN, INTENSITY_MAX)
                    if clamped not in (None, 0) and beat.get("tts_intensity") != clamped:
                        beat["tts_intensity"] = clamped
                        report.field_counts["voice_effect"] = (
                            report.field_counts.get("voice_effect", 0) + 1
                        )
                        changed = True

        # ---- 3) 送音文本（只加标签） ------------------------------------
        if narrator_beat:
            # Patch v4.48：旁白禁语气词与句中停顿。AI 给旁白的语气 / 停顿建议
            # 一律忽略；老剧本里残留的语气词 / 停顿标签在字段开放且未锁定时清掉，
            # 但 [sfx:key] 句中动作音效必须原样保留。
            if "tts_text" in wanted:
                if respect_locks and "tts_text" in locks:
                    # 人工锁定优先：原样保留，并计入锁定跳过（与情绪 / 声场同口径）。
                    report.skipped_locked += 1
                else:
                    current = str(beat.get("tts_text") or "")
                    cleaned = _strip_narrator_performance_tags(current)
                    if cleaned != current:
                        beat["tts_text"] = cleaned
                        report.field_counts["tts_text"] = (
                            report.field_counts.get("tts_text", 0) + 1
                        )
                        changed = True
                    # Patch v4.50：Stage 4 不再预填 tts_text，脱敏字的同音词
                    # 改写改由本阶段负责——旁白也允许，但**只换占位符、不加标签**。
                    if "tts_text" in raw_fields:
                        base = cleaned or str(beat.get("narration_text") or "")
                        replaced = _apply_narrator_masked_replacement(
                            base, raw_fields.get("tts_text")
                        )
                        if replaced is not None and replaced != beat.get("tts_text"):
                            beat["tts_text"] = replaced
                            report.field_counts["tts_text"] = (
                                report.field_counts.get("tts_text", 0) + 1
                            )
                            changed = True
        elif "tts_text" in raw_fields and not _skip("tts_text"):
            # Patch v4.47b：真实 S4 剧本常只填 narration_text、tts_text 为空，
            # 此时以字幕原文为基准生成送音文本；narration_text 本身绝不可改。
            original = str(beat.get("tts_text") or beat.get("narration_text") or "")
            updated = _apply_tts_text_proposal(
                original,
                raw_fields.get("tts_text"),
                sfx_locked=respect_locks and "sfx" in locks,
                budget=pause_tag_budget,
                # Patch v4.53：模型把合法的 [sfx:key] 写进 tts_text 时不再整句拒绝，
                # 但仍要受「音效未锁 + key 在曲库里 + 全话音效额度未满」三重约束。
                sfx_catalog_keys=catalog_keys,
                sfx_remaining=max(0, SFX_TARGET_MAX - report.sfx_inserted),
            )
            if updated is not None and updated != beat.get("tts_text"):
                beat["tts_text"] = updated
                report.field_counts["tts_text"] = (
                    report.field_counts.get("tts_text", 0) + 1
                )
                changed = True
                # Patch v4.53：模型把合法的 [sfx:key] 直接写进 tts_text 时，
                # 这里计入全话音效额度（通道 4 会按同一标签去重，不会重复插入）。
                original_inline = set(_inline_sfx_keys(original))
                added_inline = [
                    key
                    for key in _inline_sfx_keys(updated)
                    if key not in original_inline
                ]
                if added_inline:
                    report.sfx_inserted += len(added_inline)
                    report.field_counts["sfx"] = (
                        report.field_counts.get("sfx", 0) + len(added_inline)
                    )

        # ---- 4) 句中音效 ------------------------------------------------
        if "sfx" in raw_fields and not _skip("sfx"):
            proposals = raw_fields.get("sfx")
            if isinstance(proposals, Mapping):
                proposals = [proposals]
            if isinstance(proposals, (list, tuple)):
                for item in proposals:
                    if report.sfx_inserted >= SFX_TARGET_MAX:
                        break
                    if not isinstance(item, Mapping):
                        continue
                    key = str(item.get("key") or "").strip().lower()
                    anchor = str(item.get("anchor") or "").strip()
                    if not key or not anchor:
                        continue
                    if not is_known_sfx_key(key, assets_dir=assets_dir):
                        fallback = sfx_fallback_key(key, assets_dir=assets_dir)
                        if not fallback or not is_known_sfx_key(
                            fallback, assets_dir=assets_dir
                        ):
                            continue
                        key = fallback
                    # Patch v4.47b：tts_text 缺省时回退字幕原文作为落点基准，
                    # 插入结果只写回 tts_text，narration_text 保持原样。
                    text = str(beat.get("tts_text") or beat.get("narration_text") or "")
                    # Patch v4.53：同句既插标签又插音效时，锚点可能已被
                    # 通道 3 插入的标签切开（例如 ``他推[sighs]开门`` 里的
                    # 锚点 ``推开门``）—— 用 _find_anchor_insert_pos 兜底定位，
                    # 不再因为 find() 失配而静默丢掉音效。
                    position = _find_anchor_insert_pos(text, anchor)
                    # 允许句首（position == 0）：s5_tts 原生支持句首边缘音效；
                    # 语气 / 停顿标签的句首禁令仍由 _apply_tts_text_* 负责。
                    if position < 0:
                        continue
                    tag = f"[sfx:{key}]"
                    if tag in text:
                        continue
                    beat["tts_text"] = text[:position] + tag + text[position:]
                    _append_sfx_suggestion(beat, key, anchor)
                    report.sfx_inserted += 1
                    report.field_counts["sfx"] = report.field_counts.get("sfx", 0) + 1
                    changed = True

        # ---- 5) 句后留白 ------------------------------------------------
        # Patch v4.48：旁白句直接跳过 AI 的 pause_after_ms 提案——保持 S4
        # 原本算好的跨格 400ms / 跨幕 1150ms / 常规节奏，不让 AI 给旁白乱加停顿。
        if (
            "pause_after_ms" in raw_fields
            and not narrator_beat
            and not _skip("pause_after_ms")
        ):
            # suggested 是 AI 主动给出的建议值；后面被 _pause_floor 抬升出来的
            # 基准留白不参与防扎堆判定，也不占该幕的重锤配额。
            suggested = _clamp_int(
                raw_fields.get("pause_after_ms"), PAUSE_MIN_MS, PAUSE_MAX_MS
            )
            if suggested is not None:
                index = index_by_id.get(beat_id, 0)
                scene_id = str(beat.get("scene_id") or "")
                # Patch v4.47f 修复：scene_heavy 必须无条件取值。
                # 旧写法只在「AI 主动建议 >= HEAVY_PAUSE_AFTER_MS」分支里赋值，
                # 而下面按「抬升后的值」再判一次 —— 跨幕下限把 500ms 抬到 1150ms 时，
                # 第二个分支成立但 scene_heavy 从未赋值 → UnboundLocalError。
                scene_heavy = heavy_pause_by_scene.get(scene_id, 0)
                if suggested >= HEAVY_PAUSE_AFTER_MS:
                    # Patch v4.47f：重锤级大留白防扎堆 —— 对话段连续拖拽会显得很假。
                    # 命中「紧邻上一句刚被拉长」或「本幕已拉长满额」就丢弃本次建议，
                    # 保持原节奏值（跨幕 / 跨格下限仍由 _pause_floor 保障）。
                    has_next_in_scene = (
                        bool(scene_id)
                        and index + 1 < len(working)
                        and str(working[index + 1].get("scene_id") or "") == scene_id
                    )
                    prev_heavy = index > 0 and heavy_pause_flags[index - 1]
                    if (has_next_in_scene and prev_heavy) or (
                        scene_heavy >= MAX_HEAVY_PAUSE_PER_SCENE
                    ):
                        suggested = None
                if suggested is not None:
                    value = max(suggested, _pause_floor(index, working, scenes))
                    if beat.get("pause_after_ms") != value:
                        beat["pause_after_ms"] = value
                        report.field_counts["pause_after_ms"] = (
                            report.field_counts.get("pause_after_ms", 0) + 1
                        )
                        changed = True
                        # 只有 AI 主动建议的重锤级留白才计入该幕配额与紧邻标记。
                        if suggested >= HEAVY_PAUSE_AFTER_MS:
                            heavy_pause_by_scene[scene_id] = scene_heavy + 1
                            if index < len(heavy_pause_flags):
                                heavy_pause_flags[index] = True

        # ---- 6) 运镜（意图交给状态机裁决） ------------------------------
        if "motion" in raw_fields and not _skip("motion"):
            motion = str(raw_fields.get("motion") or "").strip().lower()
            if motion in MOTION_AUTO_ALLOWED:
                preferred_motions[beat_id] = motion
            elif motion in {item.value for item in CameraMotion}:
                # 竖扫等非法运镜直接丢弃（禁竖扫）。
                report.field_counts.setdefault("motion_rejected", 0)
                report.field_counts["motion_rejected"] += 1
        else:
            if "motion" in raw_fields and respect_locks and "motion" in locks:
                locked_motion_ids.add(beat_id)

        if changed and beat_id not in changed_ids:
            changed_ids.append(beat_id)

    # 人工锁定的运镜：保留原值，并参与相邻状态推导。
    for beat_id, beat in by_id.items():
        locks = _locks_of(beat)
        if respect_locks and "motion" in locks:
            locked_motion_ids.add(beat_id)

    # 未被模型点名的分句：保留原运镜（避免无谓抖动）；情绪被改写的分句交给
    # 状态机重新推导（情绪 ↔ 运镜联动，Patch v4.47b：跳过原运镜保留）。
    for beat_id, beat in by_id.items():
        if beat_id in preferred_motions or beat_id in locked_motion_ids:
            continue
        if beat_id in emotion_updated_ids:
            # 本轮情绪已变：不保留旧运镜偏好，让 apply_auto_motions 按新情绪重推。
            continue
        current = str(beat.get("motion") or "")
        if current in MOTION_AUTO_ALLOWED:
            preferred_motions[beat_id] = current

    motions_before = {
        beat_id: str(beat.get("motion") or "") for beat_id, beat in by_id.items()
    }
    working, _motion_report = apply_auto_motions(
        working,
        panel_metas=panel_metas,
        scenes=scenes,
        style_profile=style_profile,
        preferred_motions=preferred_motions,
        locked_motion_ids=locked_motion_ids,
    )
    by_id_after = {
        str(beat.get("beat_id") or ""): beat
        for beat in working
        if beat.get("beat_id")
    }
    for beat_id, before in motions_before.items():
        after = str(by_id_after.get(beat_id, {}).get("motion") or "")
        if after != before:
            report.field_counts["motion"] = report.field_counts.get("motion", 0) + 1
            if beat_id not in changed_ids:
                changed_ids.append(beat_id)

    report.updated_beats = changed_ids
    report.field_counts.pop("motion_rejected", None)
    return working, report


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


async def calibrate_episode_script(
    client: LLMClient,
    *,
    model: str,
    beats: Sequence[Mapping[str, Any]],
    scenes: Sequence[StoryboardScene] | None = None,
    panel_metas: Sequence[PanelMeta] | Mapping[str, PanelMeta] | None = None,
    style_profile: StyleProfileSpec | None = None,
    fields: Sequence[str] | None = None,
    respect_locks: bool = True,
    sfx_catalog: Sequence[Mapping[str, Any]] | None = None,
    assets_dir: str | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    max_concurrency: int = CALIBRATE_MAX_CONCURRENCY,
) -> tuple[list[dict[str, Any]], CalibrationReport]:
    """跑一轮完整的 AI 校正（分批 → 云端模型 → 安全收敛）。

    Patch v4.47c+d：``on_progress`` 可选回调，每批（每幕）开始与完成各上报一次：

    ``{"batch_index": 1-based, "total_batches": N, "scene_id": ..., "done": bool}``

    回调内异常一律吞掉，进度上报绝不能打断校正主流程。

    Patch v4.49：分批改成**有界并发**（默认 :data:`CALIBRATE_MAX_CONCURRENCY` 批同时在飞）。
    汇总仍严格按 ``batch.index`` 升序拼接，因此全话配额（句中停顿上限、音效密度上限）
    的消费顺序与串行完全一致 —— 结果可复现，不受批返回快慢影响。
    """
    batches = build_calibration_batches(beats)
    used_model = model

    def _emit(payload: dict[str, Any]) -> None:
        if on_progress is None:
            return
        try:
            on_progress(payload)
        except Exception as exc:  # noqa: BLE001 - 进度上报失败不影响校正
            print(
                f"[s4b_calibrator] 告警：进度回调失败（{type(exc).__name__}: {exc}）",
                file=sys.stderr,
            )

    if not batches:
        new_beats, report = apply_calibration_decisions(
            beats,
            [],
            fields=fields,
            respect_locks=respect_locks,
            panel_metas=panel_metas,
            scenes=scenes,
            style_profile=style_profile,
            sfx_catalog=sfx_catalog,
            assets_dir=assets_dir,
        )
        report.model = used_model
        report.batches = 0
        return new_beats, report

    # Patch v4.49：并发执行，但**保序汇总**。
    effective_concurrency = max(1, min(int(max_concurrency), 6))
    sem = asyncio.Semaphore(effective_concurrency)
    batch_results: list[list[dict[str, Any]]] = [[] for _ in batches]
    used_models: list[str | None] = [None for _ in batches]
    completed_count = 0
    #: Patch v4.53：失败批次不再静默吞错 —— 记录失败幕数与摘要原因。
    failed_batches = 0
    batch_errors: list[str] = []

    # 开跑前先报一次总数：前端进度条立刻知道一共有几幕。
    _emit(
        {
            "batch_index": 0,
            "total_batches": len(batches),
            "scene_id": batches[0].scene_id,
            "done": False,
        }
    )

    async def _run_batch(batch: CalibrationBatch) -> None:
        nonlocal completed_count, failed_batches
        async with sem:
            prompt = render_calibration_prompt(
                batch,
                beats=beats,
                scenes=scenes,
                style_profile=style_profile,
                sfx_catalog=sfx_catalog,
                fields=fields,
                panel_metas=panel_metas,
                assets_dir=assets_dir,
            )
            try:
                items, batch_model = await _request_batch(client, model=model, prompt=prompt)
                batch_results[batch.index] = items
                used_models[batch.index] = batch_model
            except Exception as exc:  # noqa: BLE001 - 单批失败只降级，不影响全话
                print(
                    f"[s4b_calibrator] 告警：第 {batch.index + 1} 批校正失败"
                    f"（{type(exc).__name__}: {exc}），跳过该批",
                    file=sys.stderr,
                )
                # Patch v4.53：失败批次要能被前端看到（幕数 + 首条原因）。
                failed_batches += 1
                if len(batch_errors) < 5:
                    batch_errors.append(
                        f"第 {batch.index + 1} 幕（{batch.scene_id or '未命名'}）："
                        f"{type(exc).__name__}: {exc}"
                    )
            finally:
                # 失败批次也要把进度推到下一幕，避免前端进度条卡死。
                completed_count += 1
                _emit(
                    {
                        "batch_index": completed_count,
                        "total_batches": len(batches),
                        "scene_id": batch.scene_id,
                        "done": True,
                    }
                )

    await asyncio.gather(*[_run_batch(batch) for batch in batches])

    # 严格按 batch.index 升序汇总：并发只影响「什么时候拿到」，不影响「按什么顺序用」。
    decisions: list[dict[str, Any]] = []
    for index in range(len(batches)):
        decisions.extend(batch_results[index])
    used_model = next((item for item in reversed(used_models) if item), model)

    new_beats, report = apply_calibration_decisions(
        beats,
        decisions,
        fields=fields,
        respect_locks=respect_locks,
        panel_metas=panel_metas,
        scenes=scenes,
        style_profile=style_profile,
        sfx_catalog=sfx_catalog,
        assets_dir=assets_dir,
    )
    report.model = used_model
    report.batches = len(batches)
    # Patch v4.53：失败批次统计随报告一起回传给前端。
    report.failed_batches = failed_batches
    report.batch_errors = list(batch_errors)
    return new_beats, report
