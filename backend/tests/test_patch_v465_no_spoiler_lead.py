"""Patch v4.65：旁白引导句不得提前总结 / 剧透紧随其后的角色台词。

模型常写出：「角色A道歉道：」紧接「“对不起！”」、「角色B反驳他：」紧接
「“你说的不对！”」——引导句先把台词的意思说完，观众再听到台词就毫无悬念。

两条防线：

1. **源头**（``backend/prompts/`` 三份全局提示词）补【旁白引导禁剧透原则】，
   Stage 4A 故事草稿与 4B 逐格解说都受约束；
2. **兜底**（:func:`stages.s4_parts.s4_memory_sync.sanitize_spoiler_dialogue_leads`）
   在拆分 / 说话人继承之后、顺位校验之前，把漏网的总结型引导句确定性收敛成
   中性开口词。

本文件用**多题材、多角色名**样本（都市 / 古风 / 玄幻 / 悬疑 / 校园 / 喜剧），
不绑定任何单部作品——这也是本补丁的硬约束：规则必须跨题材通用生效。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.normalize import (
    apply_dialogue_speaker_inheritance,
    apply_dialogue_turn_state_machine,
    deduplicate_adjacent_beats,
)
from core.schemas import CharacterProfile
from stages import s4_scriptwriter
from stages.s4_parts.s4_memory_sync import (
    _strip_spoiler_lead,
    sanitize_spoiler_dialogue_leads,
    split_mixed_quote_beats,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = REPO_ROOT / "backend" / "prompts"


def _character(name: str, gender: str = "unknown") -> CharacterProfile:
    return CharacterProfile(
        name=name,
        visual_traits="黑色短发，眼神锐利",
        current_status="在场",
        first_seen_ep=1,
        last_seen_ep=1,
        gender=gender,
    )


def _beat(
    narration_text: str,
    *,
    beat_id: str = "b1",
    speaker_role: str = "narrator",
    speaker_gender: str = "unknown",
    tts_text: str | None = None,
    pause_after_ms: int = 150,
) -> dict[str, Any]:
    return {
        "beat_id": beat_id,
        "narration_text": narration_text,
        "tts_text": tts_text,
        "speaker_role": speaker_role,
        "speaker_gender": speaker_gender,
        "target_panel_ids": ["p_001"],
        "motion": "zoom_in",
        "pause_after_ms": pause_after_ms,
    }


def _lead_then_line(
    lead: str,
    line: str,
    *,
    speaker_role: str = "角色A",
    speaker_gender: str = "unknown",
) -> list[dict[str, Any]]:
    """构造「旁白引导 + 角色台词」的相邻两条 Beat。"""
    return [
        _beat(lead, beat_id="b1", speaker_role="narrator"),
        _beat(line, beat_id="b2", speaker_role=speaker_role, speaker_gender=speaker_gender),
    ]


def _clean(beats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sanitize_spoiler_dialogue_leads(beats)


# ---------------------------------------------------------------------------
# 一、纯总结引导清洗：各题材通用的总结型言说动词
# ---------------------------------------------------------------------------
class TestPureSummaryLeadsAreNeutralised:
    @pytest.mark.parametrize(
        ("lead", "expected"),
        [
            # 情绪 / 态度总结
            ("女孩红着眼眶道歉道：", "女孩红着眼眶说道："),
            ("少年低头认错道：", "少年低头说道："),
            ("她连声道谢道：", "她连声" + "说道："),
            ("老人安慰道：", "老人说道："),
            ("小贩求饶道：", "小贩说道："),
            ("店小二抱怨道：", "店小二说道："),
            # 立场 / 结论总结
            ("男子反驳他：", "男子说道："),
            ("男子反驳道：", "男子说道："),
            ("少年冷着脸拒绝道：", "少年冷着脸说道："),
            ("管家婉拒道：", "管家说道："),
            ("弟子答应道：", "弟子说道："),
            ("掌门同意道：", "掌门说道："),
            ("公主承认道：", "公主说道："),
            ("刺客坦白说：", "刺客说道："),
            # 判断 / 施加总结
            ("老兵解释道：", "老兵说道："),
            ("少女解释道：", "少女说道："),
            ("黑衣人威胁道：", "黑衣人说道："),
            ("捕快警告道：", "捕快说道："),
            ("长老质问道：", "长老说道："),
            ("少年追问道：", "少年说道："),
            ("将军命令道：", "将军说道："),
            ("知县下令道：", "知县说道："),
            ("同窗讽刺道：", "同窗说道："),
            ("记者揭穿道：", "记者说道："),
            ("好友劝阻道：", "好友说道："),
            ("对手挑衅道：", "对手说道："),
            # 信息传递 / 总结陈词
            ("探子禀报道：", "探子说道："),
            ("侍从汇报说：", "侍从说道："),
            ("主持人总结道：", "主持人说道："),
            ("司仪宣布道：", "司仪说道："),
        ],
    )
    def test_summary_verb_collapses_to_neutral(
        self, lead: str, expected: str
    ) -> None:
        """成语式总结动词一律收敛成中性开口词，前面的主语/动作保留。"""
        cleaned = _clean(_lead_then_line(lead, "“我说的就是这些。”"))
        assert cleaned[0]["narration_text"] == expected
        # 台词那一侧一个字都不许动。
        assert cleaned[1]["narration_text"] == "“我说的就是这些。”"

    @pytest.mark.parametrize(
        "verb",
        [
            "道歉",
            "认错",
            "道谢",
            "赔礼",
            "安慰",
            "求饶",
            "恳求",
            "抱怨",
            "反驳",
            "回怼",
            "拒绝",
            "婉拒",
            "回绝",
            "答应",
            "应允",
            "同意",
            "承认",
            "坦白",
            "辩解",
            "解释",
            "澄清",
            "劝阻",
            "威胁",
            "恐吓",
            "警告",
            "质问",
            "追问",
            "审问",
            "命令",
            "下令",
            "吩咐",
            "嘲讽",
            "讽刺",
            "挖苦",
            "揭穿",
            "戳穿",
            "挑衅",
            "试探",
            "汇报",
            "禀报",
            "总结",
            "宣布",
            "宣告",
        ],
    )
    def test_every_blacklisted_verb_is_covered(self, verb: str) -> None:
        """黑名单里的每个词根都真的会被清洗（防止词表写了但正则漏了）。"""
        lead = f"角色甲{verb}道："
        cleaned = _clean(_lead_then_line(lead, "“我明白了。”"))
        assert "道：" in cleaned[0]["narration_text"]
        assert verb not in cleaned[0]["narration_text"], lead
        assert cleaned[0]["narration_text"] == "角色甲说道："

    def test_blacklisted_verb_without_suffix(self) -> None:
        """总结动词后面不接「道/说」直接冒号，也要清洗。"""
        cleaned = _clean(_lead_then_line("男子反驳他：", "“你说的不对！”"))
        assert cleaned[0]["narration_text"] == "男子说道："

    def test_ascii_colon_also_triggers(self) -> None:
        """半角冒号同样是「引导句」的信号，不能被绕过。"""
        cleaned = _clean(_lead_then_line("少女道歉:", "“对不起。”"))
        assert cleaned[0]["narration_text"] == "少女说道："


# ---------------------------------------------------------------------------
# 二、动作 / 神态前缀必须保留
# ---------------------------------------------------------------------------
class TestActionAndExpressionPrefixPreserved:
    @pytest.mark.parametrize(
        ("lead", "expected"),
        [
            ("少女攥紧衣角，低声解释道：", "少女攥紧衣角，低声说道："),
            ("少年握紧剑柄，沉声警告道：", "少年握紧剑柄，沉声说道："),
            ("老妇人颤着手，哽咽着道歉道：", "老妇人颤着手，哽咽着说道："),
            ("男子眯起眼睛，慢慢反驳道：", "男子眯起眼睛，慢慢说道："),
            ("学生放下书包，小声抱怨道：", "学生放下书包，小声说道："),
            ("掌柜擦着杯子，头也不抬地拒绝道：", "掌柜擦着杯子，头也不抬地说道："),
        ],
    )
    def test_prefix_kept(self, lead: str, expected: str) -> None:
        cleaned = _clean(_lead_then_line(lead, "“你听我说。”"))
        assert cleaned[0]["narration_text"] == expected

    def test_neutral_tail_not_doubled(self) -> None:
        """前缀本身已带「低声」这类修饰时，不叠加出「低声说道说道」。"""
        cleaned = _clean(_lead_then_line("少女低声解释道：", "“是我。”"))
        assert cleaned[0]["narration_text"] == "少女低声说道："
        assert "说道说道" not in cleaned[0]["narration_text"]


# ---------------------------------------------------------------------------
# 三、介词对象短语的语法安全性
# ---------------------------------------------------------------------------
class TestPrepositionObjectsStayGrammatical:
    @pytest.mark.parametrize(
        ("lead", "expected"),
        [
            ("少年低头向她认错道：", "少年低头说道："),
            ("他转身对众人解释道：", "他转身说道："),
            ("队长朝对方警告道：", "队长说道："),
            # 称谓名词做宾语时有歧义，只在前面已成句（有标点）时才认定介词短语；
            # 这句「女孩向母亲」整体通顺，收敛成「女孩向母亲说道：」是合法中文。
            ("女孩向母亲道歉道：", "女孩向母亲说道："),
            ("少年冲她解释道：", "少年说道："),
        ],
    )
    def test_preposition_phrase_swallowed_whole(
        self, lead: str, expected: str
    ) -> None:
        """介词短语必须与总结动词一起收敛，绝不留下残缺的「向她说道：」。"""
        cleaned = _clean(_lead_then_line(lead, "“我不是故意的。”"))
        cleaned_lead = cleaned[0]["narration_text"]
        assert cleaned_lead == expected
        # 病句守门：不得出现动作描写被截断后直接粘介词短语的写法
        # （「少年低头向她说道：」这种把「低头向她」当状语残留的结果）。
        assert "低头向她" not in cleaned_lead
        assert "转身对众人" not in cleaned_lead
        assert "朝对方" not in cleaned_lead
        assert not cleaned_lead.startswith(("向", "对", "朝", "冲"))

    def test_lead_without_subject_is_standalone_sentence(self) -> None:
        """整句只有「介词 + 对象 + 总结动词」时，收尾要能独立成句。"""
        cleaned = _clean(_lead_then_line("对众人解释道：", "“事情是这样的。”"))
        assert cleaned[0]["narration_text"] == "开口道："


# ---------------------------------------------------------------------------
# 四、零误伤保护
# ---------------------------------------------------------------------------
class TestNoFalsePositives:
    @pytest.mark.parametrize(
        "lead",
        [
            "平静说道：",
            "低声说：",
            "冷笑一声：",
            "咬牙开口：",
            "沉声开口：",
            "怒骂：",
            "轻声问：",
            "他叹气：",
            "少女抬起头：",
            "角色A说：",
            "角色B开口：",
            "老者缓缓说道：",
        ],
    )
    def test_performance_leads_untouched(self, lead: str) -> None:
        """神态 / 语气 / 中性开口词写的是「怎么说的」，一律原样保留。"""
        cleaned = _clean(_lead_then_line(lead, "“别怕，有我在。”"))
        assert cleaned[0]["narration_text"] == lead

    @pytest.mark.parametrize(
        "narration",
        [
            "他拒绝了对方的提议。",
            "少女站在病房门前，阳光照不暖她发冷的心。",
            "她向他道了歉。",
            "少年沉默了很久，终于承认了自己的失败。",
            "男子解释了半天，也没人愿意相信他。",
        ],
    )
    def test_plain_narration_without_colon_untouched(self, narration: str) -> None:
        """不带冒号收尾的纯叙事句，一个字都不许改。"""
        beats = [
            _beat(narration, beat_id="b1", speaker_role="narrator"),
            _beat("“我知道了。”", beat_id="b2", speaker_role="角色A"),
        ]
        cleaned = _clean(beats)
        assert cleaned[0]["narration_text"] == narration

    def test_lead_not_followed_by_dialogue_untouched(self) -> None:
        """引导句后面跟的是旁白、不是角色台词时，不动。"""
        beats = [
            _beat("少女道歉道：", beat_id="b1", speaker_role="narrator"),
            _beat("空气安静了很久。", beat_id="b2", speaker_role="narrator"),
        ]
        cleaned = _clean(beats)
        assert cleaned[0]["narration_text"] == "少女道歉道："

    def test_last_beat_untouched(self) -> None:
        """最后一条没有「紧随其后的台词」，不能当成引导句清洗。"""
        beats = [_beat("少女道歉道：", beat_id="b1", speaker_role="narrator")]
        assert _clean(beats)[0]["narration_text"] == "少女道歉道："

    def test_non_narrator_summary_kept(self) -> None:
        """只有旁白引导才清洗；角色自己说的话（含总结词）不许改。"""
        beats = _lead_then_line("角色A道歉道：", "“对不起。”")
        beats[0]["speaker_role"] = "角色B"
        cleaned = _clean(beats)
        assert cleaned[0]["narration_text"] == "角色A道歉道："

    def test_dialogue_beat_without_quotes_not_counted(self) -> None:
        """下一条虽非旁白但没带引号，不算「角色台词」，不清洗。"""
        beats = [
            _beat("少女道歉道：", beat_id="b1", speaker_role="narrator"),
            _beat("她转身离开。", beat_id="b2", speaker_role="角色A"),
        ]
        assert _clean(beats)[0]["narration_text"] == "少女道歉道："

    def test_long_tail_sentence_left_to_prompt_layer(self) -> None:
        """自由描写的长尾句式正则不覆盖，按设计保留（提示词层禁止）。"""
        lead = "角色A向对方解释了事情的来龙去脉："
        cleaned = _clean(_lead_then_line(lead, "“事情要从三年前说起。”"))
        assert cleaned[0]["narration_text"] == lead

    def test_empty_input(self) -> None:
        assert _clean([]) == []


# ---------------------------------------------------------------------------
# 五、只改 narration_text，不动其它字段契约
# ---------------------------------------------------------------------------
class TestFieldContractPreserved:
    def test_only_narration_text_changes(self) -> None:
        beats = _lead_then_line(
            "少女攥紧衣角，低声解释道：",
            "“我不是故意的。”",
            speaker_role="角色A",
            speaker_gender="female",
        )
        beats[0]["pause_after_ms"] = 60
        cleaned = _clean(beats)
        assert cleaned[0]["narration_text"] == "少女攥紧衣角，低声说道："
        # Patch v4.50：Stage 4 保持 tts_text=None，清洗不派生送音文本。
        assert cleaned[0]["tts_text"] is None
        assert cleaned[0]["speaker_role"] == "narrator"
        assert cleaned[0]["speaker_gender"] == "unknown"
        assert cleaned[0]["pause_after_ms"] == 60
        assert cleaned[0]["beat_id"] == "b1"
        assert cleaned[0]["target_panel_ids"] == ["p_001"]

    def test_input_beats_not_mutated_in_place(self) -> None:
        """返回新列表，入参 Beat 不被就地改写（monkeypatch / 复算安全）。"""
        beats = _lead_then_line("男子反驳他：", "“你说的不对！”")
        original = beats[0]["narration_text"]
        _clean(beats)
        assert beats[0]["narration_text"] == original

    def test_row_count_and_order_stable(self) -> None:
        beats = [
            _beat("少年低头认错道：", beat_id="b1"),
            _beat("“我错了。”", beat_id="b2", speaker_role="角色A"),
            _beat("空气安静了很久。", beat_id="b3"),
            _beat("女孩道歉道：", beat_id="b4"),
            _beat("“对不起。”", beat_id="b5", speaker_role="角色B"),
        ]
        cleaned = _clean(beats)
        assert [b["beat_id"] for b in cleaned] == ["b1", "b2", "b3", "b4", "b5"]
        assert cleaned[0]["narration_text"] == "少年低头说道："
        assert cleaned[3]["narration_text"] == "女孩说道："


# ---------------------------------------------------------------------------
# 六、与既有对话链路的串联（拆分 → 去重 → 状态机 → 继承 → 清洗）
# ---------------------------------------------------------------------------
class TestChainedWithDialoguePipeline:
    def test_speaker_and_gender_survive_cleanup(self) -> None:
        """清洗之后，下一句台词的 speaker_role / speaker_gender 归属无损。"""
        characters = [_character("少女", "female"), _character("男子", "male")]
        raw = [
            _beat("少女攥紧衣角，低声解释道：“我不是故意的。”"),
            _beat("男子反驳他：“你在撒谎。”"),
        ]
        beats = split_mixed_quote_beats(raw, characters=characters)
        beats = deduplicate_adjacent_beats(beats)
        beats = apply_dialogue_turn_state_machine(beats, characters=characters)
        beats = apply_dialogue_speaker_inheritance(beats)
        beats = sanitize_spoiler_dialogue_leads(beats)

        assert [b["narration_text"] for b in beats] == [
            "少女攥紧衣角，低声说道：",
            "“我不是故意的。”",
            "男子说道：",
            "“你在撒谎。”",
        ]
        assert [b["speaker_role"] for b in beats] == [
            "narrator",
            "少女",
            "narrator",
            "男子",
        ]
        assert [b["speaker_gender"] for b in beats] == [
            "unknown",
            "female",
            "unknown",
            "male",
        ]
        # 引导句保持短停顿（念完立刻接角色声音），清洗不该把它拉长。
        assert [b["pause_after_ms"] for b in beats] == [60, 150, 60, 150]

    def test_subtitle_structure_intact(self) -> None:
        """字幕侧结构：台词 Beat 保留中文双引号，引导句以冒号收尾。"""
        # 引导句里的称谓「少年」要与角色表对得上，语音归属才落得下来。
        characters = [_character("少年", "male")]
        raw = [_beat("少年承认道：“是我做的。”")]
        beats = split_mixed_quote_beats(raw, characters=characters)
        beats = sanitize_spoiler_dialogue_leads(beats)
        lead, line = beats[0], beats[1]
        assert lead["narration_text"].endswith("：")
        assert lead["speaker_role"] == "narrator"
        assert line["narration_text"].startswith("“")
        assert line["narration_text"].endswith("”")
        assert line["speaker_role"] == "少年"
        assert line["speaker_gender"] == "male"

    def test_pure_narration_through_pipeline_untouched(self) -> None:
        """整条链路走下来，不带引号的纯叙事句仍原样。"""
        narration = "她向他道了歉。"
        beats = split_mixed_quote_beats([_beat(narration)])
        beats = sanitize_spoiler_dialogue_leads(beats)
        assert beats[0]["narration_text"] == narration


# ---------------------------------------------------------------------------
# 七、门面导出与门面契约
# ---------------------------------------------------------------------------
class TestFacadeExports:
    def test_exported_from_scriptwriter_facade(self) -> None:
        """测试与外部调用方要能 ``from stages.s4_scriptwriter import ...``。"""
        assert (
            s4_scriptwriter.sanitize_spoiler_dialogue_leads
            is sanitize_spoiler_dialogue_leads
        )

    def test_facade_call_is_live(self) -> None:
        """门面导出必须是活引用，不能是模块级别名快照。"""
        beats = _lead_then_line("男子反驳他：", "“你说的不对！”")
        assert (
            s4_scriptwriter.sanitize_spoiler_dialogue_leads(beats)[0][
                "narration_text"
            ]
            == "男子说道："
        )


# ---------------------------------------------------------------------------
# 八、提示词契约：三份全局 Prompt 都已补规则，且不含单部作品专有名
# ---------------------------------------------------------------------------
#: 三份提示词里**不允许出现**的单部作品专有角色名（历史上曾被写进示例）。
_FORBIDDEN_OWN_SHOW_NAMES: tuple[str, ...] = ("道振", "恩彗", "道玄")


class TestPromptContracts:
    @pytest.mark.parametrize(
        "filename",
        ["story_draft.md", "script_story_draft.md", "script_narrate.md"],
    )
    def test_prompt_has_no_spoiler_lead_rule(self, filename: str) -> None:
        """每份提示词都必须写明「引导句不许剧透」的规则。"""
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        assert "禁剧透" in text or "不负责转述台词内容" in text
        assert "中性开口词" in text

    @pytest.mark.parametrize(
        "filename",
        ["story_draft.md", "script_story_draft.md", "script_narrate.md"],
    )
    def test_prompt_lists_banned_summary_verbs(self, filename: str) -> None:
        """提示词必须给出跨题材通用的禁止写法示例，而不是空泛描述。"""
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        assert "道歉道" in text
        assert "反驳" in text

    @pytest.mark.parametrize(
        "filename",
        ["story_draft.md", "script_story_draft.md", "script_narrate.md"],
    )
    def test_prompt_has_no_single_show_character_name(self, filename: str) -> None:
        """严禁把某一部作品的专有角色名写进全局提示词（跨题材通用）。"""
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        for banned in _FORBIDDEN_OWN_SHOW_NAMES:
            assert banned not in text, f"{filename} 出现单部作品专有角色名：{banned}"

    def test_story_draft_uses_generic_placeholders(self) -> None:
        """示例用泛化占位（角色A / 角色B / 少年），各题材都能套。"""
        text = (PROMPTS_DIR / "story_draft.md").read_text(encoding="utf-8")
        assert "角色A" in text and "角色B" in text

    def test_narrate_prompt_keeps_neutral_examples(self) -> None:
        """旁白与台词分家的示例已泛化，且仍保留中性开口词。"""
        text = (PROMPTS_DIR / "script_narrate.md").read_text(encoding="utf-8")
        assert "角色A平静说道：" in text
        assert "平静说道" in text

    def test_calibrate_prompt_untouched_by_this_patch(self) -> None:
        """Stage 4B calibrate 铁律 1 严禁改写 narration_text——不动它。

        本补丁只在 Stage 4 源头与 S4 清洗阶段解决，校准层继续尊重只读边界。
        """
        text = (PROMPTS_DIR / "calibrate.md").read_text(encoding="utf-8")
        assert "narration_text" in text
        assert "禁剧透" not in text


# ---------------------------------------------------------------------------
# 九、正则层面的边界保护
# ---------------------------------------------------------------------------
class TestRegexEdgeCases:
    @pytest.mark.parametrize(
        ("lead", "expected"),
        [
            # 「答应」既是黑名单词根，也出现在中性词表里：作言说动词时必须清洗。
            ("少年答应道：", "少年说道："),
            # 「总结」作名词时，一旦带冒号收尾仍是剧透引导。
            ("老师总结道：", "老师说道："),
            # 宾语代词（他/她/它们）要被吞掉，不能留在引导句里。
            ("男子反驳她：", "男子说道："),
            ("众人揭穿它：", "众人说道："),
            # 「了」出现在动词与宾语之间（答应了他 → 说道）。
            ("少年答应了他道：", "少年说道："),
        ],
    )
    def test_regex_handles_variants(self, lead: str, expected: str) -> None:
        cleaned = _clean(_lead_then_line(lead, "“就这样。”"))
        assert cleaned[0]["narration_text"] == expected

    def test_strip_helper_is_idempotent(self) -> None:
        """清洗结果再清洗一次必须不变（幂等，防重复调用漂移）。"""
        once = _strip_spoiler_lead("少女攥紧衣角，低声解释道：")
        twice = _strip_spoiler_lead(once)
        assert once == twice == "少女攥紧衣角，低声说道："

    def test_strip_helper_passthrough(self) -> None:
        """不命中的句子原样返回（helper 与批量函数行为一致）。"""
        assert _strip_spoiler_lead("他拒绝了对方的提议。") == "他拒绝了对方的提议。"
