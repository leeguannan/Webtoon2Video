"""Patch v4.49：审核台校正筛选高亮 + 新角色外貌提取 + S5 前缓存复用试听 + AI 校正并发提速。

三组验收线（对应 ``PATCH_v4.49`` 规范）：

1. **新角色外貌特征**：从本话识图摘要里**确定性**抽取服饰 / 发色等硬特征
   （零额外 LLM 成本），同框多人时绝不把别人的衣服记到新角色头上；
   ``collect_missing_characters_from_script`` 带上这些特征；
   ``POST /api/series/{id}/memory/backfill-characters`` 能顺带把**已登记但外貌为空**
   的角色补齐。
2. **Stage 5 之前的单句即时试听**：没有 ``audio_manifest.json`` 也能试听；
   第二次同内容直接命中缓存（假合成器调用次数不增加）；随后整话 S5 命中同一份
   ``_cache/``（``stats["reused"] >= 1``）；HTTP 层返回 ``audio/wav`` 且**不改动**
   磁盘上的 ``script.json``。
3. **AI 校正并发提速**：分批并发（默认上限 3）、进度 ``batch_index`` 严格单调递增
   不倒退、汇总严格按 ``batch.index`` 升序（配额消费顺序与串行一致）、
   单批异常降级跳过时进度仍推进到总批数。

全部离线：假合成器 + 假 LLM + TestClient，不触网、不消耗任何额度。
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import shutil
import struct
import wave
from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    ScriptBeat,
    StoryBibleV2,
    load_model,
    save_model,
)
from providers.llm_base import ChatResponse
from providers.tts_base import TTSResult
from stages import s4b_calibrator, s5_tts
from stages.s4_scriptwriter import (
    collect_missing_characters_from_script,
    extract_character_visual_traits,
)
from web.server import create_app


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------
def asyncio_run(coro: Any) -> Any:
    """跑一个协程（仓库没装 pytest-asyncio，异步用例统一走这里）。"""
    return asyncio.run(coro)


def _wav_bytes(seconds: float = 0.25, rate: int = 32000, freq: int = 440) -> bytes:
    """造一段真实可解析的 wav（440Hz 正弦，能被 ffmpeg 裁剪 / 归一）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = int(rate * seconds)
        samples = bytearray()
        for index in range(frames):
            sample = int(12000 * math.sin(2 * math.pi * freq * index / rate))
            samples += struct.pack("<h", sample)
        handle.writeframes(bytes(samples))
    return buffer.getvalue()


class FakeTTS:
    """假合成器：记录每次调用，便于断言「缓存命中时不再花钱」。"""

    model = "speech-2.8-turbo"
    provider_name = "fake"
    sample_rate = 32000
    supports_native_speed = False

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def synthesize(
        self,
        text: str,
        *,
        instruction: str = "",
        voice: str | None = None,
        language_type: str = "Chinese",
        speed: float = 1.0,
    ) -> TTSResult:
        self.calls.append({"text": text, "instruction": instruction, "speed": speed})
        return TTSResult(audio=_wav_bytes(), sample_rate=32000)


def _beat(
    beat_id: str,
    *,
    narration: str = "他推开门，屋里空无一人。",
    tts: str | None = None,
    speaker_role: str = "narrator",
    speaker_gender: str = "unknown",
    scene_id: str = "s1",
    panel_ids: Sequence[str] = ("p_001",),
    **extra: Any,
) -> ScriptBeat:
    payload: dict[str, Any] = {
        "beat_id": beat_id,
        "narration_text": narration,
        "tts_text": tts if tts is not None else narration,
        "speaker_role": speaker_role,
        "speaker_gender": speaker_gender,
        "target_panel_ids": list(panel_ids),
        "motion": "zoom_in",
        "scene_id": scene_id,
    }
    payload.update(extra)
    return ScriptBeat(**payload)


def _vision(panels: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """构造识图产物（dict 形态即可，后端两种形态都认）。"""
    return {"panels": list(panels)}


def _seed_series(client: TestClient, workspace: Path) -> str:
    """登记一部作品（落一张源图即可），返回 series_id。"""
    source = workspace / "src"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (30, 60, 90)).save(source / "001.png")
    return str(client.post("/api/series", json={"url": str(source)}).json()["series_id"])


def _episode_dir(workspace: Path, series_id: str, episode_no: int) -> Path:
    return workspace / series_id / "episodes" / f"ep_{episode_no:03d}"


def _write_script(
    workspace: Path, series_id: str, episode_no: int, beats: Sequence[ScriptBeat]
) -> Path:
    path = _episode_dir(workspace, series_id, episode_no) / "04_script" / "script.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    save_model(
        NarrationScript(
            episode_id=f"{series_id}_ep_{episode_no:03d}",
            hook_title="钩子",
            beats=list(beats),
            episode_digest=EpisodeDigest(
                episode_no=episode_no,
                one_line_hook="钩子",
                summary="摘要",
            ),
        ),
        path,
    )
    return path


def _write_vision(
    workspace: Path, series_id: str, episode_no: int, panels: Sequence[dict[str, Any]]
) -> Path:
    path = _episode_dir(workspace, series_id, episode_no) / "03_vision" / "vision.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_vision(panels), ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1) 新角色外貌特征：确定性抽取 + 防串人
# ---------------------------------------------------------------------------
def test_extract_visual_traits_picks_hard_features() -> None:
    """单人分镜：发色 / 服饰等硬特征被抽出来，且不超过长度上限。"""
    beats = [_beat("b1", speaker_role="金秘书", speaker_gender="female")]
    vision = _vision(
        [
            {
                "panel_id": "p_001",
                "scene_summary": "金秘书走进办公室，银色长发，黑色风衣，神情冷静。",
                "dialogues": [{"speaker_guess": "金秘书", "text": "会长在等您。"}],
            }
        ]
    )
    traits = extract_character_visual_traits("金秘书", beats, vision=vision)
    assert "银色长发" in traits
    assert "黑色风衣" in traits
    # 「神情冷静」不是硬特征，不该进档案。
    assert "神情冷静" not in traits
    assert len(traits) <= 80


def test_extract_visual_traits_does_not_mix_characters() -> None:
    """同框多人：没点到本角色的短句一律不收（防串人）。"""
    beats = [_beat("b1", speaker_role="金秘书", speaker_gender="female")]
    vision = _vision(
        [
            {
                "panel_id": "p_001",
                "scene_summary": "金秘书穿白色西装站在门口。林澈披着红色外套走进来。",
                "dialogues": [
                    {"speaker_guess": "金秘书", "text": "请进。"},
                    {"speaker_guess": "林澈", "text": "我来了。"},
                ],
            }
        ]
    )
    traits = extract_character_visual_traits("金秘书", beats, vision=vision)
    assert "白色西装" in traits
    assert "红色外套" not in traits


def test_collect_missing_characters_carries_visual_traits() -> None:
    """补录新角色时自动带上外貌特征。"""
    beats = [_beat("b1", speaker_role="金秘书", speaker_gender="female")]
    vision = _vision(
        [
            {
                "panel_id": "p_001",
                "scene_summary": "金秘书抱着文件夹，银色长发，黑色风衣。",
                "dialogues": [{"speaker_guess": "金秘书", "text": "文件在这里。"}],
            }
        ]
    )
    profiles = collect_missing_characters_from_script(
        beats,
        characters_present=(),
        existing_characters=(),
        character_updates=(),
        episode_no=2,
        vision=vision,
    )
    assert [profile.name for profile in profiles] == ["金秘书"]
    assert "银色长发" in profiles[0].visual_traits
    assert profiles[0].first_seen_ep == 2


def test_backfill_fills_blank_visual_traits(tmp_path: Path) -> None:
    """补扫接口顺带把「已登记但外貌为空」的角色补齐（读同话识图产物）。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    client = TestClient(create_app(config, workspace=str(workspace)))
    series_id = _seed_series(client, workspace)

    _write_script(
        workspace,
        series_id,
        1,
        [_beat("b1", speaker_role="金秘书", speaker_gender="female")],
    )
    _write_vision(
        workspace,
        series_id,
        1,
        [
            {
                "panel_id": "p_001",
                "scene_summary": "金秘书推开办公室的门，银色长发，黑色风衣。",
                "dialogues": [{"speaker_guess": "金秘书", "text": "会长在等您。"}],
            }
        ],
    )
    # 档案里先有一个「外貌为空」的同名角色（历史漏填）。
    bible_path = workspace / series_id / "story_bible.json"
    save_model(
        StoryBibleV2(
            series_id=series_id,
            series_title="测试作品",
            characters=[
                CharacterProfile(
                    name="金秘书",
                    visual_traits="",
                    current_status="",
                    first_seen_ep=1,
                    last_seen_ep=1,
                )
            ],
        ),
        bible_path,
    )

    response = client.post(f"/api/series/{series_id}/memory/backfill-characters")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "金秘书" in payload["filled_visual_traits"]
    bible = load_model(StoryBibleV2, bible_path)
    profile = next(item for item in bible.characters if item.name == "金秘书")
    assert "银色长发" in profile.visual_traits


# ---------------------------------------------------------------------------
# 2) Stage 5 之前的单句即时试听
# ---------------------------------------------------------------------------
def _audio_dir(workspace: Path, series_id: str, episode_no: int) -> Path:
    return _episode_dir(workspace, series_id, episode_no) / "05_audio"


def test_audition_works_without_stage5_and_second_call_hits_cache(
    tmp_path: Path,
) -> None:
    """没有 audio_manifest 也能试听；第二次同内容命中缓存（不再调用合成器）。"""
    if shutil.which("ffmpeg") is None:  # pragma: no cover - 环境缺 ffmpeg 时跳过
        pytest.skip("本机没有 ffmpeg，跳过真实音频链路")

    workspace = tmp_path / "ws"
    series_id = "wt_test"
    _write_script(workspace, series_id, 1, [_beat("b1", narration="他推开门。")])
    audio_dir = _audio_dir(workspace, series_id, 1)

    client = FakeTTS()
    path, duration_ms, cache_hit = asyncio_run(
        s5_tts.audition_single_beat(
            client,
            workspace / series_id,
            1,
            "b1",
            ffmpeg_bin="ffmpeg",
        )
    )
    assert path.is_file(), path
    assert duration_ms > 0
    assert cache_hit is False
    assert len(client.calls) == 1

    # 试听不该产出正式成品 / 音频清单。
    assert not list(audio_dir.glob("beat_*.wav"))
    assert not (audio_dir / "audio_manifest.json").exists()

    # 第二次同一份内容 → 直接命中缓存，不再调用合成器。
    path2, duration_ms2, cache_hit2 = asyncio_run(
        s5_tts.audition_single_beat(
            client,
            workspace / series_id,
            1,
            "b1",
            ffmpeg_bin="ffmpeg",
        )
    )
    assert cache_hit2 is True
    assert path2 == path
    assert duration_ms2 == duration_ms
    assert len(client.calls) == 1


def test_stage5_reuses_audition_cache(tmp_path: Path) -> None:
    """先试听、随后整话 S5：整话直接命中同一份 ``_cache/``（不重复计费）。"""
    if shutil.which("ffmpeg") is None:  # pragma: no cover - 环境缺 ffmpeg 时跳过
        pytest.skip("本机没有 ffmpeg，跳过真实音频链路")

    workspace = tmp_path / "ws"
    series_id = "wt_test"
    script_path = _write_script(
        workspace, series_id, 1, [_beat("b1", narration="他推开门。")]
    )
    script = load_model(NarrationScript, script_path)
    audio_dir = _audio_dir(workspace, series_id, 1)

    client = FakeTTS()
    asyncio_run(
        s5_tts.audition_single_beat(
            client, workspace / series_id, 1, "b1", ffmpeg_bin="ffmpeg"
        )
    )
    calls_after_audition = len(client.calls)

    stats: dict[str, int] = {}
    asyncio_run(
        s5_tts.synthesize_episode(
            client,
            script=script,
            audio_dir=audio_dir,
            ffmpeg_bin="ffmpeg",
            stats_out=stats,
        )
    )
    assert stats.get("reused", 0) >= 1
    # 缓存命中 → 整话合成没有再调用一次合成器。
    assert len(client.calls) == calls_after_audition


def test_audition_endpoint_returns_wav_without_touching_script(
    tmp_path: Path,
) -> None:
    """HTTP 层：返回 audio/wav，且磁盘上的 script.json 一个字节都没变。"""
    if shutil.which("ffmpeg") is None:  # pragma: no cover - 环境缺 ffmpeg 时跳过
        pytest.skip("本机没有 ffmpeg，跳过真实音频链路")

    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    fake_tts = FakeTTS()
    client = TestClient(
        create_app(config, workspace=str(workspace), tts_factory=lambda: fake_tts)
    )
    series_id = _seed_series(client, workspace)
    script_path = _write_script(
        workspace, series_id, 1, [_beat("b1", narration="他推开门。")]
    )
    before = script_path.read_bytes()

    response = client.post(
        f"/api/episodes/{series_id}_ep_001/beats/b1/audition",
        json={"beat": {"beat_id": "b1", "emotion": "sad", "tts_text": "他推开了门。"}},
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("audio/")
    assert response.content
    assert response.headers.get("X-W2V-Duration-Ms")
    # 草稿只是内存覆盖，不许落盘。
    assert script_path.read_bytes() == before


# ---------------------------------------------------------------------------
# 3) AI 校正并发提速：单调进度 + 保序汇总 + 单批降级
# ---------------------------------------------------------------------------
class _SlowLLM:
    """假云端模型：按**幕**返回预设决定，并记录并发峰值与完成顺序。

    ``delays`` 按幕给延迟，用来制造「耗时倒挂」——第 3 幕比第 1 幕先返回，
    正好检验进度条不会因为返回顺序乱而回退。

    ``fail_scenes`` 里的幕**每次调用都失败**，用来检验「单批降级跳过」。
    """

    def __init__(
        self,
        payloads: dict[str, list[dict[str, Any]]],
        *,
        delays: dict[str, float] | None = None,
        fail_scenes: Sequence[str] = (),
    ) -> None:
        self.payloads = dict(payloads)
        self.delays = dict(delays or {})
        self.fail_scenes = set(fail_scenes)
        self.calls: list[str] = []
        self.finish_order: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def chat(
        self,
        messages: Any,
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        enable_thinking: bool = False,
        **kwargs: Any,
    ) -> ChatResponse:
        prompt = messages[-1].content if messages else ""
        self.calls.append(prompt)
        scene_id = ""
        for line in prompt.splitlines():
            if line.strip().startswith("- scene_id:"):
                scene_id = line.split(":", 1)[1].strip()
                break
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            delay = self.delays.get(scene_id, 0.0)
            if delay:
                await asyncio.sleep(delay)
            self.finish_order.append(scene_id)
            if scene_id in self.fail_scenes:
                raise RuntimeError(f"{scene_id} 故意失败")
            payload = self.payloads.get(scene_id, [])
            return ChatResponse(
                content=json.dumps({"beats": payload}, ensure_ascii=False),
                finish_reason="stop",
            )
        finally:
            self.in_flight -= 1


def _calibration_beats() -> list[dict[str, Any]]:
    """三幕各一句（每幕一个批次）。"""
    beats: list[dict[str, Any]] = []
    for index in range(3):
        beats.append(
            {
                "beat_id": f"b{index + 1}",
                "narration_text": f"第 {index + 1} 幕的旁白。",
                "tts_text": f"第 {index + 1} 幕的旁白。",
                "speaker_role": "林澈",
                "target_panel_ids": [f"p_{index + 1:03d}"],
                "motion": "zoom_in",
                "scene_id": f"s{index + 1}",
            }
        )
    return beats


def _scene_payloads() -> dict[str, list[dict[str, Any]]]:
    """按幕给决定（内容与批次顺序一一对应）。"""
    return {
        "s1": [{"beat_id": "b1", "emotion": "happy"}],
        "s2": [{"beat_id": "b2", "emotion": "sad"}],
        "s3": [{"beat_id": "b3", "emotion": "angry"}],
    }


def _capture_decisions(
    llm: Any,
    *,
    max_concurrency: int,
    events: list[dict[str, Any]],
    fail_scenes: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], Any]:
    """跑一次校正，返回（送进收敛器的原始决定列表, 校正报告）。"""
    captured: list[dict[str, Any]] = []
    original_apply = s4b_calibrator.apply_calibration_decisions

    def _spy(beats: Any, decisions: Any, **kwargs: Any) -> Any:
        captured.extend(list(decisions))
        return original_apply(beats, decisions, **kwargs)

    s4b_calibrator.apply_calibration_decisions = _spy  # type: ignore[assignment]
    try:
        beats, report = asyncio_run(
            s4b_calibrator.calibrate_episode_script(
                llm,
                model="qwen-plus",
                beats=_calibration_beats(),
                on_progress=events.append,
                max_concurrency=max_concurrency,
            )
        )
    finally:
        s4b_calibrator.apply_calibration_decisions = original_apply  # type: ignore[assignment]
    return captured, report


def test_calibration_progress_is_monotonic_and_decisions_keep_batch_order() -> None:
    """并发跑时：进度单调递增、并发有上限、汇总严格按 batch.index 升序。"""
    llm = _SlowLLM(
        _scene_payloads(),
        delays={"s1": 0.30, "s2": 0.20, "s3": 0.05},
    )
    events: list[dict[str, Any]] = []
    captured, _report = _capture_decisions(llm, max_concurrency=3, events=events)

    # 并发有上限：不会超过 max_concurrency。
    assert llm.max_in_flight <= 3
    # 返回顺序确实倒挂了（第 3 幕先回），说明这个用例有鉴别力。
    assert llm.finish_order and llm.finish_order[0] != "s1"

    # 进度：0（初始）→ 1 → 2 → 3，严格单调递增，不倒退。
    indexes = [int(event["batch_index"]) for event in events]
    assert indexes == sorted(indexes)
    assert indexes == [0, 1, 2, 3]

    # 汇总顺序：严格按 batch.index 升序（b1 → b2 → b3），与返回先后无关。
    assert [item["beat_id"] for item in captured] == ["b1", "b2", "b3"]


def test_calibration_concurrency_result_matches_serial() -> None:
    """并发跑出来的结果与串行跑完全一致（配额消费顺序不变）。"""

    def _run(max_concurrency: int) -> tuple[list[dict[str, Any]], Any]:
        llm = _SlowLLM(_scene_payloads(), delays={"s1": 0.05, "s2": 0.05, "s3": 0.05})
        events: list[dict[str, Any]] = []
        captured, report = _capture_decisions(
            llm, max_concurrency=max_concurrency, events=events
        )
        assert captured
        assert report.updated_beats == ["b1", "b2", "b3"]
        return captured, report

    parallel, parallel_report = _run(3)
    serial, serial_report = _run(1)
    assert parallel == serial
    assert parallel_report.field_counts == serial_report.field_counts


def test_calibration_skips_failed_batch_and_progress_still_completes() -> None:
    """某批抛异常 → 该批降级跳过，其余照常完成，进度仍推进到总批数。"""
    llm = _SlowLLM(_scene_payloads(), fail_scenes=["s2"])
    events: list[dict[str, Any]] = []
    captured, report = _capture_decisions(llm, max_concurrency=3, events=events)

    # 失败批没进结果，其余两批都在。
    assert [item["beat_id"] for item in captured] == ["b1", "b3"]
    assert report.updated_beats == ["b1", "b3"]
    # 进度依然走到总批数（completed_count 不因为失败而卡住）。
    done_events = [event for event in events if event.get("done")]
    assert len(done_events) == 3
    indexes = [int(event["batch_index"]) for event in events]
    assert indexes == sorted(indexes)
    assert max(indexes) == 3
