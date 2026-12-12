"""Stage 4 镜头组范围：权威范围收敛、chapter/scene 对齐校验与报错映射。

从 :mod:`stages.s4_scriptwriter` 原样切出，实现由门面模块重导出。
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any
from core.normalize import (
    MAX_SPEED_OVERRIDE,
    MIN_SPEED_OVERRIDE,
    coerce_float,
    coerce_int,
    coerce_str,
    coerce_str_list,
    to_simplified_chinese,
)
from core.memory import Stage4Context
from core.panel_ids import PanelIdResolver, panel_sort_key
from core.panel_scope import order_beats_by_scene
from core.schemas import (
    MINIMAX_STABLE_EMOTIONS,
    EpisodeStoryboard,
    PanelVisionInfo,
    StoryboardScene,
    StoryChapter,
    VisionWindowOutput,
)
from core.style_profiles import StyleProfileSpec
from providers.llm_base import LLMClient
from stages.s3_vision import is_text_only_card

from stages.s4_parts.s4_memory_sync import exclude_pure_text_cards

#: Patch v4.14：MiniMax 语气词标签与停顿标签的**完整匹配**模式
#: （统一由 ``utils.tts_tags`` 提供，避免各处正则漂移）。
#:
#: 拼音校验与剥除都按标签边界切段处理：标签本身不是拼音，必须原样保留；
#: 而标签里的拉丁字母（``(coughs)``）又绝不能被当成拼音误杀。
#: 从顺位校验错误文本里提取 panel id（兼容 ``p_005`` 与旧写法 ``panel_005``）。
_ERROR_PANEL_ID_RE = re.compile(r"p(?:anel)?_\d{3}")



def _strip_punctuation(text: str) -> str:
    """去掉标点与空白，只留文字本体（用于必保原话比对）。"""
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", coerce_str(text))



@lru_cache(maxsize=8192)
def _simplified_quote_core(text: str) -> str:
    """去标点 + 简繁统一后的核心文本（带缓存，避免大批量比对反复跑 OpenCC）。"""
    return _strip_punctuation(to_simplified_chinese(text))


def _quote_core(quote: str) -> str:
    """必保原话的核心片段（去标点后的正文，Patch v4.73 起统一简繁）。

    Patch v4.73：台本里用户手录的台词可能是繁体，而模型产出恒为简体；
    两侧不统一就永远比不中，表现为「85 句必保台词大量判定为漏念」。
    这里统一转简体后再去标点，纯简体文本原样返回（零回归）。
    """
    return _simplified_quote_core(coerce_str(quote))



#: Patch v4.72：短台词（核心文本不超过该长度）必须**完整**出现才算念到。
SHORT_QUOTE_CORE_MAX = 8
#: Patch v4.72：长台词除完整包含外，还接受「头 8 字 + 尾 6 字」双锚点同时命中
#: （中间被 TTS 断句/语气词切开时仍能判为念到，但只靠开头撞车不再算通过）。
QUOTE_ANCHOR_HEAD = 8
QUOTE_ANCHOR_TAIL = 6


def _scene_hit_beats(
    beats: Sequence[dict[str, Any]],
    scene: StoryboardScene,
) -> list[dict[str, Any]]:
    """命中某幕 ``panel_ids`` 的解说句。"""
    panel_ids = set(scene.panel_ids or [])
    return [
        beat
        for beat in beats
        if panel_ids & set(coerce_str_list(beat.get("target_panel_ids") or []))
    ]


def _scene_spoken_text(hit: Sequence[dict[str, Any]]) -> str:
    """把命中幕的解说句拼成一段去标点的「已念文本」（Patch v4.73：统一简繁）。

    口径必须与 :func:`_quote_core` 完全一致（都转简体），否则台词是繁体、
    解说是简体时永远判为漏念。
    """
    return _simplified_quote_core(
        " ".join(
            f"{coerce_str(beat.get('narration_text'))}"
            f"{coerce_str(beat.get('tts_text'))}"
            for beat in hit
        )
    )


def _quote_spoken(core: str, spoken: str) -> bool:
    """Patch v4.72：判断一句必保原话是否真的被念到。

    * 短句（``len(core) <= SHORT_QUOTE_CORE_MAX``）：必须整句出现在 ``spoken`` 里；
    * 长句：整句包含，或「头 8 字 + 尾 6 字」双锚点同时命中。

    旧实现只要求「前 6 字」出现就算通过——长句的前 6 字极容易在旁白里
    被顺带撞上（例如「那个女生就是……」），于是 103 条里 86 条漏念也判通过。
    """
    if not core:
        return True
    if core in spoken:
        return True
    if len(core) <= SHORT_QUOTE_CORE_MAX:
        return False
    return (
        core[:QUOTE_ANCHOR_HEAD] in spoken
        and core[-QUOTE_ANCHOR_TAIL:] in spoken
    )


def find_missing_locked_quotes(
    beats: Sequence[dict[str, Any]],
    scene: StoryboardScene,
) -> list[str]:
    """Patch v4.72：返回某幕里**没被念到**的必保原话（保持原顺序、去重）。"""
    spoken = _scene_spoken_text(_scene_hit_beats(beats, scene))
    missing: list[str] = []
    seen: set[str] = set()
    for quote in scene.locked_quotes or []:
        core = _quote_core(quote)
        if not core or core in seen:
            continue
        seen.add(core)
        if not _quote_spoken(core, spoken):
            missing.append(str(quote))
    return missing


def validate_storyboard_coverage(
    beats: Sequence[dict[str, Any]],
    active_scenes: Sequence[StoryboardScene],
) -> list[StoryboardScene]:
    """校验解说句是否覆盖了每个必保幕，返回**缺失幕列表**（空列表表示全通过）。

    判定规则（Patch v4.0 Patch 19，v4.72 收紧必保原话匹配）：

    1. 幕必须 ``enabled`` 且 ``must_cover``；
    2. 命中该幕 ``panel_ids`` 的 beat 数量 ``>= 1``（该幕分镜 ``>= 3`` 格时至少 ``>= 2`` 条）；
    3. 该幕 ``locked_quotes`` 的每一句都必须被判为「已念到」
       （详见 :func:`_quote_spoken`；不再接受只靠前 6 字撞车通过）。
    """
    missing: list[StoryboardScene] = []
    for scene in active_scenes:
        if not scene.enabled or not scene.must_cover:
            continue
        panel_ids = set(scene.panel_ids or [])
        hit = _scene_hit_beats(beats, scene)
        required = 2 if len(panel_ids) >= 3 else 1
        if len(hit) < required:
            missing.append(scene)
            continue
        spoken = _scene_spoken_text(hit)
        for quote in scene.locked_quotes or []:
            core = _quote_core(quote)
            if not _quote_spoken(core, spoken):
                missing.append(scene)
                break
    return missing


# ---------------------------------------------------------------------------
# Patch v4.72：按幕体量分配条数预算 / 长幕子分段
# ---------------------------------------------------------------------------
#: 单幕分镜数超过该值、或必保台词数超过 ``LONG_SCENE_QUOTE_LIMIT`` 时，
#: 4B 阶段把该幕切成若干子段分别拆拍，避免一次模型调用硬吞「67 格 + 103 句」。
LONG_SCENE_PANEL_LIMIT = 25
LONG_SCENE_QUOTE_LIMIT = 18
#: 子分段的目标格数（每段约 16~20 格）。
SEGMENT_TARGET_PANELS = 18


def _quote_core_list(quotes: Sequence[str] | None) -> list[str]:
    """去标点后非空的必保台词（保持原顺序，按核心文本去重）。"""
    result: list[str] = []
    seen: set[str] = set()
    for quote in quotes or []:
        core = _quote_core(quote)
        if not core or core in seen:
            continue
        seen.add(core)
        result.append(str(quote))
    return result


def allocate_scene_beat_budgets(
    active_scenes: Sequence[StoryboardScene],
    scene_windows: Sequence[Sequence[str]],
) -> list[str]:
    """Patch v4.72：按「幕内分镜密度 + 必保台词数」给每幕分配条数预算。

    旧实现把全话预算 :func:`_split_budget` 均分给各幕，于是「67 格 + 103 条
    必保原话」的大幕和「6 格 + 4 条」的小幕拿一样多的条数，大幕连一句一格
    都做不到。这里改为按幕体量分别计算：

    * 基础密度：``base_low = max(3, round(panel_count * 0.55))``，
      ``base_high = max(base_low + 3, round(panel_count * 1.15))``；
    * 必保台词托底（``quote_count > 0``）：``low = max(base_low, quote_count)``，
      ``high = max(base_high, round(quote_count * 1.35) + 4)``。

    返回与 ``active_scenes`` 等长的 ``"low~high 条"`` 文本列表。
    例：67 格 + 103 句 → ``"103~143 条"``；6 格 + 4 句 → ``"4~9 条"``。
    """
    budgets: list[str] = []
    for index, scene in enumerate(active_scenes):
        window = (
            scene_windows[index]
            if index < len(scene_windows)
            else list(scene.panel_ids or [])
        )
        panel_count = len(list(dict.fromkeys(str(item) for item in window)))
        quote_count = len(_quote_core_list(scene.locked_quotes))
        base_low = max(3, round(panel_count * 0.55))
        base_high = max(base_low + 3, round(panel_count * 1.15))
        if quote_count > 0:
            low = max(base_low, quote_count)
            high = max(base_high, round(quote_count * 1.35) + 4)
        else:
            low, high = base_low, base_high
        budgets.append(f"{low}~{high} 条")
    return budgets


def locate_quote_panels(
    scene: StoryboardScene,
    panel_map: Mapping[str, PanelVisionInfo],
) -> dict[str, list[str]]:
    """Patch v4.72：把每条必保台词归属到「出现这句对白的分镜」。

    比对口径：分镜 ``dialogues[].text`` 去标点后与台词核心文本互相包含；
    Patch v4.73 起两侧都先做简繁统一（台本台词可能是繁体、分镜气泡恒为简体）。

    Patch v4.73：长句（核心文本 ``>= 8`` 字）额外支持「前 8 字锚点命中」——
    用户微调一两个字、或繁简用字差异（如「裡/里」）时整句包含会失效，
    归属不到就全部落进 ``leftovers`` 强塞到最后一个子段，台词与画面对不上。

    归属不到任何单格对白的（人工手录台词 / S3 改写过）返回空列表，
    由调用方按「最后一个子段 + 覆盖补写 + 确定性兜底」补齐，绝不静默丢弃。
    """
    result: dict[str, list[str]] = {}
    for quote in _quote_core_list(scene.locked_quotes):
        core = _quote_core(quote)
        owners: list[str] = []
        for panel_id in dict.fromkeys(scene.panel_ids or []):
            panel = panel_map.get(panel_id)
            if panel is None:
                continue
            texts = _simplified_quote_core(
                " ".join(
                    coerce_str(getattr(bubble, "text", ""))
                    for bubble in (getattr(panel, "dialogues", ()) or ())
                )
            )
            if not texts:
                continue
            if core in texts or (len(texts) >= 4 and texts in core):
                owners.append(panel_id)
                continue
            # Patch v4.73：长句辅助定位（前 8 字锚点），避免整幕台词掉进末子段。
            if len(core) >= 8 and core[:8] in texts:
                owners.append(panel_id)
        result[quote] = owners
    return result


# ---------------------------------------------------------------------------
# Patch v4.73：模型多轮补写后仍缺失的必保台词 → 确定性兜底补齐（0 丢失）
# ---------------------------------------------------------------------------
#: 分镜气泡情绪 → MiniMax 稳定声场情绪的收敛表（气泡取值只有 7 种，
#: 送音只认 :data:`core.schemas.MINIMAX_STABLE_EMOTIONS` 这 8 种）。
_BUBBLE_EMOTION_MAP = {
    "calm": "calm",
    "happy": "happy",
    "angry": "angry",
    "sad": "sad",
    "shocked": "surprised",
    "whisper": "calm",
    "tense": "fearful",
}


def _common_prefix_len(left: str, right: str) -> int:
    """两段文本的最长公共前缀长度。"""
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


def _match_quote_bubble(
    panel: PanelVisionInfo | None,
    quote: str,
) -> tuple[str, str]:
    """在分镜的气泡里找到这句台词，取其说话人与情绪。

    匹配口径：去标点（并统一简繁）后互相包含（分数取较短者长度），
    否则退化为最长公共前缀。匹配不到气泡时返回 ``("未知角色", "calm")``。
    """
    core = _quote_core(quote)
    best_score = 0
    best_speaker = ""
    best_emotion = ""
    for bubble in (getattr(panel, "dialogues", ()) or ()):
        text = _quote_core(coerce_str(getattr(bubble, "text", "")))
        if not text:
            continue
        if core and text and (core in text or text in core):
            score = min(len(core), len(text))
        else:
            score = _common_prefix_len(core, text)
        if score > best_score:
            best_score = score
            best_speaker = coerce_str(getattr(bubble, "speaker_guess", ""))
            best_emotion = coerce_str(getattr(bubble, "emotion", ""))
    speaker = best_speaker or "未知角色"
    emotion = _BUBBLE_EMOTION_MAP.get(best_emotion, "calm")
    if emotion not in MINIMAX_STABLE_EMOTIONS:
        emotion = "calm"
    return speaker, emotion


def _quote_display_text(quote: str) -> str:
    """台词的展示形态（带中文双引号；首尾已有引号则不重复包裹）。"""
    text = coerce_str(quote).strip()
    if not text:
        return ""
    if text.startswith("“") and text.endswith("”"):
        return text
    return f"“{text}”"


def _inject_insert_index(
    beats: Sequence[dict[str, Any]],
    scene: StoryboardScene,
    owner_panel_id: str,
    order: Mapping[str, int],
) -> int:
    """兜底句在数组里的插入位置。

    规则：插到「所属幕内分镜位置 ``<= owner_panel_id``」的**最后**一条 beat
    之后；若该幕还没有更早位置的 beat，则插到该幕首条之前。
    这样全话分镜顺序严格单调不倒流。
    """
    scene_panels = set(scene.panel_ids or [])
    owner_position = order.get(owner_panel_id, len(order))
    insert_at: int | None = None
    for index, beat in enumerate(beats):
        ids = set(coerce_str_list(beat.get("target_panel_ids") or []))
        if not (ids & scene_panels):
            continue
        positions = [order.get(panel_id, len(order)) for panel_id in ids]
        if not positions:
            continue
        if min(positions) <= owner_position:
            insert_at = index + 1
    if insert_at is not None:
        return insert_at
    for index, beat in enumerate(beats):
        ids = set(coerce_str_list(beat.get("target_panel_ids") or []))
        if ids & scene_panels:
            return index
    return len(beats)


def inject_missing_locked_quotes(
    beats: Sequence[dict[str, Any]],
    active_scenes: Sequence[StoryboardScene],
    panel_map: Mapping[str, PanelVisionInfo],
    ordered_panel_ids: Sequence[str],
) -> tuple[list[dict[str, Any]], list[tuple[int, str, list[str]]]]:
    """Patch v4.73：模型多轮补写后仍缺失的必保台词，**确定性兜底补齐**。

    模型补写是概率过程：题材越怪、台词越长、幕越大，漏词几乎必然发生
    （ep_018 实测：85 句必保台词跑满 3 轮补写仍丢 83 句）。旧实现只把漏词
    写进 stderr 日志就收工，成片里那几句就此消失——用户看到的是「台词凭空
    蒸发」。这里在多轮补写结束、覆盖校验仍报缺失时，用**分镜原文**把漏掉的
    台词逐句补回成独立 beat：

    * 归属面板：:func:`locate_quote_panels` 找到出现这句对白的分镜；找不到
      时回退到该幕有效分镜的中间格（保证有画面可配）。
    * 说话人与情绪：取该格 ``dialogues`` 里重合度最高的那个气泡；匹配不到
      时用 ``未知角色`` / ``calm``。
    * 插入位置：按分镜顺序精准插入，保证全话分镜时间顺序严格单调不倒流。

    返回 ``(补齐后的 beats, [(幕序号, 台词, [归属分镜]), ...])``。
    """
    result = [beat for beat in beats if isinstance(beat, dict)]
    records: list[tuple[int, str, list[str]]] = []
    order = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    for scene in active_scenes:
        if not scene.enabled or not scene.must_cover:
            continue
        missing = find_missing_locked_quotes(result, scene)
        if not missing:
            continue
        owners = locate_quote_panels(scene, panel_map)
        scene_panels = [
            panel_id
            for panel_id in dict.fromkeys(scene.panel_ids or [])
            if panel_id in order
        ]
        for quote in missing:
            owner = next(
                (
                    panel_id
                    for panel_id in (owners.get(quote) or [])
                    if panel_id in order
                ),
                "",
            )
            if not owner and scene_panels:
                # 归属不到单格对白（人工手录 / S3 改写）：回退到该幕中间格。
                # 宁可位置不够精准，也不能让这句台词凭空消失。
                owner = scene_panels[len(scene_panels) // 2]
            if not owner:
                continue
            speaker, emotion = _match_quote_bubble(panel_map.get(owner), quote)
            beat: dict[str, Any] = {
                "beat_id": "b_inject",
                "narration_text": _quote_display_text(quote),
                "tts_text": None,
                "speaker_role": speaker,
                "emotion": emotion,
                "emotion_source": "auto",
                "target_panel_ids": [owner],
                "scene_id": scene.scene_id,
                "pause_after_ms": 350,
                "motion": "static",
            }
            insert_at = _inject_insert_index(result, scene, owner, order)
            result = result[:insert_at] + [beat] + result[insert_at:]
            records.append((int(scene.scene_index or 0), str(quote), [owner]))
    return result, records


def split_scene_for_4b(
    scene: StoryboardScene,
    window: Sequence[str],
    panel_map: Mapping[str, PanelVisionInfo],
) -> list[tuple[list[str], list[str]]]:
    """Patch v4.72：长幕 / 多必保台词幕在 4B 阶段切成子段。

    返回 ``[(子段分镜窗口, 子段必保台词), ...]``：

    * 幕内分镜 ``<= LONG_SCENE_PANEL_LIMIT`` 且必保台词
      ``<= LONG_SCENE_QUOTE_LIMIT`` 时不切，原样返回一段；
    * 否则按分镜顺序切成每段约 :data:`SEGMENT_TARGET_PANELS` 格；
    * 每条必保台词只归到「出现它的那一格」所在的子段；
    * 归属不到具体分镜的台词全部托底放进**最后一个子段**（绝不静默丢弃）。
    """
    panel_ids = list(dict.fromkeys(str(item) for item in window))
    quotes = _quote_core_list(scene.locked_quotes)
    if (
        len(panel_ids) <= LONG_SCENE_PANEL_LIMIT
        and len(quotes) <= LONG_SCENE_QUOTE_LIMIT
    ):
        return [(panel_ids, quotes)]
    if not panel_ids:
        return [([], quotes)]
    segment_count = max(1, -(-len(panel_ids) // SEGMENT_TARGET_PANELS))
    segment_size = -(-len(panel_ids) // segment_count)
    segments = [
        panel_ids[start : start + segment_size]
        for start in range(0, len(panel_ids), segment_size)
    ]
    segment_quotes: list[list[str]] = [[] for _ in segments]
    segment_of_panel = {
        panel_id: index
        for index, segment in enumerate(segments)
        for panel_id in segment
    }
    owners = locate_quote_panels(scene, panel_map)
    leftovers: list[str] = []
    for quote in quotes:
        placed = False
        for panel_id in owners.get(quote) or []:
            index = segment_of_panel.get(panel_id)
            if index is not None:
                segment_quotes[index].append(quote)
                placed = True
                break
        if not placed:
            leftovers.append(quote)
    if leftovers:
        # 托底：归属不到单格的台词随最后一个子段补写，绝不静默丢弃。
        segment_quotes[-1].extend(leftovers)
        print(
            f"[s4_scriptwriter] 幕 {scene.scene_id} 有 {len(leftovers)} 条必保台词"
            "归属不到具体分镜，已托底并入最后一个子段。",
            file=sys.stderr,
        )
    return list(zip(segments, segment_quotes, strict=True))



def _storyboard_constraints_block(
    active_scenes: Sequence[StoryboardScene],
    reference_only_ids: Iterable[str] | None = None,
    scene_word_budgets: Sequence[tuple[int, int]] | None = None,
) -> str:
    """给 4A 故事反写的「分幕约束」文本。

    Patch v4.36：``reference_only_ids`` 是「只在 4A 讲故事时作参考、不会出镜」
    的分镜（被移出/跳过的）。它们的台词仍是真实剧情，必须让模型结合理解并
    把必要台词融入相邻的启用镜头所在章节，但**不得**为它们单独开章。

    Patch v4.73：``scene_word_budgets`` 是整话正文预算按各幕台词量分好的
    ``(下限, 上限)`` 列表，逐幕写进约束里，避免「整话预算够、单章却写不够」。
    """
    reference_only = sorted({str(item) for item in (reference_only_ids or ())})
    if not active_scenes:
        lines = [
            "【分幕约束】本话未启用镜头组编排：章节数 3~8 章，"
            "按分镜时间顺序单调排列，每章自带 panel_hint_range。"
        ]
        if reference_only:
            lines.append(
                "【仅参考分镜】以下分镜不在任何启用镜头组内，台词属于真实剧情，"
                "请结合理解并把必要台词融入相邻章节，但不得为其单独开章："
                + "、".join(reference_only)
            )
        return "\n".join(lines)
    lines = [
        f"【分幕约束】本话已切分为 {len(active_scenes)} 个镜头组，"
        "章节数量与顺序必须与下表严格一一对应（第 i 章 = 第 i 幕）：",
        # Patch v4.66：幕标题形如「第 1 幕 · 病房」，location 是 4~12 字的地点标签。
        # 模型会把它当成现成的「时间 + 地点」开场照抄，写出「黄昏巷弄。」这类
        # 无谓语的电报句，所以必须显式声明它只是定位参考。
        "（下列幕标题里的地点只是**分幕定位参考**，禁止直接照抄当解说句开头；"
        "时间、地点要按口语说完整，例如「都已经到了深夜，医院的走廊里……」）",
    ]
    budgets = list(scene_word_budgets or ())
    for index, scene in enumerate(active_scenes, start=1):
        panel_ids = list(scene.panel_ids or [])
        span = f"{panel_ids[0]} ~ {panel_ids[-1]}" if panel_ids else "（无分镜）"
        lines.append(
            f"- 第 {index} 幕（{scene.title or '未命名幕'}）："
            f"分镜 {span}，共 {len(panel_ids)} 格"
        )
        if index - 1 < len(budgets):
            word_low, word_high = budgets[index - 1]
            lines.append(
                f"  · 本章篇幅：约 {word_low}~{word_high} 字"
                "（按本幕台词量分配；台词多的幕就写长，不要把台词合并成转述）"
            )
        if scene.user_note:
            lines.append(f"  · 必讲要点：{scene.user_note}")
        if scene.locked_quotes:
            lines.append(f"  · 必保原话：{'；'.join(scene.locked_quotes)}")
        if scene.visual_recap:
            lines.append(f"  · 画面复核：{scene.visual_recap}")
    if reference_only:
        lines.append(
            "【仅参考分镜】以下分镜被移出或跳过，不在任何启用镜头组内，"
            "不会出镜；但它们的台词属于真实剧情，必须结合理解并把必要台词"
            "融入相邻启用镜头所在章节，不得为其单独开章、也不得引用其编号："
            + "、".join(reference_only)
        )
    return "\n".join(lines)



def _scene_directives_block(
    scene: StoryboardScene | None,
    *,
    locked_quotes_override: Sequence[str] | None = None,
) -> str:
    """给 4B 拆拍的「本幕指令」文本。

    Patch v4.72：新增 ``locked_quotes_override``——长幕切子段后，每次 4B 调用
    只该看到「属于这一子段」的必保台词，而不是整幕 103 句的整串清单。
    """
    if scene is None:
        return "（本幕没有额外约束，按故事节奏自行拆拍）"
    lines = [f"本幕标题：{scene.title or '未命名幕'}"]
    # Patch v4.66：幕标题带地点标签（「第 1 幕 · 病房」）。模型很容易把它当作
    # 现成的开场白照抄，产出「深夜医院。」这种无谓语的电报句；这里贴在中性位置上
    # 声明它只作定位参考。（地点本身仍在 title 里，不改 title 的生成口径。）
    lines.append(
        "（幕标题只作分幕地点参考，禁止直接照抄当解说句；"
        "时间、地点要按口语说完整，例如「都已经到了深夜，医院的走廊里……」）"
    )
    if scene.user_note:
        lines.append(f"必讲要点：{scene.user_note}")
    quotes = (
        list(locked_quotes_override)
        if locked_quotes_override is not None
        else list(scene.locked_quotes or [])
    )
    if quotes:
        lines.append(f"必保原话（必须原样念出）：{'；'.join(quotes)}")
    if scene.visual_recap:
        lines.append(f"画面复核：{scene.visual_recap}")
    lines.append("本幕关键动作与转折必须讲到；只允许跳过纯粹重复的静态反应格。")
    return "\n".join(lines)



def _scene_count_feedback(
    active_scenes: Sequence[StoryboardScene],
    chapter_count: int,
    ordered_panel_ids: Sequence[str],
) -> str:
    """4A 章数与启用幕数不符时的定向反馈（Patch v4.29）。

    章与幕不是一一对应，后续 4B 会把第 k 章的解说挂到第 k 幕的分镜上——
    章数错了，画面就整体错位。这里把期望的幕数与每幕的分镜边界原样告诉模型。
    """
    lines = [
        f"【分幕数目校验失败】你返回了 {chapter_count} 章，但本话启用幕共 "
        f"{len(active_scenes)} 幕。章与幕必须一一对应，否则解说会配错画面。"
        "请严格按下列幕边界重新输出："
    ]
    for index, scene in enumerate(active_scenes, start=1):
        panel_ids = list(scene.panel_ids or [])
        span = f"{panel_ids[0]} ~ {panel_ids[-1]}" if panel_ids else "（无分镜）"
        lines.append(
            f"- 第 {index} 章 = 第 {index} 幕"
            f"（{scene.title or '未命名幕'}）：分镜 {span}，共 {len(panel_ids)} 格"
        )
    lines.append(
        f"请输出恰好 {len(active_scenes)} 章，章节标题写成「第 k 章」，"
        "每章只讲对应幕出现的画面，不得跨幕合并或拆分。"
    )
    return "\n".join(lines)



def _important_panel_ids(
    panels: Sequence[Any],
    active_scenes: Sequence[StoryboardScene],
    *,
    scene_mode: bool,
) -> list[str]:
    """「重要分镜」= 有对白、且（Scene-Grounded 下）落在**启用幕**里的分镜。

    Patch v4.0 Patch 20.1：启用镜头组编排后，重要分镜的统计范围必须收窄到
    启用幕。否则被禁用幕或未编入任何幕的分镜会把 4B 拖进反复重写，
    而这些分镜本来就不该被讲。
    """
    ids = [
        panel.panel_id for panel in panels if getattr(panel, "dialogues", None)
    ]
    if not scene_mode:
        return ids
    enabled_panel_ids: set[str] = set()
    for scene in active_scenes:
        if scene.enabled:
            enabled_panel_ids.update(scene.panel_ids or [])
    return [panel_id for panel_id in ids if panel_id in enabled_panel_ids]



# ---------------------------------------------------------------------------
# Patch v4.29：镜头组编排范围收敛（概览 / 4A / 4B 共用同一权威范围）
# ---------------------------------------------------------------------------


async def _resolve_storyboard_context(
    *,
    client: LLMClient,
    model: str,
    story_model: str,
    context: Stage4Context,
    episode_id: str,
    vision: VisionWindowOutput | None,
    storyboard: EpisodeStoryboard | None,
    storyboard_path: Path | None,
    vision_client: LLMClient | None,
    vision_model: str,
    panels_dir: Path | None,
    reset_storyboard: bool,
    storyboard_sink: list[EpisodeStoryboard] | None,
    style_profile: StyleProfileSpec | None = None,
) -> tuple[EpisodeStoryboard | None, list[StoryboardScene], bool]:
    """解析本话镜头组编排，返回 ``(编排, 启用幕列表, 是否启用逐幕模式)``。

    Patch v4.29：这段原本排在 ``_write_overview`` 与 4A **之后**，导致概览与
    故事反写仍然「看着整话全部分镜」，而 4B 只在启用幕的窗口里挑图——
    人工重组编排后两边看到的世界不一致，解说就会大面积对不上画面。
    现在提前到撰稿之前，让「启用幕的分镜范围」成为全程唯一权威范围。
    """
    if vision is None or not vision.panels:
        return None, [], False
    # 局部导入，避免 stages 包内部的循环依赖。
    from stages import s3b_scenes

    resolved_storyboard: EpisodeStoryboard | None
    scene_mode = False
    if storyboard is not None:
        resolved_storyboard = storyboard
        scene_mode = True
    elif storyboard_path is not None:
        # Patch v4.19：改走语义切幕（LLM 通看整话摘要定幕边界），
        # 内部失败时无感回退规则切幕；人工编排依然绝不覆写。
        resolved_storyboard = await s3b_scenes.resolve_or_build_storyboard(
            client,
            episode_id=episode_id,
            vision=vision,
            storyboard_path=Path(storyboard_path),
            model=story_model or model,
            reset=reset_storyboard,
            style_profile=style_profile,
        )
        scene_mode = True
    else:
        resolved_storyboard = s3b_scenes.auto_build_storyboard(
            episode_id, vision, style_profile=style_profile
        )
    active_scenes: list[StoryboardScene] = []
    if resolved_storyboard is not None:
        active_scenes = [scene for scene in resolved_storyboard.scenes if scene.enabled]
        if vision_client is not None and panels_dir is not None:
            resolved_storyboard = await s3b_scenes.enrich_storyboard_with_vision(
                vision_client,
                storyboard=resolved_storyboard,
                panels_dir=panels_dir,
                model=vision_model,
                force=False,
                vision=vision,
                # Patch v4.19：注入 Layer 1 角色本名/别名/外貌，
                # 让整幕复核用真名总结跨格因果与关键原话归属。
                characters=getattr(context, "characters", ()) or (),
            )
            active_scenes = [
                scene for scene in resolved_storyboard.scenes if scene.enabled
            ]
    if storyboard_sink is not None and resolved_storyboard is not None:
        # Patch v4.0 Patch 20.1：把「整幕视觉复核后」的镜头组交出去，
        # 供 run_stage4 回写（auto 版需要把 visual_recap 落盘）。
        storyboard_sink.append(resolved_storyboard)
    return resolved_storyboard, active_scenes, scene_mode



def _converge_panel_pool(
    *,
    panels: Sequence[PanelVisionInfo],
    all_panels: Sequence[PanelVisionInfo],
    resolved_storyboard: EpisodeStoryboard | None,
    active_scenes: Sequence[StoryboardScene],
    scene_mode: bool,
) -> tuple[set[str] | None, list[str], dict[str, PanelVisionInfo], list[PanelVisionInfo]]:
    """按「启用幕的分镜范围」收敛有效分镜池（Patch v4.29）。

    返回 ``(valid_panel_ids, ordered_panel_ids, panel_map, story_panels)``。

    规则（仅在 ``scene_mode`` 且存在启用幕时生效，否则保持旧行为）：

    * **放行**：启用幕引用、但被过渡页/纯字卡过滤掉的普通分镜重新纳入
      （版权声明 / 推广尾页永远不放行）；
    * **剔除禁用幕独有分镜**：用户关掉的幕不再讲；
    * **剔除孤儿分镜**：不被任何启用幕引用的分镜（包括「移除分镜」后残留的）
      一律不进入撰稿范围——否则会出现「解说讲了、但画面根本没有」的句子。

    ``story_panels`` 是「与 4B 候选窗口同集合」的那份上下文（纯字卡已剔除）。

    Patch v4.36：概览与 4A 故事反写**不再**直接吃这份 ``story_panels``——
    它们改吃 :func:`_build_story_context_panels` 产出的「全貌剧情列表」
    （含仅参考分镜），否则「移出/跳过一格纯对话」会把剧情剪断。
    4B 的候选窗口仍然严格只用 ``valid_panel_ids``。
    """
    valid_panel_ids = {panel.panel_id for panel in panels} if panels else None
    panel_map: dict[str, PanelVisionInfo] = {
        panel.panel_id: panel for panel in panels
    }
    ordered_panel_ids = _ordered_panel_ids(valid_panel_ids or [])
    if not (scene_mode and active_scenes and resolved_storyboard is not None):
        # 未启用逐幕模式：保持旧兼容行为。
        return (
            valid_panel_ids,
            ordered_panel_ids,
            panel_map,
            exclude_pure_text_cards(list(panels)),
        )

    all_panel_map = {panel.panel_id: panel for panel in all_panels}
    enabled_panel_ids = {
        panel_id
        for scene in active_scenes
        for panel_id in (scene.panel_ids or [])
    }
    # 注意：必须拷贝一份，否则下面 update(extra_ids) 会连带改掉这个快照，
    # 导致「放行」的分镜又被当成孤儿剔除。
    current_ids = set(valid_panel_ids or set())
    # 放行：用户手动编入启用幕的分镜，即使被自动流程判成过渡页 / 纯字卡，
    # 也要参与本话撰稿；版权声明页与推广尾页则永远不放行。
    extra_ids = [
        panel_id
        for panel_id in sorted(enabled_panel_ids)
        if panel_id not in current_ids
        and panel_id in all_panel_map
        and all_panel_map[panel_id].non_story_type
        not in ("copyright_notice", "promo_banner")
    ]
    if extra_ids:
        if valid_panel_ids is None:
            valid_panel_ids = set()
        valid_panel_ids.update(extra_ids)
        for panel_id in extra_ids:
            panel_map[panel_id] = all_panel_map[panel_id]
        print(
            "[s4_scriptwriter] 用户编排额外放行分镜：" + "、".join(extra_ids),
            file=sys.stderr,
        )
    disabled_panel_ids = {
        panel_id
        for scene in resolved_storyboard.scenes
        if not scene.enabled
        for panel_id in (scene.panel_ids or [])
    }
    # 剔除：禁用幕独有的分镜 + 未被任何启用幕引用的孤儿分镜。
    drop_ids = (disabled_panel_ids - enabled_panel_ids) | (
        current_ids - enabled_panel_ids
    )
    if drop_ids and valid_panel_ids is not None:
        valid_panel_ids = valid_panel_ids - drop_ids
        for panel_id in drop_ids:
            panel_map.pop(panel_id, None)
        print(
            "[s4_scriptwriter] 已排除不在启用幕范围内的分镜："
            + "、".join(sorted(drop_ids)),
            file=sys.stderr,
        )
    # 放行与剔除都改过集合，这里统一重算一次顺序（放行 / 剔除都生效）。
    ordered_panel_ids = _ordered_panel_ids(valid_panel_ids or [])
    ordered_panel_ids = [
        panel_id for panel_id in ordered_panel_ids if panel_id in panel_map
    ]
    story_panels = exclude_pure_text_cards(
        [panel_map[panel_id] for panel_id in ordered_panel_ids]
    )
    return valid_panel_ids, ordered_panel_ids, panel_map, story_panels



def _build_story_context_panels(
    *,
    panels: Sequence[PanelVisionInfo],
    all_panels: Sequence[PanelVisionInfo],
    valid_panel_ids: set[str] | None,
    resolved_storyboard: EpisodeStoryboard | None,
    active_scenes: Sequence[StoryboardScene],
    scene_mode: bool,
) -> tuple[list[PanelVisionInfo], set[str]]:
    """Patch v4.36：算出 4A/概览该看到的「全貌剧情列表」与「仅参考分镜」集合。

    为什么要解耦（v4.29 收敛过头了）：

    * v4.29 把「启用幕以外的分镜」从**撰稿范围**里彻底剔掉了，于是用户把一格
      纯对话/空镜「移出」或「标记跳过」之后，S4 写稿就**看不到这格的台词**，
      剧情被剪断——「跳过格子」被误当成了「跳过剧情」。
    * 但如果反过来把参考分镜交给 4B 选图，又会重演「讲的是 A、画的是 B」。

    所以这里做**双层解耦**：

    * **4A / 概览**看全貌：所有真实剧情分镜都在（移出/跳过的那些标成
      ``[仅参考剧情·不出镜]``），台词不丢，剧情不断；
    * **4B** 仍然严格只看 ``valid_panel_ids``（启用幕 + 人工放行），参考分镜
      一格都不会被选中出镜。

    只有「**仅属于禁用幕**」的分镜（整段被 ``enabled=False`` 关掉）和版权页/
    推广尾页才真正从 4A 视野里消失——那才是用户明确不要的整段剧情。
    """
    if not (scene_mode and active_scenes and resolved_storyboard is not None):
        # 没有逐幕编排：概览 / 4A / 4B 用同一批分镜（保持旧行为）。
        return exclude_pure_text_cards(list(panels)), set()

    enabled_ids: set[str] = set()
    for scene in active_scenes:
        enabled_ids.update(str(panel_id) for panel_id in (scene.panel_ids or []))
    disabled_only_ids: set[str] = set()
    for scene in resolved_storyboard.scenes:
        if scene.enabled:
            continue
        for panel_id in scene.panel_ids or []:
            panel_id = str(panel_id)
            if panel_id not in enabled_ids:
                disabled_only_ids.add(panel_id)

    valid = {str(item) for item in (valid_panel_ids or set())}
    story_context: list[PanelVisionInfo] = []
    reference_only_ids: set[str] = set()
    for panel in all_panels:
        panel_id = str(panel.panel_id)
        non_story_type = str(getattr(panel, "non_story_type", "none") or "none")
        if non_story_type != "none":
            # 版权声明页 / 推广尾页 / 过渡空页 / 纯拟声格：本来就不是剧情，
            # 连参考都不给（与 write_episode_script 开头的硬过滤同口径）。
            continue
        if getattr(panel, "is_transition_blank", False):
            # 过渡空页：纯空白，没有可讲的剧情。
            continue
        if panel_id in disabled_only_ids:
            # 整段被关掉的镜头组：用户明确不要这一段，参考也不给。
            continue
        story_context.append(panel)
        if panel_id not in valid:
            # 移出/跳过的分镜：4A 看得到（保剧情），4B 选不到（不出镜）。
            reference_only_ids.add(panel_id)

    # Patch v3.2 Patch 12 的一贯契约：纯字卡（白底黑字 PPT）不进入任何
    # 请求体——它一旦被选进候选池就会被念成 PPT 朗读。整批都是纯字卡时
    # 兜底保留（与 exclude_pure_text_cards 同口径）。
    kept = exclude_pure_text_cards(story_context)
    if len(kept) != len(story_context):
        kept_ids = {str(item.panel_id) for item in kept}
        reference_only_ids &= kept_ids
        story_context = kept
    return story_context, reference_only_ids



#: Patch v4.45：被剔除纯字卡的**画外语义**通道。
#:
#: 视觉池与语义通道解耦后，纯排版剧情字卡（白底/黑底旁白卡、系统弹窗卡）
#: 不再进入画面渲染池，但它**写着剧情**——直接丢掉会把剧情剪断。所以把它的
#: 文字按分镜序号区间收集起来，以「画外参考」的身份回灌给 4A / 4B：可以
#: 自然融进相邻镜头的解说，但绝不能把它的 panel_id 写进 ``target_panel_ids``。
OFF_CAMERA_NOTE_HEADER = (
    "【画外转场/系统文字参考（已从画面剔除，请自然融入相邻镜头解说，"
    "严禁把其 panel_id 写入 target_panel_ids）】"
)


#: 场景摘要里「文字内容」的引导片段：命中时只取其后内容，避免把
#: 「纯黑背景上写着」这类画面描述念进解说。
_TEXT_CARD_CONTENT_MARKERS: tuple[str, ...] = (
    "写着",
    "写有",
    "显示",
    "内容为",
    "文字为",
    "文案为",
    "上写",
)


#: 画外参考单条文本的长度上限（防止整段摘要灌进提示词）。
_OFF_CAMERA_TEXT_MAX_CHARS = 160


#: 平台噪声类型：既不进画面，也不进语义（与 ``exclude_pure_text_cards`` 同口径）。
_PLATFORM_NOISE_TYPES: frozenset[str] = frozenset(
    {"copyright_notice", "promo_banner"}
)



def _text_card_text_content(panel: Any) -> str:
    """抽出一张纯字卡「写着的那句话」（Patch v4.45）。"""
    parts: list[str] = []
    for bubble in getattr(panel, "dialogues", ()) or ():
        text = coerce_str(getattr(bubble, "text", "")).strip()
        if text:
            parts.append(text)
    summary = coerce_str(getattr(panel, "scene_summary", "")).strip()
    if not parts and summary:
        content = summary
        for marker in _TEXT_CARD_CONTENT_MARKERS:
            position = content.find(marker)
            if position >= 0:
                tail = content[position + len(marker) :].strip(" ：:，,。")
                if tail:
                    content = tail
                break
        parts.append(content)
    text = "；".join(part for part in parts if part).strip()
    if len(text) > _OFF_CAMERA_TEXT_MAX_CHARS:
        text = text[:_OFF_CAMERA_TEXT_MAX_CHARS].rstrip() + "…"
    return text



def collect_off_camera_text_notes(
    all_panels: Sequence[PanelVisionInfo],
    ordered_panel_ids: Sequence[str],
) -> dict[str, list[str]]:
    """收集被剔除纯字卡的文字，按「相邻分镜」归位（Patch v4.45）。

    返回 ``{anchor_panel_id: [text, ...]}``：

    * 平台噪声（版权声明 / 推广尾页）**不进语义**，直接跳过；
    * 其余「画面上只有文字」的格子在视觉池里被剔除，但它的文字挂到画布顺序上
      **之前最近的有效分镜**；前面没有有效分镜时挂到之后最近的；
    * 锚点只可能是 ``ordered_panel_ids`` 里的分镜，保证拿到画外参考的幕
      一定能把它融进自己的解说。
    """
    ordered = [str(panel_id) for panel_id in ordered_panel_ids]
    index_of = {panel_id: index for index, panel_id in enumerate(ordered)}
    if not index_of:
        return {}

    notes: dict[str, list[str]] = {}
    last_anchor: str = ""
    pending: list[str] = []
    for panel in all_panels:
        panel_id = str(getattr(panel, "panel_id", ""))
        non_story_type = coerce_str(getattr(panel, "non_story_type", "none")) or "none"
        if non_story_type in _PLATFORM_NOISE_TYPES:
            continue
        is_card = bool(getattr(panel, "is_pure_text_card", False)) or is_text_only_card(
            panel
        )
        if not is_card:
            if panel_id in index_of:
                last_anchor = panel_id
                if pending:
                    notes.setdefault(panel_id, []).extend(pending)
                    pending = []
            continue
        text = _text_card_text_content(panel)
        if not text:
            continue
        if last_anchor:
            notes.setdefault(last_anchor, []).append(text)
        else:
            pending.append(text)
    if pending and ordered:
        notes.setdefault(ordered[0], []).extend(pending)
    return notes



def _off_camera_notes_block(
    notes: Mapping[str, Sequence[str]],
    panel_ids: Sequence[str],
) -> str:
    """把某个分镜窗口内的画外参考渲染成提示词片段（空则返回 ``""``）。"""
    lines: list[str] = []
    for panel_id in panel_ids:
        for text in notes.get(str(panel_id), ()):
            lines.append(f"- 与 {panel_id} 相邻、已从画面剔除的文字：{text}")
    if not lines:
        return ""
    return OFF_CAMERA_NOTE_HEADER + "\n" + "\n".join(lines)



def _chapter_panel_span(
    chapter: StoryChapter,
    ordered_panel_ids: Sequence[str],
) -> set[str]:
    """把章节的 ``panel_hint_range`` 展开成它覆盖的分镜集合。"""
    first, last = (chapter.panel_hint_range or ("", ""))
    if not first or not last:
        return set()
    order = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    start = order.get(first)
    end = order.get(last)
    if start is None or end is None:
        # 提示范围里出现未知分镜时，退化为「两个端点 + 区间内的全部分镜」。
        span = {first, last}
        known = [order[panel_id] for panel_id in (first, last) if panel_id in order]
        if known:
            lo, hi = min(known), max(known)
            span.update(ordered_panel_ids[lo : hi + 1])
        return span
    lo, hi = (start, end) if start <= end else (end, start)
    return set(ordered_panel_ids[lo : hi + 1])



def _pair_chapters_with_scenes(
    chapters: Sequence[StoryChapter],
    scenes: Sequence[StoryboardScene],
    ordered_panel_ids: Sequence[str],
) -> dict[int, int]:
    """把 4A 产出的章节配到镜头组上，返回 ``{幕下标: 章节下标}``。

    Patch v4.0 Patch 20.1：4A 的章节数与镜头组数不一定相等（人工改稿、
    章节切分粒度与自动聚类不同），按下标配对会整体错位——第 3 幕拿到
    第 2 章的正文。这里改成先算「章节覆盖的分镜区间」与「幕覆盖的分镜
    集合」的重叠度，再做稳定的一一匹配（重叠多的优先）。
    """
    chapter_spans = [_chapter_panel_span(ch, ordered_panel_ids) for ch in chapters]
    scene_spans = [set(scene.panel_ids or []) for scene in scenes]
    candidates: list[tuple[int, int, int]] = []
    for scene_index, scene_span in enumerate(scene_spans):
        for chapter_index, chapter_span in enumerate(chapter_spans):
            overlap = len(scene_span & chapter_span)
            if overlap:
                candidates.append((overlap, scene_index, chapter_index))
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for _overlap, scene_index, chapter_index in candidates:
        if scene_index in pairs or chapter_index in used:
            continue
        pairs[scene_index] = chapter_index
        used.add(chapter_index)
    if not pairs and chapters:
        # 完全对不上重叠时退化成按下标配对，保持旧行为兜底。
        for index in range(min(len(chapters), len(scenes))):
            pairs[index] = index
    return pairs



def _merge_unpaired_chapters(
    chapters: Sequence[StoryChapter],
    pairs: dict[int, int],
    active_scenes: Sequence[StoryboardScene],
    ordered_panel_ids: Sequence[str],
) -> list[StoryChapter]:
    """把「没配上幕」的章节正文并入**最邻近的那一幕**对应的章节。

    Patch v4.29：章幕数量不等时的旧实现把「幕下标」当成「章节下标」用
    （``target = max(pairs)`` 后直接 ``chapters[target]``）：章数比幕少时会把
    正文写进完全不相干的章节，章数比幕多时甚至直接越界——这正是「重组编排
    后解说大面积对不上画面」的一个来源。

    现在按「章节覆盖的分镜区间中心」与「幕覆盖的分镜区间中心」的距离就近
    归并：既不会写错章节，也不会丢正文。
    """
    result = list(chapters)
    used_chapters = set(pairs.values())
    unused = [index for index in range(len(result)) if index not in used_chapters]
    if not unused or not pairs:
        return result
    order_index = {
        panel_id: index for index, panel_id in enumerate(ordered_panel_ids)
    }

    def _center_of_panel_ids(panel_ids: Sequence[str]) -> float | None:
        positions = [
            order_index[panel_id]
            for panel_id in panel_ids
            if panel_id in order_index
        ]
        if not positions:
            return None
        return sum(positions) / len(positions)

    def _scene_center(scene_index: int) -> float | None:
        return _center_of_panel_ids(active_scenes[scene_index].panel_ids or [])

    def _chapter_center(chapter: StoryChapter) -> float | None:
        return _center_of_panel_ids(_chapter_panel_span(chapter, ordered_panel_ids))

    paired_scenes = sorted(pairs.items())
    extra_by_chapter: dict[int, list[str]] = {}
    for chapter_index in unused:
        chapter_center = _chapter_center(result[chapter_index])
        if chapter_center is None:
            # 没有可定位的分镜区间：并入序号最靠前的已配对幕。
            target_scene_index = paired_scenes[0][0]
        else:
            target_scene_index = min(
                paired_scenes,
                key=lambda item: (
                    abs((_scene_center(item[0]) or 0.0) - chapter_center),
                    item[0],
                ),
            )[0]
        # 注意：``pairs`` 的键是「幕下标」、值是「章节下标」，
        # 这里必须用章节下标去索引章节列表——旧实现在这里把两者搞混了。
        target_chapter = pairs[target_scene_index]
        extra_by_chapter.setdefault(target_chapter, []).append(
            result[chapter_index].story_prose or ""
        )
    for target_chapter, extra_parts in extra_by_chapter.items():
        extra = "\n".join(part for part in extra_parts if part).strip()
        if not extra:
            continue
        base = result[target_chapter]
        result[target_chapter] = base.model_copy(
            update={
                "story_prose": "\n".join([base.story_prose or "", extra]).strip()
            }
        )
    return result



def _scene_window(
    scene: StoryboardScene,
    valid_panel_ids: set[str] | None,
) -> list[str]:
    """某幕交给 4B 的候选分镜窗口（保序去重）。

    Patch v4.29：「再加一格」允许同一格被编进多幕，``scene.panel_ids`` 里会
    出现重复 panel_id。原实现直接把重复项塞给模型，模型会当成两格不同的
    画面，顺位校验随即报冲突。这里按首次出现保序去重。
    """
    return list(
        dict.fromkeys(
            panel_id
            for panel_id in (scene.panel_ids or [])
            if not valid_panel_ids or panel_id in valid_panel_ids
        )
    )



def _assign_scene_id(beats: list[dict[str, Any]], scene: StoryboardScene | None) -> None:
    """给某幕产出的解说句打上 ``scene_id``（Patch v4.13）。

    幕编排与分句画面解耦后，「这句话属于哪一幕」必须显式记录，不能再靠
    ``target_panel_ids`` 反推——同一格漫画可以被多句解说复用，反推会串幕。
    逐幕拍摄时天然知道当前幕，直接写死即可；非逐幕模式（scene 为 None）
    保持为空，由上层按分镜回退。
    """
    if scene is None or not scene.scene_id:
        return
    for beat in beats:
        beat["scene_id"] = scene.scene_id



def _clamp_beat_speed_overrides(beats: list[dict[str, Any]]) -> None:
    """把模型给的单句语速收敛到合法区间（Patch v4.13）。

    模型可能写 ``"1.3"``（字符串）、``3``（越界）、``0``（非法）或干脆不写。
    这里统一成「``None`` = 跟随角色默认语速」或落在 ``[0.5, 2.0]`` 的浮点数，
    避免非法值一路带到 Stage 5 合成时才炸。
    """
    for beat in beats:
        raw = beat.get("speed_override")
        value = coerce_float(raw)
        if value is None:
            beat["speed_override"] = None
            continue
        beat["speed_override"] = min(
            MAX_SPEED_OVERRIDE, max(MIN_SPEED_OVERRIDE, value)
        )



def _splice_scene_beats(
    beats: list[dict[str, Any]],
    scene: StoryboardScene,
    new_beats: Sequence[dict[str, Any]],
    ordered_panel_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """把某幕补写出来的解说句插回全话列表中该幕应在的位置。

    Patch v4.0 Patch 20.1：插入前先剔除**与本幕分镜有交集的旧解说**
    （首稿漏掉本幕时往往只留下一两条半幕解说）。补写是整幕重讲，
    旧残句若留着，新旧两句会并排出现——同一幕被讲两遍，甚至因为
    旧句指向更靠前的分镜而造成顺位倒挂。

    插入位置取「第一条命中本幕的旧解说」所在处；因为它之前的句子
    都不命中本幕（不会被剔除），所以剔除后插入点无需再做偏移修正。
    """
    if not new_beats:
        return beats
    scene_panels = set(scene.panel_ids or [])
    order = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    scene_start = order.get(
        scene.panel_ids[0] if scene.panel_ids else "", len(ordered_panel_ids)
    )
    kept: list[dict[str, Any]] = []
    insert_at: int | None = None
    scene_id = scene.scene_id or ""
    for beat in beats:
        ids = set(coerce_str_list(beat.get("target_panel_ids") or []))
        beat_scene_id = beat.get("scene_id") or ""
        # Patch v4.29：命中本幕的旧解说整条剔除。除了「指向本幕分镜」，
        # 还要认「自称属于本幕」的句子——之前被 _clamp_regressive_beats
        # 钳制到邻幕分镜的残句，target_panel_ids 已经落在别的幕上，
        # 只按分镜交集判定就会把它留下来，导致整幕重讲时旧句残留。
        same_scene = bool(scene_id) and bool(beat_scene_id) and beat_scene_id == scene_id
        if (scene_panels and ids & scene_panels) or same_scene:
            if insert_at is None:
                insert_at = len(kept)
            continue
        kept.append(beat)
    if insert_at is None:
        insert_at = len(kept)
        later_index: int | None = None
        for index, beat in enumerate(kept):
            ids = coerce_str_list(beat.get("target_panel_ids") or [])
            if not ids:
                continue
            positions = [order.get(panel_id, len(order)) for panel_id in ids]
            if min(positions) > scene_start:
                later_index = index
                break
        if later_index is not None:
            insert_at = later_index
    return kept[:insert_at] + list(new_beats) + kept[insert_at:]


def _merge_scene_beats(
    beats: list[dict[str, Any]],
    scene: StoryboardScene,
    new_beats: Sequence[dict[str, Any]],
    ordered_panel_ids: Sequence[str],
    *,
    full_scene: StoryboardScene | None = None,
) -> list[dict[str, Any]]:
    """Patch v4.73：多轮/多批补写的**增量合并**（作用域严格限定到分镜窗口）。

    Patch v4.72 的实现有两个致命伤（ep_018 实测：85 句必保台词大量丢失）：

    1. **跨子段互删**：旧实现按 ``scene_id`` 判定「属于本幕」，于是同一幕被
       切出的**其它子段**（甚至别的分镜窗口）的旧句会被这批补写整段删掉——
       第 1 轮补好的句子在第 2 轮被抹掉，多轮补写永远补不齐。
    2. **误杀已覆盖旧句**：旧实现只用严格 ``core in narration_core`` 判定
       「这句念到了某条必保台词」，与真正的覆盖校验口径（:func:`_quote_spoken`，
       支持长句「头 8 + 尾 6」双锚点）**不一致**，于是「已经通过覆盖校验的
       旧句」会被误判成残句删掉。

    本版规则：

    * **作用域**：`scope_scene.panel_ids` 非空时，只有 ``target_panel_ids``
      与之有交集的旧 beat 才在本次合并范围内；``panel_ids`` 为空才回退到
      ``scene_id`` 判定。绝不跨子段、跨窗口互删。
    * **保留判断**：吃 ``full_scene``（整幕）的全部 ``locked_quotes``，并用
      与覆盖校验一致的 :func:`_quote_spoken` 判定——念到任意一条必保台词的
      旧句一律保留。
    * **去重**：只有当新句**逐字包含**该台词核心时才丢弃旧句，避免同一句
      被讲两遍；新句只靠锚点撞车时旧句仍保留。
    """
    if not new_beats:
        return beats
    order = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    default = len(ordered_panel_ids)
    scope_panels = set(scene.panel_ids or [])
    scene_id = scene.scene_id or ""
    quote_source = full_scene if full_scene is not None else scene
    quoted_cores = [
        _quote_core(quote)
        for quote in (quote_source.locked_quotes or [])
        if _quote_core(quote)
    ]
    new_spoken_cores = [_scene_spoken_text([beat]) for beat in new_beats]
    new_strict_cores = {
        core
        for core in quoted_cores
        if any(core in spoken for spoken in new_spoken_cores)
    }

    def _is_scope_beat(beat: dict[str, Any]) -> bool:
        ids = set(coerce_str_list(beat.get("target_panel_ids") or []))
        if scope_panels:
            # Patch v4.73：作用域只看分镜窗口，绝不按 scene_id 跨子段捞人。
            return bool(ids & scope_panels)
        return bool(scene_id) and beat.get("scene_id") == scene_id

    kept: list[dict[str, Any]] = []
    survivors: list[dict[str, Any]] = []
    insert_at: int | None = None
    for beat in beats:
        if not _is_scope_beat(beat):
            kept.append(beat)
            continue
        if insert_at is None:
            insert_at = len(kept)
        spoken = _scene_spoken_text([beat])
        if not spoken:
            continue
        spoken_cores = [
            core for core in quoted_cores if _quote_spoken(core, spoken)
        ]
        if not spoken_cores:
            # 残句：首稿半幕解说的残渣。保留它会重现「同一幕被讲两遍」。
            continue
        if all(core in new_strict_cores for core in spoken_cores):
            # 新句已逐字把这几条台词都念了，旧句重复 → 丢弃，避免同一句讲两遍。
            continue
        # Patch v4.73：念到必保台词的旧句一律保留（跨轮次、跨子段都不许误杀）。
        survivors.append(beat)
    if insert_at is None:
        # 本窗口没有任何旧句：按分镜顺序把新句插到「窗口起点之后」的第一条，
        # 避免直接挂到全话末尾造成顺位倒挂。
        scope_positions = [
            order.get(panel_id, default) for panel_id in scope_panels
        ]
        scope_start = min(scope_positions) if scope_positions else default
        insert_at = len(kept)
        for index, beat in enumerate(kept):
            positions = [
                order.get(panel_id, default)
                for panel_id in coerce_str_list(beat.get("target_panel_ids") or [])
            ]
            if positions and min(positions) > scope_start:
                insert_at = index
                break

    merged_scene = survivors + list(new_beats)
    merged_scene.sort(
        key=lambda beat: min(
            [
                order.get(panel_id, default)
                for panel_id in coerce_str_list(beat.get("target_panel_ids") or [])
            ]
            or [default]
        )
    )
    return kept[:insert_at] + merged_scene + kept[insert_at:]



def _order_beats_by_scene(
    beats: Sequence[dict[str, Any]],
    scenes: Sequence[StoryboardScene] | None,
) -> list[dict[str, Any]]:
    """Patch v4.39：按「幕归属」给解说句排一次序。

    **为什么必须排**：Stage 4 是**逐幕**写解说句的（4B 一章一章生成），
    但合并进全话数组时，模型可能把 A 幕的句子落在 B 幕的句子中间——
    典型例子是「写第 4 章时复述了第 3 章的结论句，并把第 3 章那格分镜
    一起带上」。那句话的**画面是对的**（就是第 3 章那格），可它挂在数组里
    更靠后的位置，成片按数组顺序播放，于是那句话的画面会出现在剧情该
    出现之后（用户报的「画面和配音跑到了不该在的位置」就是这一类）。

    成片严格按 beat 数组顺序渲染，所以「这句话属于哪一幕」就是它的权威
    位置依据。这里按 ``scene_index`` 升序重排：幕内保持原有先后（模型的
    叙事顺序不打乱），认不出归属的句子按原序放到最后。

    幂等：连排两次结果相同，因此可以在重试、补写、落盘三个节点都调用。
    """
    scene_list = [
        scene
        for scene in (scenes or ())
        if coerce_str(getattr(scene, "scene_id", ""))
    ]
    if not scene_list:
        return list(beats)
    scene_list.sort(
        key=lambda scene: (
            int(getattr(scene, "scene_index", 0) or 0),
            coerce_str(getattr(scene, "scene_id", "")),
        )
    )
    scene_order = [
        coerce_str(getattr(scene, "scene_id", "")) for scene in scene_list
    ]
    panel_owner: dict[str, str] = {}
    for scene in scene_list:
        scene_id = coerce_str(getattr(scene, "scene_id", ""))
        for panel_id in coerce_str_list(getattr(scene, "panel_ids", None) or []):
            panel_owner.setdefault(panel_id, scene_id)
    return order_beats_by_scene(
        beats,
        scene_order=scene_order,
        panel_owner=panel_owner,
    )



def _renumber_beats(beats: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """按当前顺序重新连续编号 ``beat_id``（``b1``、``b2``……）。

    Patch v4.39：重排会改变下标，编号必须跟着走，否则落盘剧本的
    ``beat_id`` 与数组位置对不上（下游按 ``beat_id`` 认句子）。
    """
    renumbered: list[dict[str, Any]] = []
    for index, beat in enumerate(beats, start=1):
        if isinstance(beat, dict):
            beat["beat_id"] = f"b{index}"
        renumbered.append(beat)
    return renumbered



def _ordered_panel_ids(valid_panel_ids: Iterable[str]) -> list[str]:
    """有效分镜的顺序（传入序列则保持原序，传入集合则按自然序排列）。"""
    if isinstance(valid_panel_ids, (list, tuple)):
        return [str(item) for item in valid_panel_ids]
    return sorted((str(item) for item in valid_panel_ids), key=panel_sort_key)



def _beat_target_panel_ids(beat: object) -> list[str]:
    """取一条 beat 的目标分镜（兼容原始 dict 与 ``ScriptBeat``）。"""
    if isinstance(beat, dict):
        raw = beat.get("target_panel_ids")
    else:
        raw = getattr(beat, "target_panel_ids", None)
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    return []



def _canonicalize_beat_panel_ids(
    beats: Sequence[dict], valid_panel_ids: Iterable[str] | None
) -> None:
    """把 beat 引用的分镜 ID 归一化成本话实际使用的规范 ID（原地修改）。

    模型、历史产物与外部脚本可能引用 ``panel_001`` / ``ep_001_p001`` 这类
    旧写法，而本话真实的分镜 ID 是 ``p_001``（Stage 2 落盘的文件名主干，
    Stage 3 原样透传）。这里用与顺位校验同一套 :class:`PanelIdResolver`
    归一化，保证旧引用能被识别、也能通过 ``normalize_script_payload``
    的「只保留有效分镜」过滤。

    解析不到的 ID 原样保留——后面的归一化会把它们丢掉，报错信息也更贴近
    模型当初写下的原文。
    """
    if not valid_panel_ids:
        return
    resolver = PanelIdResolver(list(_ordered_panel_ids(valid_panel_ids)))
    for beat in beats:
        if not isinstance(beat, dict):
            continue
        raw = beat.get("target_panel_ids")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            continue
        canonical: list[str] = []
        for item in raw:
            text = str(item)
            resolved = resolver.resolve(text)
            canonical.append(resolved if resolved else text)
        beat["target_panel_ids"] = canonical



def validate_beat_alignment(
    beats: Sequence[object],
    valid_panel_ids: Iterable[str],
    *,
    important_panel_ids: Iterable[str] | None = None,
) -> list[str]:
    """校验「解说 ↔ 分镜」的顺位对齐。

    返回错误列表，空列表表示通过。两项检查：

    1. 每条 beat 的 ``target_panel_ids`` 必须全部有效，且**内部序号严格递增**；
    2. 全部 beat 展开后的分镜序号**全局单调不减**（不许回头讲前面的画面）。

    Patch v3.0-7 起**不再检查覆盖率**：Story-First 的前提就是「好故事是主角，
    分镜只是配合讲故事的插图」，跳过 30%~70% 的无关/重复/低信息格是正常行为，
    强行要求覆盖反而会把解说逼回「逐格描细节」的老路。``important_panel_ids``
    形参保留只为兼容既有调用与测试，不再参与报错。

    **ID 归一化**：``valid_panel_ids`` 与 beat 里引用的 ID 都先经过
    :class:`core.panel_ids.PanelIdResolver`（精确 → 文件名主干 → 尾部数字），
    因此历史产物里的 ``panel_001``、``ep_001_p001`` 与新流水线的 ``p_001``
    互相都能认出来，不会被误判成「引用了不存在的分镜」。
    """
    errors: list[str] = []
    order = _ordered_panel_ids(valid_panel_ids)
    resolver = PanelIdResolver(order)
    index_of = {panel_id: index for index, panel_id in enumerate(order)}
    bound: set[str] = set()
    last_index = -1

    for position, beat in enumerate(beats, start=1):
        raw_panel_ids = _beat_target_panel_ids(beat)
        if not raw_panel_ids:
            errors.append(f"第 {position} 条解说没有绑定任何分镜")
            continue
        panel_ids: list[str] = []
        for raw_panel_id in raw_panel_ids:
            canonical = resolver.resolve(raw_panel_id)
            if canonical is None:
                errors.append(
                    f"第 {position} 条解说引用了不存在的分镜 {raw_panel_id}"
                )
                continue
            panel_ids.append(canonical)
        indexes: list[int] = []
        for panel_id in panel_ids:
            indexes.append(index_of[panel_id])
            bound.add(panel_id)
        if len(indexes) >= 2 and any(
            indexes[i] >= indexes[i + 1] for i in range(len(indexes) - 1)
        ):
            errors.append(
                f"第 {position} 条解说内部的分镜顺序必须严格递增：{'、'.join(panel_ids)}"
            )
        if indexes and indexes[0] < last_index:
            errors.append(
                f"第 {position} 条解说把镜头拉回了前面的画面（{'、'.join(panel_ids)}），"
                "分镜顺序必须单调不减"
            )
        if indexes:
            last_index = max(last_index, indexes[-1])

    return errors



def _map_alignment_errors_to_plans(
    errors: Sequence[str],
    beats: Sequence[dict],
    chapter_plan: Sequence[tuple[StoryChapter, list[str], StoryboardScene | None]],
) -> set[int]:
    """Patch v4.51：把校验错误精确归因到需要重跑的幕。

    归因顺序：

    1. 错误文案里的「第 N 条解说」→ 该 beat 的 ``scene_id`` → 幕序号；
       没有幕归属时退回用该 beat 的目标分镜反查候选窗口；
    2. 错误文案里的「第 N 章」→ 章序号 → 幕序号；
    3. 错误文案里出现的分镜 id → 包含它的候选窗口 → 幕序号。

    只要有**任何一条**错误无法定位到具体哪一幕，就保守回退成「全量重跑」，
    宁可多花一次请求，也不能漏改出错的那一幕。
    """
    plan_count = len(chapter_plan)
    if plan_count <= 0:
        return set()
    plans: set[int] = set()
    unattributed = False

    scene_to_plan: dict[str, list[int]] = {}
    for index, (_chapter, _window, scene) in enumerate(chapter_plan):
        scene_id = coerce_str(getattr(scene, "scene_id", "")) if scene is not None else ""
        if scene_id:
            # Patch v4.72：一幕可能被切成多个子段计划，归因时必须全部重跑，
            # 否则只有第一个子段被修、后面几段的漏词依旧存在。
            scene_to_plan.setdefault(scene_id, []).append(index)

    def _plan_by_panel(panel_id: str) -> int | None:
        for index, (_chapter, window, _scene) in enumerate(chapter_plan):
            if panel_id in window:
                return index
        return None

    for error in errors:
        matched = False
        position_match = re.search(r"第\s*(\d+)\s*条解说", error)
        if position_match:
            position = int(position_match.group(1)) - 1
            if 0 <= position < len(beats):
                beat = beats[position]
                scene_id = coerce_str(beat.get("scene_id"))
                if scene_id and scene_id in scene_to_plan:
                    plans.update(scene_to_plan[scene_id])
                    matched = True
                if not matched:
                    for panel_id in _beat_target_panel_ids(beat):
                        plan_index = _plan_by_panel(panel_id)
                        if plan_index is not None:
                            plans.add(plan_index)
                            matched = True
                            break
        if not matched:
            chapter_match = re.search(r"第\s*(\d+)\s*章", error)
            if chapter_match:
                chapter_index = int(chapter_match.group(1))
                for index, (chapter, _window, _scene) in enumerate(chapter_plan):
                    if coerce_int(getattr(chapter, "chapter_index", 0)) == chapter_index:
                        plans.add(index)
                        matched = True
                        break
        if not matched:
            for index, (_chapter, window, _scene) in enumerate(chapter_plan):
                if any(panel_id and panel_id in error for panel_id in window):
                    plans.add(index)
                    matched = True
                    break
        if not matched:
            unattributed = True

    if unattributed or not plans:
        return set(range(plan_count))
    return plans



def _repair_isolated_lookahead_beats(
    beats: Sequence[dict],
    ordered_panel_ids: list[str],
    scenes: Sequence[StoryboardScene] | None = None,
) -> list[str]:
    """Patch v4.51：回拉「单条抢跑」的分镜绑定，避免带偏整段。

    线上症状是「分镜头画面比解说内容快 1~2 格」。根因不是模型整体乱序，
    而是**某一条解说单独抢跑**：它把目标分镜绑到了后面某一格，于是
    :func:`_clamp_regressive_beats` 的全局单调钳制会把紧随其后的所有句子
    一起前推到那一格——一条错绑 → 整段错位。

    这里做一次**只动单条**的回拉：

    * 遍历 beat，跟踪前驱的合法分镜下标 ``prev_idx``（优先同 ``scene_id``，
      没有同幕前驱再退到最近的前驱）；
    * 若某条 beat 的首个分镜下标 ``cur_first`` 越过了 ``prev_idx``（往前跳格），
      而紧跟其后的 1~3 条同幕 beat 的有效下标**全部**落在
      ``[prev_idx, cur_first - 1]`` 区间里，说明后面几句仍在正常位置，
      只有这一条抢跑；
    * 此时把该 beat 的 ``target_panel_ids`` 平滑回拉到区间内的合规分镜
      （优先取后面相邻句子的首个分镜，保持与后文连续而不是超前抢跑）。

    只改 ``target_panel_ids``，解说与字幕文本一字不动；返回修复日志。
    """
    index_of = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    beat_list = [beat for beat in beats if isinstance(beat, dict)]
    if len(beat_list) < 2 or not index_of:
        return []

    # 每条 beat 的首个有效分镜下标（None 表示没有绑定合法分镜）。
    first_index: list[int | None] = []
    first_panel: list[str | None] = []
    for beat in beat_list:
        pairs = [
            (panel_id, index_of[panel_id])
            for panel_id in _beat_target_panel_ids(beat)
            if panel_id in index_of
        ]
        if pairs:
            first_index.append(min(index for _, index in pairs))
            first_panel.append(min(pairs, key=lambda item: item[1])[0])
        else:
            first_index.append(None)
            first_panel.append(None)

    logs: list[str] = []
    for position, beat in enumerate(beat_list):
        cur_first = first_index[position]
        if cur_first is None:
            continue
        scene_id = coerce_str(beat.get("scene_id"))

        # 前驱合法分镜下标：优先同幕，其次最近的前驱。
        prev_index: int | None = None
        for back in range(position - 1, -1, -1):
            if first_index[back] is None:
                continue
            if coerce_str(beat_list[back].get("scene_id")) == scene_id:
                prev_index = first_index[back]
                break
        if prev_index is None:
            for back in range(position - 1, -1, -1):
                if first_index[back] is not None:
                    prev_index = first_index[back]
                    break
        if prev_index is None or cur_first <= prev_index:
            continue

        # 后继 1~3 条同幕 beat：它们必须都还停在 prev_index ~ cur_first-1 之间。
        follower_indexes: list[int] = []
        follower_panel: str | None = None
        for ahead in range(position + 1, min(position + 4, len(beat_list))):
            if coerce_str(beat_list[ahead].get("scene_id")) != scene_id:
                break
            follower_index = first_index[ahead]
            if follower_index is None:
                continue
            follower_indexes.append(follower_index)
            if follower_panel is None:
                follower_panel = first_panel[ahead]
        if not follower_indexes:
            continue
        if any(not (prev_index <= item < cur_first) for item in follower_indexes):
            continue

        next_valid_index = min(follower_indexes)
        next_valid_panel = follower_panel or ordered_panel_ids[next_valid_index]
        original_ids = _beat_target_panel_ids(beat)
        kept = [
            panel_id
            for panel_id in original_ids
            if panel_id in index_of
            and prev_index <= index_of[panel_id] <= next_valid_index
        ]
        repaired = kept or [next_valid_panel]
        beat["target_panel_ids"] = repaired
        first_index[position] = min(index_of[panel_id] for panel_id in repaired)
        first_panel[position] = repaired[0]
        logs.append(
            f"第 {position + 1} 条解说抢跑绑定 {original_ids}，已回拉至 {repaired}"
            f"（后文从 {next_valid_panel} 继续）"
        )
    return logs



def _clamp_regressive_beats(
    beats: Sequence[dict],
    ordered_panel_ids: list[str],
    scenes: Sequence[StoryboardScene] | None = None,
) -> list[str]:
    """确定性兜底：把重写三轮仍「回看」的 beat 钳制到当前主画面。

    模型在心理活动 / 回忆段落常想给旁白配更早的表情格，与全局单调不减铁律
    冲突，且 LLM 重写往往不收敛。重试耗尽后调用本函数做最后钳制：

    * beat 的目标分镜全部早于当前进度 → 整体锚定到上一条已推进到的主画面
      （符合撰稿 Prompt 里「多句解说可连续停留同一主画面」的约定）；
    * 部分早于当前进度、或 beat 内部逆序 / 重复 → 丢弃回看分镜，保留合规
      分镜（去重且内部严格递增）；
    * 解说与字幕文本一字不动，只改 ``target_panel_ids``。

    返回钳制日志（每条一句人话描述），由调用方打到 stderr；输出保证能通过
    :func:`validate_beat_alignment`。
    """
    index_of = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    last_index = -1
    logs: list[str] = []
    # Patch v4.29：按 scene_id 建立「幕 → 分镜」索引，钳制时保证锚点留在本幕内。
    scene_panels_by_id: dict[str, list[str]] = {}
    for scene in scenes or ():
        scene_id = coerce_str(getattr(scene, "scene_id", ""))
        if scene_id:
            scene_panels_by_id[scene_id] = list(scene.panel_ids or [])
    for position, beat in enumerate(beats, start=1):
        if not isinstance(beat, dict):
            continue
        raw_ids = _beat_target_panel_ids(beat)
        pairs = [(panel_id, index_of[panel_id]) for panel_id in raw_ids if panel_id in index_of]
        if not pairs:
            continue
        kept = [(panel_id, idx) for panel_id, idx in pairs if idx >= last_index]
        # 去重保序，顺带保证 beat 内部严格递增（首条 beat 的 kept 必非空）。
        deduped: list[str] = []
        for panel_id, idx in kept:
            if not deduped or idx > index_of[deduped[-1]]:
                deduped.append(panel_id)
        original_ids = [panel_id for panel_id, _ in pairs]
        if not deduped:
            # 全部目标分镜都在回看：锚定到当前主画面（此时 last_index 必 >= 0）。
            fallback_anchor = ordered_panel_ids[last_index]
            beat_scene_id = coerce_str(beat.get("scene_id"))
            scene_panels = [
                panel_id
                for panel_id in scene_panels_by_id.get(beat_scene_id, [])
                if panel_id in index_of
            ]
            if scene_panels:
                # Patch v4.29：这条解说属于某一幕，锚点必须留在**本幕**内。
                # 旧实现锚到「上一幕末尾分镜」，等于把本幕的解说挂到别的幕上，
                # 重组编排后就会成片出现「讲 A 幕、配 B 幕画面」的错位。
                #
                # Patch v4.39：锚点还必须**不早于当前进度**（index >= last_index）。
                # 旧实现取本幕内「index <= last_index」的最后一格，那一格本身
                # 仍然是回看的画面——等于把回看原样保留，钳制形同虚设，
                # 落盘剧本照样「回头讲前面的画面」（真实案例：wt_5081/ep_007）。
                forward = [
                    panel_id
                    for panel_id in scene_panels
                    if index_of[panel_id] >= last_index
                ]
                if forward:
                    # 本幕里还没讲到（或正好讲到）的第一格：向前推进，留在本幕。
                    anchor_id = min(forward, key=lambda panel_id: index_of[panel_id])
                    suffix = (
                        f"（原锚点 {fallback_anchor} 属于其他幕）"
                        if anchor_id != fallback_anchor
                        else ""
                    )
                    logs.append(
                        f"第 {position} 条解说回看 {original_ids}，属于第 "
                        f"{beat_scene_id} 幕，已钳制到本幕分镜 {anchor_id}{suffix}"
                    )
                else:
                    # 本幕已经全部讲过：本幕内没有「不早于当前进度」的格子可选，
                    # 只能停在当前主画面，保证全局单调不减。
                    anchor_id = fallback_anchor
                    logs.append(
                        f"第 {position} 条解说回看 {original_ids}，属于第 "
                        f"{beat_scene_id} 幕，但本幕已讲完，钳制到当前主画面 "
                        f"{anchor_id}"
                    )
            else:
                anchor_id = fallback_anchor
                logs.append(
                    f"第 {position} 条解说回看 {original_ids}，钳制到当前主画面 {anchor_id}"
                )
            beat["target_panel_ids"] = [anchor_id]
            # Patch v4.39：锚点可能落在「当前进度之后」（本幕还没讲到的那格），
            # 进度必须跟着推进，否则后面的句子会被误判成回看。
            last_index = max(last_index, index_of.get(anchor_id, last_index))
            continue
        beat["target_panel_ids"] = deduped
        if deduped != original_ids:
            logs.append(
                f"第 {position} 条解说丢弃回看分镜，保留 {deduped}（原 {original_ids}）"
            )
        last_index = max(last_index, max(index_of[panel_id] for panel_id in deduped))
    return logs
