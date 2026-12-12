"""Patch v4.73：S4 必保台词「跨子段互删」修复 + 确定性兜底补齐 + 繁简统一。

背景（ep_018 实测）：85 句必保台词跑满 3 轮补写仍丢 83 句，成片里台词
凭空蒸发。根因有三条：

1. :func:`stages.s4_scriptwriter._merge_scene_beats` 按 ``scene_id`` 判定
   「属于本幕」，同幕切出的**其它子段**的旧句会被这批补写整段删掉——
   第 1 轮补好的句子在第 2 轮被抹掉，多轮补写永远补不齐；
2. 旧句「已念到必保台词」的判定口径与覆盖校验不一致（长句「头 8 + 尾 6」
   双锚点），已经通过覆盖校验的旧句被误判成残句删掉；
3. 模型多轮补写跑满仍漏词时，旧实现只把漏词写进 stderr 就收工。

本补丁的修法：合并作用域严格限定到分镜窗口 + 保留判断吃整幕全部台词 +
多轮跑完仍缺就按**分镜原文**确定性兜底补齐（绝不静默丢词）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
import respx

from core.schemas import (
    MINIMAX_STABLE_EMOTIONS,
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

_PANEL_IDS = {"p_001", "p_002", "p_003", "p_004", "p_005", "p_006"}

#: 三幕的必保台词（分镜气泡里都有对应原话）。
LOCKED_QUOTES = [
    "你终于来了，我等了整整一夜。",
    "别再提那本账本了，早就烧干净了。",
    "门外那道影子动了一下，脚步声越来越近。",
]

#: 通用旁白：一句台词都不含，用来逼出「模型补不出来」的兜底路径。
GENERIC_NARRATIONS = {
    "p_001": "门厅里的灯还亮着，雨水顺着门缝淌进来。",
    "p_002": "他把手里的湿外套搭在椅背上，没有坐下。",
    "p_003": "客厅里只剩下雨点敲窗的声音，谁都没有先开口。",
    "p_004": "灯下的账本合着，没有人伸手去翻。",
    "p_005": "门外那道影子动了一下，却没有人回头看。",
    "p_006": "走廊尽头传来一声轻响，像有人把钥匙插进了锁孔。",
}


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


def _beat(
    narration: str,
    panel_id: str,
    *,
    scene_id: str = "sc_001",
    beat_id: str = "b1",
) -> dict:
    return {
        "beat_id": beat_id,
        "narration_text": narration,
        "tts_text": narration,
        "target_panel_ids": [panel_id],
        "scene_id": scene_id,
        "motion": "static",
        "pause_after_ms": 200,
    }


# ---------------------------------------------------------------------------
# 断言 1：跨子段互删修复
# ---------------------------------------------------------------------------
def test_merge_scene_beats_does_not_delete_other_subsegment_beats() -> None:
    """同幕切出的其它子段的旧句，绝不被本子段的补写整段删掉。

    旧实现按 ``scene_id`` 判定作用域（同一 scene_id → 整段旧句都进作用域），
    再用「是否念到本子段台词」决定去留：子段 A 的旧句念的是子段 A 的台词，
    在子段 B 的台词表里查不到 → 被当成残句删掉。第 1 轮补好的句子因此在
    第 2 轮被抹掉（ep_018 实测 85 句只剩 2 句）。
    """
    panels = [f"p_{index:03d}" for index in range(1, 21)]
    full_scene = _scene(
        "sc_001", 1, panels, ["第一段的台词。", "第二段的台词。"], title="长幕"
    )
    # v4.72 的子段切分：同一 scene_id，各自只拿自己那段��必保台词。
    segment_a = full_scene.model_copy(
        update={"panel_ids": panels[:10], "locked_quotes": ["第一段的台词。"]}
    )
    segment_b = full_scene.model_copy(
        update={"panel_ids": panels[10:], "locked_quotes": ["第二段的台词。"]}
    )
    old_beats = [
        _beat("第一段的台词。他握紧了拳头。", "p_001", beat_id="b1"),
    ]
    new_beats = [
        _beat("第二段的台词。她终于开口。", "p_011", beat_id="n1"),
    ]

    merged = s4_scriptwriter._merge_scene_beats(
        old_beats, segment_b, new_beats, panels, full_scene=full_scene
    )

    texts = [beat["narration_text"] for beat in merged]
    # 子段 A 的旧句必须活着（它念的是整幕的必保台词）。
    assert "第一段的台词。他握紧了拳头。" in texts
    assert "第二段的台词。她终于开口。" in texts
    # 子段 B 的作用域不该牵连子段 A 的分镜位置。
    assert [beat["target_panel_ids"][0] for beat in merged] == ["p_001", "p_011"]
    # 旧实现会把子段 A 的旧句当残句删掉——这里必须证明它现在活下来了。
    assert segment_a.scene_id == segment_b.scene_id


def test_merge_scene_beats_keeps_anchor_matched_old_beat() -> None:
    """长句靠「头 8 + 尾 6」双锚点念到的旧句，不许被误判成残句删掉。

    旧实现只用严格包含判定「这句念到了某条必保台词」，与覆盖校验
    （:func:`_quote_spoken`）口径不一致 → 明明已通过覆盖校验的旧句被删。
    """
    long_quote = "我在看片被你抓到的时候，你那厌恶的脸就像看到虫一样，"
    panels = ["p_001", "p_002", "p_003"]
    scene = _scene("sc_001", 1, panels, [long_quote])
    old_beats = [
        _beat(
            "我在看片被你抓到的时候他愣住，然后她说像看到虫一样。",
            "p_001",
        )
    ]
    # 这句旧句并未逐字包含整条必保台词，但双锚点命中 → 覆盖校验认为念到了。
    assert s4_scriptwriter.find_missing_locked_quotes(old_beats, scene) == []

    merged = s4_scriptwriter._merge_scene_beats(
        old_beats, scene, [], panels, full_scene=scene
    )
    assert [beat["narration_text"] for beat in merged] == [
        "我在看片被你抓到的时候他愣住，然后她说像看到虫一样。"
    ]


def test_merge_scene_beats_drops_duplicate_old_beat_when_new_covers_it() -> None:
    """新句已逐字念了同一条台词时，旧句仍要删掉（不许同一句讲两遍）。"""
    panels = ["p_001", "p_002"]
    quote = "你终于来了，我等了整整一夜。"
    scene = _scene("sc_001", 1, panels, [quote])
    old_beats = [_beat(f"{quote}他握紧了拳头。", "p_001")]
    new_beats = [_beat(f"{quote}她终于开口。", "p_002", beat_id="n1")]

    merged = s4_scriptwriter._merge_scene_beats(
        old_beats, scene, new_beats, panels, full_scene=scene
    )

    texts = [beat["narration_text"] for beat in merged]
    assert f"{quote}他握紧了拳头。" not in texts
    assert f"{quote}她终于开口。" in texts


# ---------------------------------------------------------------------------
# 断言 2：繁简统一 + 长句锚点定位
# ---------------------------------------------------------------------------
def test_locate_quote_panels_unifies_traditional_chinese() -> None:
    """台本台词是繁体、分镜气泡是简体时，归属必须照样找得到。"""
    panels = [_panel("p_001", dialogue="你終於來了，我等了整整一夜。")]
    panel_map = _panel_map(panels)
    quote = "你终于来了，我等了整整一夜。"
    scene = _scene("sc_001", 1, ["p_001"], [quote])

    owners = s4_scriptwriter.locate_quote_panels(scene, panel_map)

    assert owners[quote] == ["p_001"]


def test_find_missing_locked_quotes_unifies_traditional_chinese() -> None:
    """繁体必保台词 + 简体解说，必须判定为「念到了」。"""
    quote = "你終於來了，我等了整整一夜。"
    scene = _scene("sc_001", 1, ["p_001"], [quote])
    beats = [
        _beat("你终于来了，我等了整整一夜。他握紧了拳头。", "p_001"),
    ]

    assert s4_scriptwriter.find_missing_locked_quotes(beats, scene) == []


def test_locate_quote_panels_matches_long_quote_by_prefix() -> None:
    """长句只差一两个字时，靠前 8 字锚点也要能归属到具体分镜。"""
    quote = "我在看片被你抓到的时候，你那厌恶的脸就像看到虫一样，"
    panels = [_panel("p_001", dialogue="我在看片被你抓到的时候，他愣在原地。")]
    panel_map = _panel_map(panels)
    scene = _scene("sc_001", 1, ["p_001"], [quote])

    owners = s4_scriptwriter.locate_quote_panels(scene, panel_map)

    assert owners[quote] == ["p_001"]


# ---------------------------------------------------------------------------
# 断言 3：确定性兜底补齐
# ---------------------------------------------------------------------------
def test_inject_missing_locked_quotes_restores_missing_quotes() -> None:
    """模型没念到的必保台词，必须按分镜原文原样补回成独立 beat。"""
    quote = "你终于来了，我等了整整一夜。"
    panels = [
        _panel("p_001", dialogue=quote),
        _panel("p_002", dialogue=""),
    ]
    panel_map = _panel_map(panels)
    scene = _scene("sc_001", 1, ["p_001", "p_002"], [quote])
    beats = [_beat("雨夜的灯还亮着，谁都没有先开口。", "p_002")]

    assert s4_scriptwriter.find_missing_locked_quotes(beats, scene) == [quote]

    result, records = s4_scriptwriter.inject_missing_locked_quotes(
        beats, [scene], panel_map, ["p_001", "p_002"]
    )

    assert len(records) == 1
    assert records[0][1] == quote
    assert records[0][2] == ["p_001"]
    # 补齐之后覆盖校验必须通过。
    assert s4_scriptwriter.find_missing_locked_quotes(result, scene) == []
    injected = [beat for beat in result if beat.get("beat_id") == "b_inject"]
    assert len(injected) == 1
    assert quote in injected[0]["narration_text"]
    assert injected[0]["target_panel_ids"] == ["p_001"]
    # 说话人与情绪取自分镜气泡，且情绪必须是 MiniMax 稳定声场取值。
    assert injected[0]["speaker_role"] == "小白"
    assert injected[0]["emotion"] in MINIMAX_STABLE_EMOTIONS


def test_inject_missing_locked_quotes_falls_back_to_scene_middle_panel() -> None:
    """归属不到具体分镜时，回退到本幕中间格——宁可位置粗，也不能丢词。"""
    quote = "这句台词没有任何一格对白能对上，是人工手录的。"
    panels = [
        _panel("p_001", dialogue="第一格的对白。"),
        _panel("p_002", dialogue="第二格的对白。"),
        _panel("p_003", dialogue="第三格的对白。"),
    ]
    panel_map = _panel_map(panels)
    scene = _scene("sc_001", 1, ["p_001", "p_002", "p_003"], [quote])
    beats = [_beat("屋里安静得能听见呼吸声。", "p_001")]

    result, records = s4_scriptwriter.inject_missing_locked_quotes(
        beats, [scene], panel_map, ["p_001", "p_002", "p_003"]
    )

    assert len(records) == 1
    assert records[0][2] == ["p_002"]
    assert s4_scriptwriter.find_missing_locked_quotes(result, scene) == []


def test_inject_missing_locked_quotes_keeps_panel_order_monotonic() -> None:
    """兜底补入的句子必须插在正确的分镜位置，顺位绝不能倒流。"""
    panels = [f"p_{index:03d}" for index in range(1, 10)]
    quotes = ["第一格的关键台词。", "第八格的关键台词。"]
    panel_map = _panel_map(
        [
            _panel(panel_id, dialogue=(quotes[0] if panel_id == "p_002" else ""))
            for panel_id in panels
        ]
    )
    # p_008 的台词单独造一格气泡。
    panel_map = _panel_map(
        [
            _panel(
                panel_id,
                dialogue=(
                    quotes[0]
                    if panel_id == "p_002"
                    else (quotes[1] if panel_id == "p_008" else "")
                ),
            )
            for panel_id in panels
        ]
    )
    scene = _scene("sc_001", 1, panels, quotes)
    beats = [
        _beat("开场那一格只有雨声。", "p_001", beat_id="b1"),
        _beat("中间那一格镜头慢慢推进。", "p_005", beat_id="b2"),
        _beat("最后一格灯光暗下去。", "p_009", beat_id="b3"),
    ]

    result, records = s4_scriptwriter.inject_missing_locked_quotes(
        beats, [scene], panel_map, panels
    )

    assert len(records) == 2
    positions = [
        panels.index(beat["target_panel_ids"][0]) for beat in result
    ]
    assert positions == sorted(positions), positions
    assert positions == [0, 1, 4, 7, 8], positions
    assert s4_scriptwriter.find_missing_locked_quotes(result, scene) == []


# ---------------------------------------------------------------------------
# 断言 4：端到端——模型补不出来时兜底补齐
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
            "episode_id": "wt_v473_ep_002",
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
    series_dir = tmp_path / "wt_v473"
    series_dir.mkdir()
    bible = StoryBibleV2(
        series_id="wt_v473",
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
                    _panel("p_001", dialogue=LOCKED_QUOTES[0]),
                    _panel("p_002", dialogue=""),
                    _panel("p_003", dialogue=LOCKED_QUOTES[1]),
                    _panel("p_004", dialogue=""),
                    _panel("p_005", dialogue=LOCKED_QUOTES[2]),
                    _panel("p_006", dialogue=""),
                ]
            }
        ),
        vision_dir / "vision.json",
    )
    return series_dir


def _fallback_scenes() -> list[StoryboardScene]:
    return [
        _scene("sc_001", 1, ["p_001", "p_002"], [LOCKED_QUOTES[0]], title="门厅"),
        _scene("sc_002", 2, ["p_003", "p_004"], [LOCKED_QUOTES[1]], title="客厅"),
        _scene("sc_003", 3, ["p_005", "p_006"], [LOCKED_QUOTES[2]], title="走廊"),
    ]


@pytest.mark.anyio
@respx.mock
async def test_fallback_injects_missing_quotes_end_to_end(tmp_path, capsys) -> None:
    """模型三轮都补不出来时，兜底补齐必须让成片里的台词一条不少。"""
    series_dir = _make_series(tmp_path)
    script_dir = series_dir / "episodes" / "ep_002" / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    board_path = script_dir / s3b_scenes.STORYBOARD_FILENAME
    s3b_scenes.save_storyboard(
        EpisodeStoryboard(
            episode_id="wt_v473_ep_002",
            source="auto",
            scenes=_fallback_scenes(),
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
        panel_ids = [
            panel_id
            for panel_id in _PANEL_RE.findall(prompt)
            if panel_id in _PANEL_IDS
        ]
        picked = panel_ids[:2]
        if not picked:
            return _response(_beats_payload([], []))
        # 模型永远不念必保台词（逼出兜底路径）。
        return _response(
            _beats_payload(
                picked,
                [
                    GENERIC_NARRATIONS.get(panel_id, "这一格只有静止的画面。")
                    for panel_id in picked
                ],
            )
        )

    respx.post(CHAT_URL).mock(side_effect=handler)
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        script, script_path = await s4_scriptwriter.run_stage4(
            series_dir,
            2,
            client,
            model="qwen-plus",
            episode_id="wt_v473_ep_002",
            series_title="兜底补齐测试",
            storyboard_path=board_path,
        )

    assert script_path.is_file()
    # 多轮补写确实跑过（模型一直不念台词，必然触发复检补写）。
    assert repair_prompts, "多轮补写没有触发"

    captured = capsys.readouterr()
    # 旧实现的日志关键词必须保留（既有测试断言过它）。
    assert "仍有 1 条必保台词未念到" in captured.err
    # 新增：兜底补入必须显式曝光。
    assert "确定性兜底补入 3 条必保台词" in captured.err
    assert "兜底补入后镜头组覆盖校验通过" in captured.err

    scenes = load_model(EpisodeStoryboard, board_path).scenes
    beats = [
        {
            "narration_text": beat.narration_text,
            "tts_text": beat.tts_text,
            "target_panel_ids": list(beat.target_panel_ids),
        }
        for beat in script.beats
    ]
    # 覆盖校验必须全通过：成片里一条必保台词都不许丢。
    assert s4_scriptwriter.validate_storyboard_coverage(beats, scenes) == []
    narration_blob = " ".join(beat.narration_text for beat in script.beats)
    for quote in LOCKED_QUOTES:
        assert quote in narration_blob, quote
    # 顺位不许倒流。
    ordered = [
        panel_id
        for beat in script.beats
        for panel_id in beat.target_panel_ids
    ]
    positions = [
        int(panel_id.split("_")[1]) for panel_id in ordered
    ]
    assert positions == sorted(positions), positions


# ---------------------------------------------------------------------------
# 断言 5：补丁文档记录本次改动
# ---------------------------------------------------------------------------
def test_patch_doc_records_v473_changes() -> None:
    doc = (
        Path(__file__).resolve().parents[2]
        / "PATCH_v4.73_S4_SUBSEGMENT_MERGE_AND_FALLBACK.md"
    )
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    for keyword in (
        "_merge_scene_beats",
        "inject_missing_locked_quotes",
        "locate_quote_panels",
        "full_scene",
    ):
        assert keyword in text
