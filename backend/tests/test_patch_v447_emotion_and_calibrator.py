"""Patch v4.47：AI 校正模型 + MiniMax 全参数表现力 + AI 导演联动校正。

五组验收线（对应 ``PATCH_v4.47`` 规范）：

1. **MiniMax 请求体**：情绪必须写在 ``voice_setting.emotion``（顶层 ``emotion``
   会被服务端忽略）；白名单外的值（``whisper`` 等）一律不发；
   ``voice_modify`` / ``pronunciation_dict`` / ``pitch`` / ``text_normalization``
   按需出现，**不需要时一个字节都不多发**。
2. **拼音多音字**：MiniMax 原生拼音声调词条**保留原汉字**、只下发本句正文里
   真的命中的词条；老的汉字替换逻辑一字不变。
3. **S5 缓存增量**：表现力参数只在真正设了值时才进指纹 —— 老工程哈希不变、
   改一句只失效那一句、改 ``emotion_instruction`` 绝不重配；不支持表现力参数
   的 provider（百炼 / Edge）一个参数都不传。
4. **AI 校正器**：字幕正文零修改、人工锁定整项跳过、送音文本只准加标签、
   违规运镜被状态机闸门拦掉、留白钳位、音效密度有上限。
5. **配置与 API**：「AI 校正模型」留空沿用脚本模型；``PUT /api/config`` 与
   ``GET /api/config`` 暴露 ``calibratorModel``；
   ``POST /api/episodes/{id}/calibrate`` 写回剧本并返回校正报告。

全部离线：假合成器 + 假 LLM + TestClient，不触网、不消耗任何额度。
"""

from __future__ import annotations

import asyncio
import io
import json
import wave
from pathlib import Path
from typing import Any, Sequence

import httpx
import pytest
import respx
import yaml
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig, resolve_calibrator_model
from core.normalize import normalize_script_payload
from core.schemas import (
    EpisodeDigest,
    NarrationScript,
    PanelMeta,
    ScriptBeat,
    SfxSuggestion,
    save_model,
)
from providers.llm_base import ChatResponse
from providers.tts_base import TTSResult
from providers.tts_minimax import MiniMaxTTS
from stages import s4b_calibrator, s5_tts
from web.server import create_app

#: MiniMax 官方端点（Patch v3.4 规格固定）。
T2A_URL = "https://api.minimaxi.com/v1/t2a_v2"


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------
def asyncio_run(coro: Any) -> Any:
    """跑一个协程（仓库没装 pytest-asyncio，异步用例统一走这里）。"""
    return asyncio.run(coro)


def _wav_bytes(seconds: float = 0.2, rate: int = 32000) -> bytes:
    """造一段真实可解析的 wav。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * int(rate * seconds))
    return buffer.getvalue()


def _ok_response() -> httpx.Response:
    """MiniMax 成功响应（嵌套 ``data.audio`` 结构）。"""
    payload = _wav_bytes()
    return httpx.Response(
        200,
        json={
            "data": {"audio": payload.hex(), "status": 2, "ced": ""},
            "extra_info": {
                "audio_length": 200,
                "audio_sample_rate": 32000,
                "audio_size": len(payload),
                "audio_format": "wav",
                "audio_channel": 1,
            },
            "trace_id": "test-trace",
            "base_resp": {"status_code": 0, "status_msg": "success"},
        },
    )


def _minimax_client(**kwargs: Any) -> MiniMaxTTS:
    """构造一个不睡退避的 MiniMaxTTS（测试里不需要真等）。"""

    async def _no_sleep(_seconds: float) -> None:
        return None

    kwargs.setdefault("api_key", "sk-test")
    kwargs.setdefault("base_url", "https://api.minimaxi.com/v1")
    kwargs.setdefault("sleep", _no_sleep)
    return MiniMaxTTS(**kwargs)


def _beat(
    beat_id: str,
    *,
    narration: str = "他推开门，屋里空无一人。",
    tts: str | None = None,
    scene_id: str = "s1",
    panel_ids: Sequence[str] = ("p_001",),
    **extra: Any,
) -> ScriptBeat:
    payload: dict[str, Any] = {
        "beat_id": beat_id,
        "narration_text": narration,
        "tts_text": tts if tts is not None else narration,
        "speaker_role": "narrator",
        "target_panel_ids": list(panel_ids),
        "motion": "zoom_in",
        "scene_id": scene_id,
    }
    payload.update(extra)
    return ScriptBeat(**payload)


class FakeTTS:
    """假合成器：签名里**故意没有**表现力参数（模拟百炼 / Edge）。"""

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


class MiniMaxLikeTTS(FakeTTS):
    """支持表现力参数的假合成器（签名与 MiniMax 一致）。"""

    async def synthesize(  # type: ignore[override]
        self,
        text: str,
        *,
        instruction: str = "",
        voice: str | None = None,
        language_type: str = "Chinese",
        speed: float = 1.0,
        emotion: str | None = None,
        sound_effect: str | None = None,
        intensity: int | None = None,
        pitch: int | None = None,
        pronunciation_tones: Sequence[str] | None = None,
        text_normalization: bool = True,
    ) -> TTSResult:
        self.calls.append(
            {
                "text": text,
                "instruction": instruction,
                "speed": speed,
                "emotion": emotion,
                "sound_effect": sound_effect,
                "intensity": intensity,
                "pitch": pitch,
                "pronunciation_tones": list(pronunciation_tones or []),
                "text_normalization": text_normalization,
            }
        )
        return TTSResult(audio=_wav_bytes(), sample_rate=32000)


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


# ---------------------------------------------------------------------------
# 1) MiniMax 请求体
# ---------------------------------------------------------------------------
@respx.mock
def test_minimax_emotion_goes_into_voice_setting_not_top_level() -> None:
    """情绪必须写在 ``voice_setting.emotion``；顶层 ``emotion`` 不再出现。"""
    route = respx.post(T2A_URL).mock(return_value=_ok_response())
    client = _minimax_client(model="speech-2.8-turbo")
    asyncio_run(client.synthesize("他推开门", emotion="angry"))

    body = json.loads(route.calls[0].request.content.decode("utf-8"))
    assert body["voice_setting"]["emotion"] == "angry"
    assert "emotion" not in body


@respx.mock
def test_minimax_rejects_whisper_and_unknown_emotion() -> None:
    """``whisper`` 与白名单外的值一律不发（宁可退回关键词推断）。"""
    route = respx.post(T2A_URL).mock(return_value=_ok_response())
    client = _minimax_client(model="speech-2.8-turbo")
    asyncio_run(client.synthesize("他推开门", emotion="whisper"))
    asyncio_run(client.synthesize("他推开门", emotion="暴怒"))

    for call in route.calls:
        body = json.loads(call.request.content.decode("utf-8"))
        assert "emotion" not in body["voice_setting"]
        assert "emotion" not in body


@respx.mock
def test_minimax_writes_voice_modify_only_when_needed() -> None:
    """``voice_modify`` 只在真的要声场 / 力度时才出现。"""
    route = respx.post(T2A_URL).mock(return_value=_ok_response())
    client = _minimax_client(model="speech-2.8-turbo")
    asyncio_run(client.synthesize("他拿起电话"))
    asyncio_run(client.synthesize("他拿起电话", sound_effect="lofi_telephone"))
    asyncio_run(client.synthesize("他深吸一口气", intensity=-25))
    asyncio_run(client.synthesize("他怒吼", sound_effect="bogus_effect", intensity=0))

    bodies = [json.loads(call.request.content.decode("utf-8")) for call in route.calls]
    assert "voice_modify" not in bodies[0]
    assert bodies[1]["voice_modify"] == {"sound_effects": "lofi_telephone"}
    assert bodies[2]["voice_modify"] == {"intensity": -25}
    assert "voice_modify" not in bodies[3]


@respx.mock
def test_minimax_writes_pitch_and_text_normalization() -> None:
    """``pitch`` 钳位到 [-12, 12]；``text_normalization`` 默认开。"""
    route = respx.post(T2A_URL).mock(return_value=_ok_response())
    client = _minimax_client(model="speech-2.8-turbo")
    asyncio_run(client.synthesize("他低声说", pitch=30))
    asyncio_run(client.synthesize("他低声说"))

    bodies = [json.loads(call.request.content.decode("utf-8")) for call in route.calls]
    assert bodies[0]["voice_setting"]["pitch"] == 12
    assert bodies[1]["voice_setting"]["pitch"] == 0
    assert bodies[0]["voice_setting"]["text_normalization"] is True


@respx.mock
def test_minimax_writes_pronunciation_dict_tone() -> None:
    """拼音声调词条走 ``pronunciation_dict.tone``，没有就不写。"""
    route = respx.post(T2A_URL).mock(return_value=_ok_response())
    client = _minimax_client(model="speech-2.8-turbo")
    asyncio_run(client.synthesize("银行行长来了"))
    asyncio_run(
        client.synthesize("银行行长来了", pronunciation_tones=["银行/(yin2)(hang2)"])
    )

    bodies = [json.loads(call.request.content.decode("utf-8")) for call in route.calls]
    assert "pronunciation_dict" not in bodies[0]
    assert bodies[1]["pronunciation_dict"] == {"tone": ["银行/(yin2)(hang2)"]}


# ---------------------------------------------------------------------------
# 2) 拼音多音字
# ---------------------------------------------------------------------------
def test_tone_value_normalization() -> None:
    """两种写法都归一成 ``(yin2)(hang2)``；老式写法与汉字替换不算声调词条。"""
    assert s5_tts.normalize_pinyin_tone_value("(yin2)(hang2)") == "(yin2)(hang2)"
    assert s5_tts.normalize_pinyin_tone_value("yin2 hang2") == "(yin2)(hang2)"
    assert s5_tts.normalize_pinyin_tone_value("(yin2) (hang2)") == "(yin2)(hang2)"
    assert s5_tts.normalize_pinyin_tone_value("yín háng") is None
    assert s5_tts.normalize_pinyin_tone_value("银杭") is None
    assert s5_tts.normalize_pinyin_tone_value(None) is None


def test_tone_overrides_keep_han_characters_and_only_matching_entries() -> None:
    """声调词条**保留原汉字**，只下发本句正文里真的命中的词条。"""
    overrides = {"银行": "(yin2)(hang2)", "重庆": "(chong2)(qing4)"}
    spoken = s5_tts.build_spoken_text(
        _beat("b1", narration="银行行长来了，重庆那边在等。"), overrides
    )

    assert "银行" in spoken
    assert "重庆" in spoken
    assert "(yin2)" not in spoken
    tones = s5_tts.collect_pronunciation_tones(spoken, overrides)
    assert tones == ("银行/(yin2)(hang2)", "重庆/(chong2)(qing4)")

    only_bank = s5_tts.collect_pronunciation_tones(
        s5_tts.build_spoken_text(_beat("b2", narration="银行行长来了。"), overrides),
        overrides,
    )
    assert only_bank == ("银行/(yin2)(hang2)",)


def test_plain_han_replacement_still_works() -> None:
    """老的汉字替换逻辑一字不变（不因为声调词条上线而失效）。"""
    spoken = s5_tts.build_spoken_text(
        _beat("b1", narration="银行行长来了。"), {"银行": "yín háng"}
    )
    assert "yín háng" in spoken
    assert "银行" not in spoken


def test_split_pronunciation_overrides_separates_two_families() -> None:
    plain, tones = s5_tts.split_pronunciation_overrides(
        {"银行": "(yin2)(hang2)", "旻知": "min zhi"}
    )
    assert plain == {"旻知": "min zhi"}
    assert tones == {"银行": "(yin2)(hang2)"}


# ---------------------------------------------------------------------------
# 3) S5 缓存增量
# ---------------------------------------------------------------------------
def _plan(
    beat: ScriptBeat,
    *,
    client: Any = None,
    overrides: dict[str, str] | None = None,
):
    return s5_tts._resolve_beat_synth_plan(
        client or FakeTTS(),
        beat,
        overrides=overrides or {},
        voice="male-qn-jingying",
        default_voice="male-qn-jingying",
        voice_cast={},
        series_tts=None,
        characters=[],
        trim_silence=True,
        tts_model="speech-2.8-turbo",
        inheritance=None,
    )


def test_default_beat_keeps_legacy_fingerprint() -> None:
    """没设表现力参数时，指纹载荷与 v4.46 一字不差（老工程不失效）。"""
    plan = _plan(_beat("b1"))
    assert plan is not None
    for key in ("emotion", "sound_effect", "intensity", "pitch", "pronunciation_tones"):
        assert key not in plan.fingerprint
    assert plan.emotion is None
    assert plan.pronunciation_tones == ()


def test_emotion_change_only_invalidates_its_own_beat() -> None:
    """给一句加情绪，只让这一句的缓存失效。"""
    plain = _plan(_beat("b1"))
    other = _plan(_beat("b2"))
    assert plain is not None and other is not None

    # Patch v4.47e：旁白禁配情绪，这里显式给角色名才能测情绪进指纹。
    with_emotion = _plan(
        _beat("b1", speaker_role="林澈", emotion="sad", emotion_source="manual")
    )
    assert with_emotion is not None
    assert with_emotion.fingerprint["emotion"] == "sad"
    assert with_emotion.synth_hash != plain.synth_hash

    untouched = _plan(_beat("b2"))
    assert untouched is not None
    assert untouched.synth_hash == other.synth_hash


def test_emotion_instruction_does_not_change_fingerprint() -> None:
    """Patch v4.18 契约：情绪指令不进指纹（改它不重配）。"""
    before = _plan(_beat("b1", emotion_instruction="用低沉的语调讲"))
    after = _plan(_beat("b1", emotion_instruction="用兴奋的语调讲"))
    assert before is not None and after is not None
    assert before.synth_hash == after.synth_hash


def test_acoustic_kwargs_skipped_for_providers_without_support() -> None:
    """百炼 / Edge 这类 provider 签名里没有表现力参数 —— 一个都不能传。"""
    # Patch v4.47e：旁白的情绪 / 声场会被强制清空，显式给角色名测透传。
    plan = _plan(
        _beat(
            "b1",
            speaker_role="林澈",
            emotion="angry",
            tts_sound_effect="lofi_telephone",
            tts_intensity=20,
        )
    )
    assert plan is not None
    assert s5_tts.acoustic_synth_kwargs(FakeTTS(), plan) == {}
    kwargs = s5_tts.acoustic_synth_kwargs(MiniMaxLikeTTS(), plan)
    assert kwargs["emotion"] == "angry"
    assert kwargs["sound_effect"] == "lofi_telephone"
    assert kwargs["intensity"] == 20


def test_acoustic_kwargs_filter_empty_values() -> None:
    """空值不传（默认工程一个多余字段都不加）。"""
    plan = _plan(_beat("b1"))
    assert plan is not None
    assert s5_tts.acoustic_synth_kwargs(MiniMaxLikeTTS(), plan) == {}


def test_pinyin_tones_reach_plan_and_fingerprint() -> None:
    """声调词条进 plan 与指纹（命中才进）。"""
    overrides = {"银行": "(yin2)(hang2)"}
    plan = _plan(_beat("b1", narration="银行行长来了。"), overrides=overrides)
    assert plan is not None
    assert plan.pronunciation_tones == ("银行/(yin2)(hang2)",)
    assert plan.fingerprint["pronunciation_tones"] == ["银行/(yin2)(hang2)"]


# ---------------------------------------------------------------------------
# 4) AI 校正器
# ---------------------------------------------------------------------------
def test_calibration_never_touches_narration_text() -> None:
    """字幕正文一个字节都不能被改。"""
    # Patch v4.47e：旁白禁配情绪，显式给角色名才能测 emotion 写入链路。
    beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            narration="他推开门，屋里空无一人。",
        ).model_dump()
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "emotion": "sad",
                "pause_after_ms": 900,
                "tts_text": {"insert": [{"after": "推开门", "tag": "(sighs)"}]},
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert updated[0]["narration_text"] == "他推开门，屋里空无一人。"
    assert updated[0]["emotion"] == "sad"
    assert updated[0]["emotion_source"] == "llm"
    assert updated[0]["pause_after_ms"] == 900
    assert "(sighs)" in updated[0]["tts_text"]
    assert report.updated_beats == ["b1"]


def test_calibration_respects_manual_locks() -> None:
    """人工锁定的字段整项跳过（且计入 skipped_locked）。"""
    beats = [
        _beat("b1", manual_locks=["emotion"]).model_dump(),
        # b2 显式给角色名：v4.47e 起旁白不吃情绪，锁定语义必须在角色句上验证。
        _beat("b2", speaker_role="林澈", manual_locks=["tts_text"]).model_dump(),
    ]
    decisions = [
        {"beat_id": "b1", "fields": {"emotion": "angry"}},
        {"beat_id": "b2", "fields": {"emotion": "angry"}},
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert updated[0].get("emotion") is None
    assert updated[1].get("emotion") == "angry"
    assert report.skipped_locked == 1


def test_calibration_respects_sfx_pause_and_motion_locks() -> None:
    """人工改过的音效 / 停顿 / 运镜也整项跳过（前端审核台三类人工改动）。"""
    # 显式角色名：v4.48 起旁白会整项跳过 AI 的 pause_after_ms 提案（策略性丢弃，
    # 不计入锁定跳过），这里要测的是「人工锁定」本身，故用角色说话人。
    beats = [
        _beat("b1", speaker_role="林澈", manual_locks=["sfx"]).model_dump(),
        _beat("b2", speaker_role="林澈", manual_locks=["pause_after_ms"]).model_dump(),
        _beat("b3", speaker_role="林澈", manual_locks=["motion"]).model_dump(),
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {"sfx": [{"key": "door_open", "anchor": "推开门"}]},
        },
        {"beat_id": "b2", "fields": {"pause_after_ms": 1500}},
        {"beat_id": "b3", "fields": {"motion": "pan_up"}},
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert "[sfx:" not in (updated[0].get("tts_text") or "")
    assert updated[1].get("pause_after_ms") != 1500
    assert updated[2].get("motion") != "pan_up"
    assert report.skipped_locked == 3


def test_calibration_sfx_lock_keeps_existing_inline_sfx() -> None:
    """只锁 sfx 时，AI 仍可调语气停顿标签，但**不得凭空新增**行内音效。

    锁的是"音效"，不是整句送音 —— 两者互不破坏。
    """
    # 显式角色名：v4.48 起旁白禁语气词 / 句中停顿，本例要测的是角色句的
    # 「只锁 sfx 时语气标签仍可加」这条规则。
    beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            tts="他推开门走进屋[sfx:door_open]",
            manual_locks=["sfx"],
        ).model_dump()
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {"insert": [{"after": "推开门", "tag": "(sighs)"}]},
                "sfx": [{"key": "clock_tick", "anchor": "走进屋"}],
            },
        }
    ]
    updated, _report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    text = updated[0]["tts_text"]
    assert "(sighs)" in text
    assert "[sfx:door_open]" in text
    assert "[sfx:clock_tick]" not in text


def test_calibration_ignores_unknown_emotion_and_effect() -> None:
    """白名单外的情绪 / 声场一律丢弃。"""
    # 显式角色名：v4.47e 起旁白会被另一套规则直接拦掉，这里要测的是白名单本身。
    beats = [_beat("b1", speaker_role="林澈").model_dump()]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "emotion": "whisper",
                "voice_effect": {"effect": "bogus", "intensity": 10},
            },
        }
    ]
    updated, _report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert updated[0].get("emotion") is None
    assert updated[0].get("tts_sound_effect") is None


def test_calibration_rejects_tts_text_body_rewrite() -> None:
    """送音文本只准加标签；改正文一律拒绝。"""
    beats = [_beat("b1", narration="他推开门。").model_dump()]
    decisions = [{"beat_id": "b1", "fields": {"tts_text": "他猛地推开门！"}}]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert updated[0]["tts_text"] == "他推开门。"
    assert "tts_text" not in report.field_counts


def test_calibration_rejects_illegal_motion_via_auto_motions() -> None:
    """违规运镜（竖扫等）被状态机闸门拦掉。"""
    beats = [_beat("b1").model_dump()]
    decisions = [{"beat_id": "b1", "fields": {"motion": "pan_up"}}]
    updated, _report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert updated[0]["motion"] != "pan_up"


def test_calibration_clamps_pause_into_range() -> None:
    """留白钳位在 [0, 2000]。"""
    beats = [_beat("b1").model_dump()]
    decisions = [{"beat_id": "b1", "fields": {"pause_after_ms": 99999}}]
    updated, _report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert 0 <= int(updated[0]["pause_after_ms"]) <= 2000


def test_calibration_limits_sfx_density() -> None:
    """全话句中音效数量有上限，不会被模型一口气塞满。"""
    beats = [_beat(f"b{index}").model_dump() for index in range(12)]
    decisions = [
        {
            "beat_id": f"b{index}",
            "fields": {"sfx": [{"key": "door_open", "anchor": "推开门"}]},
        }
        for index in range(12)
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    inserted = sum(1 for beat in updated if "[sfx:" in (beat.get("tts_text") or ""))
    assert inserted <= s4b_calibrator.SFX_TARGET_MAX
    assert report.sfx_inserted == inserted


def test_calibration_batches_group_by_scene() -> None:
    """分批按幕切，每批带前后各 2 句上下文。"""
    beats = [
        _beat("b1", scene_id="s1").model_dump(),
        _beat("b2", scene_id="s1").model_dump(),
        _beat("b3", scene_id="s2").model_dump(),
    ]
    batches = s4b_calibrator.build_calibration_batches(beats)
    assert [batch.scene_id for batch in batches] == ["s1", "s2"]
    assert batches[0].context_before == []
    assert batches[1].context_after == []


def test_calibrate_episode_script_uses_model_and_survives_bad_batch() -> None:
    """单批失败只跳过该批，其余批照常校正（不整话失败）。"""
    beats = [
        _beat("b1", scene_id="s1").model_dump(),
        # v4.47e：旁白不吃情绪，b2 显式给角色名才能验证 calm 写入。
        _beat("b2", speaker_role="林澈", scene_id="s2").model_dump(),
    ]

    class _FlakyLLM:
        def __init__(self) -> None:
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
            if len(self.calls) == 1:
                raise RuntimeError("云端抽风")
            return ChatResponse(
                content=json.dumps(
                    {"beats": [{"beat_id": "b2", "fields": {"emotion": "calm"}}]}
                ),
                model=model,
                finish_reason="stop",
            )

    llm = _FlakyLLM()
    updated, report = asyncio_run(
        s4b_calibrator.calibrate_episode_script(
            llm,
            model="qwen3.7-plus",
            beats=beats,
        )
    )
    assert report.batches == 2
    assert updated[1].get("emotion") == "calm"
    assert updated[0].get("emotion") is None


# ---------------------------------------------------------------------------
# 5) 配置与 API
# ---------------------------------------------------------------------------
def test_resolve_calibrator_model_falls_back_to_script_model() -> None:
    """留空沿用脚本模型；填了就用填的。"""
    config = AppConfig(workspace=WorkspaceConfig(root=Path("/tmp")))
    assert config.models.calibrator == ""
    assert resolve_calibrator_model(config) == config.models.script

    config.models.calibrator = "qwen4-max"
    assert resolve_calibrator_model(config) == "qwen4-max"


def test_config_payload_exposes_calibrator_options(tmp_path: Path) -> None:
    """``GET /api/config`` 暴露 ``calibratorModel`` 与候选列表。"""
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path / "ws"))
    with TestClient(create_app(config)) as client:
        payload = client.get("/api/config").json()
    assert payload["calibratorModel"] == ""
    assert "qwen3.7-plus" in payload["calibratorModelOptions"]


def test_put_config_persists_calibrator_model(tmp_path: Path) -> None:
    """``PUT /api/config`` 能把校正模型写进配置。"""
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path / "ws"))
    with TestClient(create_app(config)) as client:
        response = client.put("/api/config", json={"calibratorModel": "qwen4-max"})
        assert response.status_code == 200
        assert response.json()["calibratorModel"] == "qwen4-max"
        assert client.get("/api/config").json()["calibratorModel"] == "qwen4-max"


def _seed_episode(
    client: TestClient, workspace: Path, *, speaker_role: str = "narrator"
) -> tuple[str, Path]:
    """登记一部作品并落一份 Stage 4 剧本，返回 ``(series_id, script_dir)``。

    Patch v4.47e：``speaker_role`` 可覆盖，需要验证情绪写入的用例传角色名，
    因为旁白句的情绪 / 声场建议会被校正器直接拦截。
    """
    source = workspace / "src"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (30, 60, 90)).save(source / "001.png")
    series_id = client.post("/api/series", json={"url": str(source)}).json()["series_id"]

    script_dir = workspace / series_id / "episodes" / "ep_001" / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    save_model(
        NarrationScript(
            episode_id=f"{series_id}_ep_001",
            hook_title="钩子",
            beats=[_beat("b1", scene_id="", speaker_role=speaker_role)],
            episode_digest=EpisodeDigest(
                episode_no=1, one_line_hook="钩子", summary="摘要"
            ),
        ),
        script_dir / "script.json",
    )
    return series_id, script_dir


def test_calibrate_endpoint_writes_script_and_returns_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST /api/episodes/{id}/calibrate`` 写回剧本并返回校正报告。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))

    class _FakeBailian:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def chat(
            self,
            messages: Any,
            *,
            model: str,
            temperature: float | None = None,
            max_tokens: int | None = None,
            **kwargs: Any,
        ) -> ChatResponse:
            return ChatResponse(
                content=json.dumps(
                    {"beats": [{"beat_id": "b1", "fields": {"emotion": "sad"}}]}
                ),
                model=model,
                finish_reason="stop",
            )

    monkeypatch.setattr("providers.llm_bailian.BailianClient", _FakeBailian)

    with TestClient(create_app(config)) as client:
        # v4.47e：旁白禁配情绪，用角色句验证 endpoint 的情绪写回。
        series_id, script_dir = _seed_episode(
            client, workspace, speaker_role="林澈"
        )
        response = client.post(
            f"/api/episodes/{series_id}_ep_001/calibrate",
            json={"fields": ["emotion"], "respect_locks": True},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["script"]["beats"][0]["emotion"] == "sad"
        assert payload["report"]["model"]
        assert payload["report"]["updated_beats"] == ["b1"]

    saved = json.loads((script_dir / "script.json").read_text(encoding="utf-8"))
    assert saved["beats"][0]["emotion"] == "sad"


# ---------------------------------------------------------------------------
# 6) Patch v4.47b：Code Review 定向修复回归
# ---------------------------------------------------------------------------
def test_calibration_falls_back_to_narration_when_tts_text_empty() -> None:
    """tts_text 缺省时以字幕原文为基准：语气标签与句首音效都落进 tts_text，字幕不动。"""
    narration = "他推开门，屋里空无一人。"
    # 显式角色名：v4.48 起旁白禁语气词 / 句中停顿，本例测的是「tts_text 缺省
    # 时以字幕原文为基准」这条与说话人无关的规则。
    beats = [
        {
            "beat_id": "b1",
            "narration_text": narration,
            # 真实 S4 剧本常只填 narration_text，tts_text 为 None。
            "tts_text": None,
            "speaker_role": "林澈",
            "target_panel_ids": ["p_001"],
            "motion": "zoom_in",
            "scene_id": "s1",
        }
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {"insert": [{"after": "推开门", "tag": "(sighs)"}]},
                # 触发词在句首（position == 0）：v4.47b 起允许句首边缘音效。
                "sfx": [{"key": "door_open", "anchor": "他"}],
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    beat = updated[0]
    # 字幕原文一个字节都不动。
    assert beat["narration_text"] == narration
    tts_text = beat["tts_text"]
    assert tts_text is not None
    assert "(sighs)" in tts_text
    assert "[sfx:door_open]" in tts_text
    assert tts_text.startswith("[sfx:door_open]")
    assert report.sfx_inserted == 1


def test_render_prompt_uses_real_panel_metas_and_default_sfx_catalog() -> None:
    """render_calibration_prompt：真实宽格 is_wide=true；sfx_catalog=None 回退生效曲库。"""
    wide_meta = PanelMeta(
        panel_id="p_wide",
        image_path="slices/p_wide.png",
        width=1200,
        height=600,
        aspect_ratio=2.0,
        source_slice_range=(0, 600),
        is_tall_panel=False,
    )
    beats = [
        _beat("b1", narration="宽格里两人对峙。", panel_ids=("p_wide",)).model_dump()
    ]
    batches = s4b_calibrator.build_calibration_batches(beats)
    prompt = s4b_calibrator.render_calibration_prompt(
        batches[0],
        beats=beats,
        sfx_catalog=None,
        panel_metas=[wide_meta],
    )
    assert '"is_wide": true' in prompt
    # 未显式传曲库 → 回退当前生效曲库（内置 40 条，door_open 必在其中）。
    assert "door_open" in prompt


def test_calibrate_episode_script_forwards_panel_metas_to_prompt() -> None:
    """calibrate_episode_script 必须把 panel_metas 透传进实际发给 LLM 的提示词。"""
    wide_meta = PanelMeta(
        panel_id="p_wide",
        image_path="slices/p_wide.png",
        width=1200,
        height=600,
        aspect_ratio=2.0,
        source_slice_range=(0, 600),
        is_tall_panel=False,
    )
    beats = [
        _beat("b1", narration="宽格里两人对峙。", panel_ids=("p_wide",)).model_dump()
    ]
    llm = FakeLLM([{"beats": []}])
    asyncio_run(
        s4b_calibrator.calibrate_episode_script(
            llm,
            model="qwen3.7-plus",
            beats=beats,
            panel_metas=[wide_meta],
        )
    )
    assert len(llm.calls) == 1
    prompt_text = llm.calls[0]["messages"][0].content
    assert '"is_wide": true' in prompt_text


def test_emotion_change_allows_motion_rederivation() -> None:
    """只改情绪、未点名运镜：状态机按新情绪重推，旧运镜偏好不再被保留。"""
    # model_dump() 会保留枚举成员，而生产链路从 script.json 读回的 motion 永远是
    # 字符串（json round-trip 后 CameraMotion.STATIC -> "static"），这里显式还原。
    # v4.47e：旁白不吃情绪，两句都显式给角色名才能验证情绪→运镜联动。
    beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            narration="他垂下眼，声音发沉。",
            panel_ids=("p_001",),
            motion="static",
        ).model_dump(),
        _beat(
            "b2",
            speaker_role="苏晚",
            narration="镜头停在空荡的走廊。",
            panel_ids=("p_002",),
            motion="static",
        ).model_dump(),
    ]
    for beat in beats:
        beat["motion"] = "static"
    decisions = [{"beat_id": "b1", "fields": {"emotion": "sad"}}]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    # b1 情绪变 sad（MOTION_PUSH_EMOTIONS）→ 状态机推 zoom_in，旧 static 不再被保留。
    assert updated[0]["emotion"] == "sad"
    assert updated[0]["motion"] == "zoom_in"
    # b2 未被点名、情绪未变 → 原运镜 static 保留。
    assert updated[1]["motion"] == "static"
    assert report.field_counts.get("motion", 0) >= 1


def test_normalize_script_payload_keeps_optional_performance_fields_none() -> None:
    """力度 / 音高：缺省与非法值保留 None，仅显式数值才钳位成 int。"""

    # 相邻重复对白会被 normalize 去重，每条给不同文案与面板。
    cases = [
        {},  # 缺省
        {"tts_intensity": None, "tts_pitch": None},
        {"tts_intensity": "", "tts_pitch": True},
        {"tts_intensity": "not-a-number", "tts_pitch": False},
        {"tts_intensity": 999, "tts_pitch": 99},
        {"tts_intensity": "-40", "tts_pitch": "7"},
    ]
    raw_beats: list[dict[str, Any]] = []
    for index, extra in enumerate(cases, start=1):
        beat: dict[str, Any] = {
            "narration_text": f"他推开门走进屋里第{index}拍",
            "target_panel_ids": [f"panel_{index:03d}"],
        }
        beat.update(extra)
        raw_beats.append(beat)

    payload = normalize_script_payload(
        {"beats": raw_beats},
        episode_id="wt_95_ep_001",
        episode_no=1,
    )
    beats = payload["beats"]
    assert len(beats) == 6
    for beat in beats[:4]:
        assert beat["tts_intensity"] is None
        assert beat["tts_pitch"] is None
    assert beats[4]["tts_intensity"] == 100
    assert beats[4]["tts_pitch"] == 12
    assert beats[5]["tts_intensity"] == -40
    assert beats[5]["tts_pitch"] == 7
    assert isinstance(beats[5]["tts_pitch"], int)


# ---------------------------------------------------------------------------
# 7) Patch v4.47c：S4 出稿后自动校正默认关闭 + 配置开关持久化
# ---------------------------------------------------------------------------
def test_auto_calibrate_after_s4_defaults_to_off(tmp_path: Path) -> None:
    """新工程默认不在 S4 出稿后自动跑 AI 校正（人工先调稿，再手动触发）。"""
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path / "ws"))
    assert config.auto_calibrate_after_s4 is False


def test_config_api_persists_auto_calibrate_switch(tmp_path: Path) -> None:
    """``GET/PUT /api/config`` 能读写 ``autoCalibrateAfterS4`` 并落到 yaml 根键。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    with TestClient(create_app(config)) as client:
        # 默认回显关闭。
        assert client.get("/api/config").json()["autoCalibrateAfterS4"] is False

        # 打开：响应与再次 GET 都应回显 True。
        opened = client.put("/api/config", json={"autoCalibrateAfterS4": True})
        assert opened.status_code == 200
        assert opened.json()["autoCalibrateAfterS4"] is True
        assert client.get("/api/config").json()["autoCalibrateAfterS4"] is True

        # 必须持久化到 config.yaml 的根键（job_runner 直接读这个属性）。
        on_disk = yaml.safe_load(
            (workspace / "config.yaml").read_text(encoding="utf-8")
        )
        assert on_disk["auto_calibrate_after_s4"] is True

        # 再关回去，确认开关可逆、落盘口径一致。
        closed = client.put("/api/config", json={"autoCalibrateAfterS4": False})
        assert closed.status_code == 200
        assert closed.json()["autoCalibrateAfterS4"] is False
        on_disk = yaml.safe_load(
            (workspace / "config.yaml").read_text(encoding="utf-8")
        )
        assert on_disk["auto_calibrate_after_s4"] is False


# ---------------------------------------------------------------------------
# 8) Patch v4.47c+d：beats() 表现力字段回显 + 分幕进度回调/端点
# ---------------------------------------------------------------------------
def test_studio_beats_payload_keeps_performance_fields(tmp_path: Path) -> None:
    """``StudioView.beats()`` 必须完整回传情绪/声场/力度/音高/锁定/音效建议。

    回归点：这些字段曾经只存在 script.json，经 ``GET /api/series/{id}`` 回读时
    被 beats() 的手工 item 字典丢掉，前端轮询刷新后表现力设置静默回退。
    """
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    with TestClient(create_app(config)) as client:
        series_id, script_dir = _seed_episode(client, workspace)
        # 覆盖成带全套表现力字段的剧本。
        save_model(
            NarrationScript(
                episode_id=f"{series_id}_ep_001",
                hook_title="钩子",
                beats=[
                    _beat(
                        "b1",
                        scene_id="s1",
                        emotion="sad",
                        emotion_source="manual",
                        tts_sound_effect="spacious_echo",
                        tts_intensity=-20,
                        tts_pitch=3,
                        manual_locks=["emotion", "voice_effect"],
                        sfx_position="mid",
                        sfx_suggestions=[
                            SfxSuggestion(
                                key="door_open",
                                reason="开门声",
                                source="llm",
                                anchor_text="推开门",
                            )
                        ],
                    )
                ],
                episode_digest=EpisodeDigest(
                    episode_no=1, one_line_hook="钩子", summary="摘要"
                ),
            ),
            script_dir / "script.json",
        )
        payload = client.get(f"/api/series/{series_id}").json()
        beat = payload["episodes"][0]["beats"][0]

    assert beat["emotion"] == "sad"
    assert beat["emotion_source"] == "manual"
    assert beat["tts_sound_effect"] == "spacious_echo"
    assert beat["tts_intensity"] == -20
    assert beat["tts_pitch"] == 3
    assert beat["manual_locks"] == ["emotion", "voice_effect"]
    assert beat["sfx_position"] == "mid"
    assert beat["sfx_suggestions"] == [
        {
            "key": "door_open",
            "reason": "开门声",
            "source": "llm",
            "anchor_text": "推开门",
        }
    ]


def test_calibrate_on_progress_emits_start_and_done_per_batch() -> None:
    """``on_progress`` 先报一次总批数，再每批完成报一次；失败批次也必须发 done，不卡进度条。

    Patch v4.49：校正改成**有界并发**，所以协议从「每批开始 + 完成」两报
    改成「整体开始报一次（``batch_index=0``）+ 每批完成报一次」，
    并且 ``batch_index`` 必须单调递增（前端进度条不许回退）。
    """
    beats = [
        _beat("b1", scene_id="s1").model_dump(),
        _beat("b2", scene_id="s2").model_dump(),
    ]

    class _FlakyLLM:
        def __init__(self) -> None:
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
            if len(self.calls) == 1:
                raise RuntimeError("云端抽风")
            return ChatResponse(
                content=json.dumps({"beats": []}),
                model=model,
                finish_reason="stop",
            )

    events: list[dict[str, Any]] = []
    _updated, report = asyncio_run(
        s4b_calibrator.calibrate_episode_script(
            _FlakyLLM(),
            model="qwen3.7-plus",
            beats=beats,
            on_progress=events.append,
        )
    )
    assert report.batches == 2
    # 开始报一次（batch_index=0）+ 每批完成报一次 = 3 条；第一批失败也照样发了 done。
    assert events[0] == {
        "batch_index": 0,
        "total_batches": 2,
        "scene_id": "s1",
        "done": False,
    }
    done_events = [event for event in events if event.get("done")]
    assert len(done_events) == 2
    assert {event["scene_id"] for event in done_events} == {"s1", "s2"}
    # 进度单调递增，不回退。
    indexes = [int(event["batch_index"]) for event in events]
    assert indexes == sorted(indexes)
    assert indexes == [0, 1, 2]


def test_calibrate_progress_endpoint_empty_then_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET progress：未发起返回空进度（200）；POST 校正后回显 finished。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))

    class _FakeBailian:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def chat(
            self,
            messages: Any,
            *,
            model: str,
            temperature: float | None = None,
            max_tokens: int | None = None,
            **kwargs: Any,
        ) -> ChatResponse:
            return ChatResponse(
                content=json.dumps(
                    {"beats": [{"beat_id": "b1", "fields": {"emotion": "calm"}}]}
                ),
                model=model,
                finish_reason="stop",
            )

    monkeypatch.setattr("providers.llm_bailian.BailianClient", _FakeBailian)

    with TestClient(create_app(config)) as client:
        series_id, _script_dir = _seed_episode(client, workspace)
        episode_id = f"{series_id}_ep_001"

        # 从未发起：空进度 200，前端据此自然停轮询（不做 404）。
        empty = client.get(f"/api/episodes/{episode_id}/calibrate/progress")
        assert empty.status_code == 200
        empty_payload = empty.json()
        assert empty_payload["running"] is False
        assert empty_payload["finished"] is False
        assert empty_payload["total_batches"] == 0

        # 跑一轮真实校正（走 POST 路由内的进度闭包）。
        posted = client.post(
            f"/api/episodes/{episode_id}/calibrate",
            json={"fields": ["emotion"], "respect_locks": True},
        )
        assert posted.status_code == 200, posted.text

        finished = client.get(
            f"/api/episodes/{episode_id}/calibrate/progress"
        ).json()
        assert finished["running"] is False
        assert finished["finished"] is True
        assert finished["done"] is True
        assert finished["error"] is None


# ---------------------------------------------------------------------------
# 9) Patch v4.47e：旁白去情绪 / 声场 + 对白引号与回忆判定
# ---------------------------------------------------------------------------
def test_is_narrator_role_aliases() -> None:
    """空串与中英文旁白称呼都判旁白，角色名不判。"""
    for role in ("", "narrator", "NARRATOR", "旁白", "解说", "讲解者", " 旁白 "):
        assert s4b_calibrator.is_narrator_role(role) is True
    assert s4b_calibrator.is_narrator_role("林澈") is False
    assert s4b_calibrator.is_narrator_role(None) is True
    # s5_tts 的旁白集合同步纳入「讲解者」。
    assert "讲解者" in s5_tts._NARRATOR_ROLES


def test_classify_beat_speech_kind_three_ways() -> None:
    """三分类：旁白 / 带引号对白 / 回忆或内心独白。"""
    narrator = {"speaker_role": "narrator", "narration_text": "他推开门。"}
    assert s4b_calibrator.classify_beat_speech_kind(narrator) == "narrator"

    dialogue_cn = {"speaker_role": "林澈", "narration_text": "他说：“我来了。”"}
    assert s4b_calibrator.classify_beat_speech_kind(dialogue_cn) == "dialogue"
    dialogue_en = {"speaker_role": "林澈", "narration_text": 'He said "go".'}
    assert s4b_calibrator.classify_beat_speech_kind(dialogue_en) == "dialogue"

    flashback = {"speaker_role": "林澈", "narration_text": "那段回忆又浮上心头。"}
    assert (
        s4b_calibrator.classify_beat_speech_kind(flashback)
        == "flashback_or_thought"
    )


def test_render_prompt_contains_speech_kind() -> None:
    """提示词每条 beat 都带 speech_kind，模型据此决定能否给情绪 / 声场。"""
    beats = [
        _beat("b1", narration="屋外下起了雨。").model_dump(),
        _beat(
            "b2",
            speaker_role="林澈",
            narration="他低声说：“走吧。”",
        ).model_dump(),
    ]
    batches = s4b_calibrator.build_calibration_batches(beats)
    prompt = s4b_calibrator.render_calibration_prompt(batches[0], beats=beats)
    assert '"speech_kind": "narrator"' in prompt
    assert '"speech_kind": "dialogue"' in prompt


def test_calibration_drops_emotion_and_effect_for_narrator() -> None:
    """旁白句：LLM 给的情绪 / 声场一律丢弃，且不计入变更。"""
    beats = [_beat("b1").model_dump()]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "emotion": "sad",
                "voice_effect": {"effect": "spacious_echo", "intensity": -20},
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert updated[0].get("emotion") is None
    assert updated[0].get("tts_sound_effect") is None
    assert updated[0].get("tts_intensity") is None
    assert "emotion" not in report.field_counts
    assert "voice_effect" not in report.field_counts


def test_calibration_clears_legacy_residue_for_narrator() -> None:
    """旁白句历史残留的情绪 / 声场：未锁定则清理，锁定则保留并计 skipped_locked。"""
    beats = [
        _beat(
            "b1",
            emotion="sad",
            emotion_source="manual",
            tts_sound_effect="spacious_echo",
            tts_intensity=-20,
        ).model_dump(),
        _beat(
            "b2",
            emotion="angry",
            manual_locks=["emotion", "voice_effect"],
            tts_sound_effect="robotic",
            tts_intensity=10,
        ).model_dump(),
    ]
    decisions = [
        {"beat_id": "b1", "fields": {"emotion": "calm"}},
        {"beat_id": "b2", "fields": {"emotion": "calm", "voice_effect": None}},
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    # b1：残留被清回安全缺省。
    assert updated[0].get("emotion") is None
    assert updated[0].get("emotion_source") == "auto"
    assert updated[0].get("tts_sound_effect") is None
    assert updated[0].get("tts_intensity") is None
    # b2：人工锁定优先，原值不动，跳过计数 +2（emotion + voice_effect）。
    assert updated[1].get("emotion") == "angry"
    assert updated[1].get("tts_sound_effect") == "robotic"
    assert updated[1].get("tts_intensity") == 10
    assert report.skipped_locked == 2


def test_narrator_keeps_sfx_and_motion_channels() -> None:
    """旁白只禁情绪 / 声场 / 语气停顿 / 句后留白：句中音效与运镜照常生效。

    Patch v4.48：旁白进一步禁掉 ``tts_text`` 的语气词与句中停顿，以及
    ``pause_after_ms`` 提案（保持 S4 原本算好的基准留白）；``[sfx:key]`` 是
    画面事实，必须照常落位。
    """
    beats = [_beat("b1").model_dump()]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "emotion": "sad",  # 被丢弃
                "tts_text": {"insert": [{"after": "推开门", "tag": "(sighs)"}]},
                "sfx": [{"key": "door_open", "anchor": "他"}],
                "pause_after_ms": 900,
                "motion": "zoom_in",
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    beat = updated[0]
    assert beat.get("emotion") is None
    # 旁白的语气词与停顿标签一律不给。
    assert "(sighs)" not in (beat.get("tts_text") or "")
    # 句中动作音效照常落位。
    assert "[sfx:door_open]" in (beat.get("tts_text") or "")
    # 句后留白保持 S4 原值，AI 提案被跳过。
    assert int(beat["pause_after_ms"]) != 900
    assert beat["motion"] == "zoom_in"
    assert report.sfx_inserted == 1


def test_s5_plan_forces_none_for_narrator_performance() -> None:
    """S5 合成计划：旁白的情绪 / 声场 / 力度强制 None（不进指纹），音高保留。"""
    narrator_plan = _plan(
        _beat(
            "b1",
            emotion="sad",
            tts_sound_effect="spacious_echo",
            tts_intensity=-20,
            tts_pitch=3,
        )
    )
    assert narrator_plan is not None
    assert narrator_plan.emotion is None
    assert narrator_plan.sound_effect is None
    assert narrator_plan.intensity is None
    assert narrator_plan.pitch == 3
    for key in ("emotion", "sound_effect", "intensity"):
        assert key not in narrator_plan.fingerprint
    assert narrator_plan.fingerprint["pitch"] == 3

    # 同数据换成角色句：情绪 / 声场 / 力度正常进指纹。
    role_plan = _plan(
        _beat(
            "b2",
            speaker_role="林澈",
            emotion="sad",
            tts_sound_effect="spacious_echo",
            tts_intensity=-20,
        )
    )
    assert role_plan is not None
    assert role_plan.emotion == "sad"
    assert role_plan.sound_effect == "spacious_echo"
    assert role_plan.intensity == -20
    assert role_plan.fingerprint["emotion"] == "sad"


# ---------------------------------------------------------------------------
# 10) Patch v4.47f：句中停顿 / 句后留白的收敛护栏
# ---------------------------------------------------------------------------


def test_short_line_rejects_new_pause_tag() -> None:
    """正文不足 10 字的短对白：AI 新增的句中停顿标签被拦截，原句不变。

    b1 带感叹号（同时命中强标点去重），b2 没有任何强标点 —— 两者分开验证，
    避免只用 b1 时短句规则被标点规则掩盖。
    """
    beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            narration="你别过来！",
            tts="你别过来！",
        ).model_dump(),
        _beat(
            "b2",
            speaker_role="林澈",
            narration="快跑啊",
            tts="快跑啊",
        ).model_dump(),
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {"insert": [{"after": "别过来", "tag": "<#0.5#>"}]},
            },
        },
        {
            "beat_id": "b2",
            "fields": {
                "tts_text": {"insert": [{"after": "快跑", "tag": "<#0.5#>"}]},
            },
        },
    ]
    updated, _ = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert "<#" not in updated[0]["tts_text"]
    assert updated[0]["tts_text"] == "你别过来！"
    assert "<#" not in updated[1]["tts_text"]
    assert updated[1]["tts_text"] == "快跑啊"


def test_heavy_punctuation_blocks_adjacent_pause_tag() -> None:
    """紧跟强标点（…… / ？）插入的停顿标签被拒绝，不制造结巴断片感。"""
    beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            narration="你说的话我全都记着呢……",
            tts="你说的话我全都记着呢……",
        ).model_dump(),
        _beat(
            "b2",
            speaker_role="林澈",
            narration="你真的不知道这件事吗？",
            tts="你真的不知道这件事吗？",
        ).model_dump(),
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {"insert": [{"after": "记着呢", "tag": "<#0.6#>"}]},
            },
        },
        {
            "beat_id": "b2",
            "fields": {
                "tts_text": {"insert": [{"after": "吗", "tag": "<#0.6#>"}]},
            },
        },
    ]
    updated, _ = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert "<#" not in updated[0]["tts_text"]
    assert "<#" not in updated[1]["tts_text"]


def test_pause_tag_budget_is_capped_per_beat_and_per_episode() -> None:
    """单句最多新增 1 个句中停顿标签，整话最多新增 5 个；人工已有的标签原样保留。"""
    # 单句塞两个停顿标签：只保留 1 个。
    single_beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            narration="他推开门看见她站在窗前一句话也没说",
            tts="他推开门看见她站在窗前一句话也没说",
        ).model_dump()
    ]
    single_decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {
                    "insert": [
                        {"after": "推开门", "tag": "<#0.4#>"},
                        {"after": "站在窗前", "tag": "<#0.4#>"},
                    ]
                },
            },
        }
    ]
    single, _ = s4b_calibrator.apply_calibration_decisions(
        single_beats, single_decisions
    )
    assert single[0]["tts_text"].count("<#0.4#>") == 1

    # 整话 10 句都提议插停顿：AI 新增总数不超过整话配额。
    episode_beats = [
        _beat(
            f"b{index}",
            speaker_role="林澈",
            narration=f"这是第{index}句台词他一句也没多说",
            tts=f"这是第{index}句台词他一句也没多说",
            panel_ids=(f"p_{index:03d}",),
        ).model_dump()
        for index in range(1, 11)
    ]
    episode_decisions = [
        {
            "beat_id": f"b{index}",
            "fields": {
                "tts_text": {"insert": [{"after": "一句", "tag": "<#0.5#>"}]},
            },
        }
        for index in range(1, 11)
    ]
    episode, _ = s4b_calibrator.apply_calibration_decisions(
        episode_beats, episode_decisions
    )
    inserted = sum(beat["tts_text"].count("<#0.5#>") for beat in episode)
    assert 0 < inserted <= s4b_calibrator.PAUSE_TAG_EPISODE_MAX

    # 人工原本就有的停顿标签严格保留，且不占用 AI 的整话配额。
    manual_beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            narration="他推开门<#0.4#>走进屋里一句话也没说",
            tts="他推开门<#0.4#>走进屋里一句话也没说",
        ).model_dump()
    ]
    manual_decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {"insert": [{"after": "走进屋里", "tag": "<#0.5#>"}]},
            },
        }
    ]
    manual, _ = s4b_calibrator.apply_calibration_decisions(
        manual_beats, manual_decisions
    )
    assert "<#0.4#>" in manual[0]["tts_text"]
    assert "<#0.5#>" in manual[0]["tts_text"]


def test_heavy_pause_after_is_capped_per_scene() -> None:
    """同一幕连续拉长重锤级留白：最多采纳 2 处，且不连着两句同时拉长。"""
    beats = [
        _beat(
            f"b{index}",
            speaker_role="林澈",
            narration=f"这是第{index}句台词",
            panel_ids=(f"p_{index:03d}",),
        ).model_dump()
        for index in range(1, 5)
    ]
    decisions = [
        {"beat_id": f"b{index}", "fields": {"pause_after_ms": 900}}
        for index in range(1, 5)
    ]
    updated, _ = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    heavy = [
        index
        for index, beat in enumerate(updated)
        if int(beat.get("pause_after_ms") or 0) >= s4b_calibrator.HEAVY_PAUSE_AFTER_MS
    ]
    assert len(heavy) == s4b_calibrator.MAX_HEAVY_PAUSE_PER_SCENE
    assert heavy[1] != heavy[0] + 1

    # 单句场景不受防扎堆影响，超大值仍按上限钳位。
    single, _ = s4b_calibrator.apply_calibration_decisions(
        [_beat("s1", speaker_role="林澈").model_dump()],
        [{"beat_id": "s1", "fields": {"pause_after_ms": 99999}}],
    )
    assert int(single[0]["pause_after_ms"]) == s4b_calibrator.PAUSE_MAX_MS


def test_pause_after_across_scene_floor_is_safe() -> None:
    """第 1 幕最后一句收到 500ms 建议：跨幕下限抬到 1150ms，且不得抛未赋值错误。

    旧实现只在「AI 主动建议 >= HEAVY_PAUSE_AFTER_MS」分支里给 scene_heavy 赋值，
    而落盘判定用的是被 _pause_floor 抬升之后的值 —— 跨幕下限把 500ms 抬到
    1150ms 时，抬升后的分支成立但 scene_heavy 从未赋值 → UnboundLocalError。
    """
    beats = [
        _beat(
            "b1",
            speaker_role="林澈",
            scene_id="s1",
            panel_ids=("p_001",),
        ).model_dump(),
        _beat(
            "b2",
            speaker_role="林澈",
            scene_id="s2",
            panel_ids=("p_002",),
        ).model_dump(),
    ]
    decisions = [{"beat_id": "b1", "fields": {"pause_after_ms": 500}}]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert int(updated[0]["pause_after_ms"]) == 1150
    assert int(updated[0]["pause_after_ms"]) == s4b_calibrator.PAUSE_CROSS_SCENE_FLOOR_MS
    # 跨幕下限抬升出来的是基准留白，不是 AI 主动拉长的重锤留白。
    assert report.field_counts.get("pause_after_ms") == 1


# ---------------------------------------------------------------------------
# 11) Patch v4.48：旁白净化（禁语气词与句中停顿，保留 [sfx:key]）
# ---------------------------------------------------------------------------
def test_narrator_rejects_ai_tts_text_proposals() -> None:
    """旁白句收到 AI 给的语气词 / 句中停顿建议时一律丢弃。"""
    beats = [
        _beat(
            "b1",
            speaker_role="narrator",
            narration="他推开门，屋里空无一人。",
        ).model_dump()
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {
                    "insert": [
                        {"after": "推开门", "tag": "(sighs)"},
                        {"after": "空无一人", "tag": "<#0.5#>"},
                    ]
                }
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    tts_text = str(updated[0].get("tts_text") or "")
    assert "(sighs)" not in tts_text
    assert "<#0.5#>" not in tts_text
    assert "他推开门" in tts_text
    # 旁白没被改过就不该计变更。
    assert report.field_counts.get("tts_text") is None


def test_narrator_strips_legacy_tags_but_keeps_inline_sfx() -> None:
    """老剧本旁白残留的语气词 / 停顿标签被剥掉，[sfx:key] 句中音效必须保留。"""
    beats = [
        _beat(
            "b1",
            speaker_role="旁白",
            narration="他推开门[sfx:door_open]走进屋里",
            tts="他(sighs)推开门<#0.5#>[sfx:door_open]走进屋里",
        ).model_dump()
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {"tts_text": {"insert": [{"after": "推开门", "tag": "(chuckle)"}]}},
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    tts_text = str(updated[0].get("tts_text") or "")
    assert "(sighs)" not in tts_text
    assert "<#0.5#>" not in tts_text
    assert "[sfx:door_open]" in tts_text
    assert "推开门" in tts_text and "走进屋里" in tts_text
    assert report.field_counts.get("tts_text") == 1
    # 字幕正文绝不可动。
    assert updated[0]["narration_text"] == "他推开门[sfx:door_open]走进屋里"


def test_narrator_keeps_locked_performance_tags() -> None:
    """人工锁定 tts_text 时，旁白的残留标签原样保留（不越权清理）。"""
    beats = [
        _beat(
            "b1",
            speaker_role="narrator",
            narration="他推开门走进屋里",
            tts="他(sighs)推开门走进屋里",
            manual_locks=["tts_text"],
        ).model_dump()
    ]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {"tts_text": {"insert": [{"after": "推开门", "tag": "(chuckle)"}]}},
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert "(sighs)" in str(updated[0].get("tts_text") or "")
    assert report.skipped_locked == 1


def test_narrator_skips_pause_proposal() -> None:
    """旁白句直接跳过 AI 的 pause_after_ms 提案（保持 S4 基准节奏）。"""
    beats = [
        _beat(
            "b1",
            speaker_role="narrator",
            narration="他推开门，屋里空无一人。",
            pause_after_ms=250,
        ).model_dump()
    ]
    decisions = [{"beat_id": "b1", "fields": {"pause_after_ms": 900}}]
    updated, report = s4b_calibrator.apply_calibration_decisions(beats, decisions)
    assert int(updated[0]["pause_after_ms"]) == 250
    assert report.field_counts.get("pause_after_ms") is None


def test_s5_plan_drops_narrator_interjection_and_pause_tags() -> None:
    """S5 兜底：旁白送音文本里的语气词 / 停顿标签被剥掉，[sfx:key] 保留。"""
    beat = _beat(
        "b1",
        speaker_role="narrator",
        narration="他推开门[sfx:door_open]走进屋里",
        tts="他(sighs)推开门<#0.5#>[sfx:door_open]走进屋里",
    )
    plan = _plan(beat)
    assert plan is not None
    spoken = str(plan.spoken)
    assert "(sighs)" not in spoken
    assert "<#0.5#>" not in spoken
    assert "[sfx:door_open]" in spoken
    # 旁白依旧禁情绪 / 声场 / 力度。
    assert plan.emotion is None
    assert plan.sound_effect is None
    assert plan.intensity is None
