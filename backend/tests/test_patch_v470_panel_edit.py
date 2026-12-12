"""Patch v4.70：Stage 2 切图后的人工改图 + S2 后暂停审校 + S3 长图焦点合并。

背景（用户实测的单话按步推进流程）：

1. 单话工作室只能「从头跑到尾」，想先只看切图效果就得手动在中间掐断；
2. Stage 2 切出来的格子常有两类问题——主体只占中间一小块（大片页边/水印/
   邻格残边），以及两格画面粘连成一张长图。以前只能整话重切，200+ 格子推倒重来，
   人工调好的格子一起丢；
3. ``_merge_tile_payloads`` 用 ``if focus_region is None`` 收集焦点，超长格切片
   合并时永远锁死第 1 片（常常正是纯标题字卡），核心人物所在切片的坐标被丢掉；
4. 只想先标几个废格，却因为 ``03_vision/vision.json`` 还不存在而被 PATCH 直接 404。

本文件锁死 v4.70 的新契约：

* **S2 后即可标跳过**：``PATCH /api/episodes/{id}/panels/{panel_id}`` 在没有
  ``vision.json`` 时只接受 ``is_transition_blank``，写回 ``02_panels/panels.json``，
  且 ``stages.s3_vision.blank_panel_ids`` 能读到；想改画面描述/台词则 400 明说要先跑 S3。
* **框选裁剪**：``POST .../panels/{panel_id}/crop`` 首次裁剪把原图备份进
  ``02_panels/.originals/``，连续裁剪**不覆盖**那份备份；``POST .../restore`` 能完整回到最初原图。
  备份必须在子目录（顶层备份会被 ``s3_vision.list_panel_images`` 当成新分镜）。
* **横向拆分**：``POST .../panels/{panel_id}/split`` 后全目录严格重排
  ``p_001 … p_{N+1}``，**绝不出现** ``p_011a`` / ``p_011_1``（``flag_panel`` 只抽数字匹配，
  带后缀会撞车）；``POST .../panels/undo-split`` 完整回滚。
* **改图必失效下游**：已存在 ``03_vision/vision.json`` 时，crop / restore / split /
  undo-split 都要 ``reset_from_stage("s3_vision")`` 清掉旧识图，且**绝不能**碰 ``02_panels/``。
* **焦点择优**：超长格第 1 片是纯字卡、第 2 片含核心对白时，合并结果取第 2 片的
  ``focus_region``。

全部离线：不触网、不依赖 ffmpeg。
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from stages import s0_catalog, s3_vision
from web.job_runner import JobRunner
from web.server import create_app

SERIES_ID = "wt_v470"
EPISODE_SUFFIX = "ep_001"


# ---------------------------------------------------------------------------
# 装置
# ---------------------------------------------------------------------------
def _register(root: Path) -> tuple[str, Path, AppConfig]:
    """建一个只有一话本地漫画的工作区，并注册到目录表。"""
    src = root / "src"
    ep_src = src / EPISODE_SUFFIX
    ep_src.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (40, 80, 120)).save(ep_src / "001.png")
    catalog = s0_catalog.import_local_catalog(src)
    s0_catalog.CatalogRegistry(root).register(catalog)
    config = AppConfig(workspace=WorkspaceConfig(root=root))
    return catalog.series_id, root / catalog.series_id, config


def _episode_dir(series_dir: Path) -> Path:
    return series_dir / "episodes" / EPISODE_SUFFIX


def _write_panels(
    series_dir: Path,
    sizes: list[tuple[int, int]],
    *,
    blank_ids: set[str] | None = None,
) -> Path:
    """按给定尺寸写出 ``02_panels/p_XXX.png`` 与 ``panels.json``。"""
    blank_ids = blank_ids or set()
    panels_dir = _episode_dir(series_dir) / "02_panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, object]] = []
    for index, (width, height) in enumerate(sizes, start=1):
        panel_id = f"p_{index:03d}"
        name = f"{panel_id}.png"
        Image.new("RGB", (width, height), (30, 90, 160)).save(panels_dir / name)
        items.append(
            {
                "panel_id": panel_id,
                "image_path": str((panels_dir / name).resolve()),
                "source_slice_range": [index, index],
                "is_transition_blank": panel_id in blank_ids,
                "width": width,
                "height": height,
                "aspect_ratio": round(width / height, 6),
                "is_tall_panel": bool(height >= 2 * width),
            }
        )
    manifest = {"panel_count": len(items), "panels": items}
    (panels_dir / "panels.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return panels_dir


def _write_vision(series_dir: Path) -> Path:
    """写出 ``03_vision/vision.json``（结构只需够 ``reset_from_stage`` 清理）。"""
    vision_dir = _episode_dir(series_dir) / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "episode_id": f"{series_dir.name}_{EPISODE_SUFFIX}",
        "model": "qwen-vl",
        "panels": [
            {
                "panel_id": "p_001",
                "scene_summary": "旧的画面描述",
                "dialogues": [],
                "sfx_list": [],
                "is_transition_blank": False,
            }
        ],
    }
    path = vision_dir / "vision.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _api(config: AppConfig) -> TestClient:
    runner = JobRunner(config, tts_factory=lambda: None)
    return TestClient(create_app(config, runner=runner))


def _panel_ids_in(panels_dir: Path) -> list[str]:
    return sorted(path.stem for path in panels_dir.glob("*.png"))


def _manifest_entry(panels_dir: Path, panel_id: str) -> dict:
    data = json.loads((panels_dir / "panels.json").read_text(encoding="utf-8"))
    for item in data.get("panels") or []:
        if item.get("panel_id") == panel_id:
            return item
    raise AssertionError(f"panels.json 里找不到 {panel_id}")


# ---------------------------------------------------------------------------
# A. 只跑完 S2、尚未跑 S3 时的「预先标跳过」
# ---------------------------------------------------------------------------
def test_flag_panel_without_vision_persists_to_panels_json(tmp_path) -> None:
    """没有 vision.json 时仍可标过渡废格，且 S3 的 blank_panel_ids 能读到。"""
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(690, 1200), (690, 900), (690, 700)])
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.patch(
        f"/api/episodes/{episode_id}/panels/p_002",
        json={"is_transition_blank": True},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["panel_id"] == "p_002"
    assert body["is_transition_blank"] is True
    assert body["has_vision"] is False
    # 落盘到 02_panels/panels.json（不是 03_vision/vision.json）
    assert _manifest_entry(panels_dir, "p_002")["is_transition_blank"] is True
    assert not (panels_dir.parent / "03_vision" / "vision.json").exists()
    # Stage 3 直接读这份清单，所以这次标记是会生效的。
    assert s3_vision.blank_panel_ids(panels_dir) == {"p_002"}


def test_flag_panel_without_vision_rejects_vision_fields(tmp_path) -> None:
    """没有 vision.json 却想改画面描述 / 台词 → 400 且明确提示先跑 S3。"""
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(690, 1200)])
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001",
        json={"scene_summary": "偷偷改描述"},
    )

    assert response.status_code == 400
    assert "Stage 3" in response.json()["detail"]


# ---------------------------------------------------------------------------
# B. 框选裁剪 / 连续裁剪 / 恢复原图
# ---------------------------------------------------------------------------
def test_crop_keeps_first_backup_and_restore_returns_original(tmp_path) -> None:
    """连裁两次后 ``.originals/`` 仍是最初那张；restore 完整回到原尺寸。"""
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 900), (600, 800)])
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"
    backup = panels_dir / ".originals" / "p_001.png"

    first = client.post(
        f"/api/episodes/{episode_id}/panels/p_001/crop",
        json={"box": [0.0, 0.0, 0.5, 0.5]},
    )
    assert first.status_code == 200, first.text
    assert first.json()["panel"]["has_original_backup"] is True
    with Image.open(panels_dir / "p_001.png") as cropped:
        assert (cropped.width, cropped.height) == (300, 450)
    with Image.open(backup) as saved:
        assert (saved.width, saved.height) == (600, 900)

    second = client.post(
        f"/api/episodes/{episode_id}/panels/p_001/crop",
        json={"box": [0.0, 0.0, 0.5, 0.5]},
    )
    assert second.status_code == 200, second.text
    with Image.open(panels_dir / "p_001.png") as cropped:
        assert (cropped.width, cropped.height) == (150, 225)
    # 第二次裁剪绝不能覆盖第一次存下的原图备份。
    with Image.open(backup) as saved:
        assert (saved.width, saved.height) == (600, 900)

    restored = client.post(f"/api/episodes/{episode_id}/panels/p_001/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["panel"]["has_original_backup"] is False
    with Image.open(panels_dir / "p_001.png") as back:
        assert (back.width, back.height) == (600, 900)
    entry = _manifest_entry(panels_dir, "p_001")
    assert (entry["width"], entry["height"]) == (600, 900)
    assert entry["is_tall_panel"] is False
    # 备份已消费掉，不会再出现在顶层目录里（否则会被 S3 当成新分镜）。
    assert not backup.exists()
    assert sorted(path.name for path in panels_dir.glob("*.png")) == ["p_001.png", "p_002.png"]


def test_crop_rejects_degenerate_box(tmp_path) -> None:
    """框太窄（裁完不足 32px）必须 400，且不动原图。"""
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 900)])
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.post(
        f"/api/episodes/{episode_id}/panels/p_001/crop",
        json={"box": [0.0, 0.0, 0.01, 0.5]},
    )

    assert response.status_code == 400
    with Image.open(panels_dir / "p_001.png") as untouched:
        assert (untouched.width, untouched.height) == (600, 900)


# ---------------------------------------------------------------------------
# C. 横向拆分 / 撤销
# ---------------------------------------------------------------------------
def test_split_renumbers_strictly_and_undo_restores(tmp_path) -> None:
    """拆分后全目录严格 ``p_001..p_{N+1}`` 无字母后缀；撤销完整复原。"""
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(
        series_dir, [(600, 900), (600, 1200), (600, 700)], blank_ids={"p_003"}
    )
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.post(
        f"/api/episodes/{episode_id}/panels/p_002/split",
        json={"split_y": 0.5},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["panel_count"] == 4
    assert body["can_undo"] is True
    assert body["panel_ids"] == ["p_002", "p_003"]
    names = _panel_ids_in(panels_dir)
    assert names == ["p_001", "p_002", "p_003", "p_004"]
    for name in names:
        suffix = name[len("p_") :]
        assert suffix.isdigit(), f"{name} 带了非数字后缀，会与 flag_panel 的抽数字匹配撞车"

    # 拆出来的两格继承原格的切片区间、且不是废格。
    top = _manifest_entry(panels_dir, "p_002")
    bottom = _manifest_entry(panels_dir, "p_003")
    assert top["source_slice_range"] == bottom["source_slice_range"] == [2, 2]
    assert top["is_transition_blank"] is False
    assert bottom["is_transition_blank"] is False
    assert top["height"] + bottom["height"] == 1200
    # 未参与拆分的格子保留原标记。
    assert _manifest_entry(panels_dir, "p_004")["is_transition_blank"] is True
    # 备份放在子目录，顶层只剩成品图。
    assert (panels_dir / ".originals" / "last_split_backup" / "panels.json").is_file()
    assert sorted(path.name for path in panels_dir.glob("*.png")) == [
        "p_001.png",
        "p_002.png",
        "p_003.png",
        "p_004.png",
    ]

    undone = client.post(f"/api/episodes/{episode_id}/panels/undo-split")
    assert undone.status_code == 200, undone.text
    assert undone.json()["panel_count"] == 3
    assert _panel_ids_in(panels_dir) == ["p_001", "p_002", "p_003"]
    with Image.open(panels_dir / "p_002.png") as restored:
        assert (restored.width, restored.height) == (600, 1200)
    assert _manifest_entry(panels_dir, "p_003")["is_transition_blank"] is True


def test_undo_split_without_backup_is_400(tmp_path) -> None:
    """没拆过就撤销 → 400（不是 500）。"""
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(600, 900)])
    client = _api(config)

    response = client.post(f"/api/episodes/{series_id}_{EPISODE_SUFFIX}/panels/undo-split")

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# D. 改图必失效下游（旧识图与新图对不上）
# ---------------------------------------------------------------------------
def test_crop_and_split_invalidate_stale_vision(tmp_path) -> None:
    """已有 vision.json 时，裁剪与拆分都要清掉旧识图，且绝不能碰 02_panels。"""
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 900), (600, 1200)])
    vision_path = _write_vision(series_dir)
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    cropped = client.post(
        f"/api/episodes/{episode_id}/panels/p_001/crop",
        json={"box": [0.0, 0.0, 0.5, 0.5]},
    )
    assert cropped.status_code == 200, cropped.text
    assert cropped.json()["reset_downstream"] is True
    assert not vision_path.exists()
    # 02_panels 在 S3 上游，清理下游不能连切好的图一起删。
    assert _panel_ids_in(panels_dir) == ["p_001", "p_002"]
    assert (panels_dir / "panels.json").is_file()

    # 再写回旧识图，验证拆分会同样清掉。
    _write_vision(series_dir)
    split = client.post(
        f"/api/episodes/{episode_id}/panels/p_002/split",
        json={"split_y": 0.5},
    )
    assert split.status_code == 200, split.text
    assert split.json()["reset_downstream"] is True
    assert not vision_path.exists()
    assert len(_panel_ids_in(panels_dir)) == 3


# ---------------------------------------------------------------------------
# E. S3 长图切片合并：焦点不再锁死第 1 片
# ---------------------------------------------------------------------------
def _tile(index: int, top: int, bottom: int, total: int) -> s3_vision.PanelTile:
    return s3_vision.PanelTile(
        image=Image.new("RGB", (8, 8), (0, 0, 0)),
        top=top,
        bottom=bottom,
        total_height=total,
        index=index,
        count=2,
    )


def test_merge_tile_payloads_prefers_dialogue_tile_focus() -> None:
    """第 1 片纯字卡无对白、第 2 片含核心对白 → 取第 2 片的 focus_region。"""
    total = 2000
    header = _tile(0, 0, 1000, total)
    hero = _tile(1, 1000, 2000, total)
    merged = s3_vision._merge_tile_payloads(
        "p_001",
        [
            (
                header,
                {
                    "scene_summary": "标题卡片",
                    "dialogues": [],
                    "sfx_list": [],
                    "focus_region": [0.1, 0.1, 0.9, 0.9],
                    "is_transition_blank": False,
                    "is_pure_text_card": True,
                    "non_story_type": "none",
                },
            ),
            (
                hero,
                {
                    "scene_summary": "他握紧了拳头。",
                    "dialogues": [
                        {"speaker_guess": "道振", "text": "我不会再退。", "emotion": "tense"}
                    ],
                    "sfx_list": [],
                    "focus_region": [0.2, 0.3, 0.6, 0.7],
                    "is_transition_blank": False,
                    "is_pure_text_card": False,
                    "non_story_type": "none",
                },
            ),
        ],
    )

    # 第 2 片的 [0.2, 0.3, 0.6, 0.7] 映射回整格：y 从 1000+0.3*1000=1300 到 1700。
    assert merged["focus_region"] == [0.2, 0.65, 0.6, 0.85]
    assert merged["is_pure_text_card"] is False


def test_merge_tile_payloads_without_focus_returns_none() -> None:
    """所有切片都没给 focus_region 时，合并结果保持 None（不凭空编一个框）。"""
    total = 2000
    merged = s3_vision._merge_tile_payloads(
        "p_001",
        [
            (
                _tile(0, 0, 1000, total),
                {"scene_summary": "第一段", "dialogues": [], "sfx_list": []},
            ),
            (
                _tile(1, 1000, 2000, total),
                {"scene_summary": "第二段", "dialogues": [], "sfx_list": []},
            ),
        ],
    )

    assert merged["focus_region"] is None


# ---------------------------------------------------------------------------
# F. v4.70 收口：拆分时的备份顺延与非 PNG 转存
# ---------------------------------------------------------------------------
def _paint(path: Path, color: tuple[int, int, int]) -> None:
    """把已有图片涂成纯色，用来区分各格备份的归属。"""
    with Image.open(path) as source:
        size = (source.width, source.height)
    Image.new("RGB", size, color).save(path)


def _rgb(path: Path) -> tuple[tuple[int, int], tuple[int, int, int]]:
    with Image.open(path) as image:
        return (image.width, image.height), image.convert("RGB").getpixel((0, 0))


def test_split_shifts_original_backups_without_overwriting(tmp_path) -> None:
    """连续平移改名不能把还没读到的单格备份覆盖掉。

    原 p_002 / p_003 都裁剪过（各有备份），拆分 p_001 后它们顺延成 p_003 / p_004：
    备份必须跟着编号走，且两份内容互不覆盖——这正是 v4.70 收口前的 Bug。
    """
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 900), (600, 800), (500, 700)])
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    _paint(panels_dir / "p_001.png", (10, 10, 10))
    _paint(panels_dir / "p_002.png", (200, 0, 0))
    _paint(panels_dir / "p_003.png", (0, 0, 200))

    assert client.post(
        f"/api/episodes/{episode_id}/panels/p_002/crop",
        json={"box": [0.0, 0.0, 0.5, 0.5]},
    ).status_code == 200
    assert client.post(
        f"/api/episodes/{episode_id}/panels/p_003/crop",
        json={"box": [0.0, 0.0, 0.4, 0.4]},
    ).status_code == 200

    split = client.post(
        f"/api/episodes/{episode_id}/panels/p_001/split",
        json={"split_y": 0.5},
    )
    assert split.status_code == 200, split.text
    assert split.json()["panel_count"] == 4

    # 备份精确顺延：p_003 拿到原 p_002 的备份，p_004 拿到原 p_003 的备份。
    assert _rgb(panels_dir / ".originals" / "p_003.png") == ((600, 800), (200, 0, 0))
    assert _rgb(panels_dir / ".originals" / "p_004.png") == ((500, 700), (0, 0, 200))
    # 顶层成品是裁剪后的尺寸，别把备份和成品搞混。
    assert _rgb(panels_dir / "p_003.png") == ((300, 400), (200, 0, 0))
    assert _rgb(panels_dir / "p_004.png") == ((200, 280), (0, 0, 200))

    restored_a = client.post(f"/api/episodes/{episode_id}/panels/p_003/restore")
    assert restored_a.status_code == 200, restored_a.text
    assert _rgb(panels_dir / "p_003.png") == ((600, 800), (200, 0, 0))
    restored_b = client.post(f"/api/episodes/{episode_id}/panels/p_004/restore")
    assert restored_b.status_code == 200, restored_b.text
    assert _rgb(panels_dir / "p_004.png") == ((500, 700), (0, 0, 200))

    undone = client.post(f"/api/episodes/{episode_id}/panels/undo-split")
    assert undone.status_code == 200, undone.text
    assert undone.json()["panel_count"] == 3
    # 图片与单格备份一起回到拆分前（裁剪后、编号 p_001..p_003）的状态。
    assert _rgb(panels_dir / "p_001.png") == ((600, 900), (10, 10, 10))
    assert _rgb(panels_dir / "p_002.png") == ((300, 400), (200, 0, 0))
    assert _rgb(panels_dir / "p_003.png") == ((200, 280), (0, 0, 200))
    assert _rgb(panels_dir / ".originals" / "p_002.png") == ((600, 800), (200, 0, 0))
    assert _rgb(panels_dir / ".originals" / "p_003.png") == ((500, 700), (0, 0, 200))


def _swap_panel_to_jpg(panels_dir: Path, panel_id: str) -> Path:
    """把某一格换成 .jpg（模拟历史 / 手工放入的非 PNG 面板）。"""
    png = panels_dir / f"{panel_id}.png"
    jpg = panels_dir / f"{panel_id}.jpg"
    with Image.open(png) as image:
        image.convert("RGB").save(jpg, format="JPEG", quality=90)
    png.unlink()
    data = json.loads((panels_dir / "panels.json").read_text(encoding="utf-8"))
    for item in data.get("panels") or []:
        if item.get("panel_id") == panel_id:
            item["image_path"] = str(jpg.resolve())
    (panels_dir / "panels.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return jpg


def test_split_converts_non_png_panel_to_real_png(tmp_path) -> None:
    """目录里有 .jpg 时，重编号后的 p_XXX.png 必须是真正的 PNG 流。"""
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 900), (600, 800), (500, 700)])
    _swap_panel_to_jpg(panels_dir, "p_002")
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.post(
        f"/api/episodes/{episode_id}/panels/p_001/split",
        json={"split_y": 0.5},
    )

    assert response.status_code == 200, response.text
    assert response.json()["panel_count"] == 4
    converted = panels_dir / "p_003.png"
    assert converted.is_file()
    with Image.open(converted) as image:
        assert image.format == "PNG"
        assert (image.width, image.height) == (600, 800)
    # 顶层不该再留下原始的 .jpg（否则会被 S3 当成多出来的一格）。
    assert not (panels_dir / "p_002.jpg").exists()
    assert sorted(path.name for path in panels_dir.glob("*.png")) == [
        "p_001.png",
        "p_002.png",
        "p_003.png",
        "p_004.png",
    ]
