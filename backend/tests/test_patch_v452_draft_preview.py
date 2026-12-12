"""PATCH v4.52：低画质快速审片草稿出片 + 一键转正式高清出片 的测试。

覆盖四块：

1. **Stage 7 草稿渲染引擎**：真跑 ffmpeg，草稿成片必须是 540×960 / 15fps，
   且音视频流都在（草稿也要听得见配音）。
2. **输出隔离与归档安全**：草稿只写 ``07_out/_draft/{episode_id}_draft.mp4``，
   正式成片与 ``exports/`` 一律不生成；只有草稿时归档必须被拒绝。
3. **分段缓存跨重跑保留**：``reset_from_stage(..., preserve_seg_cache=True)``
   保住 ``07_out/_seg_cache``，默认行为不变。
4. **Web API**：``/api/episodes/{id}/video`` 内联播放、导出端点的画质选择、
   批量打包只认正式成片、``render_status`` 字段准确、重跑请求能透传画质。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import wave
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from core.config import AppConfig, RenderConfig, VideoConfig, WorkspaceConfig
from core.manifest import ManifestManager
from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    EpisodeCatalogItem,
    RenderTimeline,
    SeriesCatalog,
    SubtitleLine,
    TimelineScene,
    save_model,
)
from stages import s7_renderer
from stages.s7_renderer import render_episode, render_timeline
from web.job_runner import JobRunner
from web.server import create_app

#: 允许用环境变量指定 ffmpeg（CI 里可能是绝对路径）。
FFMPEG_BIN = os.environ.get("S7_FFMPEG_BIN", "ffmpeg")

#: 真渲染时统一用 ultrafast 预设（断言强度不变，只是不浪费时间）。
TEST_VIDEO_PRESET = "ultrafast"

#: 真渲染用的轻量配置：x264 预设换 ultrafast + 强制 libx264（与硬件无关）。
#:
#: Patch v4.71：画幅默认改成 16:9 横屏后，本文件仍**专门锁定 9:16 竖屏**——
#: 草稿/正式两档的尺寸断言（540×960 / 1080×1920）与档位无关的逻辑在这里更有价值；
#: 横屏版式另有 tests/test_patch_v471_landscape_and_watermark.py 覆盖。
FAST_RENDER_CONFIG = AppConfig(
    video=VideoConfig(aspect_ratio="9:16", width=1080, height=1920),
    render=RenderConfig(video_preset=TEST_VIDEO_PRESET, video_encoder="libx264"),
)


# --------------------------------------------------------------------------
# 装置
# --------------------------------------------------------------------------
def _write_wav(path: Path, seconds: float, freq: float = 440.0, amp: float = 0.25) -> None:
    """写一段单声道正弦 wav。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 44100
    total = int(rate * seconds)
    frames = bytearray()
    for index in range(total):
        value = amp * math.sin(2 * math.pi * freq * index / rate)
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


def _ffprobe_stream_info(path: Path) -> dict[str, Any]:
    """读成片的分辨率 / 帧率 / 流类型。"""
    if shutil.which("ffprobe") is None:
        pytest.skip("本机没有 ffprobe")
    completed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout or "{}")


def _fps_value(rate: str) -> float:
    """把 ``"15/1"`` 这样的帧率字符串转成 float。"""
    if not rate or "/" not in rate:
        return 0.0
    num, _, den = rate.partition("/")
    try:
        return float(num) / float(den or 1)
    except ValueError:  # pragma: no cover - ffprobe 不会返回非法帧率
        return 0.0


# --------------------------------------------------------------------------
# 1. 草稿渲染：540×960 / 15fps
# --------------------------------------------------------------------------
@pytest.mark.slow
def test_draft_render_timeline_is_540x960_at_15fps(tmp_path: Path) -> None:
    """草稿成片：540×960、约 15fps，音视频流都在。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, timeline = _make_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001_draft.mp4"

    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="libx264",
        quality="draft",
    )

    assert out_path.is_file() and out_path.stat().st_size > 0
    info = _ffprobe_stream_info(out_path)
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    assert video is not None, "草稿也必须有视频流"
    assert audio is not None, "草稿也要保留配音音轨"
    assert int(video["width"]) == 540
    assert int(video["height"]) == 960
    assert 14.0 <= _fps_value(str(video.get("r_frame_rate") or "")) <= 16.0


@pytest.mark.slow
def test_final_render_still_1080x1920(tmp_path: Path) -> None:
    """正式档不受影响：仍是 1080×1920、30fps。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, timeline = _make_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"

    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin=FFMPEG_BIN,
        work_dir=tmp_path / "work",
        video_preset=TEST_VIDEO_PRESET,
        video_encoder="libx264",
        quality="final",
    )

    info = _ffprobe_stream_info(out_path)
    video = next(
        (s for s in (info.get("streams") or []) if s.get("codec_type") == "video"), None
    )
    assert video is not None
    assert int(video["width"]) == 1080
    assert int(video["height"]) == 1920


def test_draft_and_final_use_separate_segment_cache(tmp_path: Path) -> None:
    """草稿与正式的分段缓存互不污染（哈希里带 quality / fast_draft）。"""
    assert s7_renderer._DRAFT_FPS == 15
    assert s7_renderer._DRAFT_SCALE == 0.5
    assert s7_renderer._DRAFT_VIDEO_PRESET == "ultrafast"

    draft_hash = s7_renderer._compute_segment_hash(
        width=540,
        height=960,
        fps=15,
        background_blur=10,
        background_darken=0.0,
        video_encoder="libx264",
        video_preset="ultrafast",
        video_crf=26,
        video_bitrate="900k",
        video_maxrate="1400k",
        video_bufsize="1800k",
        scenes=[],
        scene_images=[],
        seg_begin_ms=0,
        subtitles=[],
        subtitle_shift_ms=0,
        cover_png=None,
        cover_duration_ms=0,
        cover_fade_in_ms=0,
        cover_fade_out_ms=0,
        outro_png=None,
        outro_duration_ms=0,
        outro_fade_in_ms=0,
        outro_fade_out_ms=0,
        quality="draft",
        fast_draft=True,
    )
    final_hash = s7_renderer._compute_segment_hash(
        width=1080,
        height=1920,
        fps=30,
        background_blur=30,
        background_darken=0.0,
        video_encoder="libx264",
        video_preset="ultrafast",
        video_crf=26,
        video_bitrate="900k",
        video_maxrate="1400k",
        video_bufsize="1800k",
        scenes=[],
        scene_images=[],
        seg_begin_ms=0,
        subtitles=[],
        subtitle_shift_ms=0,
        cover_png=None,
        cover_duration_ms=0,
        cover_fade_in_ms=0,
        cover_fade_out_ms=0,
        outro_png=None,
        outro_duration_ms=0,
        outro_fade_in_ms=0,
        outro_fade_out_ms=0,
        quality="final",
        fast_draft=False,
    )
    assert draft_hash != final_hash


def test_layout_geometry_keeps_final_constants_and_scales_draft() -> None:
    """1080×1920 正式档的安全区常量一字不变；540×960 草稿等比缩放。"""
    assert s7_renderer._layout_geometry(1080, 1920) == (
        1020,
        1220,
        180,
        1260,
        2040,
        2440,
    )
    safe_w, safe_h, safe_top, safe_zone_h, ss_w, ss_h = s7_renderer._layout_geometry(
        540, 960, fast_draft=True
    )
    assert (safe_w, safe_h, safe_top, safe_zone_h) == (510, 610, 90, 630)
    assert (ss_w, ss_h) == (510, 610), "草稿取消 2x 超采样"
    # 非草稿的缩放尺寸仍保持 2x 超采样。
    assert s7_renderer._layout_geometry(540, 960)[4:] == (1020, 1220)


# --------------------------------------------------------------------------
# 2. 输出隔离与归档安全
# --------------------------------------------------------------------------
@pytest.mark.slow
def test_draft_render_episode_only_writes_draft_output(tmp_path: Path) -> None:
    """草稿出片：只写 07_out/_draft/，正式成片与 exports/ 一律不生成。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    _episode_dir, _timeline = _make_workspace(tmp_path)

    out_path = render_episode(
        tmp_path,
        1,
        ffmpeg_bin=FFMPEG_BIN,
        config=FAST_RENDER_CONFIG,
        title="草稿测试",
        quality="draft",
    )

    out_dir = tmp_path / "episodes" / "ep_001" / "07_out"
    assert out_path.name == "ep_001_draft.mp4"
    assert out_path.parent == out_dir / "_draft"
    assert out_path.is_file() and out_path.stat().st_size > 0
    assert not (out_dir / "ep_001.mp4").exists(), "草稿绝不能写正式成片"
    assert not (tmp_path / "exports").exists(), "草稿绝不能写 exports/"

    meta = json.loads((out_dir / "render_meta.json").read_text(encoding="utf-8"))
    assert meta["latest_quality"] == "draft"
    assert meta["draft"]["width"] == 540
    assert meta["draft"]["height"] == 960
    assert meta["draft"]["fps"] == 15
    assert meta["draft"]["size_bytes"] > 0
    assert "final" not in meta or meta.get("final") is None


@pytest.mark.slow
def test_final_render_episode_writes_formal_output(tmp_path: Path) -> None:
    """正式出片：写 07_out/{ep}.mp4 并同步 exports/。"""
    if shutil.which(FFMPEG_BIN) is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    _episode_dir, _timeline = _make_workspace(tmp_path)

    out_path = render_episode(
        tmp_path,
        1,
        ffmpeg_bin=FFMPEG_BIN,
        config=FAST_RENDER_CONFIG,
        title="正式测试",
        quality="final",
    )

    out_dir = tmp_path / "episodes" / "ep_001" / "07_out"
    assert out_path == out_dir / "ep_001.mp4"
    assert out_path.is_file()
    exports = list((tmp_path / "exports").glob("EP001_*.mp4"))
    assert exports, "正式成片必须同步到 exports/"

    meta = json.loads((out_dir / "render_meta.json").read_text(encoding="utf-8"))
    assert meta["latest_quality"] == "final"
    assert meta["final"]["width"] == 1080
    assert meta["final"]["height"] == 1920


def test_archive_rejects_episode_with_only_draft(tmp_path: Path) -> None:
    """只有审片草稿时，归档必须明确拒绝（不能把草稿当正式成片清掉底图）。"""
    series_dir = tmp_path / "series"
    out_dir = series_dir / "episodes" / "ep_001" / "07_out"
    (out_dir / "_draft").mkdir(parents=True)
    (out_dir / "_draft" / "ep_001_draft.mp4").write_bytes(b"draft-bytes")

    manager = ManifestManager(series_dir, series_id="wt_test")
    with pytest.raises(FileNotFoundError) as excinfo:
        manager.archive_episode_keep_video(1)
    assert "正式高清" in str(excinfo.value)


def test_archive_cleans_draft_dir_after_formal_render(tmp_path: Path) -> None:
    """正式成片存在时，归档会连同 _draft/ 一起清掉。"""
    series_dir = tmp_path / "series"
    out_dir = series_dir / "episodes" / "ep_001" / "07_out"
    (out_dir / "_draft").mkdir(parents=True)
    (out_dir / "_draft" / "ep_001_draft.mp4").write_bytes(b"draft-bytes")
    (out_dir / "ep_001.mp4").write_bytes(b"final-bytes")

    manager = ManifestManager(series_dir, series_id="wt_test")
    summary = manager.archive_episode_keep_video(1)

    assert summary["archived"] is True
    assert not (out_dir / "_draft").exists(), "_draft 属于过程文件，归档时一并清掉"
    assert (out_dir / "ep_001.mp4").is_file(), "正式成片必须保留"


# --------------------------------------------------------------------------
# 3. 分段缓存跨重跑保留
# --------------------------------------------------------------------------
def test_reset_from_stage_preserves_segment_cache_on_request(tmp_path: Path) -> None:
    """preserve_seg_cache=True → 保住 07_out/_seg_cache。"""
    series_dir = tmp_path / "series"
    out_dir = series_dir / "episodes" / "ep_001" / "07_out"
    cache_dir = out_dir / "_seg_cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "seg_v_0123456789abcdef.mp4").write_bytes(b"segment-cache")
    (out_dir / "ep_001.mp4").write_bytes(b"old-final")

    manager = ManifestManager(series_dir, series_id="wt_test")
    manager.reset_from_stage(1, "s7_renderer", preserve_seg_cache=True)

    assert (cache_dir / "seg_v_0123456789abcdef.mp4").is_file(), "分段缓存必须保留"
    assert not (out_dir / "ep_001.mp4").exists(), "旧正式成片仍要清掉"


def test_reset_from_stage_default_clears_segment_cache(tmp_path: Path) -> None:
    """默认行为不变：分段缓存照旧被清掉。"""
    series_dir = tmp_path / "series"
    out_dir = series_dir / "episodes" / "ep_001" / "07_out"
    cache_dir = out_dir / "_seg_cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "seg_v_0123456789abcdef.mp4").write_bytes(b"segment-cache")

    manager = ManifestManager(series_dir, series_id="wt_test")
    manager.reset_from_stage(1, "s7_renderer")

    assert not (cache_dir / "seg_v_0123456789abcdef.mp4").exists()


# --------------------------------------------------------------------------
# 4. Web API
# --------------------------------------------------------------------------
def _seed_series(client, workspace: Path) -> str:
    """登记一部作品并写好 catalog（含一话）。"""
    source = workspace / "src"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (30, 60, 90)).save(source / "001.png")
    series_id = str(client.post("/api/series", json={"url": str(source)}).json()["series_id"])
    catalog = SeriesCatalog(
        series_id=series_id,
        series_title="草稿测试作品",
        list_url="",
        episodes=[
            EpisodeCatalogItem(
                episode_no=1,
                episode_id=f"{series_id}_ep_001",
                title="第一话",
                viewer_url="",
            )
        ],
    )
    save_model(catalog, workspace / series_id / "catalog.json")
    return series_id


def _episode_dir(workspace: Path, series_id: str, episode_no: int = 1) -> Path:
    return workspace / series_id / "episodes" / f"ep_{episode_no:03d}"


def _make_client(tmp_path: Path):
    from fastapi.testclient import TestClient

    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    client = TestClient(create_app(config, workspace=str(workspace)))
    return client, workspace


def test_video_endpoint_serves_draft_and_rejects_final(tmp_path: Path) -> None:
    """/video?quality=draft 能播；?quality=final 在没有正式成片时 404。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    draft_dir = _episode_dir(workspace, series_id) / "07_out" / "_draft"
    draft_dir.mkdir(parents=True)
    (draft_dir / f"{episode_id}_draft.mp4").write_bytes(b"draft-bytes")

    response = client.get(f"/api/episodes/{episode_id}/video", params={"quality": "draft"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("video/mp4")
    assert "attachment" not in response.headers.get("content-disposition", "")

    missing = client.get(f"/api/episodes/{episode_id}/video", params={"quality": "final"})
    assert missing.status_code == 404

    auto = client.get(f"/api/episodes/{episode_id}/video", params={"quality": "auto"})
    assert auto.status_code == 200, "auto 应回退到草稿版"


def test_export_endpoint_downloads_draft_with_draft_filename(tmp_path: Path) -> None:
    """导出端点：quality=draft 下载草稿，文件名带 _draft；quality=final 404。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    draft_dir = _episode_dir(workspace, series_id) / "07_out" / "_draft"
    draft_dir.mkdir(parents=True)
    (draft_dir / f"{episode_id}_draft.mp4").write_bytes(b"draft-bytes")

    response = client.get(
        f"/api/episodes/{episode_id}/export", params={"format": "mp4", "quality": "draft"}
    )
    assert response.status_code == 200
    assert "ep_001_draft.mp4" in response.headers.get("content-disposition", "")

    strict = client.get(
        f"/api/episodes/{episode_id}/export", params={"format": "mp4", "quality": "final"}
    )
    assert strict.status_code == 404


def test_export_zip_rejects_draft_only_series(tmp_path: Path) -> None:
    """只有草稿时，批量打包必须 404（草稿绝不混入交付 zip）。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    draft_dir = _episode_dir(workspace, series_id) / "07_out" / "_draft"
    draft_dir.mkdir(parents=True)
    (draft_dir / f"{episode_id}_draft.mp4").write_bytes(b"draft-bytes")

    response = client.get(f"/api/series/{series_id}/export-zip")
    assert response.status_code == 404


def test_episode_payload_reports_render_status(tmp_path: Path) -> None:
    """话次详情里的 render_status 字段准确。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    out_dir = _episode_dir(workspace, series_id) / "07_out"
    (out_dir / "_draft").mkdir(parents=True)
    (out_dir / "_draft" / f"{episode_id}_draft.mp4").write_bytes(b"draft-bytes")
    (out_dir / "render_meta.json").write_text(
        json.dumps(
            {
                "latest_quality": "draft",
                "draft": {
                    "width": 540,
                    "height": 960,
                    "fps": 15,
                    "size_bytes": 11,
                    "rendered_at": "2026-12-02T09:00:00",
                },
            }
        ),
        encoding="utf-8",
    )

    payload = client.get(f"/api/series/{series_id}").json()
    episode = next(item for item in payload["episodes"] if item["episode_id"] == episode_id)
    status = episode["render_status"]

    assert status["draft_ready"] is True
    assert status["final_ready"] is False
    assert status["latest_quality"] == "draft"
    assert status["draft_info"]["width"] == 540
    assert status["draft_info"]["height"] == 960
    assert status["final_info"] is None


def test_rerun_endpoint_forwards_quality(tmp_path: Path, monkeypatch) -> None:
    """重跑请求把 quality 透传给调度器。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"

    seen: list[dict[str, Any]] = []

    async def _fake_submit(
        self,
        series_id_,
        episode_no,
        *,
        from_stage,
        mode,
        quality="final",
        to_stage=None,
    ):
        # Patch v4.53：调度器多了一个 to_stage（单步重跑终点）关键字参数。
        seen.append(
            {
                "from_stage": from_stage,
                "mode": mode,
                "quality": quality,
                "to_stage": to_stage,
            }
        )
        return {"job_id": "job-1", "episode_id": episode_id, "status": "queued"}

    monkeypatch.setattr(JobRunner, "submit_episode", _fake_submit)

    response = client.post(
        f"/api/episodes/{episode_id}/rerun",
        json={"from_stage": "s7_renderer", "mode": "full_video", "quality": "draft"},
    )

    assert response.status_code == 200
    assert seen and seen[0]["quality"] == "draft"
    assert seen[0]["from_stage"] == "s7_renderer"
