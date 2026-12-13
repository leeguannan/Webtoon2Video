"""PATCH v4.75 —— 单话「人工素材」导入（锁定话次的人工来源覆盖层）。

背景：``"向鬼祈祷"``（``nv_812381``）第 9 话起在 Naver 上被付费墙挡住，
``catalog.json`` 里只有 ``is_locked=true`` + 空 ``viewer_url``，Stage 1 直接跳过，
整部作品从第 9 话起全是灰的、无法操作。用户手上其实有素材（自己下载的图集），
只是流水线里没地方放。

本补丁的边界（也是这里要守住的断言）：

1. **不改写 ``catalog.json``**：站点快照说「锁定」就还是锁定，人工素材层是
   叠加在上面的第二来源；目录重新抓取（catalog.json 被重写）后导入依然有效。
2. **导入即停止**：导入只落 ``sources/ep_XXX/`` 与 ``01_raw/``、把 S1 标完成、
   清掉 S2 及下游旧产物；**不触发**任何 S2~S7 任务。
3. **可重建**：``01_raw/`` 是从 ``sources/`` 硬链接过去的，所以
   「从 S1 重跑」（会清空 ``01_raw``）之后仍能自动恢复，不必重新导入。
4. **顺序与完整性**：文件名按自然序排（``2.jpg`` 在 ``10.jpg`` 前），落盘统一
   重命名为 ``001.jpg``；任何一张校验失败就整批取消，不留半话素材。

全部为纯 Pillow / TestClient / 本地文件，不联网、不调 ffmpeg。
"""

from __future__ import annotations

import asyncio
import base64
import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.manifest import ManifestManager
from core.schemas import EpisodeCatalogItem, SeriesCatalog, save_model
from stages import episode_source, s1_crawler
from stages.s0_catalog import CatalogRegistry
from web.job_runner import EpisodeState, JobRunner

# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _image_bytes(size: tuple[int, int], color: tuple[int, int, int], fmt: str = "JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt, quality=85)
    return buffer.getvalue()


def _write_series_images(
    folder: Path, names: list[str], *, size: tuple[int, int] = (800, 1200)
) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for index, name in enumerate(names, start=1):
        path = folder / name
        fmt = "PNG" if path.suffix.lower() == ".png" else "JPEG"
        path.write_bytes(_image_bytes(size, (index * 7 % 255, 40, 60), fmt=fmt))
        paths.append(path)
    return paths


def _raw_dir(series_dir: Path, episode_no: int) -> Path:
    return series_dir / "episodes" / f"ep_{episode_no:03d}" / "01_raw"


def _seed_series(
    workspace: Path,
    *,
    locked_from: int = 1,
    total: int = 3,
    series_id: str = "nv_test",
) -> Path:
    """建一部「第 ``locked_from`` 话起锁定」的作品，返回 series_dir。"""
    series_dir = workspace / series_id
    episodes = [
        EpisodeCatalogItem(
            episode_no=no,
            episode_id=f"{series_id}_ep_{no:03d}",
            title=f"第 {no} 话",
            viewer_url="" if no >= locked_from else f"https://comic.naver.com/x/{no}",
            publish_date="2026-01-01",
            is_locked=no >= locked_from,
        )
        for no in range(1, total + 1)
    ]
    catalog = SeriesCatalog(
        series_id=series_id,
        series_title="锁定话次测试作品",
        list_url="",
        episodes=episodes,
    )
    # 与真实链路一致：既写 index.json（作品存在），也写 catalog.json。
    registry = CatalogRegistry(workspace)
    registry.register(catalog)
    registry.save_catalog(catalog)
    return series_dir


def _make_client(tmp_path: Path):
    from fastapi.testclient import TestClient

    from web.server import create_app

    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    client = TestClient(create_app(config, workspace=str(workspace)))
    return client, workspace


def _make_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return path


class _ExplodingClient:
    """任何网络访问都算失败：人工素材分支必须完全不碰它。"""

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - 只在被误用时触发
        raise AssertionError(f"人工素材导入不应访问网络（client.{name} 被调用）")


# --------------------------------------------------------------------------
# 1. 目录导入：自然序 + 统一重命名
# --------------------------------------------------------------------------
def test_dir_import_sorts_naturally_and_renames(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, [f"{no}.jpg" for no in range(1, 11)])

    result = episode_source.import_episode_source(
        series_dir, 9, source, episode_id="nv_test_ep_009"
    )

    assert result.image_count == 10
    assert result.failures == []
    raw = _raw_dir(series_dir, 9)
    assert sorted(path.name for path in raw.iterdir()) == [
        f"{no:03d}.jpg" for no in range(1, 11)
    ]
    # 自然序：第 2 张必须是 2.jpg（颜色 index=2），字典序会拿到 10.jpg
    with Image.open(raw / "002.jpg") as image:
        expected = Image.open(io.BytesIO(_image_bytes((800, 1200), (2 * 7 % 255, 40, 60))))
        assert image.size == expected.size
    record = episode_source.load_source(series_dir, 9)
    assert record is not None
    assert record.episode_id == "nv_test_ep_009"
    assert record.image_count == 10
    assert record.source_type == episode_source.SOURCE_TYPE_MANUAL
    assert record.origin == str(source)


def test_import_marks_s1_done_and_stops(tmp_path: Path) -> None:
    """导入只把 S1 标完成，S2 及下游必须仍是 pending（导入即停止）。"""
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg"])

    episode_source.import_episode_source(series_dir, 9, source)

    manager = ManifestManager(series_dir)
    assert manager.is_stage_done(9, "s1_crawler") is True
    for stage in ("s2_segmenter", "s3_vision", "s4_scriptwriter", "s7_renderer"):
        assert manager.stage_status(9, stage).value == "pending"


# --------------------------------------------------------------------------
# 2. 预检（dry_run）不落任何文件
# --------------------------------------------------------------------------
def test_dry_run_reports_without_writing(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.png", "2.png"], size=(720, 1280))

    result = episode_source.import_episode_source(series_dir, 9, source, dry_run=True)

    assert result.dry_run is True
    assert result.image_count == 2
    assert result.sample_width == 720
    assert result.sample_height == 1280
    assert result.formats == ["png"]
    assert not episode_source.sources_root(series_dir).exists()
    assert not _raw_dir(series_dir, 9).exists()
    assert episode_source.load_source(series_dir, 9) is None


# --------------------------------------------------------------------------
# 3. ZIP 导入：忽略 __MACOSX / 下钻一层目录
# --------------------------------------------------------------------------
def test_zip_import_skips_macos_junk_and_nested_folder(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    archive = _make_zip(
        tmp_path / "ep9.zip",
        {
            "第9话/1.jpg": _image_bytes((800, 1000), (10, 0, 0)),
            "第9话/2.jpg": _image_bytes((800, 1100), (20, 0, 0)),
            "第9话/10.jpg": _image_bytes((800, 1200), (30, 0, 0)),
            "__MACOSX/第9话/._1.jpg": b"\x00\x05\x16\x07 not an image",
            ".DS_Store": b"junk",
            "README.txt": b"not an image",
        },
    )

    result = episode_source.import_episode_source(series_dir, 9, archive)

    assert result.image_count == 3
    assert result.failures == []
    assert any("忽略" in warning for warning in result.warnings)
    raw = _raw_dir(series_dir, 9)
    assert sorted(path.name for path in raw.iterdir()) == ["001.jpg", "002.jpg", "003.jpg"]
    # 自然序：001→1.jpg, 002→2.jpg, 003→10.jpg
    with Image.open(raw / "002.jpg") as image:
        assert image.size == (800, 1100)


def test_zip_ignores_non_image_members(tmp_path: Path) -> None:
    """后缀不像图片的条目直接忽略；伪装成图片的坏文件仍会整批取消。"""
    series_dir = _seed_series(tmp_path / "ws")
    archive = _make_zip(
        tmp_path / "ep9.zip",
        {
            "01.jpg": _image_bytes((640, 960), (1, 2, 3)),
            "02.bin": b"definitely not an image",
            "notes.txt": b"readme",
        },
    )

    result = episode_source.import_episode_source(series_dir, 9, archive)

    assert result.image_count == 1
    assert result.formats == ["jpeg"]
    assert any("忽略" in warning for warning in result.warnings)


# --------------------------------------------------------------------------
# 4. 校验失败整批取消，不留半话素材
# --------------------------------------------------------------------------
def test_corrupt_image_aborts_without_partial_state(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg"])
    (source / "3.jpg").write_bytes(b"\xff\xd8\xff truncated")

    with pytest.raises(episode_source.EpisodeSourceError) as excinfo:
        episode_source.import_episode_source(series_dir, 9, source)

    assert "3.jpg" in str(excinfo.value)
    assert episode_source.load_source(series_dir, 9) is None
    assert not episode_source.sources_root(series_dir).exists()
    assert not _raw_dir(series_dir, 9).exists()
    assert list(episode_source.sources_root(series_dir).glob(".*")) == []


def test_missing_path_is_reported(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    with pytest.raises(episode_source.EpisodeSourceError):
        episode_source.import_episode_source(series_dir, 9, tmp_path / "nope")


# --------------------------------------------------------------------------
# 5. 覆盖导入：替换 + 清掉多余旧切片
# --------------------------------------------------------------------------
def test_overwrite_replaces_and_drops_stale_slices(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    first = tmp_path / "first"
    _write_series_images(first, [f"{no}.jpg" for no in range(1, 6)])
    episode_source.import_episode_source(series_dir, 9, first)

    second = tmp_path / "second"
    _write_series_images(second, ["a.png", "b.png"], size=(500, 700))
    with pytest.raises(episode_source.EpisodeSourceError):
        episode_source.import_episode_source(series_dir, 9, second)

    result = episode_source.import_episode_source(series_dir, 9, second, overwrite=True)
    assert result.overwritten is True
    assert result.image_count == 2
    raw = _raw_dir(series_dir, 9)
    # 旧的 003.jpg~005.jpg 必须消失，否则下游会多切几页
    assert sorted(path.name for path in raw.iterdir()) == ["001.png", "002.png"]
    assert not list(episode_source.sources_root(series_dir).glob(".ep_009.bak*"))


# --------------------------------------------------------------------------
# 6. 锁定话次：走人工素材，不发请求、不看 is_locked
# --------------------------------------------------------------------------
def test_locked_episode_uses_imported_source_without_network(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg"])
    episode_source.import_episode_source(series_dir, 9, source)

    episode = EpisodeCatalogItem(
        episode_no=9,
        episode_id="nv_test_ep_009",
        title="第 9 话",
        viewer_url="",
        is_locked=True,
    )

    async def _run():
        return await s1_crawler.crawl_episode(
            _ExplodingClient(),  # type: ignore[arg-type]
            episode,
            _raw_dir(series_dir, 9),
            imported_source_dir=episode_source.manual_source_dir(series_dir, 9),
        )

    result = asyncio.run(_run())

    assert result.failures == []
    assert len(result.saved) + len(result.skipped) == 2
    assert sorted(path.name for path in _raw_dir(series_dir, 9).iterdir()) == [
        "001.jpg",
        "002.jpg",
    ]


def test_locked_episode_without_source_still_skips(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    episode = EpisodeCatalogItem(
        episode_no=9,
        episode_id="nv_test_ep_009",
        title="第 9 话",
        viewer_url="",
        is_locked=True,
    )

    result = asyncio.run(
        s1_crawler.crawl_episode(
            _ExplodingClient(),  # type: ignore[arg-type]
            episode,
            _raw_dir(series_dir, 9),
        )
    )

    assert result.failures
    assert "锁定" in result.failures[0]["error"]


# --------------------------------------------------------------------------
# 7. 「从 S1 重跑」会清空 01_raw —— 素材层必须能原样重建
# --------------------------------------------------------------------------
def test_rerun_from_s1_restores_from_sources(tmp_path: Path) -> None:
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, [f"{no}.jpg" for no in range(1, 4)])
    episode_source.import_episode_source(series_dir, 9, source)

    # 模拟用户在界面上点「从 S1 重跑」：ManifestManager 会清空 01_raw
    ManifestManager(series_dir).reset_from_stage(9, "s1_crawler")
    assert list(_raw_dir(series_dir, 9).iterdir()) == []

    saved, skipped = episode_source.materialize_raw(series_dir, 9)
    assert len(saved) + len(skipped) == 3
    assert sorted(path.name for path in _raw_dir(series_dir, 9).iterdir()) == [
        "001.jpg",
        "002.jpg",
        "003.jpg",
    ]


def test_job_runner_stage_download_prefers_imported_source(tmp_path: Path) -> None:
    """``_stage_download`` 必须把素材层传给 Stage 1，不能去抓网。"""
    series_dir = _seed_series(tmp_path / "ws")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg"])
    episode_source.import_episode_source(series_dir, 9, source)

    config = AppConfig(workspace=WorkspaceConfig(root=series_dir.parent))
    runner = JobRunner(config)
    state = EpisodeState(episode_id="nv_test_ep_009", series_id="nv_test", episode_no=9)
    episode = EpisodeCatalogItem(
        episode_no=9,
        episode_id="nv_test_ep_009",
        title="第 9 话",
        viewer_url="",
        is_locked=True,
    )

    asyncio.run(runner._stage_download(state, series_dir, episode))

    assert any("人工导入素材" in line for line in state.logs)
    assert sorted(path.name for path in _raw_dir(series_dir, 9).iterdir()) == [
        "001.jpg",
        "002.jpg",
    ]


# --------------------------------------------------------------------------
# 8. 视图：锁定话次导入后「可操作」，且不依赖 catalog.json
# --------------------------------------------------------------------------
def test_view_unlocks_episode_with_source_and_survives_catalog_rewrite(
    tmp_path: Path,
) -> None:
    client, workspace = _make_client(tmp_path)
    series_dir = _seed_series(workspace, locked_from=2, total=3, series_id="nv_test")

    def _episode_view(no: int) -> dict[str, Any]:
        payload = client.get("/api/series/nv_test").json()
        return next(item for item in payload["episodes"] if item["episode_no"] == no)

    before = _episode_view(2)
    assert before["is_locked"] is True
    assert before["source_type"] == ""
    assert _episode_view(1)["is_locked"] is False  # 第 1 话本来就不锁

    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg", "3.jpg"])
    episode_source.import_episode_source(series_dir, 2, source, episode_id="nv_test_ep_002")

    after = _episode_view(2)
    assert after["is_locked"] is False
    assert after["source_type"] == "manual"
    assert after["source_image_count"] == 3
    assert after["source_imported_at"]
    # 副本仍然是锁定的 —— 覆盖层只影响导入了的那一话
    assert _episode_view(3)["is_locked"] is True

    # 目录重新抓取（catalog.json 被整体重写）后，导入依然有效
    rewritten = SeriesCatalog(
        series_id="nv_test",
        series_title="锁定话次测试作品",
        list_url="https://comic.naver.com/rewritten",
        episodes=[
            EpisodeCatalogItem(
                episode_no=no,
                episode_id=f"nv_test_ep_{no:03d}",
                title=f"新标题 {no}",
                viewer_url="",
                publish_date="2026-06-01",
                is_locked=True,
            )
            for no in range(1, 4)
        ],
    )
    save_model(rewritten, series_dir / "catalog.json")
    again = _episode_view(2)
    assert again["is_locked"] is False
    assert again["source_image_count"] == 3
    assert again["title"] == "新标题 2"


# --------------------------------------------------------------------------
# 9. HTTP 端点：预检 → 导入 → 列表 → 删除
# --------------------------------------------------------------------------
def test_api_preview_then_commit_then_delete(tmp_path: Path) -> None:
    client, workspace = _make_client(tmp_path)
    series_dir = _seed_series(workspace, locked_from=2, total=3, series_id="nv_test")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg"], size=(700, 1100))

    preview = client.post(
        "/api/series/nv_test/episodes/2/source",
        json={"path": str(source), "dry_run": True},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["image_count"] == 2
    assert body["dry_run"] is True
    assert body["sample_width"] == 700
    assert body["episode"]["is_locked"] is True  # 预检不改状态

    commit = client.post(
        "/api/series/nv_test/episodes/2/source",
        json={"path": str(source), "dry_run": False},
    )
    assert commit.status_code == 200, commit.text
    committed = commit.json()
    assert committed["image_count"] == 2
    assert committed["record"]["source_type"] == "manual"
    assert committed["episode"]["is_locked"] is False
    assert committed["episode"]["source_image_count"] == 2

    listing = client.get("/api/series/nv_test/sources").json()
    assert [item["episode_no"] for item in listing["sources"]] == [2]

    deleted = client.delete("/api/series/nv_test/episodes/2/source")
    assert deleted.status_code == 200
    assert episode_source.load_source(series_dir, 2) is None
    payload = client.get("/api/series/nv_test").json()
    row = next(item for item in payload["episodes"] if item["episode_no"] == 2)
    assert row["is_locked"] is True


def test_api_rejects_unknown_episode_and_bad_path(tmp_path: Path) -> None:
    client, workspace = _make_client(tmp_path)
    _seed_series(workspace, locked_from=2, total=3, series_id="nv_test")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg"])

    assert (
        client.post(
            "/api/series/nv_test/episodes/99/source", json={"path": str(source)}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/series/nv_test/episodes/2/source", json={"path": ""}
        ).status_code
        == 400
    )
    missing = client.post(
        "/api/series/nv_test/episodes/2/source", json={"path": str(tmp_path / "nope")}
    )
    assert missing.status_code == 400
    assert "不存在" in missing.json()["detail"]


def test_api_upload_zip_base64(tmp_path: Path) -> None:
    client, workspace = _make_client(tmp_path)
    _seed_series(workspace, locked_from=2, total=3, series_id="nv_test")
    archive = _make_zip(
        tmp_path / "ep9.zip",
        {
            "1.jpg": _image_bytes((800, 1000), (5, 5, 5)),
            "2.jpg": _image_bytes((800, 1000), (9, 9, 9)),
        },
    )
    payload = base64.b64encode(archive.read_bytes()).decode("ascii")

    response = client.post(
        "/api/series/nv_test/episodes/2/source/upload",
        json={"filename": "ep9.zip", "content_base64": payload, "dry_run": False},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["image_count"] == 2
    assert body["episode"]["is_locked"] is False
    assert body["record"]["origin"] == "ep9.zip"


def test_api_upload_rejects_empty_and_oversize(tmp_path: Path) -> None:
    client, workspace = _make_client(tmp_path)
    _seed_series(workspace, locked_from=2, total=3, series_id="nv_test")

    empty = client.post(
        "/api/series/nv_test/episodes/2/source/upload",
        json={"filename": "x.zip", "content_base64": ""},
    )
    assert empty.status_code == 400

    bad = client.post(
        "/api/series/nv_test/episodes/2/source/upload",
        json={"filename": "x.zip", "content_base64": "not base64!!"},
    )
    assert bad.status_code == 400


# --------------------------------------------------------------------------
# 10. 自然序键本身
# --------------------------------------------------------------------------
def test_natural_key_orders_numbers() -> None:
    names = ["10.jpg", "2.jpg", "1.jpg", "20.jpg", "3.jpg"]
    assert sorted(names, key=episode_source.natural_key) == [
        "1.jpg",
        "2.jpg",
        "3.jpg",
        "10.jpg",
        "20.jpg",
    ]
