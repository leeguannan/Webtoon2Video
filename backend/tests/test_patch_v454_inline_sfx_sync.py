"""Patch v4.54：句内音效整句同步合成 + MiniMax 字级时间戳精准对齐。

覆盖三条主线：

1. **模块 A**：``TTSResult.word_timings`` 与 MiniMax ``subtitle_enable``；
2. **模块 B**：句中音效不再切段拼接（整句一次合成），落点走双层对齐；
3. **模块 B2**：只有含 ``[sfx:`` 的句子指纹升级（普通句缓存零失效）。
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

import httpx
import pytest

from core.schemas import CameraMotion, ScriptBeat
from providers.tts_base import TTSResult, WordTiming
from providers.tts_minimax import MiniMaxTTS, parse_minimax_subtitles
from stages import s5_tts

FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="需要 ffmpeg 才能跑真实音频链路"
)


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
    speaker_role: str = "恩彗",
) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=narration,
        tts_text=tts_text,
        target_panel_ids=["p_001"],
        motion=CameraMotion.STATIC,
        speaker_role=speaker_role,
    )


class _FakeClient:
    """假 TTS 引擎：按文本长度生成对应时长的正弦波。

    ``supports_subtitles=True`` 时模拟 MiniMax：支持 ``subtitle_enable`` 并
    回带字级时间戳。
    """

    model = "speech-2.8-hd"
    provider_name = "fake"
    sample_rate = 24000
    supports_subtitles = True

    def __init__(self, word_timings: tuple[WordTiming, ...] = ()) -> None:
        self.calls: list[str] = []
        self.subtitle_flags: list[bool] = []
        self._word_timings = tuple(word_timings)

    async def synthesize(self, text: str, instruction: str = "", **kwargs) -> TTSResult:
        self.calls.append(text)
        self.subtitle_flags.append(bool(kwargs.get("subtitle_enable")))
        seconds = 0.5 + 0.1 * len(text.strip())
        return TTSResult(
            audio=_make_wav(seconds),
            content_type="audio/wav",
            word_timings=self._word_timings,
        )


class _NoSubtitleClient(_FakeClient):
    """不支持字级时间戳的引擎（走加权估算兜底）。"""

    supports_subtitles = False


async def _synth(client: object, beat: ScriptBeat, audio_dir: Path):
    return await s5_tts._synthesize_beat(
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


# ---------------------------------------------------------------------------
# 1. 模块 A：MiniMax 字级字幕时间戳
# ---------------------------------------------------------------------------


def _minimax_client(handler) -> tuple[MiniMaxTTS, list[dict]]:
    captured: list[dict] = []

    def _route(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/t2a_v2"):
            captured.append(json.loads(request.content.decode("utf-8")))
            return handler(request)
        return handler(request)

    transport = httpx.MockTransport(_route)
    http_client = httpx.AsyncClient(transport=transport)
    provider = MiniMaxTTS(
        api_key="test-key",
        base_url="https://api.minimaxi.com/v1",
        http_client=http_client,
        sleep=_no_sleep,
    )
    return provider, captured


@pytest.mark.anyio
async def test_minimax_subtitle_enable_only_when_requested() -> None:
    """``subtitle_enable=True`` 才写请求体并解析字级时间戳；失败必须降级。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/t2a_v2"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "audio": _make_wav(0.2, rate=32000).hex(),
                        "subtitle_file": "https://cdn.example.com/sub.json",
                    },
                    "base_resp": {"status_code": 0, "status_msg": "success"},
                },
            )
        if request.url.path == "/sub.json":
            return httpx.Response(
                200,
                json={
                    "words": [
                        {"text": "恩", "time_begin": 0, "time_end": 100},
                        {"text": "彗", "time_begin": 100, "time_end": 260},
                        {"text": "心头一紧", "time_begin": 260, "time_end": 900},
                    ]
                },
            )
        return httpx.Response(404, text="not found")

    provider, captured = _minimax_client(handler)
    try:
        result = await provider.synthesize(
            "恩彗心头一紧", subtitle_enable=True
        )
    finally:
        await provider.aclose()

    assert captured and captured[0].get("subtitle_enable") is True
    assert captured[0].get("subtitle_type") == "word"
    assert result.audio
    assert [(item.text, item.start_ms, item.end_ms) for item in result.word_timings] == [
        ("恩", 0, 100),
        ("彗", 100, 260),
        ("心头一紧", 260, 900),
    ]

    # 不请求字幕时：请求体零变化 + 无字级时间戳。
    provider2, captured2 = _minimax_client(handler)
    try:
        result2 = await provider2.synthesize("恩彗心头一紧")
    finally:
        await provider2.aclose()
    assert "subtitle_enable" not in captured2[0]
    assert "subtitle_type" not in captured2[0]
    assert result2.word_timings == ()


@pytest.mark.anyio
async def test_minimax_subtitle_download_failure_degrades_gracefully() -> None:
    """字幕下载失败 / 结构异常时只降级为无时间戳，绝不影响音频。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/t2a_v2"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "audio": _make_wav(0.2, rate=32000).hex(),
                        "subtitle_file": "https://cdn.example.com/missing.json",
                    },
                    "base_resp": {"status_code": 0, "status_msg": "success"},
                },
            )
        return httpx.Response(500, text="boom")

    provider, _captured = _minimax_client(handler)
    try:
        result = await provider.synthesize("恩彗心头一紧", subtitle_enable=True)
    finally:
        await provider.aclose()
    assert result.audio
    assert result.word_timings == ()


def test_parse_minimax_subtitles_accepts_multiple_shapes() -> None:
    """字幕解析要兼容列表 / 多种容器键 / 多种字段名。"""

    listed = parse_minimax_subtitles(
        [{"text": "恩", "time_begin": 0, "time_end": 120}]
    )
    assert [(item.text, item.start_ms, item.end_ms) for item in listed] == [
        ("恩", 0, 120)
    ]

    aliased = parse_minimax_subtitles(
        {"words": [{"word": "彗", "begin_time": 10, "end_time": 90}]}
    )
    assert [(item.text, item.start_ms, item.end_ms) for item in aliased] == [
        ("彗", 10, 90)
    ]

    nested = parse_minimax_subtitles(
        {
            "sentences": [
                {
                    "text": "恩彗心头一紧",
                    "time_begin": 0,
                    "time_end": 900,
                    "words": [
                        {"text": "恩", "time_begin": 0, "time_end": 100},
                        {"text": "彗", "time_begin": 100, "time_end": 260},
                    ],
                }
            ]
        }
    )
    assert [item.text for item in nested] == ["恩", "彗"]

    # 空文本与非法区间一律过滤。
    assert parse_minimax_subtitles([{"text": "", "time_begin": 0, "time_end": 10}]) == ()
    assert (
        parse_minimax_subtitles([{"text": "恩", "time_begin": 300, "time_end": 100}]) == ()
    )


# ---------------------------------------------------------------------------
# 2. 模块 B：句中音效整句一次合成 + 双层落点
# ---------------------------------------------------------------------------

#: 「恩彗」二字 + 后续内容的字级时间戳。
_WORD_TIMINGS: tuple[WordTiming, ...] = (
    WordTiming(text="恩彗", start_ms=100, end_ms=400),
    WordTiming(text="心头一紧", start_ms=400, end_ms=1000),
    WordTiming(text="朴敏赫是", start_ms=1000, end_ms=1600),
    WordTiming(text="……", start_ms=1600, end_ms=1800),
)


@requires_ffmpeg
def test_mid_inline_sfx_uses_single_tts_call_and_word_timings() -> None:
    """句中音效：整句只合成 1 次，落点精确落在「恩彗」结束处。"""
    client = _FakeClient(_WORD_TIMINGS)
    spoken = "恩彗[sfx:heart_thump]心头一紧。朴敏赫是……"
    beat = _beat("b1", "恩彗心头一紧。朴敏赫是……", tts_text=spoken)
    meta, issues = asyncio.run(_synth(client, beat, Path("/tmp/v454_test_sync")))
    assert issues == []
    assert meta is not None

    # 一次合成，送进引擎的是剥掉音效标签的整句。
    assert len(client.calls) == 1
    assert client.calls[0] == "恩彗心头一紧。朴敏赫是……"
    assert "[sfx:" not in client.calls[0]
    # 支持字级时间戳的引擎才会收到 subtitle_enable。
    assert client.subtitle_flags == [True]

    # 没有旧实现那 80ms 人工静音膨胀。
    assert 1650 <= meta.duration_ms <= 1950, f"实际 {meta.duration_ms}"

    # 落点：按字级时间戳映射（“恩彗”结束于原始 400ms，首字起点 100ms，
    # 原始跨度 100→1800 共 1700ms）。
    offset = meta.inline_sfx[0].offset_ms
    assert meta.inline_sfx[0].sfx_key == "heart_thump"
    expected = round((400 - 100) * (meta.duration_ms / 1700))
    assert abs(offset - expected) <= 5, f"落点 {offset}，期望 {expected}"
    assert 0 < offset < meta.duration_ms


@requires_ffmpeg
def test_mid_inline_sfx_weighted_fallback_without_timings() -> None:
    """没有字级时间戳时：按标点与停顿权重估算落点。"""
    client = _NoSubtitleClient()
    spoken = "恩彗[sfx:heart_thump]心头一紧。朴敏赫是……"
    beat = _beat("b1", "恩彗心头一紧。朴敏赫是……", tts_text=spoken)
    meta, issues = asyncio.run(_synth(client, beat, Path("/tmp/v454_test_fallback")))
    assert issues == []
    assert meta is not None
    assert len(client.calls) == 1
    assert client.subtitle_flags == [False]

    expected = s5_tts.align_inline_sfx_offsets(spoken, meta.duration_ms)[0].offset_ms
    assert meta.inline_sfx[0].offset_ms == expected
    # 「恩彗」两字占全句权重很小 → 落点靠近句首，但绝不是 0。
    assert 0 < expected < meta.duration_ms // 2


@requires_ffmpeg
def test_explicit_pause_tag_before_inline_sfx_preserved() -> None:
    """``<#0.4#>`` 停顿标签保留给引擎，音效落点落在停顿之后。

    注意：Patch v4.48 起**旁白**会被剥掉停顿标签，所以这里必须用具名角色
    （``speaker_role="恩彗"``）来验证「角色对白保留停顿标签」这条契约。
    """
    client = _NoSubtitleClient()
    spoken = "恩彗<#0.4#>[sfx:heart_thump]心头一紧"
    beat = _beat("b1", "恩彗心头一紧。", tts_text=spoken)
    meta, issues = asyncio.run(_synth(client, beat, Path("/tmp/v454_test_pause")))
    assert issues == []
    assert meta is not None

    # 停顿标签原样送进引擎（由 MiniMax 原生处理），音效标签绝不进引擎。
    assert client.calls[0] == "恩彗<#0.4#>心头一紧"
    assert "[sfx:" not in client.calls[0]

    offset = meta.inline_sfx[0].offset_ms
    # 落点必须在 400ms 停顿之后。
    assert offset >= 400, f"落点 {offset} 应在显式停顿之后"
    assert offset < meta.duration_ms


# ---------------------------------------------------------------------------
# 3. 模块 B2：指纹平滑升级
# ---------------------------------------------------------------------------


def test_inline_sfx_fingerprint_upgrade_does_not_affect_plain_beats() -> None:
    """只有含 ``[sfx:`` 的句子指纹升级，普通句指纹一个字节都不变。"""
    client = _FakeClient()
    plain = s5_tts._resolve_beat_synth_plan(
        client,
        _beat("b1", "恩彗心头一紧。"),
        overrides={},
        voice=None,
    )
    tagged = s5_tts._resolve_beat_synth_plan(
        client,
        _beat("b2", "恩彗心头一紧。", tts_text="恩彗[sfx:heart_thump]心头一紧。"),
        overrides={},
        voice=None,
    )
    assert plain is not None and tagged is not None
    assert "inline_sfx_mode" not in plain.fingerprint
    assert tagged.fingerprint["inline_sfx_mode"] == "sync_v2"
    # 普通句的指纹载荷除自身文本外不受影响。
    assert set(plain.fingerprint) == {
        "v",
        "spoken_text",
        "voice",
        "speed",
        "native_speed",
        "tts_model",
        "provider",
        "sample_rate",
        "trim_silence",
    }
