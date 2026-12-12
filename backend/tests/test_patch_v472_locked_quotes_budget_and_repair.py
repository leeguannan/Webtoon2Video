"""Patch v4.72：S4 必保台词预算 / 长幕子分段 / 缺失检出 / 多轮补写回归测试。

覆盖规格里的四组断言：

1. :func:`stages.s4_scriptwriter.allocate_scene_beat_budgets` 按「幕内分镜密度 +
   必保台词数」分配条数，大幕不再被均分成 12~30 条；
2. :func:`stages.s4_scriptwriter.split_scene_for_4b` 长幕切子段后，每段只拿属于
   自己分镜的必保台词，归属不到单格的托底进最后一个子段、绝不丢弃；
3. :func:`stages.s4_scriptwriter.find_missing_locked_quotes` 对 20 字以上长句
   不再因「前 6 字撞车」假通过；
4. 端到端：首轮只补出一部分 → 复检触发第 2 轮 → 全部补齐；补不齐时日志曝光。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
import respx

from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    EpisodeStoryboard,
    PanelVisionInfo,
    PlotThread,
    StoryBibleV2,
    StoryboardScene,
    VisionWindowOutput,
    load_model,
    save_model,
)
from providers.llm_bailian import BailianClient
from stages import s3b_scenes, s4_scriptwriter

CHAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"

_PANEL_RE = re.compile(r"^- (p_\d{3})：", re.MULTILINE)


async def _no_sleep(_seconds: float) -> None:
    return None


# ---------------------------------------------------------------------------
# 构造装置
# ---------------------------------------------------------------------------
def _scene(
    scene_id: str,
    scene_index: int,
    panel_ids: list[str],
    locked_quotes: list[str] | None = None,
    *,
    title: str = "",
) -> StoryboardScene:
    return StoryboardScene(
        scene_id=scene_id,
        scene_index=scene_index,
        title=title or f"第 {scene_index} 幕",
        panel_ids=panel_ids,
        locked_quotes=list(locked_quotes or []),
        enabled=True,
        must_cover=True,
    )


def _panel(panel_id: str, *, dialogue: str = "一句台词。") -> dict:
    return {
        "panel_id": panel_id,
        "scene_summary": f"{panel_id} 的画面。",
        "dialogues": (
            [{"speaker_guess": "小白", "text": dialogue, "emotion": "tense"}]
            if dialogue
            else []
        ),
        "sfx_list": [],
        "is_transition_blank": False,
        "is_pure_text_card": False,
        "non_story_type": "none",
    }


def _panel_map(panels: list[dict]) -> dict[str, PanelVisionInfo]:
    vision = VisionWindowOutput.model_validate({"panels": panels})
    return {panel.panel_id: panel for panel in vision.panels}


def _parse_budget(text: str) -> tuple[int, int]:
    numbers = [int(value) for value in re.findall(r"\d+", text)]
    assert len(numbers) >= 2, text
    return numbers[0], numbers[1]


# ---------------------------------------------------------------------------
# 断言 1：按幕体量分配预算
# ---------------------------------------------------------------------------
def test_allocate_scene_beat_budgets_scales_by_scene_size() -> None:
    big_panels = [f"p_{index:03d}" for index in range(1, 68)]
    big_quotes = [f"这是第 {index} 句必保台词，长度够长。" for index in range(103)]
    scenes = [
        _scene("sc_001", 1, big_panels, big_quotes, title="道振病房"),
        _scene("sc_002", 2, ["p_101", "p_102", "p_103", "p_104", "p_105", "p_106"], [
            "第一句小幕台词。",
            "第二句小幕台词。",
            "第三句小幕台词。",
            "第四句小幕台词。",
        ], title="恩彗病房"),
        _scene(
            "sc_003",
            3,
            [f"p_{index:03d}" for index in range(201, 210)],
            ["走廊里的一句话。", "走廊里的第二句。", "走廊里的第三句。", "走廊里的第四句。"],
            title="门外走廊",
        ),
    ]
    windows = [list(scene.panel_ids) for scene in scenes]

    budgets = s4_scriptwriter.allocate_scene_beat_budgets(scenes, windows)

    assert len(budgets) == 3
    big_low, big_high = _parse_budget(budgets[0])
    # 旧实现把 35~88 均分成 3 份 ≈ 11~30 条；新实现下限必须抬到台词条数。
    assert big_low >= 103, budgets[0]
    assert big_high >= big_low
    # 小幕：6 格 + 4 句 → 4~9 条左右，不再被大幕稀释。
    small_low, small_high = _parse_budget(budgets[1])
    assert 4 <= small_low <= 9, budgets[1]
    assert small_high >= small_low
    # 没有台词的小幕也要有基础密度预算（3 条起）。
    assert _parse_budget(budgets[2])[0] >= 3


def test_allocate_scene_beat_budgets_small_scene_without_quotes() -> None:
    scene = _scene("sc_009", 1, ["p_001", "p_002", "p_003", "p_004"])
    low, high = _parse_budget(
        s4_scriptwriter.allocate_scene_beat_budgets([scene], [scene.panel_ids])[0]
    )
    assert low == 3  # max(3, round(4 * 0.55)) = 3
    assert high >= low + 3


def test_compute_story_word_budget_keeps_legacy_values_and_raises_dense_episode() -> None:
    assert s4_scriptwriter.compute_story_word_budget(1, 3) == (600, 1000)
    assert s4_scriptwriter.compute_story_word_budget(5, 15) == (650, 1050)
    assert s4_scriptwriter.compute_story_word_budget(8, 75) == (1040, 1680)
    # 3 幕 84 格：旧公式只给 600~1000 字，新公式必须明显抬高。
    dense_low, dense_high = s4_scriptwriter.compute_story_word_budget(3, 84)
    assert dense_low == 840
    assert dense_high == 1848


def test_hard_contracts_unchanged() -> None:
    assert s4_scriptwriter.CHAPTER_MAX_PANELS == 120
    assert s4_scriptwriter._split_budget("5~11 条", 2) == ["2~6 条", "2~6 条"]
    assert s4_scriptwriter.compute_episode_beat_budget(1, 1) == (35, 55)
    assert s4_scriptwriter.compute_episode_beat_budget(0, 0) == (35, 55)


# ---------------------------------------------------------------------------
# 断言 2：长幕子分段只带自己的必保台词
# ---------------------------------------------------------------------------
def test_split_scene_for_4b_assigns_quotes_to_own_segment() -> None:
    panels = [_panel(f"p_{index:03d}", dialogue=f"第 {index} 格的对白。") for index in range(1, 41)]
    panel_map = _panel_map(panels)
    quotes = [
        "第 5 格的对白。",
        "第 22 格的对白。",
        "第 40 格的对白。",
        "人工手录的一句台词，任何单格都没有。",
    ]
    scene = _scene("sc_001", 1, [p["panel_id"] for p in panels], quotes)

    segments = s4_scriptwriter.split_scene_for_4b(
        scene, list(scene.panel_ids), panel_map
    )

    assert len(segments) == 3, [len(window) for window, _quotes in segments]
    assert all(len(window) <= 20 for window, _quotes in segments)
    # 每段只拿「出现它的那一格」所在子段的台词。
    assert segments[0][1] == ["第 5 格的对白。"]
    assert segments[1][1] == ["第 22 格的对白。"]
    # 归属不到单格的台词托底进最后一段，绝不静默丢弃。
    assert segments[2][1] == ["第 40 格的对白。", "人工手录的一句台词，任何单格都没有。"]
    flattened = [quote for _window, seg_quotes in segments for quote in seg_quotes]
    assert sorted(flattened) == sorted(quotes)


def test_split_scene_for_4b_keeps_short_scene_intact() -> None:
    panels = [_panel(f"p_{index:03d}") for index in range(1, 13)]
    panel_map = _panel_map(panels)
    scene = _scene("sc_001", 1, [p["panel_id"] for p in panels], ["一句必保台词。"])

    segments = s4_scriptwriter.split_scene_for_4b(
        scene, list(scene.panel_ids), panel_map
    )

    assert segments == [(list(scene.panel_ids), ["一句必保台词。"])]


# ---------------------------------------------------------------------------
# 断言 3：长句不再被前 6 字撞车蒙混
# ---------------------------------------------------------------------------
def test_find_missing_locked_quotes_rejects_prefix_only_hit() -> None:
    long_quote = "我在看片被你抓到的时候，你那厌恶的脸就像看到虫一样，"
    scene = _scene("sc_001", 1, ["p_001", "p_002", "p_003"], [long_quote])

    prefix_only = [
        {
            "narration_text": "我在看片被你抓到的时候，他愣在原地没说话。",
            "tts_text": "我在看片被你抓到的时候，他愣在原地没说话。",
            "target_panel_ids": ["p_001"],
        },
        {
            "narration_text": "走廊里静得只剩呼吸声，谁也没先开口。",
            "tts_text": "走廊里静得只剩呼吸声，谁也没先开口。",
            "target_panel_ids": ["p_002"],
        },
    ]
    # 旧实现只看前 6 字（「我在看片被你」）就会判通过。
    assert s4_scriptwriter.find_missing_locked_quotes(prefix_only, scene) == [long_quote]

    with_tail = json.loads(json.dumps(prefix_only))
    with_tail[1]["narration_text"] = (
        "走廊里静得只剩呼吸声，你那厌恶的脸就像看到虫一样，谁也没先开口。"
    )
    with_tail[1]["tts_text"] = with_tail[1]["narration_text"]
    assert s4_scriptwriter.find_missing_locked_quotes(with_tail, scene) == []


def test_find_missing_locked_quotes_requires_full_text_for_short_quote() -> None:
    scene = _scene("sc_001", 1, ["p_001", "p_002", "p_003"], ["早知道就别倒油了"])
    beats = [
        {
            "narration_text": "早知道就别倒油了，他终于开口。",
            "tts_text": "早知道就别倒油了，他终于开口。",
            "target_panel_ids": ["p_001"],
        },
        {
            "narration_text": "窗外天色沉下来，屋里没人接话。",
            "tts_text": "窗外天色沉下来，屋里没人接话。",
            "target_panel_ids": ["p_002"],
        },
    ]
    assert s4_scriptwriter.find_missing_locked_quotes(beats, scene) == []

    beats[0]["narration_text"] = "早知道就别，他终于开口。"
    beats[0]["tts_text"] = beats[0]["narration_text"]
    assert s4_scriptwriter.find_missing_locked_quotes(beats, scene) == [
        "早知道就别倒油了"
    ]


def test_validate_storyboard_coverage_catches_prefix_only_long_quote() -> None:
    """覆盖校验本身也要认出「只念了前半句」的漏词。"""
    long_quote = "我在看片被你抓到的时候，你那厌恶的脸就像看到虫一样，"
    scenes = [_scene("sc_001", 1, ["p_001", "p_002", "p_003"], [long_quote])]
    beats = [
        {
            "narration_text": "我在看片被你抓到的时候，他愣在原地没说话。",
            "tts_text": "我在看片被你抓到的时候，他愣在原地没说话。",
            "target_panel_ids": ["p_001"],
        },
        {
            "narration_text": "走廊里静得只剩呼吸声，谁也没先开口。",
            "tts_text": "走廊里静得只剩呼吸声，谁也没先开口。",
            "target_panel_ids": ["p_002"],
        },
    ]
    assert [scene.scene_id for scene in s4_scriptwriter.validate_storyboard_coverage(beats, scenes)] == [
        "sc_001"
    ]


# ---------------------------------------------------------------------------
# 断言 4：端到端多轮补写
# ---------------------------------------------------------------------------
def _response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "qwen-plus",
            "choices": [
                {
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        },
    )


def _overview_payload() -> str:
    return json.dumps(
        {
            "hook_title": "雨夜来客",
            "episode_digest": {
                "one_line_hook": "一句话钩子",
                "summary": "整话通读后得到的剧情摘要",
                "keywords": ["雨夜"],
                "characters_present": ["小白"],
            },
            "character_updates": [],
            "new_plot_threads": [],
            "resolved_thread_ids": [],
        },
        ensure_ascii=False,
    )


def _story_payload() -> str:
    prose = "这一段讲的是雨夜里的相遇与试探，人物在沉默中一点点交出底牌。"
    return json.dumps(
        {
            "episode_id": "wt_v472_ep_002",
            "hook_opening": "雨夜有人敲门，来者不善。",
            "full_story_markdown": f"## 雨夜试探\n\n{prose}",
            "chapters": [
                {
                    "chapter_index": index,
                    "chapter_title": f"第 {index} 幕",
                    "panel_hint_range": [first, last],
                    "story_prose": prose,
                }
                for index, (first, last) in enumerate(
                    [("p_001", "p_002"), ("p_003", "p_004"), ("p_005", "p_006")],
                    start=1,
                )
            ],
        },
        ensure_ascii=False,
    )


def _beats_payload(panel_ids: list[str], narrations: list[str]) -> str:
    return json.dumps(
        {
            "beats": [
                {
                    "beat_id": f"b{index}",
                    "narration_text": narration,
                    "target_panel_ids": [panel_id],
                    "motion": "static",
                    "pause_after_ms": 200,
                }
                for index, (panel_id, narration) in enumerate(
                    zip(panel_ids, narrations, strict=True), start=1
                )
            ]
        },
        ensure_ascii=False,
    )


def _make_series(tmp_path: Path) -> Path:
    series_dir = tmp_path / "wt_v472"
    series_dir.mkdir()
    bible = StoryBibleV2(
        series_id="wt_v472",
        series_title="雨夜来信",
        synopsis="雨夜里总有人敲门。",
        characters=[
            CharacterProfile(
                name="小白",
                role="主角",
                description="学生",
                visual_traits="短发、校服、常年背着旧书包。",
                current_status="雨夜收到匿名信。",
                first_seen_ep=1,
                last_seen_ep=1,
            )
        ],
        plot_threads=[
            PlotThread(
                thread_id="t_1",
                title="母亲的旧账本",
                description="账本最后一页被撕掉了",
                introduced_ep=1,
            )
        ],
        episodes_index=[
            EpisodeDigest(
                episode_no=1,
                one_line_hook="雨夜里的信",
                summary="小白在雨夜收到一封匿名信。",
                keywords=["雨夜"],
                characters_present=["小白"],
            )
        ],
    )
    save_model(bible, series_dir / "story_bible.json")
    snapshot_dir = series_dir / "bible_snapshots"
    snapshot_dir.mkdir(parents=True)
    save_model(bible, snapshot_dir / "ep_001.json")

    vision_dir = series_dir / "episodes" / "ep_002" / "03_vision"
    vision_dir.mkdir(parents=True)
    save_model(
        VisionWindowOutput.model_validate(
            {
                "panels": [
                    _panel("p_001", dialogue="你终于来了，我等了整整一夜。"),
                    _panel("p_002", dialogue="雨这么大，你怎么找到这里的。"),
                    _panel("p_003", dialogue="别再提那本账本了，早就烧干净了。"),
                    _panel("p_004", dialogue=""),
                    _panel("p_005", dialogue="门外那道影子动了一下，脚步声越来越近。"),
                    _panel("p_006", dialogue=""),
                ]
            }
        ),
        vision_dir / "vision.json",
    )
    return series_dir


def _multi_round_scenes() -> list[StoryboardScene]:
    return [
        _scene(
            "sc_001",
            1,
            ["p_001", "p_002"],
            ["你终于来了，我等了整整一夜。"],
            title="门厅",
        ),
        _scene(
            "sc_002",
            2,
            ["p_003", "p_004"],
            [
                "别再提那本账本了，早就烧干净了。",
                "那本账本的最后一页，还留在你手里。",
            ],
            title="客厅",
        ),
        _scene(
            "sc_003",
            3,
            ["p_005", "p_006"],
            ["门外那道影子动了一下，脚步声越来越近。"],
            title="走廊",
        ),
    ]


@pytest.mark.anyio
@respx.mock
async def test_coverage_repair_reruns_after_partial_fix(tmp_path, capsys) -> None:
    series_dir = _make_series(tmp_path)
    script_dir = series_dir / "episodes" / "ep_002" / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    board_path = script_dir / s3b_scenes.STORYBOARD_FILENAME
    s3b_scenes.save_storyboard(
        EpisodeStoryboard(
            episode_id="wt_v472_ep_002",
            source="auto",
            scenes=_multi_round_scenes(),
        ),
        board_path,
    )

    repair_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][-1]["content"]
        if "story_prose" in prompt:
            return _response(_story_payload())
        if "target_panel_ids" not in prompt:
            return _response(_overview_payload())
        if "上一稿漏掉了本幕必保台词" in prompt:
            repair_prompts.append(prompt)
            match = re.search(r"上一稿漏掉了本幕必保台词「([^」]*)」", prompt)
            asked = match.group(1) if match else ""
            # 第 1 轮被要求补两句时只补出其中一句：复检必须发现还缺一句，
            # 触发第 2 轮（这才是「补写只跑一轮会导致大量漏词」的真实场景）。
            if "别再提那本账本了" in asked:
                return _response(
                    _beats_payload(
                        ["p_003", "p_004"],
                        [
                            "别再提那本账本了，早就烧干净了。他别过脸去。",
                            "客厅里只剩下雨点敲窗的声音。",
                        ],
                    )
                )
            return _response(
                _beats_payload(
                    ["p_003", "p_004"],
                    [
                        "那本账本的最后一页，还留在你手里。他盯着桌面。",
                        "桌角那盏灯忽明忽暗地闪了两下。",
                    ],
                )
            )
        panel_ids = [
            panel_id
            for panel_id in _PANEL_RE.findall(prompt)
            if panel_id in {"p_001", "p_002", "p_003", "p_004", "p_005", "p_006"}
        ]
        narrations = {
            "p_001": "你终于来了，我等了整整一夜。门厅里的灯还亮着。",
            "p_002": "雨这么大，你怎么找到这里的。他把湿透的外套搭在椅背上。",
            "p_003": "客厅里只剩下雨点敲窗的声音，谁都没有再开口。",
            "p_004": "灯下的账本合着，谁也没有伸手去翻。",
            "p_005": "门外那道影子动了一下，脚步声越来越近。",
            "p_006": "走廊尽头传来一声轻响，像有人把钥匙插进了锁孔。",
        }
        picked = [panel_id for panel_id in panel_ids[:2]]
        return _response(
            _beats_payload(picked, [narrations.get(panel_id, "这一格只有静止的画面。") for panel_id in picked])
        )

    respx.post(CHAT_URL).mock(side_effect=handler)
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        script, script_path = await s4_scriptwriter.run_stage4(
            series_dir,
            2,
            client,
            model="qwen-plus",
            episode_id="wt_v472_ep_002",
            series_title="多轮补写测试",
            storyboard_path=board_path,
        )

    assert script_path.is_file()
    # 首轮补写只给了一句 → 复检必须再触发一轮。
    assert len(repair_prompts) >= 2
    assert "那本账本的最后一页" in repair_prompts[-1]
    # 第 1 轮反馈只带「真正没念到的」两句，而不是整幕所有台词。
    assert "别再提那本账本了" in repair_prompts[0]
    assert "那本账本的最后一页" in repair_prompts[0]
    assert "你终于来了" not in repair_prompts[0]

    scenes = load_model(EpisodeStoryboard, board_path).scenes
    beats = [
        {
            "narration_text": beat.narration_text,
            "tts_text": beat.tts_text,
            "target_panel_ids": list(beat.target_panel_ids),
        }
        for beat in script.beats
    ]
    assert s4_scriptwriter.validate_storyboard_coverage(beats, scenes) == []


@pytest.mark.anyio
@respx.mock
async def test_coverage_repair_logs_remaining_quotes(tmp_path, capsys) -> None:
    """补不齐时必须在 stderr 曝光剩余条数与具体句子（不许静默吞掉）。"""
    series_dir = _make_series(tmp_path)
    script_dir = series_dir / "episodes" / "ep_002" / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    board_path = script_dir / s3b_scenes.STORYBOARD_FILENAME
    s3b_scenes.save_storyboard(
        EpisodeStoryboard(
            episode_id="wt_v472_ep_002",
            source="auto",
            scenes=_multi_round_scenes(),
        ),
        board_path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][-1]["content"]
        if "story_prose" in prompt:
            return _response(_story_payload())
        if "target_panel_ids" not in prompt:
            return _response(_overview_payload())
        if "上一稿漏掉了本幕必保台词" in prompt:
            # 永远补不出「那本账本的最后一页」。
            return _response(
                _beats_payload(
                    ["p_003", "p_004"],
                    [
                        "别再提那本账本了，早就烧干净了。他别过脸去。",
                        "客厅里只剩下雨点敲窗的声音。",
                    ],
                )
            )
        panel_ids = _PANEL_RE.findall(prompt)[:2]
        return _response(
            _beats_payload(panel_ids, ["这一格只有静止的画面，没有更多可讲的细节。" for _ in panel_ids])
        )

    respx.post(CHAT_URL).mock(side_effect=handler)
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        await s4_scriptwriter.run_stage4(
            series_dir,
            2,
            client,
            model="qwen-plus",
            episode_id="wt_v472_ep_002",
            series_title="剩余缺失曝光测试",
            storyboard_path=board_path,
        )

    captured = capsys.readouterr()
    assert "仍有 1 条必保台词未念到" in captured.err
    assert "那本账本的最后一页" in captured.err


# ---------------------------------------------------------------------------
# 断言 5：补丁文档记录本次改动
# ---------------------------------------------------------------------------
def test_patch_doc_records_v472_changes() -> None:
    doc = Path(__file__).resolve().parents[2] / "PATCH_v4.72_S4_LOCKED_QUOTES_BUDGET_AND_REPAIR.md"
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    for keyword in (
        "allocate_scene_beat_budgets",
        "find_missing_locked_quotes",
        "split_scene_for_4b",
        "COVERAGE_MAX_RETRIES",
    ):
        assert keyword in text
