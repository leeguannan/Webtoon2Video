"""PATCH v4.74 —— 发布成品封面文字排版（作品级设置生效 + 标题独立定位）。

背景：v4.71 的 ``render_publish_cover_image`` 自己写死「整块垂直居中」，
完全不读作品设置里的 ``cover_text`` / ``cover_landscape_text``，导致用户在
「漫画设置」里调好的位置在发布封面上不生效、文字压在底图自书名上。

本补丁测试三件事：

1. **话次文字遵守设置**：``x_ratio`` / ``y_ratio`` / ``font_size`` / ``enabled``
   全部生效；
2. **标题独立定位**：``cover_title`` 的 X/Y/字号独立于话次；未显式设置时
   自动跟随话次（下方放不下翻上方，话次隐藏则接替锚点）；
3. **链路**：``PUT /branding`` 能保存/重置（``null`` 恢复自动跟随）、
   ``cover-preview`` 能渲染发布版式、生成封面后改排版会被状态端点标为过期。

全部为纯 Pillow / TestClient，不联网、不调 ffmpeg。
"""

from __future__ import annotations

import base64
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.branding_render import render_publish_cover_image
from core.config import (
    AppConfig,
    CoverTextSpec,
    CoverTitleSpec,
    RenderConfig,
    WorkspaceConfig,
)
from web.server import create_app


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _write_image(path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _png_base64(size: tuple[int, int], color: tuple[int, int, int]) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _dark_rows(image: Image.Image, threshold: int = 128) -> list[int]:
    """返回「有足够多深色像素」的行号（白底黑字用）。"""
    gray = image.convert("L")
    width, height = gray.size
    pixels = gray.load()
    rows: list[int] = []
    for y in range(height):
        dark = 0
        for x in range(0, width, 2):
            if pixels[x, y] < threshold:
                dark += 1
                if dark >= 3:
                    rows.append(y)
                    break
    return rows


def _row_center_ratio(rows: list[int], height: int) -> float:
    return (min(rows) + max(rows)) / 2.0 / height


def _clusters(rows: list[int], gap: int = 12) -> list[list[int]]:
    """把连续行号聚成文字块（用于区分话次与标题两段）。"""
    if not rows:
        return []
    groups: list[list[int]] = [[rows[0]]]
    for row in rows[1:]:
        if row - groups[-1][-1] <= gap:
            groups[-1].append(row)
        else:
            groups.append([row])
    return groups


def _black_text(**overrides) -> CoverTextSpec:
    payload = dict(
        x_ratio=0.5,
        y_ratio=0.85,
        font_size=72,
        color="#000000",
        stroke_width=0,
    )
    payload.update(overrides)
    return CoverTextSpec(**payload)


def _black_title(**overrides) -> CoverTitleSpec:
    payload = dict(
        font_size=64,
        color="#000000",
        stroke_width=0,
    )
    payload.update(overrides)
    return CoverTitleSpec(**payload)


def _render(
    tmp_path: Path,
    *,
    cover_text: CoverTextSpec,
    title_spec: CoverTitleSpec,
    width: int = 1080,
    height: int = 1920,
    title: str = "项链里洗不掉的红点，牵出她母亲为他而死的秘密",
) -> Image.Image:
    source = _write_image(tmp_path / "src.png", (width, height), (255, 255, 255))
    out = render_publish_cover_image(
        source,
        tmp_path / "cover.png",
        episode_no=18,
        cover_text=cover_text,
        confirmed_title=title,
        target_width=width,
        target_height=height,
        title_spec=title_spec,
    )
    with Image.open(out) as opened:
        return opened.convert("RGB").copy()


# ---------------------------------------------------------------------------
# 1. 话次文字：完全遵守作品设置
# ---------------------------------------------------------------------------
def test_label_position_follows_series_settings(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(y_ratio=0.85),
        title_spec=CoverTitleSpec(enabled=False),
    )
    rows = _dark_rows(image)
    assert rows, "话次文字应该被画出来"
    assert 0.82 <= _row_center_ratio(rows, image.height) <= 0.88


def test_label_position_reacts_to_another_y(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(y_ratio=0.2),
        title_spec=CoverTitleSpec(enabled=False),
    )
    rows = _dark_rows(image)
    assert 0.17 <= _row_center_ratio(rows, image.height) <= 0.23


def test_label_font_size_is_respected(tmp_path: Path) -> None:
    small = _render(
        tmp_path,
        cover_text=_black_text(font_size=36),
        title_spec=CoverTitleSpec(enabled=False),
    )
    small_rows = _dark_rows(small)
    tall = _render(
        tmp_path,
        cover_text=_black_text(font_size=96),
        title_spec=CoverTitleSpec(enabled=False),
    )
    tall_rows = _dark_rows(tall)
    assert max(tall_rows) - min(tall_rows) > max(small_rows) - min(small_rows)


def test_label_hidden_when_disabled(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(enabled=False, y_ratio=0.9),
        title_spec=_black_title(y_ratio=0.4),
    )
    rows = _dark_rows(image)
    assert rows
    # 只有标题：0.9 附近不应再有文字。
    assert not any(y > int(image.height * 0.8) for y in rows)


# ---------------------------------------------------------------------------
# 2. 标题：独立定位 + 自动跟随
# ---------------------------------------------------------------------------
def test_title_uses_its_own_anchor(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(y_ratio=0.15),
        title_spec=_black_title(x_ratio=0.3, y_ratio=0.8),
    )
    groups = _clusters(_dark_rows(image))
    assert len(groups) >= 2
    label_center = _row_center_ratio(groups[0], image.height)
    title_center = _row_center_ratio(groups[-1], image.height)
    assert label_center < 0.2
    assert 0.75 <= title_center <= 0.85
    # 标题横向锚点 0.3：统计底部文字块的深色像素重心。
    gray = image.convert("L")
    pixels = gray.load()
    xs = [
        x
        for y in groups[-1]
        for x in range(0, image.width, 2)
        if pixels[x, y] < 128
    ]
    assert xs and 0.2 <= (sum(xs) / len(xs)) / image.width <= 0.4


def test_title_auto_follows_label_below(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(y_ratio=0.2),
        title_spec=_black_title(),  # x/y 都是 None → 自动
    )
    groups = _clusters(_dark_rows(image))
    assert len(groups) >= 2
    label_center = _row_center_ratio(groups[0], image.height)
    title_rows = [row for group in groups[1:] for row in group]
    title_center = _row_center_ratio(title_rows, image.height)
    assert label_center < title_center
    assert 0.2 < title_center < 0.55


def test_title_auto_flips_above_when_bottom_is_full(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(y_ratio=0.9),
        title_spec=_black_title(),
    )
    groups = _clusters(_dark_rows(image))
    assert len(groups) >= 2
    title_rows = [row for group in groups[:-1] for row in group]
    title_center = _row_center_ratio(title_rows, image.height)
    label_center = _row_center_ratio(groups[-1], image.height)
    assert title_center < label_center
    assert title_center > 0.6


def test_title_takes_label_anchor_when_label_hidden(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(enabled=False, y_ratio=0.62),
        title_spec=_black_title(),
    )
    rows = _dark_rows(image)
    assert 0.58 <= _row_center_ratio(rows, image.height) <= 0.66


def test_title_disabled_draws_only_label(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(y_ratio=0.3),
        title_spec=CoverTitleSpec(enabled=False),
    )
    groups = _clusters(_dark_rows(image))
    assert len(groups) == 1
    assert _row_center_ratio(groups[0], image.height) < 0.35


def test_landscape_layout_respects_both_anchors(tmp_path: Path) -> None:
    image = _render(
        tmp_path,
        cover_text=_black_text(x_ratio=0.5, y_ratio=0.82, font_size=96),
        title_spec=_black_title(y_ratio=0.4, font_size=58),
        width=1920,
        height=1080,
    )
    groups = _clusters(_dark_rows(image))
    assert len(groups) >= 2
    title_rows = [row for group in groups[:-1] for row in group]
    title_center = _row_center_ratio(title_rows, image.height)
    label_center = _row_center_ratio(groups[-1], image.height)
    assert 0.35 <= title_center <= 0.45
    assert 0.78 <= label_center <= 0.86


# ---------------------------------------------------------------------------
# 3. Web 链路
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    config = AppConfig(
        workspace=WorkspaceConfig(root=tmp_path / "ws"),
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


def _episode_dir(tmp_path: Path, series_id: str) -> Path:
    episode_dir = tmp_path / "ws" / series_id / "episodes" / "ep_001"
    episode_dir.mkdir(parents=True, exist_ok=True)
    return episode_dir


def test_branding_put_roundtrip_and_auto_reset(client: TestClient, tmp_path: Path) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    base = f"/api/series/{series_id}/branding"

    saved = client.put(
        base,
        json={
            "cover_title": {"x_ratio": 0.35, "y_ratio": 0.72, "font_size": 52},
            "cover_landscape_title": {"x_ratio": 0.6, "y_ratio": 0.3},
        },
    )
    assert saved.status_code == 200, saved.text
    payload = saved.json()
    assert payload["cover_title"]["x_ratio"] == 0.35
    assert payload["cover_title"]["font_size"] == 52
    assert payload["cover_landscape_title"]["y_ratio"] == 0.3

    # 刷新后仍是保存值（落盘到 series_config.yaml，不是只在响应里回显）。
    fetched = client.get(base)
    assert fetched.status_code == 200
    assert fetched.json()["cover_title"]["y_ratio"] == 0.72

    # 显式传 null = 恢复自动跟随（不能被 exclude_none 吞掉）。
    reset = client.put(base, json={"cover_title": {"x_ratio": None, "y_ratio": None}})
    assert reset.status_code == 200, reset.text
    assert reset.json()["cover_title"]["x_ratio"] is None
    assert reset.json()["cover_title"]["y_ratio"] is None
    # 其它字段保持原值。
    assert reset.json()["cover_title"]["font_size"] == 52


def test_branding_put_rejects_dirty_title_spec(client: TestClient, tmp_path: Path) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    response = client.put(
        f"/api/series/{series_id}/branding",
        json={"cover_title": {"y_ratio": 3.5}},
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("orientation", "expected"),
    [("portrait", (1080, 1920)), ("landscape", (1920, 1080))],
)
def test_cover_preview_publish_mode_returns_png(
    client: TestClient, tmp_path: Path, orientation: str, expected: tuple[int, int]
) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    base = f"/api/series/{series_id}/branding"
    slot = "cover" if orientation == "portrait" else "cover_landscape"
    upload = client.post(
        base + "/upload",
        json={"slot": slot, "content_base64": _png_base64(expected, (20, 20, 20))},
    )
    assert upload.status_code == 200, upload.text

    preview = client.post(
        base + "/cover-preview",
        json={
            "episode_no": 18,
            "orientation": orientation,
            "mode": "publish",
            "publish_title": "项链里洗不掉的红点",
            "cover_title": {"y_ratio": 0.5, "font_size": 48},
        },
    )
    assert preview.status_code == 200, preview.text
    assert preview.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(preview.content)) as image:
        assert image.size == expected


def test_generate_uses_settings_and_status_flags_layout_change(
    client: TestClient, tmp_path: Path
) -> None:
    series_id = _register_series(client, _make_source(tmp_path))
    episode_dir = _episode_dir(tmp_path, series_id)
    episode_id = f"{series_id}_ep_001"
    base = f"/api/series/{series_id}/branding"

    # 竖屏底图 + 关掉标题，只留话次，方便按行定位。
    upload = client.post(
        base + "/upload",
        json={"slot": "cover", "content_base64": _png_base64((1080, 1920), (255, 255, 255))},
    )
    assert upload.status_code == 200, upload.text
    settings = client.put(
        base,
        json={
            "cover_text": {
                "y_ratio": 0.85,
                "font_size": 72,
                "color": "#000000",
                "stroke_width": 0,
            },
            "cover_title": {"enabled": False},
        },
    )
    assert settings.status_code == 200, settings.text

    copy = client.put(
        f"/api/episodes/{episode_id}/publish-copy",
        json={
            "title": "雨夜里的陌生来客",
            "summary": "测试介绍",
            "tags": ["悬疑", "复仇", "反转", "爽文"],
        },
    )
    assert copy.status_code == 200, copy.text

    generated = client.post(
        f"/api/episodes/{episode_id}/publish-covers/generate",
        json={"orientation": "portrait"},
    )
    assert generated.status_code == 200, generated.text

    cover_path = episode_dir / "07_out" / "publish_cover_portrait.png"
    with Image.open(cover_path) as image:
        rows = _dark_rows(image.convert("RGB"))
    assert 0.82 <= _row_center_ratio(rows, 1920) <= 0.88

    # 刚生成完：排版未变 → 没过期。
    fresh = client.get(f"/api/episodes/{episode_id}/publish-covers/status")
    assert fresh.status_code == 200
    assert fresh.json()["layout_stale"] is False

    # 改了位置 → 状态端点提示旧图过期。
    changed = client.put(base, json={"cover_text": {"y_ratio": 0.7}})
    assert changed.status_code == 200, changed.text
    stale = client.get(f"/api/episodes/{episode_id}/publish-covers/status")
    assert stale.status_code == 200
    assert stale.json()["layout_stale"] is True
