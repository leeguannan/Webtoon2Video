"""PATCH v4.78：人称代词专项补丁的回归锁。

现象（用户 2026-12-14 反馈）：S5 之后的成片、标题、介绍、总结里满地是「他 / 她」，
观众根本不知道说的是谁——同一段里两个男人时，「他说完就走了」等于没讲。

本补丁在四层同时收口，这里逐层锁住：

1. **判断层** ``core/pronoun_guard``：只动引号外的裸代词；「其他 / 他人」不是代词；
   `他` 按男性候选、`她` 按女性候选收窄，**唯一**才替换；`他们 / 她们` 一律不换。
2. **S4 收口** ``stages/s4_parts/s4_pronoun_names``：旁白 / `hook_title` /
   `episode_digest.summary` 一起清理，候选来自本格 `characters`、对白说话人、
   `characters_present`；没解决的写进 ``04_script/pronoun_report.json``。
3. **发布文案**：硬约束从「不写角色真名」翻转为「必须点名、禁止裸代词」，
   生成后按本话角色做一次同样的收敛。
4. **Prompt**：五个模板都写上「人物一律点名」。

全部离线：假 LLM 客户端，不触网、不依赖 ffmpeg。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.pronoun_guard import find_bare_pronouns, sanitize_text
from core.publish_copy import episode_character_names, generate_publish_copy
from core.schemas import NarrationScript, VisionWindowOutput, save_model
from stages.s4_parts.s4_pronoun_names import sanitize_script_pronouns

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"

GENDERS = {"白昌宇": "male", "李泰琳": "female", "泰琳奶奶": "female"}


# --------------------------------------------------------------------------
# 1. 判断层
# --------------------------------------------------------------------------
def test_protects_quoted_dialogue() -> None:
    """引号里是角色原话：介词宾语「跟他说」必须原样保留。"""
    text = "“跟他说我们到了。”他把手机揣回兜里。"
    new_text, report = sanitize_text(text, candidates=["白昌宇"], genders=GENDERS)
    assert "“跟他说我们到了。”" in new_text
    assert new_text.endswith("白昌宇把手机揣回兜里。")
    assert report.replaced == [("他", "白昌宇")]


def test_ignores_other_words_with_ta() -> None:
    """「其他 / 他人 / 他乡」里的「他」不是人称代词。"""
    text = "其他人都走了，他人不错，他乡遇故知。"
    new_text, report = sanitize_text(text, candidates=["白昌宇"], genders=GENDERS)
    assert new_text == text
    assert report.replaced == []


def test_resolves_by_gender() -> None:
    text = "她把伞递给他。"
    new_text, report = sanitize_text(
        text, candidates=["白昌宇", "李泰琳"], genders=GENDERS
    )
    assert new_text == "李泰琳把伞递给白昌宇。"
    assert len(report.replaced) == 2


def test_ambiguous_stays_untouched_and_warns() -> None:
    """两个男性候选时绝不猜：原样保留 + 记告警。"""
    text = "他推开门。"
    new_text, report = sanitize_text(
        text,
        candidates=["白昌宇", "金发短发男子"],
        genders={"白昌宇": "male", "金发短发男子": "male"},
    )
    assert new_text == text
    assert report.unresolved == ["他"]


def test_plural_pronouns_never_auto_replaced() -> None:
    text = "他们在走廊里站了很久。"
    new_text, report = sanitize_text(
        text, candidates=["白昌宇", "李泰琳"], genders=GENDERS
    )
    assert new_text == text
    assert "他们" in report.unresolved


def test_find_bare_pronouns_skips_quotes_and_other_words() -> None:
    text = "“他走了。”他留下其他人。"
    assert find_bare_pronouns(text) == ["他"]


def test_single_candidate_without_gender_resolves() -> None:
    text = "他回头看了一眼。"
    new_text, _ = sanitize_text(text, candidates=["白昌宇"], genders=None)
    assert new_text == "白昌宇回头看了一眼。"


# --------------------------------------------------------------------------
# 2. S4 收口
# --------------------------------------------------------------------------
def _vision() -> VisionWindowOutput:
    return VisionWindowOutput.model_validate(
        {
            "panels": [
                {
                    "panel_id": "p_001",
                    "scene_summary": "白昌宇站在走廊尽头。",
                    "characters": ["白昌宇"],
                    "dialogues": [],
                },
                {
                    "panel_id": "p_002",
                    "scene_summary": "李泰琳推门进来。",
                    "characters": ["李泰琳"],
                    "dialogues": [
                        {
                            "speaker_guess": "李泰琳",
                            "text": "你还没走？",
                        }
                    ],
                },
            ]
        }
    )


def _profile(name: str, gender: str) -> dict:
    """最小的合法 CharacterProfile（角色档案必填字段较多）。"""
    return {
        "name": name,
        "gender": gender,
        "visual_traits": "黑色短发",
        "current_status": "在场",
        "first_seen_ep": 1,
        "last_seen_ep": 1,
    }


def _script(**overrides) -> NarrationScript:
    payload = {
        "episode_id": "wt_v478_ep_001",
        "hook_title": "他藏在走廊尽头",
        "beats": [
            {
                "beat_id": "b1",
                "narration_text": "他把手机揣回兜里。",
                "target_panel_ids": ["p_001"],
                "speaker_role": "narrator",
            },
            {
                "beat_id": "b2",
                "narration_text": "“你还没走？”李泰琳推门进来。",
                "target_panel_ids": ["p_002"],
                "speaker_role": "narrator",
            },
        ],
        "episode_digest": {
            "episode_no": 1,
            "one_line_hook": "他回来了",
            "summary": "他站在走廊尽头，她推门进来。",
            "keywords": ["对峙"],
            "characters_present": ["白昌宇", "李泰琳"],
        },
        "character_updates": [
            {
                "name": "白昌宇",
                "gender": "male",
                "visual_traits": "黑色短发，褐色眼瞳",
                "current_status": "在走廊",
                "first_seen_ep": 1,
                "last_seen_ep": 1,
            },
            {
                "name": "李泰琳",
                "gender": "female",
                "visual_traits": "黑色长直发",
                "current_status": "推门进来",
                "first_seen_ep": 1,
                "last_seen_ep": 1,
            },
        ],
    }
    payload.update(overrides)
    return NarrationScript.model_validate(payload)


def test_s4_sanitizes_narration_title_and_digest() -> None:
    script = _script()
    issues = sanitize_script_pronouns(script, vision=_vision())
    assert script.beats[0].narration_text == "白昌宇把手机揣回兜里。"
    # 引号里的台词不动。
    assert script.beats[1].narration_text == "“你还没走？”李泰琳推门进来。"
    assert script.hook_title == "白昌宇藏在走廊尽头"
    assert script.episode_digest.summary == "白昌宇站在走廊尽头，李泰琳推门进来。"
    assert script.episode_digest.one_line_hook == "白昌宇回来了"
    assert all(not item["unresolved"] for item in issues)


def test_s4_leaves_ambiguous_beats_and_reports() -> None:
    """同一格里两个同性角色：一句「他」没法唯一确定，必须原样保留并告警。"""
    vision = VisionWindowOutput.model_validate(
        {
            "panels": [
                {
                    "panel_id": "p_001",
                    "scene_summary": "两个男人对峙。",
                    "characters": ["白昌宇", "金发短发男子"],
                    "dialogues": [],
                }
            ]
        }
    )
    script = _script(
        beats=[
            {
                "beat_id": "b1",
                "narration_text": "他推开门。",
                "target_panel_ids": ["p_001"],
                "speaker_role": "narrator",
            }
        ],
        hook_title="门口",
        episode_digest={
            "episode_no": 1,
            "one_line_hook": "",
            "summary": "",
            "keywords": [],
            "characters_present": ["白昌宇", "金发短发男子"],
        },
        character_updates=[
            _profile("白昌宇", "male"),
            _profile("金发短发男子", "male"),
        ],
    )
    issues = sanitize_script_pronouns(script, vision=vision)
    assert script.beats[0].narration_text == "他推开门。"
    assert issues and issues[0]["unresolved"] == ["他"]


def test_s4_uses_speaker_role_as_candidate() -> None:
    """对白 beat 的说话人就是最可靠的消歧依据。"""
    script = _script(
        beats=[
            {
                "beat_id": "b1",
                "narration_text": "她压低声音说完了这句话。",
                "target_panel_ids": ["p_002"],
                "speaker_role": "李泰琳",
            }
        ],
        hook_title="门口",
        episode_digest={
            "episode_no": 1,
            "one_line_hook": "",
            "summary": "",
            "keywords": [],
            "characters_present": ["李泰琳"],
        },
    )
    sanitize_script_pronouns(script, vision=None)
    assert script.beats[0].narration_text == "李泰琳压低声音说完了这句话。"


def test_pronoun_report_written_to_script_dir(tmp_path: Path) -> None:
    """没解决的代词要落盘成人工待办清单。"""
    from stages.s4_scriptwriter import (
        PRONOUN_REPORT_FILENAME,
        _write_pronoun_report,
        script_dir_for,
    )

    series_dir = tmp_path / "series"
    _write_pronoun_report(
        series_dir,
        1,
        [
            {
                "field": "beat:b1",
                "before": "他推开门。",
                "after": "他推开门。",
                "replaced": [],
                "unresolved": ["他"],
            }
        ],
    )
    path = script_dir_for(series_dir, 1) / PRONOUN_REPORT_FILENAME
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["unresolved_count"] == 1
    assert data["issues"][0]["field"] == "beat:b1"


# --------------------------------------------------------------------------
# 3. 发布文案
# --------------------------------------------------------------------------
class _FakeLLM:
    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls = 0

    async def chat(self, messages, *, model, temperature=None, max_tokens=None, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            content=self.payload,
            text=self.payload,
            model=model,
            finish_reason="stop",
        )


def test_publish_prompt_now_requires_names() -> None:
    text = (PROMPTS_DIR / "publish_copy.md").read_text(encoding="utf-8")
    assert "人物一律点名，禁止裸代词" in text
    assert "角色真名" in text
    # 旧口径必须消失：不能再教模型用「他 / 她 / 那个男人」糊过去。
    assert "确有必要时用「他 / 她 / 主角 / 那个男人" not in text
    assert "不要出现具体作品名 / 角色真名" not in text


def test_generate_publish_copy_names_characters(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "title": "她被赶出病房的那个晚上",
            "summary": "她被赶出病房，他站在门后没有出声。悬念留到了最后。",
            "tags": ["漫画解说", "情感冲突", "病房", "悬念"],
        },
        ensure_ascii=False,
    )
    copy = asyncio.run(
        generate_publish_copy(
            _FakeLLM(payload),
            model="qwen-plus",
            series_title="测试作品",
            episode_no=1,
            series_context="",
            episode_script="（剧本）",
            character_names=["恩彗", "道振"],
            character_genders={"恩彗": "female", "道振": "male"},
        )
    )
    assert copy.title == "恩彗被赶出病房的那个晚上"
    assert copy.summary.startswith("恩彗被赶出病房，道振站在门后没有出声。")
    # 标签不受影响。
    assert len(copy.tags) >= 4


def test_generate_publish_copy_without_names_keeps_text() -> None:
    payload = json.dumps(
        {"title": "她走了", "summary": "他愣在原地。", "tags": ["漫画解说"]},
        ensure_ascii=False,
    )
    copy = asyncio.run(
        generate_publish_copy(
            _FakeLLM(payload),
            model="qwen-plus",
            series_title="测试作品",
            episode_no=1,
            series_context="",
            episode_script="（剧本）",
        )
    )
    assert copy.title == "她走了"
    assert len(copy.tags) >= 4


def test_episode_character_names_reads_script(tmp_path: Path) -> None:
    episode_dir = tmp_path / "ep"
    script_dir = episode_dir / "04_script"
    script_dir.mkdir(parents=True)
    save_model(
        _script(
            beats=[
                {
                    "beat_id": "b1",
                    "narration_text": "白昌宇站在门口。",
                    "target_panel_ids": ["p_001"],
                    "speaker_role": "narrator",
                }
            ]
        ),
        script_dir / "script.json",
    )
    names, genders = episode_character_names(episode_dir)
    assert names == ["白昌宇", "李泰琳"]
    assert genders == {"白昌宇": "male", "李泰琳": "female"}


def test_episode_character_names_without_script(tmp_path: Path) -> None:
    assert episode_character_names(tmp_path) == ([], {})


# --------------------------------------------------------------------------
# 4. Prompt 契约
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "filename",
    [
        "story_draft.md",
        "script_story_draft.md",
        "script_narrate.md",
        "script_overview.md",
        "memory_induce.md",
        "publish_copy.md",
    ],
)
def test_prompts_forbid_bare_pronouns(filename: str) -> None:
    text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
    assert "他" in text  # 规则里必然要列出被禁的代词
    assert "禁止" in text
    assert "角色名" in text or "真名" in text


def test_story_draft_keeps_colloquial_rules() -> None:
    """v4.66 的口语铁律不能被这次改写挤掉。"""
    text = (PROMPTS_DIR / "story_draft.md").read_text(encoding="utf-8")
    assert "黄昏巷弄" in text
    assert "口语" in text


# --------------------------------------------------------------------------
# 5. 实测踩出来的两条硬规则（真实老剧本 wt_3924/ep_003 探针）
# --------------------------------------------------------------------------
def test_same_clause_name_is_never_the_pronoun() -> None:
    """「他冲到金部长面前」里的「他」不可能是金部长 —— 同小句已点名的人不进候选。"""
    text = "他冲到金部长面前："
    new_text, report = sanitize_text(
        text,
        candidates=["金部长"],
        genders={"金部长": "male"},
    )
    assert new_text == text
    assert report.replaced == []
    assert report.unresolved == ["他"]


def test_same_clause_exclusion_keeps_other_clause_candidate() -> None:
    """跨分句仍然可以换：分句里没点名时，前一分句的人是合法候选。"""
    text = "李泰琳推门进来，她把伞收好。"
    new_text, report = sanitize_text(
        text, candidates=["李泰琳"], genders={"李泰琳": "female"}
    )
    assert new_text == "李泰琳推门进来，李泰琳把伞收好。"
    assert report.replaced == [("她", "李泰琳")]


def test_neutral_pronoun_warns_without_replacing() -> None:
    """「对方」是关系词：换成名字实测会错（「吴旼彻…已经被对方销毁」→ 朴正浩）。"""
    text = "朴正浩家里，吴旼彻手机上的聊天室已经被对方销毁。"
    new_text, report = sanitize_text(
        text,
        candidates=["朴正浩"],
        genders={"朴正浩": "male"},
    )
    assert new_text == text
    assert report.replaced == []
    assert "对方" in report.unresolved


def test_descriptive_alias_blocks_but_is_never_written() -> None:
    """描写型称呼只挡不换：它在场就算歧义，但绝不会被写进正文。"""
    narrow = sanitize_text(
        "他推开门。",
        candidates=["金发短发男子"],
        genders={"金发短发男子": "male"},
        replaceable=lambda name: False,
    )
    assert narrow[0] == "他推开门。"
    assert narrow[1].unresolved == ["他"]

    # 同一句里另有一个真名：描写型称呼在场 → 两个男性 → 依然不猜。
    both = sanitize_text(
        "他推开门。",
        candidates=["白昌宇", "金发短发男子"],
        genders={"白昌宇": "male", "金发短发男子": "male"},
        replaceable=lambda name: name == "白昌宇",
    )
    assert both[0] == "他推开门。"
    assert both[1].unresolved == ["他"]


def test_s4_descriptive_alias_is_blocker_not_candidate() -> None:
    """S4 层：分镜里「白昌宇 + 金发短发男子」并存时不许收敛成白昌宇。"""
    vision = VisionWindowOutput.model_validate(
        {
            "panels": [
                {
                    "panel_id": "p_001",
                    "scene_summary": "两个男人对峙。",
                    "characters": ["白昌宇", "金发短发男子"],
                    "dialogues": [],
                }
            ]
        }
    )
    script = _script(
        beats=[
            {
                "beat_id": "b1",
                "narration_text": "他推开门。",
                "target_panel_ids": ["p_001"],
                "speaker_role": "narrator",
            }
        ],
        hook_title="门口",
        episode_digest={
            "episode_no": 1,
            "one_line_hook": "",
            "summary": "",
            "keywords": [],
            "characters_present": ["白昌宇", "金发短发男子"],
        },
        character_updates=[
            _profile("白昌宇", "male"),
            _profile("金发短发男子", "male"),
        ],
    )
    issues = sanitize_script_pronouns(script, vision=vision)
    assert script.beats[0].narration_text == "他推开门。"
    assert issues and issues[0]["unresolved"] == ["他"]


def test_publish_copy_never_writes_descriptive_alias() -> None:
    """发布文案里也不能把「金发短发男子」当名字写进标题。"""
    payload = json.dumps(
        {
            "title": "他被赶出病房的那个晚上",
            "summary": "他愣在原地。",
            "tags": ["漫画解说", "情感冲突", "病房", "悬念"],
        },
        ensure_ascii=False,
    )
    copy = asyncio.run(
        generate_publish_copy(
            _FakeLLM(payload),
            model="qwen-plus",
            series_title="测试作品",
            episode_no=1,
            series_context="",
            episode_script="（剧本）",
            character_names=["金发短发男子"],
            character_genders={"金发短发男子": "male"},
        )
    )
    assert copy.title == "他被赶出病房的那个晚上"
    assert copy.summary == "他愣在原地。"


def test_publish_copy_descriptive_alias_blocks_naming() -> None:
    """描写型称呼在场时算歧义：真名也不许拿来猜。"""
    payload = json.dumps(
        {
            "title": "他被赶出病房的那个晚上",
            "summary": "她站在门外。",
            "tags": ["漫画解说", "情感冲突", "病房", "悬念"],
        },
        ensure_ascii=False,
    )
    copy = asyncio.run(
        generate_publish_copy(
            _FakeLLM(payload),
            model="qwen-plus",
            series_title="测试作品",
            episode_no=1,
            series_context="",
            episode_script="（剧本）",
            character_names=["恩彗", "金发短发男子"],
            character_genders={"恩彗": "female", "金发短发男子": "male"},
        )
    )
    # 她 → 恩彗（唯一女性）；他 → 男性有恩彗以外的人在场，不许猜。
    assert copy.summary == "恩彗站在门外。"
    assert copy.title == "他被赶出病房的那个晚上"
