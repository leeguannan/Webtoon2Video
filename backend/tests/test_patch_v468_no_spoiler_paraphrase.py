"""Patch v4.68：旁白不得用**任何句式**提前转述紧随其后的角色台词。

v4.65 只拦「总结动词 + 冒号」的引导句。实测分镜里模型改用下面两种写法绕过了兜底：

* ``角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。``
  紧接 ``“你可以……先离开这里吗……”``——句号陈述句 + 动作带出对白意图；
* ``角色A请求对方先离开，低声说：`` 紧接 ``“能先离开吗？”``
  ——剧透子句 + 逗号 + 中性开口词。

本补丁三层防线：

1. **源头**：``backend/prompts/`` 三份全局提示词补「换个句式提前转述也算剧透」；
2. **词表**：:data:`_SPOILER_LEAD_VERBS` 补齐 ``请求`` / ``催促`` / ``叮嘱`` /
   ``挽留`` / ``询问`` / ``保证`` 等高频交际意图动词，v4.65 的冒号兜底同步吃到新词；
3. **兜底**：:func:`sanitize_spoiler_dialogue_paraphrases` 在 v4.65 清洗之后、
   电报引导收敛之前接管「句号转述」与「冒号前嵌套剧透」两条链路。

样本一律使用 ``角色A`` / ``角色B`` / ``少年`` 这类泛化占位，覆盖言情 / 悬疑 / 动作 /
校园 / 古风 / 玄幻各题材——**不绑定任何单部作品**，这是本补丁的硬约束。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stages import s4_scriptwriter
from stages.s4_parts.s4_memory_sync import (
    _SPOILER_LEAD_VERBS,
    _strip_spoiler_paraphrase,
    sanitize_spoiler_dialogue_leads,
    sanitize_spoiler_dialogue_paraphrases,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = REPO_ROOT / "backend" / "prompts"

#: 三份必须同步增强的提示词（``calibrate.md`` 被 v4.65/v4.68 明确排除）。
PARAPHRASE_PROMPTS: tuple[str, ...] = (
    "story_draft.md",
    "script_story_draft.md",
    "script_narrate.md",
)

#: 不允许出现在提示词里的单部作品专有角色名（历史上曾被写进示例）。
FORBIDDEN_OWN_SHOW_NAMES: tuple[str, ...] = ("道振", "恩彗", "道玄")


def _beat(
    narration_text: str,
    *,
    beat_id: str = "b1",
    speaker_role: str = "narrator",
    speaker_gender: str = "unknown",
    target_panel_ids: list[str] | None = None,
    motion: str = "zoom_in",
    pause_after_ms: int = 150,
) -> dict[str, Any]:
    return {
        "beat_id": beat_id,
        "narration_text": narration_text,
        "tts_text": None,
        "speaker_role": speaker_role,
        "speaker_gender": speaker_gender,
        "target_panel_ids": target_panel_ids or ["p_001"],
        "motion": motion,
        "pause_after_ms": pause_after_ms,
    }


def _lead_then_line(
    lead: str,
    line: str,
    *,
    speaker_role: str = "角色A",
    speaker_gender: str = "unknown",
) -> list[dict[str, Any]]:
    """构造「旁白旁白 + 角色台词」的相邻两条 Beat。"""
    return [
        _beat(lead, beat_id="b1"),
        _beat(
            line,
            beat_id="b2",
            speaker_role=speaker_role,
            speaker_gender=speaker_gender,
        ),
    ]


def _clean(beats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sanitize_spoiler_dialogue_paraphrases(beats)


def _read_prompt(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 一、本次真实变体：句号先行转述（跨题材）
# ---------------------------------------------------------------------------
class TestSentenceParaphraseTrimmed:
    @pytest.mark.parametrize(
        ("lead", "line", "expected"),
        [
            # 动作裁决案例（用户实测复现）——求助型诉求。
            (
                "角色A窜到墙边抱着脑袋，背对着所有人请求对方先离开。",
                "“你可以……先离开这里吗……”",
                "角色A窜到墙边抱着脑袋，背对着所有人。",
            ),
            (
                "角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。",
                "“你可以……先离开这里吗……”",
                "角色A已经窜到墙边抱着脑袋，背对着所有人。",
            ),
            # 言情：表白 / 挽留。
            (
                "女孩攥着袖口，低着头向对方表白说自己喜欢他很久了。",
                "“我……喜欢你很久了。”",
                "女孩攥着袖口，低着头。",
            ),
            # 悬疑：警告 / 威胁。
            (
                "男人挡在门口，警告他别靠近那扇门。",
                "“别靠近那扇门。”",
                "男人挡在门口。",
            ),
            # 动作：催促 / 撤退。
            (
                "队长按住伤口，回头催促众人赶紧撤退。",
                "“赶紧撤退！”",
                "队长按住伤口，回头。",
            ),
            # 校园：叮嘱。
            (
                "班长把作业本塞进他怀里，叮嘱他明天别忘了带。",
                "“明天别忘了带。”",
                "班长把作业本塞进他怀里。",
            ),
            # 古风：斥责。
            (
                "老者拂袖转身，斥责弟子不该擅自下山。",
                "“你怎敢擅自下山！”",
                "老者拂袖转身。",
            ),
            # 玄幻：保证 / 起誓。
            (
                "少年举起三根手指，发誓自己一定会回来。",
                "“我一定会回来。”",
                "少年举起三根手指。",
            ),
        ],
    )
    def test_tail_trimmed_to_action_only(
        self, lead: str, line: str, expected: str
    ) -> None:
        """句号陈述句里的转述尾巴被裁掉，只留画面动作。"""
        cleaned = _clean(_lead_then_line(lead, line))
        assert cleaned[0]["narration_text"] == expected
        # 台词侧一个字都不许动。
        assert cleaned[1]["narration_text"] == line

    def test_reported_case_exact(self) -> None:
        """用户复现的原句必须精确收敛到「只写动作」。"""
        cleaned = _clean(
            _lead_then_line(
                "角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。",
                "“你可以……先离开这里吗……”",
            )
        )
        assert cleaned[0]["narration_text"] == (
            "角色A已经窜到墙边抱着脑袋，背对着所有人。"
        )


# ---------------------------------------------------------------------------
# 二、优雅收口：残句不能念成病句
# ---------------------------------------------------------------------------
class TestGracefulClosure:
    def test_dangling_manner_falls_back_to_neutral_lead(self) -> None:
        """裁完悬在「小声」这类副词上时，补中性开口词收口。"""
        cleaned = _clean(
            _lead_then_line(
                "角色A低着头，小声向她道歉说自己不是故意的。",
                "“对不起……”",
            )
        )
        assert cleaned[0]["narration_text"] == "角色A低着头，小声说道："

    def test_whole_sentence_is_paraphrase_falls_back_to_bare_lead(self) -> None:
        """整句都在转述台词、没有动作前缀时，收敛成能独立念的中性引导。"""
        cleaned = _clean(
            _lead_then_line("角色A请求对方留下来。", "“请留下来好吗？”")
        )
        assert cleaned[0]["narration_text"] == "角色A开口道："

    def test_whole_sentence_with_preposition_object(self) -> None:
        """「介词 + 对象 + 动词」整句剧透时，连主语都没有，也要收口成句。"""
        cleaned = _clean(_lead_then_line("她向对方请求先离开。", "“先离开吧。”"))
        assert cleaned[0]["narration_text"] == "她开口道："


# ---------------------------------------------------------------------------
# 三、冒号前的嵌套剧透子句
# ---------------------------------------------------------------------------
class TestNestedClauseBeforeColon:
    @pytest.mark.parametrize(
        ("lead", "line", "expected"),
        [
            (
                "角色A请求对方先离开，低声说：",
                "“能先离开吗？”",
                "角色A低声说：",
            ),
            (
                "角色B冷笑一声嘲讽对方不自量力，开口说道：",
                "“就凭你也配？”",
                "角色B冷笑一声，开口说道：",
            ),
            (
                "少年挽留她，声音发抖，低声说：",
                "“别走。”",
                "少年低声说：",
            ),
            (
                "女孩红着脸向他表白，轻声说：",
                "“我喜欢你。”",
                "女孩红着脸，轻声说：",  # 动作前缀保留，只删「向他表白」
            ),
            (
                "长老拍了拍他的肩，叮嘱他路上小心，缓缓说道：",
                "“路上小心。”",
                "长老拍了拍他的肩，缓缓说道：",  # 「拍了拍他的肩」是画面动作，保留
            ),
        ],
    )
    def test_nested_spoiler_clause_removed(
        self, lead: str, line: str, expected: str
    ) -> None:
        """剧透子句被删掉，前面纯动作与末尾中性开口词保留。"""
        cleaned = _clean(_lead_then_line(lead, line))
        assert cleaned[0]["narration_text"] == expected

    def test_neutral_lead_without_spoiler_untouched(self) -> None:
        """中性引导句本身（没有剧透子句）必须原样保留。"""
        for lead in ("角色A哭着脸，大声说：", "角色B冷着脸，低声说：", "角色A说："):
            assert _strip_spoiler_paraphrase(lead, "“别走！”") == lead


# ---------------------------------------------------------------------------
# 四、高频新词表：v4.65 的冒号兜底必须同步吃到
# ---------------------------------------------------------------------------
class TestExpandedVerbTable:
    @pytest.mark.parametrize(
        "verb",
        [
            "请求",
            "要求",
            "催促",
            "叮嘱",
            "嘱咐",
            "拜托",
            "挽留",
            "劝说",
            "劝告",
            "指责",
            "责备",
            "斥责",
            "提醒",
            "表白",
            "告别",
            "保证",
            "发誓",
            "询问",
            "打听",
            "抗议",
            "提议",
            "建议",
        ],
    )
    def test_new_verb_in_shared_table(self, verb: str) -> None:
        """新增动词真的进了 v4.65/v4.68 共用的主词表。"""
        assert verb in _SPOILER_LEAD_VERBS

    @pytest.mark.parametrize(
        ("lead", "expected"),
        [
            ("角色A催促道：", "角色A说道："),
            ("角色B叮嘱他：", "角色B说道："),
            ("少年挽留道：", "少年说道："),
            ("她询问道：", "她说道："),
            ("男子保证道：", "男子说道："),
            ("女孩撒娇道：", "女孩撒娇道："),  # 不在词表 → 原样
        ],
    )
    def test_colon_lead_uses_expanded_table(
        self, lead: str, expected: str
    ) -> None:
        """v4.65 的清洗函数直接吃到新词表（新旧两条链路共用一份）。"""
        cleaned = sanitize_spoiler_dialogue_leads(
            _lead_then_line(lead, "“我明白了。”")
        )
        assert cleaned[0]["narration_text"] == expected


# ---------------------------------------------------------------------------
# 五、误伤防线：宁可漏，绝不误改纯叙事
# ---------------------------------------------------------------------------
class TestNoFalsePositives:
    @pytest.mark.parametrize(
        "narration",
        [
            # 否定 / 未果 / 未发生
            "他本想解释，却话到嘴边没说出口。",
            "男子解释了半天，也没人相信。",
            "少年张了张嘴，最终没有请求对方留下。",
            "女孩不敢表白，只是低着头。",
            "他不想挽留她，转身走了。",
            # 纯物理动作
            "他把门重重关上。",
            "她攥紧拳头，指节泛白。",
            "少年沿着墙根慢慢后退。",
            # 名词化的「总结动词」（被定语修饰，不是在讲述台词）
            "他拒绝了对方的提议。",
            "她的解释没能说服任何人。",
            "这个决定让所有人沉默。",
            # v4.44 / v4.65 纯叙事基线
            "她向他道了歉。",
            "少女站在病房门前，阳光照不暖她发冷的心。",
            "少年沉默了很久，终于承认了自己的失败。",
        ],
    )
    def test_plain_narration_untouched(self, narration: str) -> None:
        """纯叙事句一个字都不许改。"""
        cleaned = _clean(_lead_then_line(narration, "“我知道了。”"))
        assert cleaned[0]["narration_text"] == narration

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
    def test_v465_baseline_untouched(self, narration: str) -> None:
        """v4.65 单测里的 5 条纯叙事基线，v4.68 必须保持原样（硬约束）。"""
        cleaned = _clean(
            [
                _beat(narration, beat_id="b1"),
                _beat("“我知道了。”", beat_id="b2", speaker_role="角色A"),
            ]
        )
        assert cleaned[0]["narration_text"] == narration

    def test_no_follower_untouched(self) -> None:
        """没有「紧随其后的台词」时不做任何裁剪。"""
        beats = [_beat("角色A请求对方留下来。", beat_id="b1")]
        assert _clean(beats)[0]["narration_text"] == "角色A请求对方留下来。"

    def test_follower_is_narration_untouched(self) -> None:
        """后面跟的是旁白而不是台词时，不动。"""
        beats = [
            _beat("角色A请求对方留下来。", beat_id="b1"),
            _beat("空气安静了很久。", beat_id="b2"),
        ]
        assert _clean(beats)[0]["narration_text"] == "角色A请求对方留下来。"

    def test_follower_without_quotes_untouched(self) -> None:
        """下一条虽非旁白但没带中文双引号，不算台词，不动。"""
        beats = [
            _beat("角色A请求对方留下来。", beat_id="b1"),
            _beat("她转身离开。", beat_id="b2", speaker_role="角色A"),
        ]
        assert _clean(beats)[0]["narration_text"] == "角色A请求对方留下来。"

    def test_non_narrator_speaker_untouched(self) -> None:
        """角色自己说的话（哪怕含总结词）不归这条链路管。"""
        beats = _lead_then_line("角色A请求对方先离开。", "“能先离开吗？”")
        beats[0]["speaker_role"] = "角色B"
        assert _clean(beats)[0]["narration_text"] == "角色A请求对方先离开。"

    def test_empty_input(self) -> None:
        assert _clean([]) == []


# ---------------------------------------------------------------------------
# 六、字段契约：只改 narration_text
# ---------------------------------------------------------------------------
class TestFieldContractPreserved:
    def test_only_narration_text_changes(self) -> None:
        beats = _lead_then_line(
            "角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。",
            "“你可以……先离开这里吗……”",
            speaker_role="角色A",
            speaker_gender="female",
        )
        beats[0]["pause_after_ms"] = 60
        beats[0]["target_panel_ids"] = ["p_007", "p_008"]
        beats[0]["motion"] = "pan_left"
        cleaned = _clean(beats)
        assert cleaned[0]["narration_text"] == (
            "角色A已经窜到墙边抱着脑袋，背对着所有人。"
        )
        assert cleaned[0]["tts_text"] is None
        assert cleaned[0]["speaker_role"] == "narrator"
        assert cleaned[0]["speaker_gender"] == "unknown"
        assert cleaned[0]["pause_after_ms"] == 60
        assert cleaned[0]["target_panel_ids"] == ["p_007", "p_008"]
        assert cleaned[0]["motion"] == "pan_left"
        assert cleaned[0]["beat_id"] == "b1"

    def test_input_not_mutated_in_place(self) -> None:
        beats = _lead_then_line("角色A请求对方先离开。", "“能先离开吗？”")
        original = beats[0]["narration_text"]
        _clean(beats)
        assert beats[0]["narration_text"] == original

    def test_row_count_and_order_stable(self) -> None:
        beats = [
            _beat("角色A请求对方先离开。", beat_id="b1"),
            _beat("“能先离开吗？”", beat_id="b2", speaker_role="角色A"),
            _beat("空气安静了很久。", beat_id="b3"),
            _beat("角色B冷笑一声嘲讽对方不自量力，开口说道：", beat_id="b4"),
            _beat("“就凭你也配？”", beat_id="b5", speaker_role="角色B"),
        ]
        cleaned = _clean(beats)
        assert [b["beat_id"] for b in cleaned] == ["b1", "b2", "b3", "b4", "b5"]
        assert cleaned[0]["narration_text"] == "角色A开口道："
        assert cleaned[3]["narration_text"] == "角色B冷笑一声，开口说道："


# ---------------------------------------------------------------------------
# 七、链路协同：v4.65 先跑，v4.68 后跑，互不打架
# ---------------------------------------------------------------------------
class TestChainedWithV465Cleaner:
    def test_both_cleaners_compose(self) -> None:
        beats = _lead_then_line("角色A催促道：", "“快点。”")
        beats = sanitize_spoiler_dialogue_leads(beats)
        beats = sanitize_spoiler_dialogue_paraphrases(beats)
        assert beats[0]["narration_text"] == "角色A说道："

    def test_v468_is_idempotent(self) -> None:
        """裁剪结果再裁剪一次必须不变（幂等）。"""
        once = _strip_spoiler_paraphrase(
            "角色A窜到墙边抱着脑袋，背对着所有人请求对方先离开。",
            "“你可以先离开这里吗……”",
        )
        twice = _strip_spoiler_paraphrase(once, "“你可以先离开这里吗……”")
        assert once == twice == "角色A窜到墙边抱着脑袋，背对着所有人。"

    def test_v468_leaves_v465_output_alone(self) -> None:
        """v4.65 收敛出的中性引导不能被 v4.68 二次改动。"""
        beats = _lead_then_line("角色A说道：", "“我明白了。”")
        assert _clean(beats)[0]["narration_text"] == "角色A说道："

    def test_v468_leaves_telegraph_output_alone(self) -> None:
        """v4.66 的电报引导收口结果同样不动。"""
        from stages.s4_parts.s4_memory_sync import sanitize_telegraphic_leads

        beats = _lead_then_line("角色A开口问到：", "“你是谁？”")
        beats = sanitize_telegraphic_leads(beats)
        before = beats[0]["narration_text"]
        assert _clean(beats)[0]["narration_text"] == before


# ---------------------------------------------------------------------------
# 八、Stage 4 接线与门面导出
# ---------------------------------------------------------------------------
class TestPipelineWiringAndFacade:
    def test_main_flow_calls_both_cleaners(self) -> None:
        """主流程在 v4.65 之后、v4.66 之前接入 v4.68。"""
        source = Path(s4_scriptwriter.__file__).read_text(encoding="utf-8")
        leads_at = source.index("merged_beats = sanitize_spoiler_dialogue_leads(")
        para_at = source.index(
            "merged_beats = sanitize_spoiler_dialogue_paraphrases("
        )
        telegraph_at = source.index("merged_beats = sanitize_telegraphic_leads(")
        assert leads_at < para_at < telegraph_at

    def test_shortwrite_branch_calls_both_cleaners(self) -> None:
        """补写分支同样接入（两处调用）。"""
        source = Path(s4_scriptwriter.__file__).read_text(encoding="utf-8")
        assert source.count(
            "merged_beats = sanitize_spoiler_dialogue_paraphrases("
        ) >= 2

    def test_exported_from_facade(self) -> None:
        assert (
            s4_scriptwriter.sanitize_spoiler_dialogue_paraphrases
            is sanitize_spoiler_dialogue_paraphrases
        )

    def test_facade_call_is_live(self) -> None:
        beats = _lead_then_line("角色A请求对方先离开。", "“能先离开吗？”")
        assert (
            s4_scriptwriter.sanitize_spoiler_dialogue_paraphrases(beats)[0][
                "narration_text"
            ]
            == "角色A开口道："
        )


# ---------------------------------------------------------------------------
# 九、提示词契约
# ---------------------------------------------------------------------------
class TestPromptContracts:
    @pytest.mark.parametrize("filename", PARAPHRASE_PROMPTS)
    def test_prompt_forbids_sentence_style_paraphrase(self, filename: str) -> None:
        """三份提示词都要写明「换个句式转述同样算剧透」。"""
        text = _read_prompt(filename)
        assert "句号陈述句" in text or "句号先行转述" in text
        assert "绕" in text or "同样违规" in text or "同样禁止" in text

    @pytest.mark.parametrize("filename", PARAPHRASE_PROMPTS)
    def test_prompt_uses_generic_placeholders(self, filename: str) -> None:
        text = _read_prompt(filename)
        assert "角色A" in text and "角色B" in text

    @pytest.mark.parametrize("filename", PARAPHRASE_PROMPTS)
    def test_prompt_lists_new_intent_verbs(self, filename: str) -> None:
        text = _read_prompt(filename)
        for verb in ("请求", "催促", "叮嘱", "挽留", "询问", "保证"):
            assert verb in text, f"{filename} 未列出新词：{verb}"

    @pytest.mark.parametrize("filename", PARAPHRASE_PROMPTS)
    def test_prompt_has_no_own_show_names(self, filename: str) -> None:
        text = _read_prompt(filename)
        for banned in FORBIDDEN_OWN_SHOW_NAMES:
            assert banned not in text, f"{filename} 出现单部作品专有名：{banned}"

    @pytest.mark.parametrize("filename", PARAPHRASE_PROMPTS)
    def test_prompt_keeps_v465_contract(self, filename: str) -> None:
        """v4.65 的既有契约不能因为 v4.68 的插入被删。"""
        text = _read_prompt(filename)
        assert "中性开口词" in text
        assert "道歉道" in text
        assert "反驳" in text

    def test_narrate_prompt_has_same_panel_rule(self) -> None:
        """同格画面硬规则写在 ``script_narrate.md``。"""
        text = _read_prompt("script_narrate.md")
        assert "target_panel_ids" in text
        assert "同一格" in text or "同格" in text

    @pytest.mark.parametrize(
        "filename", ["story_draft.md", "script_story_draft.md", "script_narrate.md"]
    )
    def test_calibrate_prompt_still_untouched(self, filename: str) -> None:
        """``calibrate.md`` 不被本补丁改动：Stage 4B 仍只读 narration_text。"""
        text = _read_prompt("calibrate.md")
        assert "narration_text" in text
        assert "换个句式" not in text
