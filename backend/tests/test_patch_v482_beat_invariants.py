"""Patch v4.82：剧本 Beat 结构不变量（硬切分 / 旁白转述 / 一格多句）。

锁住四条契约：

1. **INV-2 归并**（``merge_lead_into_previous_narration``）：只承载引导词的旁白
   Beat 并回前一条旁白——判据只用**结构特征**（角色类型、正文形态、画面集合关系），
   没有人名 / 句子模板 / 题材特征；主语去重走角色档案表，不做文本正则。
2. **归并的边界**：下一条不是台词 / 前面不是旁白 / 正文含句号 / 合并后超长 → 都不合并。
3. **INV-1 体检**（``check_beat_invariants``）：旁白与前一条共用同一组画面 → 报出来；
   同格连续**台词**是合法例外，不报；一格被引用超阈值 → 报出来。
4. **INV-3 兜底**：v4.68 的清理链要能**跨过引导句**看到台词，并且认「转述型」动词
   （告诉 / 提到 / 说起 …），但基线叙事句一个字都不许动。
"""

from __future__ import annotations

from typing import Any

import pytest

from core.schemas import CharacterProfile
from stages import s4_scriptwriter
from stages.s4_parts.s4_beat_invariants import (
    MERGED_MAX_CHARS,
    check_beat_invariants,
    merge_lead_into_previous_narration,
)
from stages.s4_parts.s4_memory_sync import sanitize_spoiler_dialogue_paraphrases


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
def _beat(
    beat_id: str,
    text: str,
    panels: list[str],
    role: str = "narrator",
) -> dict[str, Any]:
    return {
        "beat_id": beat_id,
        "narration_text": text,
        "tts_text": None,
        "speaker_role": role,
        "speaker_gender": "unknown",
        "target_panel_ids": list(panels),
        "pause_after_ms": 200,
    }


def _character(name: str, aliases: list[str] | None = None) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=list(aliases or []),
        visual_traits="",
        current_status="",
        first_seen_ep=1,
        last_seen_ep=1,
        gender="unknown",
    )


# ---------------------------------------------------------------------------
# 1. INV-2 归并
# ---------------------------------------------------------------------------
def test_lead_is_merged_into_previous_narration() -> None:
    """只有引导词的旁白并回前一条旁白：正文拼接、画面取并集、送音文本作废。"""
    beats = [
        _beat("b1", "走到街边时手机响了，金发少年笑着接起电话。", ["p_006", "p_007"]),
        _beat("b2", "金发少年对着听筒说道：", ["p_007"]),
        _beat("b3", "“喂，您好。”", ["p_007"], role="金发男子"),
    ]
    merged, issues = merge_lead_into_previous_narration(beats)
    assert len(merged) == 2
    assert merged[0]["narration_text"] == (
        "走到街边时手机响了，金发少年笑着接起电话，金发少年对着听筒说道："
    )
    # 画面是并集（同格情形下 = 前一条原有的画面，画面零变化）。
    assert merged[0]["target_panel_ids"] == ["p_006", "p_007"]
    assert merged[0]["tts_text"] is None
    assert merged[1]["narration_text"] == "“喂，您好。”"
    assert issues == []


def test_lead_subject_is_dropped_when_already_mentioned() -> None:
    """前一句已经提到这个人 → 后一句只留方式词，不出现两个主语。"""
    beats = [
        _beat("b1", "白昌宇抱着胳膊靠在墙边，眉头紧锁。", ["p_068"]),
        _beat("b2", "白昌宇说道：", ["p_068"]),
        _beat("b3", "“谁在那儿？”", ["p_068"], role="白昌宇"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("白昌宇")]
    )
    assert merged[0]["narration_text"] == "白昌宇抱着胳膊靠在墙边，眉头紧锁，说道："


def test_lead_subject_is_kept_when_not_mentioned_before() -> None:
    """前一句没提到这个人 → 保留主语（否则句子会缺主语）。"""
    beats = [
        _beat("b1", "两个人的脚步同时停住。", ["p_030"]),
        _beat("b2", "李泰琳坚定地说道：", ["p_031"]),
        _beat("b3", "“不，我会去找出来的。”", ["p_031"], role="李泰琳"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("李泰琳")]
    )
    assert merged[0]["narration_text"] == "两个人的脚步同时停住，李泰琳坚定地说道："


def test_alias_is_treated_as_same_character() -> None:
    """别名也算「同一个人」——主语去重走角色档案表，不做句子正则。"""
    beats = [
        _beat("b1", "泰琳攥紧了手里的名牌。", ["p_030"]),
        _beat("b2", "李泰琳说道：", ["p_030"]),
        _beat("b3", "“我不走。”", ["p_030"], role="李泰琳"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("李泰琳", ["泰琳"])]
    )
    assert merged[0]["narration_text"] == "泰琳攥紧了手里的名牌，说道："


def test_lead_is_not_merged_when_next_is_not_dialogue() -> None:
    """下一条不是角色台词 → 不合并（这只是一句普通叙述）。"""
    beats = [
        _beat("b1", "他站在窗前沉思。", ["p_010"]),
        _beat("b2", "他缓缓开口：", ["p_010"]),
        _beat("b3", "窗外起了风。", ["p_011"]),
    ]
    merged, _ = merge_lead_into_previous_narration(beats)
    assert len(merged) == 3


def test_lead_is_not_merged_when_previous_is_dialogue() -> None:
    """前一条是台词 → 没有旁白可并，不合并（两句台词之间那句引导保留自己的位置）。"""
    beats = [
        _beat("b1", "“喂，您好。”", ["p_007"], role="金发男子"),
        _beat("b2", "金发少年继续说道：", ["p_010"]),
        _beat("b3", "“没事。”", ["p_010"], role="金发男子"),
    ]
    merged, issues = merge_lead_into_previous_narration(beats)
    assert len(merged) == 3
    assert issues == []


def test_sentence_with_period_is_not_a_lead() -> None:
    """正文含句号 → 是多句拼接，不是「一句……说：」，不合并。"""
    beats = [
        _beat("b1", "他站在窗前沉思。", ["p_010"]),
        _beat("b2", "他缓缓开口。他又停住了。", ["p_010"]),
        _beat("b3", "“我回来了。”", ["p_010"], role="金发男子"),
    ]
    merged, _ = merge_lead_into_previous_narration(beats)
    assert len(merged) == 3


def test_merge_is_skipped_when_result_too_long() -> None:
    """合并后超过上限 → 不合并（宁可留一次断句，也不造超长解说句）。"""
    long_head = "他站在窗前沉思，" * 10
    beats = [
        _beat("b1", long_head, ["p_010"]),
        _beat("b2", "他缓缓开口说道：", ["p_010"]),
        _beat("b3", "“我回来了。”", ["p_010"], role="金发男子"),
    ]
    merged, issues = merge_lead_into_previous_narration(beats)
    assert len(merged) == 3
    assert issues and issues[0]["kind"] == "lead_too_long"
    assert issues[0]["merged_chars"] > MERGED_MAX_CHARS


def test_merge_keeps_both_panels_for_different_panels() -> None:
    """异格也归并（画面取并集）——用户确认的口径：宁可多带一格，也别硬切分。"""
    beats = [
        _beat("b1", "泰琳和白昌宇并肩站在路边。", ["p_020"]),
        _beat("b2", "白昌宇侧过头，开口问道：", ["p_021"]),
        _beat("b3", "“为什么没告诉警察？”", ["p_021"], role="白昌宇"),
    ]
    merged, _ = merge_lead_into_previous_narration(beats)
    assert len(merged) == 2
    assert merged[0]["target_panel_ids"] == ["p_020", "p_021"]


def test_merge_is_idempotent_and_pure() -> None:
    """跑两次结果相同，且不改写入参。"""
    beats = [
        _beat("b1", "走到街边时手机响了。", ["p_006"]),
        _beat("b2", "金发少年对着听筒说道：", ["p_007"]),
        _beat("b3", "“喂，您好。”", ["p_007"], role="金发男子"),
    ]
    snapshot = [dict(beat) for beat in beats]
    once, _ = merge_lead_into_previous_narration(beats)
    twice, _ = merge_lead_into_previous_narration(once)
    assert [beat["narration_text"] for beat in once] == [
        beat["narration_text"] for beat in twice
    ]
    assert beats == snapshot


def test_contentful_lead_without_narrator_is_reported() -> None:
    """引导句自带画面描写、但前面没有旁白可并 → 报出来（写稿层的问题）。"""
    beats = [
        _beat("b1", "“我什么也没找到。”", ["p_010"], role="金发男子"),
        _beat("b2", "白昌宇侧过头，眉头拧起来，开口问道：", ["p_011"]),
        _beat("b3", "“为什么？”", ["p_011"], role="白昌宇"),
    ]
    _merged, issues = merge_lead_into_previous_narration(beats)
    assert [issue["kind"] for issue in issues] == ["contentful_lead_without_narrator"]


def test_two_consecutive_leads_merge_only_the_pair_next_to_the_dialogue() -> None:
    """连续两条引导句：只有「紧挨台词的那一对」归并，前一条引导句保持独立。

    归并判据要求「本条的下一条是角色台词」，所以
    ``旁白 → 引导1 → 引导2 → 台词`` 里归并的是 ``引导2 → 台词`` 前面那一对，
    引导1 因为下一条不是台词而保持独立——它是**另一句台词**的引导，
    合并过去反而会把两句台词的引导混成一条。
    """
    beats = [
        _beat("b1", "他站在窗前沉思。", ["p_010"]),
        _beat("b2", "他缓缓开口：", ["p_010"]),
        _beat("b3", "他顿了顿：", ["p_010"]),
        _beat("b4", "“我回来了。”", ["p_010"], role="金发男子"),
    ]
    merged, _ = merge_lead_into_previous_narration(beats)
    assert len(merged) == 3
    assert merged[1]["narration_text"] == "他缓缓开口，他顿了顿："
    assert merged[2]["narration_text"] == "“我回来了。”"


# ---------------------------------------------------------------------------
# 2. INV-1 体检
# ---------------------------------------------------------------------------
def test_narrator_reusing_same_panel_is_reported() -> None:
    """旁白与前一条共用同一组画面 → 报出来（INV-1 不成立）。"""
    beats = [
        _beat("b1", "他站在窗前沉思。", ["p_010"]),
        _beat("b2", "他缓缓抬起眼睛。", ["p_010"]),
    ]
    issues = check_beat_invariants(beats)
    assert [issue["kind"] for issue in issues] == ["narrator_panel_reuse"]


def test_same_panel_dialogue_is_not_reported() -> None:
    """同格连续台词是合法例外，不报。"""
    beats = [
        _beat("b1", "“喂，您好。”", ["p_010"], role="金发男子"),
        _beat("b2", "“爸爸？”", ["p_010"], role="金发男子"),
    ]
    assert check_beat_invariants(beats) == []


def test_panel_reuse_overflow_is_reported() -> None:
    """同一格被引用超过阈值 → 报出来。"""
    beats = [_beat(f"b{index}", f"第 {index} 句。", ["p_010"]) for index in range(1, 6)]
    issues = check_beat_invariants(beats, panel_reuse_warn=4)
    kinds = {issue["kind"] for issue in issues}
    assert "panel_reuse_overflow" in kinds
    overflow = next(issue for issue in issues if issue["kind"] == "panel_reuse_overflow")
    assert overflow["panel_id"] == "p_010"
    assert overflow["count"] == 5


def test_panel_reuse_within_limit_is_not_reported() -> None:
    """同一格被引用没超阈值 → 不报（台词连着几句是漫画的常态）。"""
    beats = [
        _beat(f"b{index}", f"“第 {index} 句。”", ["p_010"], role="金发男子")
        for index in range(1, 4)
    ]
    assert check_beat_invariants(beats, panel_reuse_warn=4) == []


# ---------------------------------------------------------------------------
# 3. INV-3 兜底
# ---------------------------------------------------------------------------
def test_spoiler_cleanup_sees_past_the_lead_beat() -> None:
    """「旁白总结句 → 引导句 → 台词」：总结句的下一条不是台词，清理链要跨过引导句看。"""
    beats = [
        _beat("b1", "他告诉父亲警察没有找到尸体。", ["p_001"]),
        _beat("b2", "他对着听筒说道：", ["p_001"]),
        _beat("b3", "“我什么也没找到。”", ["p_001"], role="金发男子"),
    ]
    cleaned = sanitize_spoiler_dialogue_paraphrases([dict(beat) for beat in beats])
    assert cleaned[0]["narration_text"] != "他告诉父亲警察没有找到尸体。"
    assert cleaned[2]["narration_text"] == "“我什么也没找到。”"


def test_transcribe_verbs_are_now_high_confidence() -> None:
    """转述型动词（告诉 / 提到 / 说起 …）纳入高置信词表。"""
    beats = [
        _beat("b1", "他告诉父亲警察没有找到尸体。", ["p_001"]),
        _beat("b2", "“我什么也没找到。”", ["p_001"], role="金发男子"),
    ]
    cleaned = sanitize_spoiler_dialogue_paraphrases([dict(beat) for beat in beats])
    assert cleaned[0]["narration_text"] != "他告诉父亲警察没有找到尸体。"


def test_baseline_narration_is_untouched() -> None:
    """基线叙事句一个字都不许动（v4.68 的「绝对放行」清单仍然有效）。"""
    beats = [
        _beat("b1", "少年沉默了很久，终于承认了自己的失败。", ["p_050"]),
        _beat("b2", "“我什么也没找到。”", ["p_050"], role="金发男子"),
    ]
    cleaned = sanitize_spoiler_dialogue_paraphrases([dict(beat) for beat in beats])
    assert cleaned[0]["narration_text"] == "少年沉默了很久，终于承认了自己的失败。"


def test_same_panel_uses_relaxed_rule() -> None:
    """同格硬规则：同格时「承认 + 宾语」也算提前转述（异格不动）。"""
    beats = [
        _beat("b1", "他承认了偷东西。", ["p_050"]),
        _beat("b2", "“是我偷的。”", ["p_050"], role="金发男子"),
    ]
    cleaned = sanitize_spoiler_dialogue_paraphrases([dict(beat) for beat in beats])
    assert cleaned[0]["narration_text"] != "他承认了偷东西。"


# ---------------------------------------------------------------------------
# 4. 挂载点
# ---------------------------------------------------------------------------
def test_s4_pipeline_calls_the_merge() -> None:
    """S4 加工链必须真的调用归并器（挂在拆分之后）。"""
    assert hasattr(s4_scriptwriter, "merge_lead_into_previous_narration")
    source = open(s4_scriptwriter.__file__, encoding="utf-8").read()
    assert "merge_lead_into_previous_narration(" in source
    # 两条收口链都要调用归并：正常链路 + 兜底补入后的重跑链。
    assert source.count("_merge_lead_beats(merged_beats, context.characters)") >= 2
    # 调用点必须在拆分之后（拆分产出的引导句也是这个形态）。
    first_split = source.index("merged_beats = split_mixed_quote_beats(")
    first_merge = source.index("_merge_lead_beats(merged_beats, context.characters)")
    assert first_split < first_merge


@pytest.mark.parametrize("name", ["merge_lead_into_previous_narration", "check_beat_invariants"])
def test_facade_exports_are_available(name: str) -> None:
    assert callable(getattr(s4_scriptwriter, name, None))
