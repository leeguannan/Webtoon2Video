"""PATCH v4.51：Stage 7 硬件编码器探测 + 分段级内容寻址缓存的测试。

覆盖三块：

1. :func:`detect_video_encoder` 的探测/回退/缓存（用假 ``run_ffmpeg`` 驱动，
   不依赖本机有没有硬件编码器）；
2. :func:`_build_video_encode_args` 三种编码器的参数形状；
3. 真跑 ffmpeg 的增量缓存：第二遍零次分段编码、只改某段运镜时只重编那一段、
   ``render_episode`` 结束后 ``_work`` 被清而 ``_seg_cache`` 留着。

**测试机器没有硬件编码器也能跑通**：显式传 ``video_encoder="libx264"``
的用例与硬件无关；走 ``auto`` 的用例只断言「结果是三种编码器之一」。
"""

from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from core.config import AppConfig, RenderConfig
from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    RenderTimeline,
    SubtitleLine,
    TimelineScene,
    save_model,
)
from stages import s7_renderer
from stages.s7_renderer import (
    _SEG_CACHE_MAX_FILES,
    _build_video_encode_args,
    detect_video_encoder,
    render_episode,
    render_timeline,
    reset_video_encoder_cache,
)

#: 允许用环境变量指定 ffmpeg（CI 里可能是绝对路径）。
FFMPEG_BIN = os.environ.get("S7_FFMPEG_BIN", "ffmpeg")

#: 真渲染用例统一用 ultrafast 预设（断言强度不变，只是不在测试里浪费时间）。
TEST_VIDEO_PRESET = "ultrafast"

#: 真渲染时用的轻量 AppConfig：只把 x264 预设换成 ultrafast。
FAST_RENDER_CONFIG = AppConfig(render=RenderConfig(video_preset=TEST_VIDEO_PRESET))

#: 假的 ``ffmpeg -encoders`` 输出（只列 libx264 与 VideoToolbox，**没有 nvenc**）。
FAKE_ENCODER_LISTING = (
    " Encoders:\n"
    " V..... = Video\n"
    " V....D libx264             H.264 (codec h264)\n"
    " V....D h264_videotoolbox   Video H.264 via VideoToolbox (codec h264)\n"
)


@pytest.fixture(autouse=True)
def _isolated_encoder_cache():
    """每个用例前后清空编码器探测缓存（模块级 dict，跨用例会串味）。"""
    reset_video_encoder_cache()
    yield
    reset_video_encoder_cache()


# --------------------------------------------------------------------------
# 1. 编码器探测与回退
# --------------------------------------------------------------------------
def _install_fake_probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    available: tuple[str, ...] = ("libx264",),
    listing: str | None = FAKE_ENCODER_LISTING,
) -> list[str]:
    """把编码器探测换成假的，返回记录到的探测顺序列表。"""
    probed: list[str] = []

    def _fake_probe(ffmpeg_bin: str, encoder: str) -> bool:
        probed.append(encoder)
        return encoder in available

    monkeypatch.setattr(s7_renderer, "_encoder_probe", _fake_probe)
    monkeypatch.setattr(s7_renderer, "_ffmpeg_encoder_listing", lambda _bin: listing)
    return probed


def test_auto_falls_back_to_libx264_when_all_probes_fail(monkeypatch) -> None:
    """auto：硬件编码器全挂 → 回退 libx264（前提是 libx264 自己能空测通过）。"""
    probed = _install_fake_probe(monkeypatch, available=("libx264",))

    assert detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto") == "libx264"
    # VideoToolbox → NVENC → libx264，顺序探测。
    assert probed == ["h264_videotoolbox", "h264_nvenc", "libx264"]


def test_explicit_hardware_encoder_falls_back_with_warning(
    monkeypatch, capsys
) -> None:
    """显式指定硬件编码器但探测失败 → 打印告警并回退 libx264。"""
    _install_fake_probe(monkeypatch, available=("libx264",))

    resolved = detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="h264_videotoolbox")
    captured = capsys.readouterr()

    assert resolved == "libx264"
    assert "警告" in captured.err
    assert "h264_videotoolbox" in captured.err


def test_explicit_libx264_skips_probe(monkeypatch) -> None:
    """显式指定 libx264 → 直接返回，一次探测都不做。"""

    def _boom(*_args, **_kwargs):
        raise AssertionError("显式 libx264 不该触发探测")

    monkeypatch.setattr(s7_renderer, "_encoder_probe", _boom)
    monkeypatch.setattr(s7_renderer, "_ffmpeg_encoder_listing", _boom)

    assert detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="libx264") == "libx264"


def test_auto_prefers_videotoolbox_when_probe_passes(monkeypatch) -> None:
    """auto：VideoToolbox 空测通过 → 直接采用，不去试 NVENC。"""
    probed = _install_fake_probe(
        monkeypatch, available=("h264_videotoolbox", "libx264")
    )

    resolved = detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto")
    assert resolved == "h264_videotoolbox"
    assert probed == ["h264_videotoolbox"]


def test_probe_result_is_cached_per_ffmpeg_and_preferred(monkeypatch) -> None:
    """同一 ``(ffmpeg_bin, preferred)`` 只探测一次（进程内缓存）。"""
    probed = _install_fake_probe(monkeypatch, available=("libx264",))

    first = detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto")
    before = len(probed)
    second = detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto")

    assert first == second == "libx264"
    assert len(probed) == before, "第二次命中缓存，不该再探测"


def test_probe_mechanism_failure_falls_back_without_raising(
    monkeypatch, capsys
) -> None:
    """ffmpeg 起不来（探测机制失败）→ 告警 + 回退 libx264，不抛异常。"""
    _install_fake_probe(monkeypatch, available=("libx264",), listing=None)

    resolved = detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto")
    captured = capsys.readouterr()

    assert resolved == "libx264"
    assert "警告" in captured.err


def test_libx264_probe_failure_raises(monkeypatch) -> None:
    """ffmpeg 正常但连 libx264 都测不过 → 抛 RuntimeError（渲染必然失败）。"""
    _install_fake_probe(monkeypatch, available=())

    with pytest.raises(RuntimeError):
        detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto")


def test_detect_video_encoder_on_real_machine() -> None:
    """真机探测：结果必须是三种编码器之一（有没有硬件都能过）。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实探测")
    resolved = detect_video_encoder(ffmpeg_bin=FFMPEG_BIN, preferred="auto")
    assert resolved in ("h264_videotoolbox", "h264_nvenc", "libx264")


# --------------------------------------------------------------------------
# 2. 编码参数拼装
# --------------------------------------------------------------------------
def test_libx264_args_match_legacy_parameters() -> None:
    """libx264：参数与历史链路逐字一致（码率档 + aq-mode=3）。"""
    args = _build_video_encode_args(
        "libx264",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate="5500k",
        video_bufsize="7000k",
        video_crf=17,
    )
    joined = " ".join(args)
    assert "-c:v libx264" in joined
    assert "-pix_fmt yuv420p" in joined
    assert "-preset medium" in joined
    assert "-b:v 3500k" in joined
    assert "-minrate 2500k" in joined
    assert "-maxrate 5500k" in joined
    assert "-bufsize 7000k" in joined
    assert "-x264-params aq-mode=3" in joined
    assert "-crf" not in joined


def test_libx264_args_use_crf_when_no_bitrate() -> None:
    """没有码率时回落到 CRF。"""
    args = _build_video_encode_args(
        "libx264",
        video_preset="medium",
        video_bitrate=None,
        video_maxrate=None,
        video_bufsize=None,
        video_crf=20,
    )
    joined = " ".join(args)
    assert "-crf 20" in joined
    assert "-b:v" not in joined


def test_videotoolbox_args_never_carry_x264_only_flags() -> None:
    """VideoToolbox：严禁 ``-preset`` / ``-x264-params`` / ``-crf``。"""
    args = _build_video_encode_args(
        "h264_videotoolbox",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate="5500k",
        video_bufsize="7000k",
        video_crf=17,
    )
    joined = " ".join(args)
    assert "-c:v h264_videotoolbox" in joined
    assert "-pix_fmt yuv420p" in joined
    assert "-profile:v high" in joined
    assert "-allow_sw 1" in joined
    assert "-b:v 3500k" in joined
    assert "-maxrate 5500k" in joined
    assert "-bufsize 7000k" in joined
    assert "-preset" not in joined
    assert "-x264-params" not in joined
    assert "-crf" not in joined


def test_videotoolbox_uses_qscale_without_bitrate() -> None:
    """VideoToolbox 没有码率时用 ``-q:v 65``。"""
    args = _build_video_encode_args(
        "h264_videotoolbox",
        video_preset="medium",
        video_bitrate=None,
        video_maxrate=None,
        video_bufsize=None,
        video_crf=17,
    )
    assert "-q:v 65" in " ".join(args)
    assert "-b:v" not in args


def test_nvenc_args_use_its_own_preset_and_rate_control() -> None:
    """NVENC：``-preset p4 -rc vbr -cq 19``（与 x264 的 preset 无关）。"""
    args = _build_video_encode_args(
        "h264_nvenc",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate="5500k",
        video_bufsize="7000k",
        video_crf=17,
    )
    joined = " ".join(args)
    assert "-c:v h264_nvenc" in joined
    assert "-preset p4" in joined
    assert "-rc vbr" in joined
    assert "-cq 19" in joined
    assert "-b:v 3500k" in joined
    assert "-maxrate 5500k" in joined
    assert "-bufsize 7000k" in joined


def test_unknown_encoder_falls_back_to_libx264() -> None:
    """未知编码器按 libx264 处理（宁可慢也不出片）。"""
    args = _build_video_encode_args(
        "h264_something_else",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate=None,
        video_bufsize=None,
        video_crf=17,
    )
    assert "-c:v libx264" in " ".join(args)


# --------------------------------------------------------------------------
# 3. 缓存淘汰
# --------------------------------------------------------------------------
def test_prune_segment_cache_removes_least_recently_used(tmp_path: Path) -> None:
    """淘汰：按访问时间排序，超出上限的先删最久未访问的。"""
    cache_dir = tmp_path / "_seg_cache"
    cache_dir.mkdir()
    files: list[Path] = []
    for index in range(5):
        path = cache_dir / f"seg_v_{index:032x}.mp4"
        path.write_bytes(b"payload")
        stamp = 1_000_000 + index * 100
        os.utime(path, (stamp, stamp))
        files.append(path)

    removed = s7_renderer._prune_segment_cache(cache_dir, limit=2)

    assert removed == files[:3]
    assert sorted(p.name for p in cache_dir.glob("seg_v_*.mp4")) == sorted(
        path.name for path in files[3:]
    )


def test_prune_keeps_protected_files(tmp_path: Path) -> None:
    """``keep`` 里的文件本轮正在用，永不淘汰。"""
    cache_dir = tmp_path / "_seg_cache"
    cache_dir.mkdir()
    old = cache_dir / "seg_v_0.mp4"
    new = cache_dir / "seg_v_1.mp4"
    old.write_bytes(b"a")
    new.write_bytes(b"b")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))

    s7_renderer._prune_segment_cache(cache_dir, limit=1, keep=[old])

    assert old.is_file()
    assert not new.is_file()


def test_segment_cache_limit_constant() -> None:
    """缓存上限常量 = 160 个分段文件。"""
    assert _SEG_CACHE_MAX_FILES == 160


# --------------------------------------------------------------------------
# 4. 真跑 ffmpeg：增量缓存
# --------------------------------------------------------------------------
def _write_wav(path: Path, seconds: float, freq: float = 440.0, amp: float = 0.25) -> None:
    """写一段单声道正弦 wav。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 44100
    total = int(rate * seconds)
    frames = bytearray()
    for i in range(total):
        value = amp * math.sin(2 * math.pi * freq * i / rate)
        frames += struct.pack("<h", int(value * 32767))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


def _write_panel(path: Path, color: tuple[int, int, int]) -> None:
    """写一张 800×1400 的面板图。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (800, 1400), (18, 22, 38))
    draw = ImageDraw.Draw(image)
    draw.rectangle([80, 160, 720, 1240], fill=color)
    image.save(path)


def _write_subtitle_png(path: Path) -> None:
    """写一张 1080×1920 的 RGBA 字幕图（底部一块纯红色块）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rectangle([300, 1500, 780, 1700], fill=(255, 0, 0, 255))
    image.save(path)


def _make_workspace(root: Path, *, scene_count: int = 6, duration_ms: int = 400):
    """造一话的 Stage 6 产物（时间轴 + 字幕 PNG + 面板 + 音频）。"""
    episode_dir = root / "episodes" / "ep_001"
    plan_dir = episode_dir / "06_plan"
    (plan_dir / "subtitles").mkdir(parents=True, exist_ok=True)
    (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
    (episode_dir / "05_audio").mkdir(parents=True, exist_ok=True)

    scenes: list[TimelineScene] = []
    audios: list[AudioClipMeta] = []
    subtitles: list[SubtitleLine] = []
    for index in range(scene_count):
        name = f"{index + 1:03d}"
        _write_panel(
            episode_dir / "02_panels" / f"panel_{name}.png",
            ((index * 17) % 200 + 20, 60, 120),
        )
        _write_wav(episode_dir / "05_audio" / f"a{name}.wav", 0.3, 300.0 + index * 5)
        _write_subtitle_png(plan_dir / "subtitles" / f"{index + 1:04d}.png")
        start = index * duration_ms
        scenes.append(
            TimelineScene(
                scene_index=index,
                beat_id=f"beat_{name}",
                panel_id=f"panel_{name}",
                image_path=f"02_panels/panel_{name}.png",
                start_ms=start,
                end_ms=start + duration_ms,
                duration_ms=duration_ms,
                motion=CameraMotion.ZOOM_IN,
            )
        )
        audios.append(
            AudioClipMeta(
                beat_id=f"beat_{name}",
                audio_path=f"a{name}.wav",
                duration_ms=300,
                pause_after_ms=100,
            )
        )
        subtitles.append(
            SubtitleLine(
                index=index + 1,
                beat_id=f"beat_{name}",
                text=f"第{index + 1}句",
                start_ms=start,
                end_ms=start + duration_ms,
            )
        )

    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=scene_count * duration_ms,
        scenes=scenes,
        audios=audios,
        subtitles=subtitles,
    )
    save_model(timeline, plan_dir / "timeline.json")
    return episode_dir, timeline


def _count_video_only_segment_calls(calls: list[list[str]]) -> int:
    """统计「纯视频流分段编码」的调用次数（命令里带 ``-an``）。"""
    return sum(1 for call in calls if "-an" in call)


def _segment_hashes_from_calls(calls: list[list[str]]) -> list[str]:
    """从纯视频流分段编码调用里取出段哈希（临时文件名 ``{hash}.tmp.mp4``）。

    调用顺序即分段顺序。
    """
    hashes: list[str] = []
    for call in calls:
        if "-an" not in call:
            continue
        name = Path(call[-1]).name
        if name.endswith(".tmp.mp4"):
            hashes.append(name[: -len(".tmp.mp4")])
    return hashes


def _ffprobe_duration_ms(path: Path) -> int:
    """用 ffprobe 读成片时长（毫秒）。"""
    if shutil.which("ffprobe") is None:
        pytest.skip("本机没有 ffprobe")
    completed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return round(float(completed.stdout.strip()) * 1000)


@pytest.mark.slow
def test_second_render_hits_segment_cache_entirely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二遍渲染：全部分段命中缓存，零次视频编码。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, timeline = _make_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"
    cache_dir = tmp_path / "out" / "_seg_cache"

    calls: list[list[str]] = []
    real_run_ffmpeg = s7_renderer.run_ffmpeg

    def _counting(args, *, ffmpeg_bin="ffmpeg", timeout_s=3600):
        calls.append(list(args))
        return real_run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin, timeout_s=timeout_s)

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _counting)

    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="libx264",
    )

    cached = sorted(cache_dir.glob("seg_v_*.mp4"))
    assert len(cached) == 2, "6 个场景应切成 2 段"
    assert out_path.is_file() and out_path.stat().st_size > 0
    first_round_calls = _count_video_only_segment_calls(calls)
    assert first_round_calls == 2

    # 第二遍：同样的内容 → 全段命中，零次分段编码。
    calls.clear()
    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="libx264",
    )

    assert _count_video_only_segment_calls(calls) == 0
    assert sorted(cache_dir.glob("seg_v_*.mp4")) == cached
    assert out_path.is_file() and out_path.stat().st_size > 0


@pytest.mark.slow
def test_changing_one_scene_motion_reencodes_only_its_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只改第 2 段里某场景的运镜 → 第 1 段命中缓存，只重编第 2 段。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, timeline = _make_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"
    cache_dir = tmp_path / "out" / "_seg_cache"

    calls: list[list[str]] = []
    real_run_ffmpeg = s7_renderer.run_ffmpeg

    def _counting(args, *, ffmpeg_bin="ffmpeg", timeout_s=3600):
        calls.append(list(args))
        return real_run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin, timeout_s=timeout_s)

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _counting)

    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="libx264",
    )
    cached_before = {path.name for path in cache_dir.glob("seg_v_*.mp4")}
    assert len(cached_before) == 2
    first_round_hashes = _segment_hashes_from_calls(calls)
    assert len(first_round_hashes) == 2
    seg1 = cache_dir / f"seg_v_{first_round_hashes[0]}.mp4"
    seg2_old = cache_dir / f"seg_v_{first_round_hashes[1]}.mp4"
    seg1_mtime_before = seg1.stat().st_mtime
    seg2_old_mtime = seg2_old.stat().st_mtime

    # 第 2 段 = 场景 4/5（_MAX_SCENES_PER_SEGMENT = 4）：改场景 4 的运镜。
    scenes = list(timeline.scenes)
    scenes[4] = scenes[4].model_copy(update={"motion": CameraMotion.ZOOM_OUT})
    changed = timeline.model_copy(update={"scenes": scenes})

    calls.clear()
    render_timeline(
        changed,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="libx264",
    )

    # 只有第 2 段被重编（1 次纯视频流分段编码）。
    assert _count_video_only_segment_calls(calls) == 1
    second_round_hashes = _segment_hashes_from_calls(calls)
    assert len(second_round_hashes) == 1
    assert second_round_hashes[0] != first_round_hashes[1], "第 2 段换了内容 → 新哈希"

    cached_after = {path.name for path in cache_dir.glob("seg_v_*.mp4")}
    assert len(cached_after) == 3, "第 1 段复用 + 第 2 段新生成 = 3 个缓存文件"
    assert cached_before <= cached_after, "旧的第 2 段缓存仍在（未达淘汰上限）"
    assert len(cached_after - cached_before) == 1

    # 第 1 段命中缓存 → os.utime 刷新访问时间（mtime 变化）；
    # 第 2 段未命中 → 旧文件原样躺着（mtime 不变）。
    assert seg1.is_file()
    assert seg1.stat().st_mtime > seg1_mtime_before, "第 1 段命中缓存应被 os.utime 刷新"
    assert seg2_old.stat().st_mtime == seg2_old_mtime, "第 2 段未命中，旧缓存不该被动"


@pytest.mark.slow
def test_render_episode_keeps_cache_and_clears_work_dir(tmp_path: Path) -> None:
    """``render_episode`` 结束后 ``07_out/_work`` 被清，``07_out/_seg_cache`` 留着。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, _timeline = _make_workspace(tmp_path)

    out_path = render_episode(
        tmp_path,
        1,
        ffmpeg_bin=FFMPEG_BIN,
        config=FAST_RENDER_CONFIG,
        title="缓存测试",
    )

    out_dir = tmp_path / "episodes" / "ep_001" / "07_out"
    assert out_path.is_file() and out_path.stat().st_size > 0
    assert not (out_dir / "_work").exists(), "_work 必须被清掉"
    cache_dir = out_dir / "_seg_cache"
    assert cache_dir.is_dir(), "_seg_cache 必须留在 _work 之外"
    assert len(list(cache_dir.glob("seg_v_*.mp4"))) == 2


@pytest.mark.slow
def test_hardware_encoder_failure_falls_back_to_libx264(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """硬件编码分段失败 → 打印一次告警并整轮降级 libx264 重跑全部分段。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, timeline = _make_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"

    monkeypatch.setattr(
        s7_renderer, "detect_video_encoder", lambda **_kwargs: "h264_videotoolbox"
    )

    real_render_segment = s7_renderer._render_segment
    seen: list[str] = []

    def _flaky(**kwargs):
        encoder = str(kwargs.get("video_encoder"))
        seen.append(encoder)
        if encoder != "libx264":
            raise s7_renderer.RenderError("mock：VideoToolbox 渲染失败")
        return real_render_segment(**kwargs)

    monkeypatch.setattr(s7_renderer, "_render_segment", _flaky)

    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="h264_videotoolbox",
    )
    captured = capsys.readouterr()

    assert "整轮降级" in captured.err, "必须打印一条降级告警"
    assert captured.err.count("整轮降级") == 1, "降级告警只打印一次"
    # 首个分段失败即整轮降级：只试一次硬件编码，然后全部分段用 libx264 重跑。
    assert seen.count("h264_videotoolbox") == 1, "硬件失败后立即整轮降级，不逐段重试"
    assert seen.count("libx264") == 2, "降级后全部分段都重跑了 libx264"
    assert out_path.is_file() and out_path.stat().st_size > 0


@pytest.mark.slow
def test_videotoolbox_render_produces_playable_video(tmp_path: Path) -> None:
    """本机有 VideoToolbox 时，硬件编码链路能跑通并出可播放的成片。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    resolved = detect_video_encoder(ffmpeg_bin=FFMPEG_BIN, preferred="auto")
    if resolved != "h264_videotoolbox":
        pytest.skip(f"本机没有可用的 VideoToolbox（探测结果 {resolved}）")

    episode_dir, timeline = _make_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"
    cache_dir = tmp_path / "out" / "_seg_cache"

    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="h264_videotoolbox",
    )

    assert out_path.is_file() and out_path.stat().st_size > 0
    cached = sorted(cache_dir.glob("seg_v_*.mp4"))
    assert len(cached) == 2

    duration_ms = _ffprobe_duration_ms(out_path)
    assert abs(duration_ms - timeline.total_duration_ms) <= 300, (
        f"成片时长 {duration_ms}ms 与时间轴 {timeline.total_duration_ms}ms 偏差过大"
    )
