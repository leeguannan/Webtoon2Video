"""Patch v4.66：全面纠偏 Stage 4 旁白文风——所有漫画题材的旁白都必须「说人话」。

模型为了省字数，会写出三类电报体：

1. **照抄分幕地点标签**：``黄昏巷弄。`` / ``深夜医院。`` / ``雨夜天台。``
   ——把 ``scene_split.md`` 里 4~12 字的 ``location``（分幕地点标签）
   直接当前导句，整句没有谓语；
2. **半文言 / 电报式省略**：``只问一句：`` / ``仅答二字：`` / ``片刻后`` /
   ``良久`` / ``旋即`` / ``言罢``；
3. **四字名词堆砌**：``拳脚相交。`` / ``瞬息倒地。`` / ``刀光乍现。``

三层防线：

* **源头**（``backend/prompts/`` 三份全局提示词 + 两份风格片段）立下
  【口语说人话】铁律，并同步修正「读起来像小说梗概」「10~45 字要挤」
  「8~18 字要压」这些**诱发缩写**的旧措辞；
* **传入层**（``s4_storyboard_scope``）在分幕表 / 幕指令里显式声明
  幕标题里的地点「仅作分幕地点参考，禁止直接照抄」；
* **兜底**（``s4_memory_sync``）只对**已拆分的引导 Beat** 收敛电报引导，
  其余碎片只打 ``WARNING`` 日志，绝不硬改写。

本文件的硬约束：**规则必须跨题材通用**。所有正反例都是通用场景词
（巷子 / 医院 / 天台 / 寺庙），不绑定任何单部作品的角色名或专有地名。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import pytest

from core.schemas import StoryboardScene
from stages import s4_scriptwriter
from stages.s4_parts.s4_memory_sync import (
    _is_telegraphic_fragment,
    flag_telegraphic_fragments,
    sanitize_telegraphic_leads,
)
from stages.s4_parts.s4_storyboard_scope import (
    _scene_directives_block,
    _storyboard_constraints_block,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = REPO_ROOT / "backend" / "prompts"

#: 五份被本补丁改写的 Prompt。
V466_PROMPTS: tuple[str, ...] = (
    "story_draft.md",
    "script_story_draft.md",
    "script_narrate.md",
    "styles/action_combat.md",
    "styles/drama_suspense.md",
)

#: 三份**必须**带完整【口语说人话】四条约束的全局 Prompt。
CORE_RULE_PROMPTS: tuple[str, ...] = (
    "story_draft.md",
    "script_story_draft.md",
    "script_narrate.md",
)

#: 单部作品专有角色 / 地名：绝不允许出现在全局提示词里。
_FORBIDDEN_OWN_SHOW_TOKENS: tuple[str, ...] = (
    "道振",
    "恩彗",
    "道玄",
)

#: 通用地点标签样本（跨题材：都市巷战 / 都市医疗 / 悬疑 / 古风武侠）。
_GENERIC_LOCATIONS: tuple[str, ...] = ("巷弄", "医院", "天台", "后院")


def _beat(
    narration_text: str,
    *,
    beat_id: str = "b1",
    speaker_role: str = "narrator",
    speaker_gender: str = "unknown",
    tts_text: str | None = None,
) -> dict[str, Any]:
    return {
        "beat_id": beat_id,
        "narration_text": narration_text,
        "tts_text": tts_text,
        "speaker_role": speaker_role,
        "speaker_gender": speaker_gender,
        "target_panel_ids": ["p_001"],
        "motion": "zoom_in",
        "pause_after_ms": 150,
    }


def _lead_then_line(lead: str, line: str = "“你来干什么？”") -> list[dict[str, Any]]:
    """「旁白电报引导 + 角色台词」的相邻两条 Beat。"""
    return [
        _beat(lead, beat_id="b1", speaker_role="narrator"),
        _beat(line, beat_id="b2", speaker_role="角色A"),
    ]


def _scene(index: int, location: str) -> StoryboardScene:
    return StoryboardScene(
        scene_id=f"s{index:02d}",
        scene_index=index,
        title=f"第 {index} 幕 · {location}",
        location=location,
        panel_ids=[f"p_{index:03d}"],
    )


def _read_prompt(relative: str) -> str:
    return (PROMPTS_DIR / relative).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 一、源头：五份 Prompt 都立起了口语铁律，且清掉了诱发缩写的旧措辞
# ---------------------------------------------------------------------------
class TestPromptRuleLanded:
    @pytest.mark.parametrize("filename", V466_PROMPTS)
    def test_prompt_carries_v466_marker(self, filename: str) -> None:
        """每份被改的 Prompt 都要能追溯到 v4.66，便于事后审计。"""
        assert "v4.66" in _read_prompt(filename)

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_prompt_has_colloquial_rule_title(self, filename: str) -> None:
        """三份全局 Prompt 都要有正式的【口语说人话】铁律条目。"""
        text = _read_prompt(filename)
        assert "口语说人话" in text

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_prompt_bans_four_char_noun_blocks(self, filename: str) -> None:
        """必须点名禁止「四字名词块 / 无谓语缩写开场」。"""
        text = _read_prompt(filename)
        assert "四字名词" in text
        assert "无谓语" in text or "没有谓语" in text

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_prompt_bans_classical_telegraph(self, filename: str) -> None:
        """必须点名禁止半文言 / 电报式省略，并给出通用反例。"""
        text = _read_prompt(filename)
        assert "文言" in text
        assert "电报" in text
        for banned in ("片刻后", "良久", "旋即", "言罢"):
            assert banned in text, f"{filename} 未列出文言反例：{banned}"

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_prompt_forbids_copying_location_label(self, filename: str) -> None:
        """必须写明：``location`` 是分幕地点标签，不是旁白正文。"""
        text = _read_prompt(filename)
        assert "location" in text
        assert "地点标签" in text or "地点参考" in text

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_prompt_gives_colloquial_examples(self, filename: str) -> None:
        """正反例必须成对出现，且都是跨题材通用的场景句。"""
        text = _read_prompt(filename)
        assert "黄昏巷弄。" in text  # 通用反例：时间前缀 + 地点标签
        assert "小巷子里" in text or "走廊里" in text  # 通用正例

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_prompt_keeps_colloquial_particles(self, filename: str) -> None:
        """必须要求保留口语时间词 / 方位词 / 量词 / 连接词。"""
        text = _read_prompt(filename)
        assert "口语" in text
        assert "方位词" in text
        assert "连接词" in text


class TestSqueezeWordingFixed:
    """把「压缩 / 梗概」这类会诱发缩写的旧措辞逐条钉死。"""

    def test_story_story_draft_no_longer_says_outline(self) -> None:
        """``script_story_draft.md`` 的 ``story_prose`` 不再要求「像小说梗概」。"""
        text = _read_prompt("script_story_draft.md")
        assert "读起来像小说梗概" not in text
        assert "像真人面对面用口语讲故事" in text
        assert "梗概" in text  # 只允许以「不要写成压缩梗概」的否定形式出现
        assert "不要写成压缩梗概" in text

    def test_story_draft_clarifies_what_tightening_means(self) -> None:
        """铁律三必须澄清：收紧收的是废话，不是砍虚词。"""
        text = _read_prompt("story_draft.md")
        assert "收的是重复剧情与无意义废话" in text
        assert "虚词" in text
        assert "压缩成书面缩写" in text

    def test_narrate_prompt_treats_char_limit_as_ceiling(self) -> None:
        """``10~45 字`` 必须被明确为宽裕上限，不是往 10 字挤。"""
        text = _read_prompt("script_narrate.md")
        assert "上限参考" in text
        assert "宁可多用三五个" in text
        # 撞上限时的正确做法是拆 Beat，而不是砍词。
        assert "拆成两条" in text

    def test_action_combat_clarifies_short_means_sharp_cuts(self) -> None:
        """``8~18 字、短促有力`` 旁必须补「短促指动作切换干脆」。"""
        text = _read_prompt("styles/action_combat.md")
        assert "短促" in text
        assert "动作切换干脆" in text
        assert "完整顺口的口语主谓句" in text
        # 动作风格里被点名的四字反例。
        for banned in ("拳脚相交。", "瞬息倒地。", "巷弄交锋。"):
            assert banned in text, f"action_combat.md 未列出反例：{banned}"

    def test_drama_prompt_separates_pause_from_omission(self) -> None:
        """留白是「节奏慢」，不是「省字」。"""
        text = _read_prompt("styles/drama_suspense.md")
        assert "留白是慢，不是省" in text
        assert "有主谓的" in text  # 短情绪句例外被写明

    def test_drama_prompt_avoids_action_only_vocabulary(self) -> None:
        """剧情风格片段不得混入动作风格的专属术语。"""
        text = _read_prompt("styles/drama_suspense.md")
        for banned in ("连招", "蒙太奇", "8~18 字"):
            assert banned not in text

    def test_action_prompt_keeps_required_terms(self) -> None:
        """既有 v4.44 契约：动作片段必须讲到「动作」「合并」「sfx_suggestions」。"""
        text = _read_prompt("styles/action_combat.md")
        assert "动作" in text
        assert "合并" in text
        assert "sfx_suggestions" in text
        assert "Stage 4 一律不填 `tts_text`" in text


class TestPromptPortability:
    """规则必须跨题材通用：不写死任何单部作品的角色 / 地名。"""

    @pytest.mark.parametrize("filename", V466_PROMPTS)
    def test_no_own_show_names(self, filename: str) -> None:
        text = _read_prompt(filename)
        for banned in _FORBIDDEN_OWN_SHOW_TOKENS:
            assert banned not in text, f"{filename} 出现单部作品专有名：{banned}"

    @pytest.mark.parametrize("filename", CORE_RULE_PROMPTS)
    def test_uses_generic_placeholders(self, filename: str) -> None:
        """示例用泛化占位，任何题材都能套。"""
        text = _read_prompt(filename)
        assert "角色A" in text or "少年" in text

    @pytest.mark.parametrize("filename", V466_PROMPTS)
    def test_no_hardcoded_location_whitelist_in_prompt(self, filename: str) -> None:
        """提示词里不许出现「只针对某某地名」的白名单句法。"""
        text = _read_prompt(filename)
        assert "仅限" not in text or "地点" not in text.split("仅限", 1)[1][:20]


# ---------------------------------------------------------------------------
# 二、传入层：分幕地点标签必须显式标注「禁止照抄」
# ---------------------------------------------------------------------------
class TestStoryboardScopeDeclaresLocationIsReferenceOnly:
    def test_constraints_block_marks_location_as_reference(self) -> None:
        scenes = [_scene(1, "巷弄"), _scene(2, "医院")]
        block = _storyboard_constraints_block(scenes, None)
        assert "分幕定位参考" in block
        assert "禁止直接照抄当解说句" in block
        # 既有的序号 / 分镜信息不能被挤掉。
        assert "第 1 幕" in block and "第 2 幕" in block

    def test_scene_directives_block_marks_title_as_reference(self) -> None:
        block = _scene_directives_block(_scene(1, "巷弄"))
        assert "本幕标题：" in block
        assert "禁止直接照抄当解说句" in block
        # 既有固定句保持不变。
        assert "本幕关键动作与转折必须讲到" in block

    def test_reference_only_scene_still_flagged(self) -> None:
        """仅参考分镜的分支未被本补丁改动（v4.0 Patch 19 行为保持）。"""
        scenes = [_scene(1, "巷弄"), _scene(2, "医院")]
        block = _storyboard_constraints_block(scenes, {"p_002"})
        assert "【仅参考分镜】" in block
        assert "p_002" in block
        assert "不得为其单独开章" in block

    def test_time_place_needs_full_colloquial_expression(self) -> None:
        """约束里要给出「时间地点说完整」的正例，否则模型仍会照抄。"""
        block = _storyboard_constraints_block([_scene(1, "医院")], None)
        assert "走廊里" in block


# ---------------------------------------------------------------------------
# 三、字数预算：不存在压窄下限导致模型必须删词
# ---------------------------------------------------------------------------
class TestWordBudgetIsNotSqueezed:
    def test_low_bound_is_generous(self) -> None:
        """单幕的额度足够展开，不存在「挤到必须砍虚词」。"""
        low, high = s4_scriptwriter.compute_story_word_budget(1, 3)
        assert low >= 600, f"单幕下限只有 {low} 字，会逼模型缩写"
        assert high >= low

    def test_budget_scales_with_scenes(self) -> None:
        one, _ = s4_scriptwriter.compute_story_word_budget(1, 3)
        five, _ = s4_scriptwriter.compute_story_word_budget(5, 15)
        assert five > one

    def test_budget_never_inverts(self) -> None:
        """幕数很多时上限被硬顶住，必须保证 high >= low。"""
        for scenes in (1, 3, 8, 20, 60):
            low, high = s4_scriptwriter.compute_story_word_budget(scenes, scenes * 3)
            assert high >= low


# ---------------------------------------------------------------------------
# 四、兜底：口语碎片判定（只在引导 Beat 上收敛，其余只告警）
# ---------------------------------------------------------------------------
class TestTelegraphicFragmentDetection:
    @pytest.mark.parametrize(
        "text",
        [
            "黄昏巷弄。",
            "深夜医院。",
            "雨夜天台。",
            "古刹后院。",
            "巷弄。",
        ],
    )
    def test_location_label_copy_is_flagged(self, text: str) -> None:
        """时间前缀 + 真实地点标签 = 照抄，必须命中。"""
        assert _is_telegraphic_fragment(text, _GENERIC_LOCATIONS) is True

    @pytest.mark.parametrize(
        "text",
        ["片刻后。", "良久。", "旋即。", "言罢。", "须臾。", "俄顷。"],
    )
    def test_classical_transition_is_flagged(self, text: str) -> None:
        """文言过渡词单独成句 = 电报，必须命中。"""
        assert _is_telegraphic_fragment(text, _GENERIC_LOCATIONS) is True

    @pytest.mark.parametrize(
        "text",
        [
            "门忽然开了。",
            "他愣住了。",
            "她没说话。",
            "都已经到了深夜，医院的走廊里，灯还亮着。",
            "傍晚的时候，小巷子里特别安静。",
            "下着大雨的夜里，天台上站着一个人。",
        ],
    )
    def test_normal_colloquial_sentence_is_clean(self, text: str) -> None:
        """正常口语句（含短情绪句）一律不命中——这是零误伤红线。"""
        assert _is_telegraphic_fragment(text, _GENERIC_LOCATIONS) is False

    def test_without_location_hints_nothing_is_guessed(self) -> None:
        """没传地点列表就不许凭空猜地名。"""
        assert _is_telegraphic_fragment("黄昏巷弄。") is False
        # 文言词不依赖地点列表，仍然能抓。
        assert _is_telegraphic_fragment("片刻后。") is True

    def test_long_sentence_is_not_a_fragment(self) -> None:
        """超过 12 字就不可能是地点标签照抄。"""
        assert (
            _is_telegraphic_fragment(
                "那天黄昏的时候他一个人走进了狭窄的巷弄里。",
                _GENERIC_LOCATIONS,
            )
            is False
        )

    @pytest.mark.parametrize("text", ["", "。", "  ", "…"])
    def test_degenerate_input_is_safe(self, text: str) -> None:
        assert _is_telegraphic_fragment(text, _GENERIC_LOCATIONS) is False

    def test_ascii_location_is_ignored(self) -> None:
        """地点标签必须是纯中文，英文 / 数字标签不参与判定。"""
        assert _is_telegraphic_fragment("黄昏 Rooftop。", ("Rooftop",)) is False


class TestFlagTelegraphicFragments:
    def test_returns_index_and_text(self) -> None:
        beats = [
            _beat("黄昏巷弄。"),
            _beat("门忽然开了。"),
            _beat("片刻后。"),
        ]
        hits = flag_telegraphic_fragments(beats, locations=_GENERIC_LOCATIONS)
        assert hits == [(0, "黄昏巷弄。"), (2, "片刻后。")]

    def test_never_mutates_beats(self) -> None:
        """体检是只读的：绝不能偷偷改文本。"""
        beats = [_beat("黄昏巷弄。")]
        snapshot = [dict(beat) for beat in beats]
        flag_telegraphic_fragments(beats, locations=_GENERIC_LOCATIONS)
        assert beats == snapshot

    def test_clean_beats_yield_empty(self) -> None:
        beats = [_beat("门忽然开了。"), _beat("他愣住了。")]
        assert flag_telegraphic_fragments(beats, locations=_GENERIC_LOCATIONS) == []

    def test_ignores_non_dict_entries(self) -> None:
        beats: list[Any] = [{"narration_text": "黄昏巷弄。"}, "坏数据", None]
        hits = flag_telegraphic_fragments(beats, locations=_GENERIC_LOCATIONS)
        assert hits == [(0, "黄昏巷弄。")]


class TestSanitizeTelegraphicLeads:
    @pytest.mark.parametrize(
        ("lead", "expected"),
        [
            ("只问一句：", "开口问道："),
            ("只问两句：", "开口问道："),
            ("只说一句：", "开口说道："),
            ("只答一句：", "开口答道："),
            ("只回一句：", "开口回道："),
            ("仅答二字：", "开口答道："),
            # 半角冒号也要认。
            ("只问一句:", "开口问道："),
        ],
    )
    def test_telegraph_lead_is_converted(self, lead: str, expected: str) -> None:
        beats = _lead_then_line(lead)
        assert sanitize_telegraphic_leads(beats)[0]["narration_text"] == expected

    def test_requires_following_dialogue(self) -> None:
        """后面不是角色台词就不动——避免把正常叙述改成开口词。"""
        beats = [_beat("只问一句："), _beat("他低下头，走了。")]
        assert sanitize_telegraphic_leads(beats)[0]["narration_text"] == "只问一句："

    def test_requires_narrator_role(self) -> None:
        """角色 Beat 上的同名文本不动。"""
        beats = [
            _beat("只问一句：", speaker_role="角色A"),
            _beat("“你来干什么？”", speaker_role="角色B"),
        ]
        assert sanitize_telegraphic_leads(beats)[0]["narration_text"] == "只问一句："

    def test_substring_is_not_touched(self) -> None:
        """只认整句匹配：正常句子里含这四个字不能改。"""
        beats = _lead_then_line("他只问一句：“你来干什么？”")
        assert (
            sanitize_telegraphic_leads(beats)[0]["narration_text"]
            == "他只问一句：“你来干什么？”"
        )

    @pytest.mark.parametrize(
        "text",
        ["门忽然开了。", "他愣住了。", "她没说话。", "开口道：", "片刻后。"],
    )
    def test_normal_beats_pass_through_untouched(self, text: str) -> None:
        beats = _lead_then_line(text)
        assert sanitize_telegraphic_leads(beats)[0]["narration_text"] == text

    def test_other_fields_preserved(self) -> None:
        """只改 narration_text，其余字段原样带过。"""
        beats = _lead_then_line("只问一句：")
        beats[0]["tts_text"] = None
        beats[0]["target_panel_ids"] = ["p_007", "p_008"]
        beats[0]["motion"] = "pan_left"
        cleaned = sanitize_telegraphic_leads(beats)[0]
        assert cleaned["speaker_role"] == "narrator"
        assert cleaned["target_panel_ids"] == ["p_007", "p_008"]
        assert cleaned["motion"] == "pan_left"
        assert cleaned["tts_text"] is None

    def test_empty_and_degenerate(self) -> None:
        assert sanitize_telegraphic_leads([]) == []
        beats: list[Any] = ["坏数据", None, {"narration_text": ""}]
        # 与 v4.65 的清洗器一致：非 dict 条目被跳过，只留下合法的 Beat。
        assert len(sanitize_telegraphic_leads(beats)) == 1

    def test_last_beat_without_follower(self) -> None:
        """末条没有后续 Beat，不能越界。"""
        beats = [_beat("只问一句：")]
        assert sanitize_telegraphic_leads(beats)[0]["narration_text"] == "只问一句："


# ---------------------------------------------------------------------------
# 五、链路协同：与 v4.65 剧透清洗串联不打架
# ---------------------------------------------------------------------------
class TestChainedWithSpoilerPipeline:
    def test_both_cleaners_run_in_order(self) -> None:
        """先清剧透引导 → 再收敛电报引导，两步各自只管自己的模式。"""
        from stages.s4_parts.s4_memory_sync import sanitize_spoiler_dialogue_leads

        beats = _lead_then_line("角色A道歉道：")
        beats = sanitize_spoiler_dialogue_leads(beats)
        beats = sanitize_telegraphic_leads(beats)
        assert beats[0]["narration_text"] == "角色A说道："

    def test_telegraph_cleaner_leaves_spoiler_output(self) -> None:
        """v4.65 收敛出来的中性引导不能被 v4.66 二次改动。"""
        beats = _lead_then_line("角色A说道：")
        assert (
            sanitize_telegraphic_leads(beats)[0]["narration_text"] == "角色A说道："
        )


# ---------------------------------------------------------------------------
# 六、Stage 4 主流程接线：告警不阻断、地点取自真实分幕
# ---------------------------------------------------------------------------
class TestPipelineWiring:
    def test_scene_location_labels_collected(self) -> None:
        scenes = [_scene(1, "巷弄"), _scene(2, "医院的走廊")]
        labels = s4_scriptwriter._scene_location_labels(scenes)
        assert "巷弄" in labels
        assert "医院的走廊" in labels

    def test_scene_location_labels_handles_missing(self) -> None:
        assert s4_scriptwriter._scene_location_labels(None) == []
        assert s4_scriptwriter._scene_location_labels([]) == []

    def test_scene_location_labels_from_title_when_location_blank(self) -> None:
        """``location`` 为空时退回幕标题 ``·`` 之后的尾段。"""
        scene = StoryboardScene(
            scene_id="s01",
            scene_index=1,
            title="第 1 幕 · 后院",
            panel_ids=["p_001"],
        )
        assert "后院" in s4_scriptwriter._scene_location_labels([scene])

    def test_warn_helper_logs_without_raising(self, caplog: pytest.LogCaptureFixture) -> None:
        """碎片只打 WARNING，绝不让 Stage 4 中断。"""
        beats = [_beat("黄昏巷弄。")]
        with caplog.at_level(logging.WARNING):
            hits = s4_scriptwriter._warn_telegraphic_fragments(
                beats, [_scene(1, "巷弄")], 0
            )
        assert hits == [(0, "黄昏巷弄。")]
        assert any("v4.66" in record.getMessage() for record in caplog.records)

    def test_warn_helper_silent_when_clean(self, caplog: pytest.LogCaptureFixture) -> None:
        beats = [_beat("门忽然开了。")]
        with caplog.at_level(logging.WARNING):
            hits = s4_scriptwriter._warn_telegraphic_fragments(beats, None, 1)
        assert hits == []
        assert not [r for r in caplog.records if "v4.66" in str(r.msg)]


# ---------------------------------------------------------------------------
# 七、门面导出：活引用，不是模块级别名快照
# ---------------------------------------------------------------------------
class TestFacadeExports:
    def test_sanitize_lead_exported(self) -> None:
        assert (
            s4_scriptwriter.sanitize_telegraphic_leads is sanitize_telegraphic_leads
        )

    def test_flag_fragments_exported(self) -> None:
        assert (
            s4_scriptwriter.flag_telegraphic_fragments is flag_telegraphic_fragments
        )

    def test_facade_call_is_live(self) -> None:
        beats = _lead_then_line("只问一句：")
        assert (
            s4_scriptwriter.sanitize_telegraphic_leads(beats)[0]["narration_text"]
            == "开口问道："
        )


# ---------------------------------------------------------------------------
# 八、正则层面的边界：反例清单本身不能有歧义
# ---------------------------------------------------------------------------
class TestRegexEdgeCases:
    def test_lead_regex_is_anchored(self) -> None:
        """引导黑名单必须整句锚定，否则「他只问一句：」也会被误伤。"""
        from stages.s4_parts.s4_memory_sync import _TELEGRAPH_FRAGMENT_LEAD_RE

        assert _TELEGRAPH_FRAGMENT_LEAD_RE.match("只问一句：")
        assert not _TELEGRAPH_FRAGMENT_LEAD_RE.match("他只问一句：")
        assert not _TELEGRAPH_FRAGMENT_LEAD_RE.match("只问一句：然后又走了")

    def test_verbal_markers_cover_core_particles(self) -> None:
        """口语标记必须覆盖「了 / 的 / 在」这些最常见的谓语标志。"""
        from stages.s4_parts.s4_memory_sync import _TELEGRAPH_VERBAL_MARKERS

        for marker in ("了", "的", "在", "是", "把", "不"):
            assert marker in _TELEGRAPH_VERBAL_MARKERS

    def test_classical_cues_are_generic(self) -> None:
        """文言黑名单是通用文言词，不含任何作品专有文本。"""
        from stages.s4_parts.s4_memory_sync import _TELEGRAPH_CLASSICAL_CUES

        for cue in _TELEGRAPH_CLASSICAL_CUES:
            assert len(cue) <= 4
            assert re.match(r"^[\u4e00-\u9fff]+$", cue)
