"""Patch v4.50：审核台筛选真过滤 + Stage 4 送音文本清空（仅 AI 校正 / 人工写入）。

两条主线：

1. **Stage 4 不再预填** ``tts_text``——即使底层模型违规吐了送音文本，落盘的剧本
   也必须每条都是 ``None``；送音文本只由 Stage 4B「AI 一键校正」或审核台人工编辑写入。
2. **送音阶段兜底剥除对白引号**——跳过 AI 校正直接跑 S5 时，``“别怕，有我在。”``
   合成出来依然是不带引号的整句。
3. **审核台筛选真过滤**（前端）：筛选命中集合必须真正接进表格渲染，
   否则点「字数异常」只变计数、表格一动不动（静默失效）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

import httpx
import pytest
import respx

from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    PlotThread,
    ScriptBeat,
    StoryBibleV2,
    VisionWindowOutput,
    save_model,
)
from providers.llm_base import ChatResponse
from providers.llm_bailian import BailianClient
from stages import s4_scriptwriter, s4b_calibrator, s5_tts

CHAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
REPO_ROOT = Path(__file__).resolve().parents[2]


async def _no_sleep(_seconds: float) -> None:
    return None


# ---------------------------------------------------------------------------
# Stage 4 契约：输出的剧本里 tts_text 必须全空
# ---------------------------------------------------------------------------
def _script_payload() -> str:
    """模型违规写了送音文本（含拼音、含引号对白）的剧本。"""
    return json.dumps(
        {
            "episode_id": "模型乱填的ID",
            "hook_title": "雨夜来客",
            "beats": [
                {
                    "beat_id": "b1",
                    "narration_text": "他把信纸攥成一团，指节发白。",
                    "tts_text": "他把信纸攥成一团，指节发白。",
                    "target_panel_ids": ["panel_001"],
                    "motion": "zoom_in",
                    "pause_after_ms": 320,
                },
                {
                    "beat_id": "b2",
                    "narration_text": "“别怕，有我在。”",
                    "tts_text": "别怕，有我在。",
                    "target_panel_ids": ["panel_002"],
                    "motion": "static",
                    "pause_after_ms": 200,
                },
                {
                    "beat_id": "b3",
                    "narration_text": "他指使那个混X的！",
                    "tts_text": "他指使那个混蛋的！",
                    "target_panel_ids": ["panel_002"],
                    "motion": "zoom_in",
                    "pause_after_ms": 180,
                },
            ],
            "episode_digest": {
                "episode_no": 999,
                "one_line_hook": "雨夜有人来访",
                "summary": "小白收到一封匿名信，来客自称银行行长。",
                "keywords": ["雨夜", "匿名信"],
                "characters_present": ["小白"],
            },
            "character_updates": [],
            "new_plot_threads": [],
            "resolved_thread_ids": [],
        },
        ensure_ascii=False,
    )


def _script_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "qwen-plus",
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        },
    )


def _make_series(tmp_path: Path, *, episode_no: int = 2) -> Path:
    series_dir = tmp_path / "workspace" / "wt_test"
    series_dir.mkdir(parents=True)
    bible = StoryBibleV2(
        series_id="wt_test",
        series_title="测试漫画",
        characters=[
            CharacterProfile(
                name="小白",
                aliases=["阿白"],
                visual_traits="白发红瞳，左颊有疤",
                current_status="浑身湿透",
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
                keywords=["雨夜", "匿名信"],
                characters_present=["小白"],
            )
        ],
    )
    save_model(bible, series_dir / "story_bible.json")
    snapshot_dir = series_dir / "bible_snapshots"
    snapshot_dir.mkdir(parents=True)
    save_model(bible, snapshot_dir / "ep_001.json")

    vision_dir = series_dir / "episodes" / f"ep_{episode_no:03d}" / "03_vision"
    vision_dir.mkdir(parents=True)
    save_model(
        VisionWindowOutput.model_validate(
            {
                "panels": [
                    {
                        "panel_id": "panel_001",
                        "scene_summary": "雨夜街头，少年攥紧信纸",
                        "dialogues": [
                            {"speaker_guess": "小白", "text": "谁寄的？", "emotion": "tense"}
                        ],
                        "sfx_list": ["雨声"],
                    },
                    {
                        "panel_id": "panel_002",
                        "scene_summary": "黑衣人撑伞而立",
                        "dialogues": [],
                        "sfx_list": [],
                    },
                ]
            }
        ),
        vision_dir / "vision.json",
    )
    return series_dir


@pytest.mark.anyio
@respx.mock
async def test_stage4_output_never_carries_tts_text(tmp_path) -> None:
    """Stage 4 出口强收口：模型违规写的 tts_text 一律不落盘。"""
    series_dir = _make_series(tmp_path)
    respx.post(CHAT_URL).mock(return_value=_script_response(_script_payload()))
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        script, script_path = await s4_scriptwriter.run_stage4(
            series_dir, 2, client, model="qwen-plus", episode_id="wt_test_ep_002"
        )

    assert script.beats, "剧本不应为空"
    assert all(beat.tts_text is None for beat in script.beats)
    raw = json.loads(script_path.read_text(encoding="utf-8"))
    assert all(beat["tts_text"] is None for beat in raw["beats"])
    # 字幕原句不受影响（含引号与脱敏字都保持原样）。
    texts = [beat.narration_text for beat in script.beats]
    assert any("“别怕，有我在。”" in text for text in texts)


@pytest.mark.anyio
@respx.mock
async def test_stage4_split_quotes_leaves_tts_text_empty(tmp_path) -> None:
    """对白拆分出来的子句也不预填送音文本（送音阶段负责剥引号）。"""
    series_dir = _make_series(tmp_path)
    payload = json.loads(_script_payload())
    payload["beats"] = [
        {
            "beat_id": "b1",
            "narration_text": "道振平静说道：“别怕，有我在。”",
            "tts_text": "道振平静说道：别怕，有我在。",
            "target_panel_ids": ["panel_001"],
            "motion": "zoom_in",
            "pause_after_ms": 200,
        }
    ]
    respx.post(CHAT_URL).mock(
        return_value=_script_response(json.dumps(payload, ensure_ascii=False))
    )
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        script, _script_path = await s4_scriptwriter.run_stage4(
            series_dir, 2, client, model="qwen-plus", episode_id="wt_test_ep_002"
        )
    assert script.beats
    assert all(beat.tts_text is None for beat in script.beats)
    assert any("别怕" in beat.narration_text for beat in script.beats)


# ---------------------------------------------------------------------------
# S5 兜底：送音文本剥对白引号
# ---------------------------------------------------------------------------
def _beat(narration: str, tts_text: str | None = None) -> ScriptBeat:
    return ScriptBeat(
        beat_id="b1",
        narration_text=narration,
        tts_text=tts_text,
        speaker_role="narrator",
        target_panel_ids=["p_001"],
        motion="zoom_in",
        pause_after_ms=200,
    )


def test_build_spoken_text_strips_dialogue_quotes() -> None:
    """Stage 4 不写送音文本时，字幕里的对白引号必须在送音阶段剥掉。"""
    assert s5_tts.build_spoken_text(_beat("“别怕，有我在。”")) == "别怕，有我在。"
    assert s5_tts.build_spoken_text(_beat("「别怕，有我在。」")) == "别怕，有我在。"
    assert s5_tts.build_spoken_text(_beat('"别怕，有我在。"')) == "别怕，有我在。"
    # 送音文本本身带引号时同样剥掉。
    assert s5_tts.build_spoken_text(_beat("别怕，有我在。", "“别怕，有我在。”")) == "别怕，有我在。"


def test_build_spoken_text_keeps_inline_sfx_tags() -> None:
    """剥引号不能误伤句中音效标签（S5 靠它切分句内音效时段）。"""
    spoken = s5_tts.build_spoken_text(_beat("他推开门[sfx:door_open]走进屋里"))
    assert spoken == "他推开门[sfx:door_open]走进屋里"


# ---------------------------------------------------------------------------
# Stage 4B：AI 校正仍然能写 tts_text（含脱敏字同音词）
# ---------------------------------------------------------------------------
class FakeLLM:
    """假云端模型：按批次返回预设 JSON。"""

    def __init__(self, payloads: Sequence[Any]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: Any,
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        self.calls.append({"model": model, "messages": messages})
        index = min(len(self.calls) - 1, len(self.payloads) - 1)
        payload = self.payloads[index]
        content = payload if isinstance(payload, str) else json.dumps(payload)
        return ChatResponse(content=content, model=model, finish_reason="stop")


@pytest.mark.anyio
async def test_calibration_still_writes_tts_text() -> None:
    """Stage 4 不写送音文本了，AI 一键校正这条写入通道必须仍然有效。"""
    beats = [
        {
            "beat_id": "b1",
            "narration_text": "他指使那个混X的！",
            "tts_text": None,
            "speaker_role": "林澈",
            "speaker_gender": "male",
            "target_panel_ids": ["p_001"],
            "motion": "zoom_in",
            "pause_after_ms": 200,
        }
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": "他指使那个混蛋的！",
                "sfx": [{"key": "boom_hit", "anchor": "指使"}],
            },
        }
    ]
    client = FakeLLM([{"beats": decisions}])
    updated, report = await s4b_calibrator.calibrate_episode_script(
        client,
        model="qwen-plus",
        beats=beats,
        fields=["tts_text", "sfx"],
    )
    # 脱敏字同音词替换 + 句中音效标签都落在送音文本里。
    assert "混蛋" in updated[0]["tts_text"]
    assert "混X" not in updated[0]["tts_text"]
    assert "[sfx:boom_hit]" in updated[0]["tts_text"]
    # 字幕原文一个字都没动。
    assert updated[0]["narration_text"] == "他指使那个混X的！"
    assert report.sfx_inserted == 1


@pytest.mark.anyio
async def test_calibration_rejects_other_body_rewrites() -> None:
    """脱敏字同音词是唯一允许改写送音正文的场景，其余改写一律拒绝。"""
    beats = [
        {
            "beat_id": "b1",
            "narration_text": "他指使那个混X的！",
            "tts_text": None,
            "speaker_role": "林澈",
            "speaker_gender": "male",
            "target_panel_ids": ["p_001"],
            "motion": "zoom_in",
            "pause_after_ms": 200,
        }
    ]
    # 差异落在非脱敏占位符位置（末字「！」被改成「。」），必须被拒。
    client = FakeLLM(
        [{"beats": [{"beat_id": "b1", "fields": {"tts_text": "他指使那个混X的。"}}]}]
    )
    updated, _report = await s4b_calibrator.calibrate_episode_script(
        client,
        model="qwen-plus",
        beats=beats,
        fields=["tts_text"],
    )
    assert updated[0].get("tts_text") is None


# ---------------------------------------------------------------------------
# 前端契约：审核台筛选必须真正接进表格渲染
# ---------------------------------------------------------------------------
def test_studio_view_wires_filter_into_table_rendering() -> None:
    """筛选命中集合必须真的接进渲染，否则筛选是「只变计数」的静默失效。"""
    # PATCH v4.59：审核台已拆分为容器 + src/components/studio/ 子模块，断言按拼接源码核查。
    components = REPO_ROOT / "src" / "components"
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in [
            components / "EpisodeStudioView.tsx",
            *sorted((components / "studio").glob("*.ts*")),
        ]
        if path.is_file()
    )
    assert "visibleSceneGroups" in source
    assert "scriptFilterState.matched.has(beat.beat_id)" in source
    assert "handleSelectScriptFilter" in source
    assert "暂无匹配的分镜头" in source
    assert "显示全部分镜" in source
    # 过滤只影响显示，保存 / 校正仍读完整草稿。
    assert "draftBeatsRef.current" in source


def test_stage4_prompt_forbids_writing_tts_text() -> None:
    """S4 提示词必须明确「不写 tts_text」，并把送音文本交给后续阶段。"""
    narrate = (REPO_ROOT / "backend" / "prompts" / "script_narrate.md").read_text(
        encoding="utf-8"
    )
    assert "Stage 4 一律不写 `tts_text`" in narrate
    assert "Stage 4B" in narrate
    combat = (REPO_ROOT / "backend" / "prompts" / "styles" / "action_combat.md").read_text(
        encoding="utf-8"
    )
    assert "sfx_suggestions" in combat
