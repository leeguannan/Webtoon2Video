"""Patch v4.55：旁白屏蔽隐式 ``fluent`` 情绪 + 逗号停顿恢复 + ``[sfx:]`` 残余空白收敛。

覆盖三条主线：

1. **模块 A**：旁白不再因为默认 ``instruction`` 含「流畅」二字而被 MiniMax
   暗中映射成 ``fluent``（连读加速、吞掉逗号气口）；
2. **模块 B**：旁白默认语速回调 1.18 → 1.08；人工锁定 ``tts_text`` 的旁白
   保留 ``<#...#>`` 停顿标签（未锁定 / AI 自动校正的旁白仍然全部剥除）；
3. **模块 C**：句中 ``[sfx:key]`` 剥离时连同残余空白一起收敛，中文不留气口、
   英文保留词间距。
"""

from __future__ import annotations

import io
import json
import math
import shutil
import struct
import wave
from pathlib import Path

import httpx
import pytest

from core.schemas import CameraMotion, ScriptBeat
from providers.tts_base import TTSResult
from providers.tts_minimax import MiniMaxTTS
from stages import s5_tts

FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="需要 ffmpeg 才能跑真实音频链路"
)

NARRATOR_INSTRUCTION = "用自然、流畅且有代入感的漫评解说语气说出"


# ---------------------------------------------------------------------------
# 造数工具
# ---------------------------------------------------------------------------


def _make_wav(seconds: float, freq: float = 440.0, rate: int = 24000) -> bytes:
    """造一段单声道正弦波 WAV（无首尾静音，方便断言精确时长）。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        count = max(1, int(seconds * rate))
        frames = bytearray()
        for index in range(count):
            sample = int(12000 * math.sin(2 * math.pi * freq * index / rate))
            frames += struct.pack("<h", sample)
        handle.writeframes(bytes(frames))
    return buf.getvalue()


async def _no_sleep(_seconds: float) -> None:
    """测试里不真的等。"""
    return None


def _beat(
    beat_id: str,
    narration: str,
    *,
    tts_text: str | None = None,
    speaker_role: str = "narrator",
    manual_locks: list[str] | None = None,
) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=narration,
        tts_text=tts_text,
        target_panel_ids=["p_001"],
        motion=CameraMotion.STATIC,
        speaker_role=speaker_role,
        emotion_instruction=NARRATOR_INSTRUCTION,
        manual_locks=manual_locks or [],
    )


class _MiniMaxLikeClient:
    """显式声明 ``infer_emotion_from_instruction`` 的假引擎（模拟 MiniMax）。"""

    model = "speech-2.8-hd"
    provider_name = "fake"
    sample_rate = 24000
    supports_native_speed = True

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.kwargs: list[dict] = []

    async def synthesize(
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
        pronunciation_tones=None,
        text_normalization: bool = True,
        subtitle_enable: bool = False,
        infer_emotion_from_instruction: bool = True,
    ) -> TTSResult:
        self.calls.append(text)
        self.kwargs.append(
            {
                "emotion": emotion,
                "infer_emotion_from_instruction": infer_emotion_from_instruction,
            }
        )
        return TTSResult(audio=_make_wav(0.3), content_type="audio/wav")


class _PlainClient:
    """不支持 ``infer_emotion_from_instruction`` 的引擎（只有 ``**kwargs``）。"""

    model = "speech-2.8-hd"
    provider_name = "fake"
    sample_rate = 24000

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.kwargs: list[dict] = []

    async def synthesize(self, text: str, instruction: str = "", **kwargs) -> TTSResult:
        self.calls.append(text)
        self.kwargs.append(dict(kwargs))
        return TTSResult(audio=_make_wav(0.3), content_type="audio/wav")


class _RecordingClient(_PlainClient):
    """记录送入引擎的文本（用于断言空白收敛）。"""

    supports_native_speed = True


def _plan(client: object, beat: ScriptBeat):
    return s5_tts._resolve_beat_synth_plan(
        client,
        beat,
        overrides={},
        voice=None,
    )


# ---------------------------------------------------------------------------
# 1. 模块 A：旁白屏蔽 instruction 触发的隐式情绪
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_minimax_narrator_blocks_instruction_emotion_inference() -> None:
    """``infer_emotion_from_instruction=False`` 时请求体绝不能出现 emotion。"""
    captured: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "data": {"audio": _make_wav(0.2, rate=32000).hex()},
                "base_resp": {"status_code": 0, "status_msg": "success"},
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = MiniMaxTTS(
        api_key="test-key",
        base_url="https://api.minimaxi.com/v1",
        http_client=http_client,
        sleep=_no_sleep,
    )
    try:
        await provider.synthesize(
            "深夜的街道空无一人",
            instruction=NARRATOR_INSTRUCTION,
            infer_emotion_from_instruction=False,
        )
    finally:
        await provider.aclose()

    assert captured, "MiniMax 请求没打出去"
    voice_setting = captured[0]["voice_setting"]
    assert "emotion" not in voice_setting, (
        "旁白不得被 instruction 关键词反推情绪（会暗中下发 fluent）"
    )

    # 默认行为不变：仍然按 instruction 关键词映射情绪。
    captured.clear()
    http_client2 = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider2 = MiniMaxTTS(
        api_key="test-key",
        base_url="https://api.minimaxi.com/v1",
        http_client=http_client2,
        sleep=_no_sleep,
    )
    try:
        await provider2.synthesize(
            "深夜的街道空无一人",
            instruction=NARRATOR_INSTRUCTION,
        )
    finally:
        await provider2.aclose()

    assert captured[0]["voice_setting"]["emotion"] == "fluent"


def test_s5_narrator_passes_no_instruction_emotion_to_minimax_and_busts_cache() -> None:
    """旁白关掉指令推断情绪并刷新旧缓存；角色句与不支持的 provider 零变化。"""
    client = _MiniMaxLikeClient()
    narrator = _beat("b_narration", "深夜的街道空无一人")
    plan = _plan(client, narrator)

    assert plan.infer_emotion_from_instruction is False
    # instruction 本身原值保留（不清空）——只是不再让它反推情绪。
    assert plan.instruction == NARRATOR_INSTRUCTION
    # 指纹带该字段 → 此前被暗中按 fluent 合成的旧缓存自动失效重配。
    assert plan.fingerprint["infer_emotion_from_instruction"] is False
    # 真正下发给 provider 的关键字里也带上。
    extra = s5_tts.acoustic_synth_kwargs(client, plan)
    assert extra["infer_emotion_from_instruction"] is False

    # 角色对白：一律保持 True，指纹一个字节都不变。
    role_plan = _plan(client, _beat("b_role", "快跑啊", speaker_role="恩彗"))
    assert role_plan.infer_emotion_from_instruction is True
    assert "infer_emotion_from_instruction" not in role_plan.fingerprint
    assert "infer_emotion_from_instruction" not in s5_tts.acoustic_synth_kwargs(
        client, role_plan
    )

    # 不支持该关键字的 provider（只有 **kwargs）：指纹与请求体都不注入。
    plain = _PlainClient()
    plain_plan = _plan(plain, narrator)
    assert plain_plan.infer_emotion_from_instruction is False
    assert "infer_emotion_from_instruction" not in plain_plan.fingerprint
    assert "infer_emotion_from_instruction" not in s5_tts.acoustic_synth_kwargs(
        plain, plain_plan
    )


# ---------------------------------------------------------------------------
# 2. 模块 B：人工锁定的旁白保留停顿标签
# ---------------------------------------------------------------------------


def test_s5_locked_narrator_keeps_manual_pause_tags_but_strips_interjections() -> None:
    """人工锁定 tts_text 的旁白保留 <#0.2#>；未锁定 / AI 校正的旁白全部剥除。"""
    client = _PlainClient()

    locked = _beat(
        "b_locked",
        "他抬起头看向窗外",
        tts_text="他<#0.2#>(sighs)抬起头看向窗外",
        manual_locks=["tts_text"],
    )
    locked_plan = _plan(client, locked)
    assert "<#0.2#>" in locked_plan.spoken, "人工锁定的停顿标签必须保留"
    assert "(sighs)" not in locked_plan.spoken, "表演性语气词仍然要剥"

    unlocked = _beat(
        "b_unlocked",
        "他抬起头看向窗外",
        tts_text="他<#0.2#>(sighs)抬起头看向窗外",
    )
    unlocked_plan = _plan(client, unlocked)
    assert "<#0.2#>" not in unlocked_plan.spoken, "未锁定的旁白不得带停顿标签"
    assert "(sighs)" not in unlocked_plan.spoken


# ---------------------------------------------------------------------------
# 3. 模块 C：句中音效剥离时的残余空白收敛
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@requires_ffmpeg
async def test_inline_sfx_strips_surrounding_spaces_without_pauses(tmp_path: Path) -> None:
    """``[sfx:key]`` 两侧的空白不能让引擎念出额外气口。"""
    audio_dir = tmp_path / "05_audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    client = _RecordingClient()
    beat = _beat(
        "b_sfx",
        "道振随即起身，将牛皮信封丢进垃圾桶，说道：",
        tts_text="道振随即起身，将[sfx:paper_rustle]牛皮信封[sfx:heavy_thud]丢进垃圾桶，说道：",
        speaker_role="道振",
    )
    await s5_tts._synthesize_beat(
        client,
        beat,
        audio_dir=audio_dir,
        overrides={},
        voice=None,
        ffmpeg_bin=FFMPEG_BIN,
        trim_silence=True,
        use_cache=True,
        write_cache=True,
        cache_records=[],
        stats_out={},
    )
    assert len(client.calls) == 1, "含句中音效的句子只合成一次（不切段拼接）"
    assert client.calls[0] == "道振随即起身，将牛皮信封丢进垃圾桶，说道："

    # 标签两侧带空格的变体：中文不留空格。
    client2 = _RecordingClient()
    beat2 = _beat(
        "b_sfx_gap",
        "道振随即起身，将牛皮信封丢进垃圾桶，说道：",
        tts_text="道振随即起身，将 [sfx:paper_rustle] 牛皮信封丢进垃圾桶，说道：",
        speaker_role="道振",
    )
    await s5_tts._synthesize_beat(
        client2,
        beat2,
        audio_dir=audio_dir,
        overrides={},
        voice=None,
        ffmpeg_bin=FFMPEG_BIN,
        trim_silence=True,
        use_cache=True,
        write_cache=True,
        cache_records=[],
        stats_out={},
    )
    assert len(client2.calls) == 1
    assert client2.calls[0] == "道振随即起身，将牛皮信封丢进垃圾桶，说道："

    # 英文：词间距必须保留（不能把两个词粘成一个）。
    client3 = _RecordingClient()
    beat3 = _beat(
        "b_sfx_en",
        "Hello world",
        tts_text="Hello [sfx:ding] world",
        speaker_role="恩彗",
    )
    await s5_tts._synthesize_beat(
        client3,
        beat3,
        audio_dir=audio_dir,
        overrides={},
        voice=None,
        ffmpeg_bin=FFMPEG_BIN,
        trim_silence=True,
        use_cache=True,
        write_cache=True,
        cache_records=[],
        stats_out={},
    )
    assert len(client3.calls) == 1
    assert client3.calls[0] == "Hello world"
