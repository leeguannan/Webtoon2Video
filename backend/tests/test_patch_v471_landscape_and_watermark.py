"""PATCH v4.71 —— 16:9 横屏成片 / 纯黑底 / 免责水印 / 发布封面图。

覆盖四块：

1. **配置契约**：默认画幅 16:9（1920×1080），两种声明各自按宽高比校验，
   免责水印与横屏背景色默认值存在。
2. **版式几何**：``_layout_geometry`` 横屏主画面 1360×900 居中、草稿档按 0.5
   等比、竖屏分支逐字不变；Stage 6 ``subtitle_layout`` 横/竖两套字幕口径。
3. **Pillow 侧**：横屏封页底图走纯黑 contain（不再高斯模糊）、免责水印是
   透明 PNG 且真的画了字、发布封面图必须带已确认标题才肯渲染。
4. **Stage 7 + API**：横屏真渲染产出 1920×1080 且叠上水印不报错；
   ``/publish-covers/*`` 三端点（生成 / 查询 / 下载）走完整流程。

所有网络交互都在 TestClient 内部完成，**不发起任何真实外网请求**。
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image

from core.branding_render import (
    LANDSCAPE_BRANDING_SLOTS,
    EpisodeRenderOptions,
    SeriesBrandingConfig,
    fit_image_to_canvas,
    render_disclaimer_overlay,
    render_publish_cover_image,
    resolve_effective_branding,
)
from core.config import (
    AppConfig,
    CoverTextSpec,
    RenderConfig,
    SeriesConfig,
    VideoConfig,
    WorkspaceConfig,
)
from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    RenderTimeline,
    SubtitleLine,
    TimelineScene,
    save_model,
)
from stages.s6_timeline import subtitle_layout
from stages.s7_parts.s7_filters import (
    LANDSCAPE_SAFE_BOX_HEIGHT,
    LANDSCAPE_SAFE_TOP,
    LANDSCAPE_SAFE_WIDTH,
    LANDSCAPE_SAFE_ZONE_HEIGHT,
    LANDSCAPE_SS_HEIGHT,
    LANDSCAPE_SS_WIDTH,
    SAFE_BOX_HEIGHT,
    SAFE_WIDTH,
    SS_HEIGHT,
    SS_WIDTH,
    _layout_geometry,
    _pan_axis_expressions,
    _pan_plan,
)
from stages.s7_renderer import render_timeline
from web.server import create_app

FFMPEG_BIN = "ffmpeg"
FFPROBE_BIN = "ffprobe"


def _has_binary(name: str) -> bool:
    import shutil

    return shutil.which(name) is not None


needs_ffmpeg = pytest.mark.skipif(
    not (_has_binary(FFMPEG_BIN) and _has_binary(FFPROBE_BIN)),
    reason="本机没有 ffmpeg/ffprobe",
)


# ---------------------------------------------------------------------------
# 1. 配置契约
# ---------------------------------------------------------------------------
def test_default_video_config_is_landscape_1080p() -> None:
    config = AppConfig()
    assert config.video.aspect_ratio == "16:9"
    assert (config.video.width, config.video.height, config.video.fps) == (1920, 1080, 30)
    assert config.video.disclaimer_enabled is True
    assert config.video.disclaimer_text == "故事纯属虚构 切勿带入现实"
    assert config.video.landscape_bg_color == "#000000"


def test_video_config_aspect_ratio_validation_both_ways() -> None:
    # 16:9 声明 + 竖屏尺寸 → 报错。
    with pytest.raises(ValueError):
        VideoConfig(aspect_ratio="16:9", width=1080, height=1920)
    # 9:16 声明 + 横屏尺寸 → 报错。
    with pytest.raises(ValueError):
        VideoConfig(aspect_ratio="9:16", width=1920, height=1080)
    # 合法组合照常通过。
    portrait = VideoConfig(aspect_ratio="9:16", width=1080, height=1920)
    assert (portrait.width, portrait.height) == (1080, 1920)


def test_series_branding_has_landscape_slots_and_text_spec() -> None:
    branding = SeriesBrandingConfig()
    assert branding.cover_landscape_image is None
    assert branding.outro_continue_landscape_image is None
    assert branding.outro_final_landscape_image is None
    # 横屏文字基准字号更大（1920 宽画布），且与竖屏各自独立。
    assert branding.cover_landscape_text.font_size == 96
    assert branding.cover_text.font_size == 72
    assert LANDSCAPE_BRANDING_SLOTS == (
        "cover_landscape",
        "outro_continue_landscape",
        "outro_final_landscape",
    )


def test_series_config_disclaimer_override_field() -> None:
    assert SeriesConfig().disclaimer_text is None
    assert SeriesConfig(disclaimer_text="").disclaimer_text == ""


# ---------------------------------------------------------------------------
# 2. 版式几何
# ---------------------------------------------------------------------------
def test_landscape_layout_geometry() -> None:
    safe_w, safe_h, safe_top, safe_zone_h, ss_w, ss_h = _layout_geometry(1920, 1080)
    assert (safe_w, safe_h) == (LANDSCAPE_SAFE_WIDTH, LANDSCAPE_SAFE_BOX_HEIGHT)
    assert (safe_top, safe_zone_h) == (LANDSCAPE_SAFE_TOP, LANDSCAPE_SAFE_ZONE_HEIGHT)
    assert (ss_w, ss_h) == (LANDSCAPE_SS_WIDTH, LANDSCAPE_SS_HEIGHT)
    # 主画面不超出画面宽度，字幕区仍留在底部。
    assert safe_w < 1920
    assert safe_top + safe_zone_h < 1080


def test_landscape_draft_layout_scales_to_half() -> None:
    full = _layout_geometry(1920, 1080)
    draft = _layout_geometry(960, 540, fast_draft=True)
    assert draft[0] == full[0] // 2
    assert draft[1] == full[1] // 2
    # 草稿档取消 2x 超采样：ss 与 safe 同尺寸。
    assert (draft[4], draft[5]) == (draft[0], draft[1])


def test_portrait_layout_geometry_unchanged() -> None:
    # 1080×1920 走现网常量，历史行为逐字不变。
    assert _layout_geometry(1080, 1920) == (1020, 1220, 180, 1260, 2040, 2440)


def test_subtitle_layout_landscape_vs_portrait() -> None:
    landscape = subtitle_layout(1920, 1080)
    assert landscape[0] < 56  # 横屏字号更小
    assert landscape[3] == landscape[4] == 160  # 左右留黑区
    assert subtitle_layout(1080, 1920) == (56, 250, 65, 65, 65)
    # 显式传入优先。
    assert subtitle_layout(1920, 1080, font_size=60)[0] == 60


# ---------------------------------------------------------------------------
# 3. Pillow 侧：纯黑底 / 水印 / 发布封面
# ---------------------------------------------------------------------------
def _write_image(path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def test_fit_image_to_canvas_landscape_uses_pure_black_padding(tmp_path: Path) -> None:
    # 竖版源图贴到横屏画布：左右必须是纯黑（不再做模糊柔暗垫底）。
    source = _write_image(tmp_path / "src.png", (600, 1200), (200, 40, 40))
    canvas = fit_image_to_canvas(source, width=1920, height=1080)
    assert canvas.size == (1920, 1080)
    assert canvas.getpixel((4, 4)) == (0, 0, 0)
    assert canvas.getpixel((1915, 1075)) == (0, 0, 0)
    # 居中区域是源图颜色。
    assert canvas.getpixel((960, 540))[:3] == (200, 40, 40)


def test_fit_image_to_canvas_portrait_keeps_blur_background(tmp_path: Path) -> None:
    source = _write_image(tmp_path / "src.png", (1600, 900), (30, 90, 30))
    canvas = fit_image_to_canvas(source, width=1080, height=1920)
    assert canvas.size == (1080, 1920)
    # 上下是被压暗的模糊底（不是纯黑）。
    top = canvas.getpixel((4, 4))
    assert top != (0, 0, 0)
    assert max(top) < 120


def test_render_disclaimer_overlay_writes_transparent_png(tmp_path: Path) -> None:
    out = render_disclaimer_overlay(
        "故事纯属虚构 切勿带入现实", tmp_path / "disc.png", width=1920, height=1080
    )
    assert out.is_file()
    with Image.open(out) as image:
        assert image.mode == "RGBA"
        assert image.size == (1920, 1080)
        # 左上角字区有像素，右下角完全透明（不遮挡画面）。
        assert image.getpixel((40, 30))[3] > 0
        assert image.getpixel((1900, 1060))[3] == 0


def test_render_publish_cover_requires_confirmed_title(tmp_path: Path) -> None:
    source = _write_image(tmp_path / "src.png", (1920, 1080), (20, 20, 20))
    with pytest.raises(ValueError):
        render_publish_cover_image(
            source,
            tmp_path / "out.png",
            episode_no=1,
            cover_text=CoverTextSpec(),
            confirmed_title="   ",
            target_width=1920,
            target_height=1080,
        )


@pytest.mark.parametrize(
    ("width", "height"),
    [(1080, 1920), (1920, 1080)],
)
def test_render_publish_cover_image_outputs_target_size(
    tmp_path: Path, width: int, height: int
) -> None:
    source = _write_image(tmp_path / "src.png", (1080, 1920), (90, 40, 10))
    out = render_publish_cover_image(
        source,
        tmp_path / "cover.png",
        episode_no=12,
        cover_text=CoverTextSpec(font_size=88),
        confirmed_title="雨夜里的陌生来客",
        target_width=width,
        target_height=height,
    )
    with Image.open(out) as image:
        assert image.size == (width, height)


def test_resolve_effective_branding_landscape_never_borrows_portrait(
    tmp_path: Path,
) -> None:
    series_dir = tmp_path / "series"
    _write_image(series_dir / "assets/branding/cover.png", (1080, 1920), (10, 10, 10))
    series_config = SeriesConfig(
        branding=SeriesBrandingConfig(cover_image="assets/branding/cover.png")
    )
    episode_options = EpisodeRenderOptions()

    landscape = resolve_effective_branding(
        series_config, episode_options, series_dir, is_landscape=True
    )
    assert landscape.cover_enabled is False  # 没上传横屏封面就绝不硬顶
    assert landscape.cover_image_path is None

    portrait = resolve_effective_branding(
        series_config, episode_options, series_dir, is_landscape=False
    )
    assert portrait.cover_enabled is True
    assert portrait.cover_text is series_config.branding.cover_text


# ---------------------------------------------------------------------------
# 4. Stage 7 横屏真渲染 + 发布封面 API
# ---------------------------------------------------------------------------
def _write_wav(path: Path, seconds: float, freq: float = 440.0) -> None:
    import math
    import struct
    import wave

    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 44100
    frames = bytearray()
    for i in range(int(rate * seconds)):
        value = 0.25 * math.sin(2 * math.pi * freq * i / rate)
        frames += struct.pack("<h", int(value * 32767))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


def _make_landscape_timeline(tmp_path: Path) -> tuple[Path, RenderTimeline]:
    episode_dir = tmp_path / "episodes" / "ep_001"
    plan_dir = episode_dir / "06_plan"
    (plan_dir / "subtitles").mkdir(parents=True, exist_ok=True)
    (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
    (episode_dir / "05_audio").mkdir(parents=True, exist_ok=True)

    _write_image(episode_dir / "02_panels/panel_001.png", (1600, 900), (200, 50, 50))
    _write_wav(episode_dir / "05_audio/a1.wav", 0.8, 300.0)
    # 横屏字幕 PNG：Stage 6 在 1920×1080 下产出的整帧透明图。
    Image.new("RGBA", (1920, 1080), (0, 0, 0, 0)).save(plan_dir / "subtitles/0001.png")

    scene = TimelineScene(
        scene_index=0,
        beat_id="beat_001",
        panel_id="panel_001",
        image_path="02_panels/panel_001.png",
        start_ms=0,
        end_ms=1000,
        duration_ms=1000,
        motion=CameraMotion.STATIC,
    )
    timeline = RenderTimeline(
        episode_id="ep_001",
        aspect_ratio="16:9",
        width=1920,
        height=1080,
        total_duration_ms=1000,
        scenes=[scene],
        audios=[
            AudioClipMeta(
                beat_id="beat_001", audio_path="a1.wav", duration_ms=800, pause_after_ms=200
            )
        ],
        subtitles=[
            SubtitleLine(index=1, beat_id="beat_001", text="横屏第一句", start_ms=0, end_ms=1000)
        ],
    )
    save_model(timeline, plan_dir / "timeline.json")
    return episode_dir, timeline


@needs_ffmpeg
@pytest.mark.slow
def test_render_landscape_timeline_with_disclaimer(tmp_path: Path) -> None:
    episode_dir, timeline = _make_landscape_timeline(tmp_path)
    disclaimer = render_disclaimer_overlay(
        "故事纯属虚构 切勿带入现实", tmp_path / "work/disc.png", width=960, height=540
    )
    out_path = tmp_path / "landscape.mp4"
    render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        work_dir=tmp_path / "work",
        ffmpeg_bin=FFMPEG_BIN,
        video_preset="ultrafast",
        quality="draft",
        disclaimer_png=disclaimer,
        background_color="#000000",
    )
    assert out_path.is_file() and out_path.stat().st_size > 0
    probe = subprocess.run(
        [
            FFPROBE_BIN,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    width, height = probe.stdout.strip().split(",")
    assert (int(width), int(height)) == (960, 540)  # 草稿档 = 1920×1080 的一半


# ---------------------------------------------------------------------------
# 5. 发布封面 API（TestClient，纯本地）
# ---------------------------------------------------------------------------
def _png_base64(size: tuple[int, int], color: tuple[int, int, int]) -> str:
    import base64

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    workspace = tmp_path / "ws"
    config = AppConfig(
        workspace=WorkspaceConfig(root=workspace),
        render=RenderConfig(video_preset="ultrafast"),
    )
    return TestClient(create_app(config))


def _make_source(root: Path) -> Path:
    source = root / "src" / "ep_001"
    source.mkdir(parents=True, exist_ok=True)
    _write_image(source / "001.png", (400, 300), (30, 60, 90))
    return source.parent


def _register_series(client: TestClient, source: Path) -> str:
    response = client.post("/api/series", json={"url": str(source)})
    assert response.status_code == 200, response.text
    return str(response.json()["series_id"])


def _episode_publish_copy(
    client: TestClient, episode_id: str, title: str
) -> None:
    response = client.put(
        f"/api/episodes/{episode_id}/publish-copy",
        json={"title": title, "summary": "测试介绍", "tags": ["悬疑", "复仇", "反转", "爽文"]},
    )
    assert response.status_code == 200, response.text


def test_publish_covers_generate_status_download(
    client: TestClient, tmp_path: Path
) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    episode_dir = tmp_path / "ws" / series_id / "episodes" / "ep_001"
    episode_dir.mkdir(parents=True, exist_ok=True)
    episode_id = f"{series_id}_ep_001"

    # 上传竖屏 + 横屏封页底图。
    base = f"/api/series/{series_id}/branding"
    for slot, size, color in (
        ("cover", (1080, 1920), (10, 20, 30)),
        ("cover_landscape", (1920, 1080), (40, 50, 60)),
    ):
        response = client.post(
            base + "/upload",
            json={"slot": slot, "content_base64": _png_base64(size, color)},
        )
        assert response.status_code == 200, response.text

    # 没有确认标题 → 400 明确拦截。
    blocked = client.post(
        f"/api/episodes/{episode_id}/publish-covers/generate",
        json={"orientation": "both"},
    )
    assert blocked.status_code == 400
    assert "标题" in blocked.json()["detail"]

    _episode_publish_copy(client, episode_id, "雨夜里的陌生来客")

    # 两版一次生成。
    generated = client.post(
        f"/api/episodes/{episode_id}/publish-covers/generate",
        json={"orientation": "both"},
    )
    assert generated.status_code == 200, generated.text
    payload = generated.json()
    assert payload["title"] == "雨夜里的陌生来客"
    assert payload["warning"] is None
    assert payload["covers"]["portrait"]["width"] == 1080
    assert payload["covers"]["landscape"]["width"] == 1920
    assert payload["covers"]["landscape"]["url"].startswith("/workspace/")

    # 查询状态：两张都在。
    status = client.get(f"/api/episodes/{episode_id}/publish-covers/status")
    assert status.status_code == 200, status.text
    covers = status.json()["covers"]
    assert covers["portrait"]["height"] == 1920
    assert covers["landscape"]["height"] == 1080

    # 下载两版 PNG。
    for orientation, expected in (("portrait", (1080, 1920)), ("landscape", (1920, 1080))):
        download = client.get(
            f"/api/episodes/{episode_id}/publish-covers/{orientation}"
        )
        assert download.status_code == 200, download.text
        assert download.headers["content-type"] == "image/png"
        with Image.open(io.BytesIO(download.content)) as image:
            assert image.size == expected

    # 非法画幅 → 400。
    bad = client.get(f"/api/episodes/{episode_id}/publish-covers/square")
    assert bad.status_code == 400


def test_publish_covers_skip_missing_landscape_source(
    client: TestClient, tmp_path: Path
) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    episode_dir = tmp_path / "ws" / series_id / "episodes" / "ep_001"
    episode_dir.mkdir(parents=True, exist_ok=True)
    episode_id = f"{series_id}_ep_001"
    # 只传竖屏底图：横屏那版应被跳过并给出 warning，而不是硬顶竖图。
    client.post(
        f"/api/series/{series_id}/branding/upload",
        json={"slot": "cover", "content_base64": _png_base64((1080, 1920), (9, 9, 9))},
    )
    _episode_publish_copy(client, episode_id, "只做竖屏封面")

    generated = client.post(
        f"/api/episodes/{episode_id}/publish-covers/generate",
        json={"orientation": "both"},
    )
    assert generated.status_code == 200, generated.text
    payload = generated.json()
    assert payload["covers"]["portrait"] is not None
    assert payload["covers"]["landscape"] is None
    assert payload["warning"] and "横屏" in payload["warning"]


def test_cover_preview_orientation_switch(client: TestClient, tmp_path: Path) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    base = f"/api/series/{series_id}/branding"
    client.post(
        base + "/upload",
        json={"slot": "cover_landscape", "content_base64": _png_base64((1920, 1080), (5, 5, 5))},
    )

    # 显式横屏：用横屏底图渲染。
    landscape = client.post(
        base + "/cover-preview",
        json={"episode_no": 3, "orientation": "landscape"},
    )
    assert landscape.status_code == 200, landscape.text
    # 显式竖屏：没上传竖屏底图 → 404 清晰提示。
    portrait = client.post(
        base + "/cover-preview",
        json={"episode_no": 3, "orientation": "portrait"},
    )
    assert portrait.status_code == 404
    assert "封页" in portrait.json()["detail"]


def test_branding_payload_exposes_landscape_fields(client: TestClient, tmp_path: Path) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    payload = client.get(f"/api/series/{series_id}/branding").json()
    assert payload["cover_landscape_image"] is None
    assert payload["cover_landscape_url"] is None
    assert payload["cover_landscape_text"]["font_size"] == 96
    # 竖屏字段仍在（向后兼容）。
    assert payload["cover_text"]["font_size"] == 72


def test_series_config_yaml_roundtrip_landscape_text(tmp_path: Path) -> None:
    config = SeriesConfig(
        disclaimer_text="本作品纯属虚构",
        branding=SeriesBrandingConfig(
            cover_landscape_text=CoverTextSpec(font_size=104, y_ratio=0.8),
            cover_landscape_image="assets/branding/cover_landscape.png",
        ),
    )
    path = tmp_path / "series_config.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert loaded["disclaimer_text"] == "本作品纯属虚构"
    assert loaded["branding"]["cover_landscape_text"]["font_size"] == 104
    assert loaded["branding"]["cover_landscape_image"].endswith("cover_landscape.png")


def test_validation_error_when_bad_landscape_text(client: TestClient, tmp_path: Path) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    response = client.put(
        f"/api/series/{series_id}/branding",
        json={"cover_landscape_text": {"font_size": "很大"}},
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 8. 收口：横屏 pan_down / pan_up 的尺寸与扫速
# ---------------------------------------------------------------------------
#: 1920×1080 的版式几何（与 ``_layout_geometry(1920, 1080)`` 同源）。
_LS_SAFE_W = LANDSCAPE_SAFE_WIDTH
_LS_SAFE_H = LANDSCAPE_SAFE_BOX_HEIGHT
_LS_SS_W = LANDSCAPE_SS_WIDTH
_LS_SS_H = LANDSCAPE_SS_HEIGHT


def _landscape_pan_plan(motion: str, size: tuple[int, int]):
    return _pan_plan(
        motion,
        size,
        safe_w=_LS_SAFE_W,
        safe_h=_LS_SAFE_H,
        ss_w=_LS_SS_W,
        ss_h=_LS_SS_H,
    )


def test_landscape_pan_down_normal_panel_uses_fit_scale() -> None:
    """690×900 的普通画格不能触发竖扫：它比 static 镜头暴涨近两倍就是画面事故。"""
    scale, pad, canvas_w, canvas_h = _landscape_pan_plan("pan_down", (690, 900))

    # 走「等比适配安全框 + 1.16x 余量」的表达式方案，画布运行期才定。
    assert "min(" in scale
    assert canvas_w is None and canvas_h is None
    # 仍是那层防越界的 pad（crop 要求输入不小于取景窗）。
    assert pad is not None and "pad=w=" in pad
    # 关键：绝不能出现「宽度直接铺满 2720」的竖扫缩放。
    assert "scale=2720" not in scale


def test_landscape_pan_down_tall_panel_uses_comfortable_width() -> None:
    """690×2200 长竖格：竖扫宽度收敛到 1944 超采样 px（成片约 972px），居中留黑。"""
    scale, pad, canvas_w, canvas_h = _landscape_pan_plan("pan_down", (690, 2200))

    # 1944 = _even(min(2720, 900 * 2 * 1.08))
    assert canvas_w == 1944
    assert f"scale={canvas_w}:-2" in scale
    assert canvas_h is not None and canvas_h > _LS_SS_H
    assert pad is not None

    # 成片里的实际宽度：1944 在 2720 宽的取景窗里占多少，就缩回 1360 的多少。
    rendered_width = canvas_w / _LS_SS_W * _LS_SAFE_W
    assert 940 <= rendered_width <= 1000, rendered_width
    # 比铺满安全框（1360）窄，才不会比旁边的 static 镜头「暴涨一倍」。
    assert rendered_width < _LS_SAFE_W * 0.8


def test_landscape_vertical_speed_cap_uses_height_scale() -> None:
    """竖扫速度按 ss_h/SS_HEIGHT 归一化，不能被 ss_w=2720 放大 1.33 倍。"""
    frames, fps = 60, 30
    x_expr, y_expr = _pan_axis_expressions(
        "pan_down",
        frames,
        fps,
        pan_start_ratio=None,
        pan_end_ratio=None,
        focus_centered=False,
        canvas_w=1944,
        canvas_h=4400,
        ss_w=_LS_SS_W,
        ss_h=_LS_SS_H,
    )
    # 起止定格 5 帧 → 有效运动 50 帧 = 5/3 秒；封顶 = 520 * 1800/2440 * 5/3。
    expected = 520.0 * (_LS_SS_H / float(SS_HEIGHT)) * (50 / 30)
    assert f"{expected:.4f}" in y_expr
    assert x_expr == "(iw-2720)/2"

    # 横扫仍按宽度尺度归一化（不能跟着竖扫一起改）。
    sweep_x, sweep_y = _pan_axis_expressions(
        "pan_right",
        frames,
        fps,
        pan_start_ratio=None,
        pan_end_ratio=None,
        focus_centered=False,
        canvas_w=None,
        canvas_h=_LS_SS_H,
        ss_w=_LS_SS_W,
        ss_h=_LS_SS_H,
    )
    expected_x = 600.0 * (_LS_SS_W / float(SS_WIDTH)) * (50 / 30)
    assert f"{expected_x:.4f}" in sweep_x
    assert sweep_y == "0" 


def test_portrait_pan_plan_and_speed_unchanged() -> None:
    """竖屏分支一字不改：长竖格仍铺满 2040，速度仍按 2440 归一化（=1.0）。"""
    scale, _pad, canvas_w, canvas_h = _pan_plan(
        "pan_down", (690, 2200), safe_w=SAFE_WIDTH, safe_h=SAFE_BOX_HEIGHT
    )
    assert canvas_w == SS_WIDTH
    assert "scale=2040" in scale
    assert canvas_h is not None and canvas_h > SS_HEIGHT

    # 普通画格在竖屏下也走 fit_scale（原逻辑）。
    # 注意竖屏阈值是按超采样高判的：690×900 在 ss_w=2040 下高 2661 > 2586，
    # 属于既有「长竖格」口径；这里用 690×800 才落在普通画格分支。
    normal_scale, _pad2, normal_w, normal_h = _pan_plan(
        "pan_down", (690, 800), safe_w=SAFE_WIDTH, safe_h=SAFE_BOX_HEIGHT
    )
    assert normal_w is None and normal_h is None
    assert "min(" in normal_scale

    _, y_expr = _pan_axis_expressions(
        "pan_down",
        60,
        30,
        pan_start_ratio=None,
        pan_end_ratio=None,
        focus_centered=False,
        canvas_w=SS_WIDTH,
        canvas_h=6500,
    )
    assert f"{520.0 * (50 / 30):.4f}" in y_expr
