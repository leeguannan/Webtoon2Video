"""PATCH v4.46：音效库标准化清洗 + 高频扩充 + Stage 7 时长包络护栏。

**问题**（v4.45 实测 24 条内置音效）：

* 时长跨 114 倍——``punch`` 0.29s 与 ``phone_vibrating`` 33.20s 同库；
  长素材播进句子里会贯穿好几句台词、把 BGM 一起压住；
* 响度差 24dB——``gasp`` 均值 -8.9dB、``door_open`` -32.9dB；
* ``mp3`` / ``wav`` 混装，采样率与声道不统一。

**解法**（三层，本文件逐层覆盖）：

1. ``core/sfx_normalizer.py``：入库标准化（去前导静音 → 按包络档裁剪 →
   响度归一到 -16 LUFS / 真峰 -1.5dBTP → 44.1kHz）+ ``probe_sfx_health`` 体检；
2. ``core/normalize.py``：内置曲库 24 → 40 条，每条带 ``envelope_profile``，
   旧 24 个 key 完全向后兼容，缺素材严格回落到声明的 ``fallback_key``；
3. ``stages/s7_renderer.py``：渲染期兜底——单次触发 ``inline`` 最多 1.5s、
   ``beat`` 最多 2.4s，超出即在限幅前裁断并加 180ms 尾淡出。

全部离线：纯函数 + TestClient + 临时盘面；涉及真实音频的用例走 ffmpeg，
无 ffmpeg 时自动跳过。
"""

from __future__ import annotations

import io
import math
import re
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core import normalize
from core.config import AppConfig, WorkspaceConfig
from core.normalize import (
    SFX_CUE_CATALOG,
    SFX_CUE_KEYS,
    get_effective_sfx_keys,
    sfx_fallback_key,
)
from core.schemas import AudioClipMeta, RenderTimeline, SfxEvent
from core.sfx_normalizer import (
    ENVELOPE_PROFILES,
    normalize_sfx_audio,
    probe_sfx_health,
)
from stages import s7_renderer
from web.server import create_app

FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE_BIN = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="需要 ffmpeg 才能跑真实音频处理"
)

#: v4.38 起就一直存在的 24 个标准 key（v4.46 之后必须仍是子集）。
LEGACY_24_KEYS = {
    "heart_thump",
    "door_slam",
    "door_open",
    "footstep",
    "slap",
    "punch",
    "sword_clash",
    "cloth_rustle",
    "whoosh",
    "gasp",
    "boom_hit",
    "applause",
    "crash",
    "glass_shatter",
    "thunder",
    "clock_tick",
    "page_turn",
    "phone_msg",
    "phone_ringing",
    "phone_vibrating",
    "phone_call",
    "phone_unavailable",
    "camera_shutter",
    "car_horn",
}

#: v4.46 新增的 16 个卷内高频槽位。
NEW_16_KEYS = {
    "flashback_chime",
    "tension_riser",
    "deep_impact",
    "record_scratch",
    "sparkle_ding",
    "heartbeat_fast",
    "heel_footstep",
    "typing_msg",
    "cup_clink",
    "door_lock",
    "paper_rustle",
    "rain_window",
    "sword_draw",
    "heavy_thud",
    "crowd_gasp",
    "wind_howl",
}


# ---------------------------------------------------------------------------
# 造数工具
# ---------------------------------------------------------------------------
def _tone_wav_bytes(seconds: float, *, freq: float = 440.0, rate: int = 44100) -> bytes:
    """造一段单声道正弦波 WAV（无首尾静音）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        count = max(1, int(seconds * rate))
        frames = bytearray()
        for index in range(count):
            sample = int(9000 * math.sin(2 * math.pi * freq * index / rate))
            frames += struct.pack("<h", sample)
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def _write_loud_tone(path: Path, seconds: float) -> None:
    """写一段尽量响的正弦波（做响度归一时有充足余量可压）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        count = max(1, int(seconds * 44100))
        frames = bytearray()
        for index in range(count):
            sample = int(28000 * math.sin(2 * math.pi * 220.0 * index / 44100))
            frames += struct.pack("<h", sample)
        handle.writeframes(bytes(frames))
    path.write_bytes(buffer.getvalue())


def _probe_duration_ms(path: Path) -> int:
    out = subprocess.run(
        [
            FFPROBE_BIN,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return int(round(float(out) * 1000))


def _max_volume_db(path: Path, *, start_s: float, end_s: float) -> float:
    """量某个时间窗内的峰值电平（dB），用于验证「裁断后确实没声音了」。"""
    result = subprocess.run(
        [
            FFMPEG_BIN,
            "-hide_banner",
            "-v",
            "info",
            "-i",
            str(path),
            "-af",
            f"atrim={start_s}:{end_s},volumedetect",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", result.stderr)
    assert match, result.stderr[-400:]
    return float(match.group(1))


# ---------------------------------------------------------------------------
# 1) 曲库扩充：24 → 40，旧 key 不丢、包络档合法
# ---------------------------------------------------------------------------
def test_catalog_expands_to_40_with_legacy_keys_kept() -> None:
    assert len(SFX_CUE_CATALOG) == len(SFX_CUE_KEYS) == 40
    assert LEGACY_24_KEYS.issubset(set(SFX_CUE_KEYS))
    assert NEW_16_KEYS.issubset(set(SFX_CUE_KEYS))
    assert {entry["key"] for entry in SFX_CUE_CATALOG} == set(SFX_CUE_KEYS)


def test_every_entry_declares_a_known_envelope_profile() -> None:
    for entry in SFX_CUE_CATALOG:
        profile = entry.get("envelope_profile")
        assert profile in ENVELOPE_PROFILES, f"{entry['key']} 的包络档非法：{profile!r}"


def test_new_keys_resolve_to_declared_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """盘面没有素材时，16 个新槽位必须严格回落到声明的 fallback。"""
    monkeypatch.setattr(s7_renderer, "assets_root", lambda: tmp_path / "empty")
    for key in NEW_16_KEYS:
        fallback = sfx_fallback_key(key)
        assert fallback in SFX_CUE_KEYS, f"{key} 的 fallback 不在曲库里：{fallback}"
        resolved = s7_renderer.resolve_sfx_asset(key, assets_dir=tmp_path / "empty")
        # 空盘面下连 fallback 素材也没有，这里只断言「不会凭空造出文件」。
        assert resolved is None or resolved.exists()


def test_effective_keys_expose_new_slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(s7_renderer, "assets_root", lambda: tmp_path / "empty")
    monkeypatch.setattr(normalize, "_SFX_REGISTRY_CACHE", {})
    keys = set(get_effective_sfx_keys(tmp_path / "empty"))
    assert NEW_16_KEYS.issubset(keys)
    assert LEGACY_24_KEYS.issubset(keys)


# ---------------------------------------------------------------------------
# 2) 入库标准化：超长裁断 + 响度归一 + 体检
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_normalize_audio_caps_long_material(tmp_path: Path) -> None:
    """6 秒素材走 loop_cue 档，必须被裁到 2.4s 上限内。"""
    src = tmp_path / "long.wav"
    _write_loud_tone(src, 6.0)
    dst = tmp_path / "long.norm.wav"

    assert normalize_sfx_audio(
        src,
        dst,
        category_profile="loop_cue",
        ffmpeg_bin=FFMPEG_BIN,
        ffprobe_bin=FFPROBE_BIN,
    )
    assert _probe_duration_ms(dst) <= 2450

    health = probe_sfx_health(dst, ffmpeg_bin=FFMPEG_BIN, ffprobe_bin=FFPROBE_BIN)
    assert health is not None
    assert health["warnings"] == []
    assert -18.0 <= float(health["lufs"]) <= -14.0


@requires_ffmpeg
def test_probe_flags_overlong_material(tmp_path: Path) -> None:
    src = tmp_path / "long.wav"
    _write_loud_tone(src, 6.0)
    health = probe_sfx_health(src, ffmpeg_bin=FFMPEG_BIN, ffprobe_bin=FFPROBE_BIN)
    assert health is not None
    assert health["duration_ms"] > 2500
    assert "too_long" in health["warnings"]


# ---------------------------------------------------------------------------
# 3) API：体检字段与一键标准化
# ---------------------------------------------------------------------------
def _isolate_assets(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """把整条链路的盘面指到临时目录（与 v4.45 测试同口径）。"""
    monkeypatch.setattr(s7_renderer, "assets_root", lambda: root)
    monkeypatch.setattr("web.server.assets_root", lambda: root)
    monkeypatch.setattr("core.config.assets_root", lambda: root)
    monkeypatch.setattr(normalize, "_SFX_REGISTRY_CACHE", {})


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    _isolate_assets(monkeypatch, tmp_path / "assets")
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path / "ws"))
    return TestClient(create_app(config))


def test_library_items_expose_health_fields(client: TestClient) -> None:
    items = client.get("/api/sfx-library").json()["items"]
    assert len(items) == len(SFX_CUE_CATALOG)
    for item in items:
        assert item["envelope_profile"] in ENVELOPE_PROFILES
        assert "mean_volume_db" in item
        assert "max_volume_db" in item
        assert isinstance(item["warnings"], list)


def test_normalize_endpoint_rejects_unknown_key(client: TestClient) -> None:
    # 非法 / 不存在的 key 先被合法性校验拦下（返回 400，与其它音效路由同口径）。
    resp = client.post("/api/sfx-library/not_a_real_key/normalize")
    assert resp.status_code in (400, 404)


def test_normalize_endpoint_all_reports_missing(
    client: TestClient, tmp_path: Path
) -> None:
    """空盘面下整形 all：不报错，逐 key 记 missing。"""
    resp = client.post("/api/sfx-library/all/normalize")
    assert resp.status_code == 200
    data = resp.json()
    assert data["message"]
    report = data["normalized"]
    assert isinstance(report, list) and report, "all 模式必须逐 key 返回明细"
    assert all(entry["normalized"] is False for entry in report)
    assert all(entry["reason"] == "missing" for entry in report)


@requires_ffmpeg
def test_normalize_endpoint_rewrites_single_asset(
    client: TestClient, tmp_path: Path
) -> None:
    """单 key 整形：盘面放一条 6 秒素材，接口应把它裁到档位上限内。"""
    sfx_dir = tmp_path / "assets" / s7_renderer.SFX_DIR_NAME
    sfx_dir.mkdir(parents=True, exist_ok=True)
    asset = sfx_dir / "thunder.wav"
    _write_loud_tone(asset, 6.0)

    resp = client.post("/api/sfx-library/thunder/normalize")
    assert resp.status_code == 200
    report = {entry["key"]: entry for entry in resp.json()["normalized"]}
    assert report["thunder"]["normalized"] is True
    assert _probe_duration_ms(asset) <= 2450


# ---------------------------------------------------------------------------
# 4) Stage 7 渲染期护栏：单次触发最大可播时长
# ---------------------------------------------------------------------------
class _RecordingFFmpeg:
    """替换 ``run_ffmpeg``：记录命令并造占位产物。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: object) -> str:
        self.calls.append(list(args))
        target = Path(args[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fake")
        return ""

    @property
    def filter_complex(self) -> str:
        for call in self.calls:
            if "-filter_complex" in call:
                return call[call.index("-filter_complex") + 1]
        return ""

    @property
    def joined(self) -> str:
        return " ".join(" ".join(call) for call in self.calls)


def _prepare_sfx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: str,
    material_ms: int,
) -> _RecordingFFmpeg:
    recorder = _RecordingFFmpeg()
    monkeypatch.setattr(s7_renderer, "run_ffmpeg", recorder)
    monkeypatch.setattr(s7_renderer, "probe_duration_ms", lambda *a, **k: material_ms)
    monkeypatch.setattr(s7_renderer, "_measure_audio_lufs", lambda *a, **k: -16.0)

    episode_dir = tmp_path / "episodes" / "ep_001"
    (episode_dir / "05_audio").mkdir(parents=True, exist_ok=True)
    (episode_dir / "05_audio" / "a1.wav").write_bytes(_tone_wav_bytes(1.0))

    assets = tmp_path / "assets"
    (assets / s7_renderer.SFX_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (assets / s7_renderer.SFX_DIR_NAME / "heart_thump.wav").write_bytes(
        _tone_wav_bytes(0.5)
    )

    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=6000,
        scenes=[],
        audios=[
            AudioClipMeta(
                beat_id="b1",
                audio_path="a1.wav",
                duration_ms=900,
                pause_after_ms=100,
            )
        ],
        subtitles=[],
        sfx_events=[SfxEvent(sfx_key="heart_thump", start_ms=0, source=source)],
    )
    s7_renderer._prepare_audio(
        timeline,
        episode_dir=episode_dir,
        work_dir=tmp_path / "work",
        total_s=6.0,
        bgm_path=None,
        bgm_gain_db=-8.0,
        ffmpeg_bin="ffmpeg",
        sfx_events=timeline.sfx_events,
        assets_dir=assets,
    )
    return recorder


def test_inline_sfx_chain_is_trimmed_at_1500ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _prepare_sfx(tmp_path, monkeypatch, source="inline", material_ms=6000)
    chain = recorder.filter_complex
    assert "atrim=0:1.500" in chain
    assert "asetpts=PTS-STARTPTS" in chain
    assert "afade=t=out:st=1.320:d=0.180" in chain


def test_beat_sfx_chain_is_trimmed_at_2400ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _prepare_sfx(tmp_path, monkeypatch, source="beat", material_ms=6000)
    chain = recorder.filter_complex
    assert "atrim=0:2.400" in chain
    assert "afade=t=out:st=2.220:d=0.180" in chain


def test_short_sfx_is_not_trimmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """素材本来就不超档时链路不变（不能顺手把所有音效都截一刀）。"""
    recorder = _prepare_sfx(tmp_path, monkeypatch, source="inline", material_ms=1000)
    assert "atrim=0:1.500" not in recorder.filter_complex


@requires_ffmpeg
def test_rendered_inline_sfx_silences_after_cap(tmp_path: Path) -> None:
    """真渲染：6 秒素材做 inline 音效，1.5s 之后必须彻底安静。"""
    episode_dir = tmp_path / "episodes" / "ep_001"
    (episode_dir / "05_audio").mkdir(parents=True, exist_ok=True)
    (episode_dir / "05_audio" / "a1.wav").write_bytes(_tone_wav_bytes(1.0))

    assets = tmp_path / "assets"
    sfx_dir = assets / s7_renderer.SFX_DIR_NAME
    sfx_dir.mkdir(parents=True, exist_ok=True)
    _write_loud_tone(sfx_dir / "heart_thump.wav", 6.0)

    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=6000,
        scenes=[],
        audios=[
            AudioClipMeta(
                beat_id="b1",
                audio_path="a1.wav",
                duration_ms=900,
                pause_after_ms=100,
            )
        ],
        subtitles=[],
        sfx_events=[SfxEvent(sfx_key="heart_thump", start_ms=0, source="inline")],
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    _voice, _bgm, sfx_path = s7_renderer._prepare_audio(
        timeline,
        episode_dir=episode_dir,
        work_dir=work_dir,
        total_s=6.0,
        bgm_path=None,
        bgm_gain_db=-8.0,
        ffmpeg_bin=FFMPEG_BIN,
        sfx_events=timeline.sfx_events,
        assets_dir=assets,
    )
    assert sfx_path is not None and sfx_path.exists()
    # 1.5s 处截断 + 180ms 淡出：1.8s 之后应只剩数字静音。
    assert _max_volume_db(sfx_path, start_s=1.8, end_s=6.0) < -60.0
    # 而素材开头确实有声音（否则上面的断言等于没验证任何东西）。
    assert _max_volume_db(sfx_path, start_s=0.0, end_s=1.0) > -40.0
