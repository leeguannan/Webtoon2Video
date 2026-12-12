"""PATCH v4.73：正文预算纳入必保台词字数 + 分幕篇幅分配 + 补写对白还原口径。

背景（ep_018 实测）：第 1 幕 103 句必保原话合计 1755 字，而旧公式只按
「3 幕 / 84 格」给出 ``840~1848 字`` 的正文预算，4A 故事反写只能把台词
合并成转述或整句删掉；4B 又有「绝不改写正文」铁律，于是多轮补写零进展，
最终 83 条台词未念到。

本补丁三件事一起修：
1. ``compute_story_word_budget`` 把必保台词字数按 1.15 / 1.6 倍水位纳入；
2. 逐幕分配正文篇幅（``compute_scene_story_word_budgets``），写进 4A 分幕约束；
3. 4A 提示词加「必保原话必须逐字落进正文」，4B 补写反馈明确「对白还原不算改写」。
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND / "src") not in sys.path:
    sys.path.insert(0, str(BACKEND / "src"))

from stages import s4_scriptwriter  # noqa: E402
from stages.s4_parts.s4_storyboard_scope import (  # noqa: E402
    _storyboard_constraints_block,
)
from core.schemas import StoryboardScene  # noqa: E402

PROMPT_DIR = BACKEND / "prompts"


def _scene(scene_id: str, quotes: list[str], panels: list[str] | None = None) -> StoryboardScene:
    return StoryboardScene(
        scene_id=scene_id,
        scene_index=int(scene_id.split("_")[-1]),
        title=f"第 {int(scene_id.split('_')[-1])} 幕 · 医院",
        panel_ids=panels or ["p_001", "p_002"],
        locked_quotes=list(quotes),
    )


# ---------------------------------------------------------------------------
# 1) 正文预算纳入台词字数
# ---------------------------------------------------------------------------


def test_budget_counts_locked_quote_chars() -> None:
    """ep_018 真实参数：1799 字台词 → 预算抬到 2069~2878 字。"""
    assert s4_scriptwriter.compute_story_word_budget(3, 84, 1799) == (2069, 2878)


def test_budget_without_quotes_keeps_legacy_values() -> None:
    """不传台词字数时必须与 v4.72 公式逐字一致。"""
    assert s4_scriptwriter.compute_story_word_budget(1, 3) == (600, 1000)
    assert s4_scriptwriter.compute_story_word_budget(5, 15) == (650, 1050)
    assert s4_scriptwriter.compute_story_word_budget(8, 75) == (1040, 1680)
    assert s4_scriptwriter.compute_story_word_budget(3, 84) == (840, 1848)


def test_budget_never_shorter_than_quotes() -> None:
    """台词极端多时预算以台词为准，不允许出现「上限比台词还短」。"""
    low, high = s4_scriptwriter.compute_story_word_budget(3, 84, 10000)
    assert low == high == 11500
    assert high >= round(10000 * 1.15)


def test_budget_caps_runaway_narration() -> None:
    """常规台词密集话仍受 6000 字封顶，避免单话无限膨胀。"""
    low, high = s4_scriptwriter.compute_story_word_budget(3, 84, 3000)
    assert (low, high) == (3450, 4800)
    assert high <= 6000


# ---------------------------------------------------------------------------
# 2) 逐幕篇幅分配
# ---------------------------------------------------------------------------


def test_scene_budgets_follow_quote_density() -> None:
    """台词多的幕拿到更长篇幅，台词少的幕保底也能写一小段。"""
    scenes = [
        _scene("sc_001", ["一二三四五六七八九十" * 10]),  # 100 字 + 60 基数
        _scene("sc_002", ["短"]),  # 1 字 + 60 基数
    ]
    budgets = s4_scriptwriter.compute_scene_story_word_budgets(scenes, (2000, 3000))
    assert len(budgets) == 2
    (low_big, high_big), (low_small, high_small) = budgets
    assert low_big > low_small and high_big > high_small
    assert low_big >= 120 and low_small >= 120
    assert high_big > low_big and high_small > low_small


def test_scene_budgets_empty_scenes() -> None:
    assert s4_scriptwriter.compute_scene_story_word_budgets([], (600, 1000)) == []


def test_storyboard_constraints_carry_scene_word_budgets() -> None:
    scenes = [_scene("sc_001", ["你为什么不回家"]), _scene("sc_002", [])]
    block = _storyboard_constraints_block(
        scenes, None, scene_word_budgets=[(600, 900), (200, 400)]
    )
    assert "本章篇幅：约 600~900 字" in block
    assert "本章篇幅：约 200~400 字" in block
    assert "不要把台词合并成转述" in block


def test_storyboard_constraints_unchanged_without_budgets() -> None:
    """不传篇幅预算时，输出与旧版本逐字一致（不出现「本章篇幅」）。"""
    block = _storyboard_constraints_block([_scene("sc_001", ["甲"])], None)
    assert "本章篇幅" not in block
    assert "必保原话：甲" in block


# ---------------------------------------------------------------------------
# 3) 提示词与补写口径
# ---------------------------------------------------------------------------


def test_story_draft_prompt_forbids_quote_merge_and_omission() -> None:
    text = (PROMPT_DIR / "story_draft.md").read_text(encoding="utf-8")
    assert "铁律三点五" in text
    assert "必保原话必须逐字落进正文" in text
    assert "严禁合并" in text
    assert "严禁省略" in text
    assert "漏台词是不允许的" in text


def test_repair_feedback_declares_dialogue_restoration() -> None:
    """补写反馈必须声明「对白还原不算改写」，否则模型会继续守铁律空转。"""
    source = (BACKEND / "src/stages/s4_scriptwriter.py").read_text(encoding="utf-8")
    assert "属于**对白还原**，不算改写故事" in source
    assert "这是本稿唯一允许超出" in source
    assert "不得合并成转述" in source
