"""PATCH v4.70 —— Stage 2 切图后的人工改图（裁剪主体 / 还原 / 横向拆分 / 撤销）。

**为什么需要这一层**：Stage 2 的切图是纯几何启发式，切出来的格子难免有两类
问题——(a) 画格里留着大片页边、水印或相邻格的残边，主体只占中间一小块，
Stage 3 识图与 Stage 6 渲染都按整格取景，主体被缩小；(b) 两格画面粘在一起
（中间没有可识别的缝隙），被切成了一张「一格两画面」的长图。以前只能整话重切，
代价是把 200 多格全部推倒重来，用户手工调过的格子也一起没了。

本模块提供**单格级**的物理改图，全部只动 ``02_panels/`` 顶层图与其清单：

* :func:`crop_panel_image` —— 按归一化框选裁剪并覆盖原图（首刀前自动备份原图）；
* :func:`restore_panel_image` —— 一键还原到第一次裁剪前的那张 S2 原图；
* :func:`split_panel_image` —— 横向一刀切分粘连格，并对全目录重新编号；
* :func:`undo_split_panels` —— 撤销最近一次拆分，整目录回滚。

三条铁律：

1. **备份必须放在子目录**（``02_panels/.originals/``）。``stages.s3_vision.
   list_panel_images`` 与 ``stages.s6_timeline.scan_panels`` 只扫 ``02_panels/``
   **顶层文件**，把备份放在顶层会被当成新的分镜一起送进识图与成片。
2. **绝不产生带字母/下划线后缀的 ID**（``p_011a`` / ``p_011_1``）。
   ``web/routes/storyboard.py`` 的 ``flag_panel`` 与 ``web/workspace_views.py``
   的 ``_match_vision`` 都靠「只抽数字」做模糊匹配，带后缀的 ID 会和数字相同的
   原格撞车。拆分后统一重排成 ``p_001 … p_{N+1}``。
3. **只改磁盘，不碰下游产物**。清理 ``03_vision`` 及更下游（旧识图与新图对不上）
   由 HTTP 路由层调 ``ManifestManager.reset_from_stage`` 完成——本模块不 import
   ``core.manifest``，避免 core 之间互相牵连。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image

from core.io_utils import write_json_atomic

#: Stage 2 面板目录名（与 ``core.manifest.STAGE_DIR_NAMES["s2_segmenter"]`` 一致）。
PANELS_DIRNAME = "02_panels"
#: 面板清单文件名（与 ``stages.s2_segmenter.PANELS_MANIFEST_FILENAME`` 一致）。
PANELS_MANIFEST_FILENAME = "panels.json"
#: 原图备份子目录（**必须**是子目录，见模块文档铁律 1）。
ORIGINALS_DIRNAME = ".originals"
#: 缩略图缓存子目录（与 ``web/server.py`` 的 ``_panel_thumbnail`` 一致）。
THUMBS_DIRNAME = ".thumbs"
#: 拆分快照子目录名（``.originals/last_split_backup/``）。
LAST_SPLIT_BACKUP_DIRNAME = "last_split_backup"
#: 拆分快照里的话次 sidecar 备份目录名（位于拆分快照下）。
EPISODE_SIDECARS_BACKUP_DIRNAME = "_episode_sidecars"
#: 拆分时需要快照 / 回滚的话次 sidecar（相对话次根目录）。
EPISODE_SIDECAR_PATHS = (
    "panel_review_marks.json",
    "panel_narration.json",
    "04_script/storyboard.json",
)
#: Stage 2 面板图片后缀（判定 ``02_panels`` 顶层文件用）。
PANEL_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})

#: 裁剪/拆分后任一边的最小像素（再小就只剩噪点，没有保留价值）。
MIN_PANEL_EDGE_PX = 32
#: 拆分点允许的归一化纵向区间（太靠边等于没切）。
SPLIT_Y_MIN = 0.03
SPLIT_Y_MAX = 0.97
#: 重新编号时的标准文件名模板。
PANEL_FILENAME_TEMPLATE = "p_{index:03d}.png"


class PanelEditError(Exception):
    """改图失败（面板不存在 / 坐标非法 / 尺寸过小 / 无可撤销拆分）。"""


# ---------------------------------------------------------------------------
# 路径与清单
# ---------------------------------------------------------------------------
def panels_dir_for(episode_dir: str | Path) -> Path:
    """某话的面板目录：``episodes/ep_XXX/02_panels``。"""
    return Path(episode_dir) / PANELS_DIRNAME


def manifest_path(panels_dir: str | Path) -> Path:
    return Path(panels_dir) / PANELS_MANIFEST_FILENAME


def originals_dir(panels_dir: str | Path) -> Path:
    return Path(panels_dir) / ORIGINALS_DIRNAME


def original_backup_path(panels_dir: str | Path, panel_id: str) -> Path:
    return originals_dir(panels_dir) / f"{panel_id}.png"


def has_original_backup(panels_dir: str | Path, panel_id: str) -> bool:
    return original_backup_path(panels_dir, panel_id).is_file()


def last_split_backup_dir(panels_dir: str | Path) -> Path:
    return originals_dir(panels_dir) / LAST_SPLIT_BACKUP_DIRNAME


def episode_sidecars_backup_dir(panels_dir: str | Path) -> Path:
    """拆分快照里的 sidecar 备份目录：``.originals/last_split_backup/_episode_sidecars``。"""
    return last_split_backup_dir(panels_dir) / EPISODE_SIDECARS_BACKUP_DIRNAME


def has_split_backup(panels_dir: str | Path) -> bool:
    """是否存在可撤销的拆分快照。"""
    backup = last_split_backup_dir(panels_dir)
    return (backup / PANELS_MANIFEST_FILENAME).is_file()


def clear_thumb_cache(panels_dir: str | Path, panel_id: str) -> int:
    """删除某格在 ``.thumbs/`` 下的全部旧缩略图，返回删除数量。

    裁剪/还原后原图 mtime 会变新，``_panel_thumbnail`` 的 stale 判据本会重建，
    但**拆分**会让编号整体错位、**还原**可能把 mtime 改回更旧的值，此时
    陈旧缓存会被继续命中。这里直接清掉，让下一次请求必定重建。
    """
    thumbs = Path(panels_dir) / THUMBS_DIRNAME
    if not thumbs.is_dir():
        return 0
    removed = 0
    for path in thumbs.glob(f"{panel_id}_w*"):
        if path.is_file():
            try:
                path.unlink()
                removed += 1
            except OSError:  # pragma: no cover - 删不掉不该阻断改图
                pass
    return removed


def clear_all_thumb_cache(panels_dir: str | Path) -> int:
    """清空整个缩略图缓存目录（拆分/撤销后编号整体变化时用）。"""
    thumbs = Path(panels_dir) / THUMBS_DIRNAME
    if not thumbs.is_dir():
        return 0
    removed = 0
    for path in thumbs.iterdir():
        if path.is_file():
            try:
                path.unlink()
                removed += 1
            except OSError:  # pragma: no cover
                pass
    return removed


def load_manifest(panels_dir: str | Path) -> dict[str, Any]:
    """读取 ``02_panels/panels.json``（缺失或损坏时返回空字典）。"""
    path = manifest_path(panels_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def manifest_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = data.get("panels") if isinstance(data, dict) else None
    return [item for item in (items or []) if isinstance(item, dict)]


def find_manifest_entry(
    items: Sequence[dict[str, Any]], panel_id: str
) -> dict[str, Any] | None:
    """在清单里找某一格的条目。

    先用精确 ID，再用「只抽数字」比对——与 ``flag_panel`` / ``_match_vision``
    的历史容错口径保持一致（``p_001`` 与 ``panel_001`` 视为同一格）。
    """
    for item in items:
        if str(item.get("panel_id") or "") == panel_id:
            return item
    digits_target = "".join(ch for ch in panel_id if ch.isdigit())
    if not digits_target:
        return None
    for item in items:
        value = str(item.get("panel_id") or "")
        digits = "".join(ch for ch in value if ch.isdigit())
        if digits and digits == digits_target:
            return item
    return None


def panel_image_path(panels_dir: str | Path, panel_id: str, entry: Any = None) -> Path:
    """定位某一格的面板图（清单路径优先，其次同名同目录回退多后缀）。"""
    root = Path(panels_dir)
    if isinstance(entry, dict):
        raw = str(entry.get("image_path") or "")
        if raw:
            candidate = Path(raw)
            if candidate.is_file():
                return candidate
            sibling = root / candidate.name
            if sibling.is_file():
                return sibling
    direct = root / f"{panel_id}.png"
    if direct.is_file():
        return direct
    for path in sorted(root.glob(f"{panel_id}.*")):
        if path.is_file():
            return path
    raise PanelEditError(f"找不到分镜图片：{panel_id}")


# ---------------------------------------------------------------------------
# 几何同步
# ---------------------------------------------------------------------------
def _apply_geometry(entry: dict[str, Any], width: int, height: int) -> None:
    """按新尺寸同步清单里的宽高 / 宽高比 / 长竖格标记。"""
    entry["width"] = int(width)
    entry["height"] = int(height)
    entry["aspect_ratio"] = (width / height) if height else 0.0
    entry["is_tall_panel"] = bool(width and height and height >= 2 * width)


def _save_manifest(panels_dir: Path, data: dict[str, Any], items: list[dict[str, Any]]) -> None:
    payload = dict(data) if isinstance(data, dict) else {}
    payload["panels"] = items
    payload["panel_count"] = len(items)
    write_json_atomic(manifest_path(panels_dir), payload)


def _entry_panel_id(entry: dict[str, Any]) -> str:
    return str(entry.get("panel_id") or "")


def _entry_image_name(entry: dict[str, Any], panels_dir: Path) -> str:
    raw = str(entry.get("image_path") or "")
    if raw:
        name = Path(raw).name
        if (panels_dir / name).is_file():
            return name
    return f"{_entry_panel_id(entry)}.png"


def ordered_entries(panels_dir: Path, data: dict[str, Any]) -> list[dict[str, Any]]:
    """按清单顺序（无清单时按文件名）返回现存面板的条目列表。"""
    items = manifest_items(data)
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        panel_id = _entry_panel_id(item)
        if not panel_id or panel_id in seen:
            continue
        try:
            panel_image_path(panels_dir, panel_id, item)
        except PanelEditError:
            continue
        seen.add(panel_id)
        ordered.append(item)
    # 清单之外的新图片（手工丢进来的）补在末尾，避免拆分时被漏掉。
    on_disk = sorted(
        (
            path
            for path in panels_dir.iterdir()
            if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
        ),
        key=lambda path: path.name,
    )
    for path in on_disk:
        if path.stem in seen:
            continue
        seen.add(path.stem)
        ordered.append(
            {
                "panel_id": path.stem,
                "image_path": str(path.resolve()),
                "source_slice_range": [0, 0],
                "is_transition_blank": False,
            }
        )
    return ordered


def _image_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        return int(image.width), int(image.height)


def _save_image(image: Image.Image, target: Path) -> None:
    """按目标后缀保存（PNG 无损；JPEG 保持高质量，避免反复改图糊掉）。"""
    suffix = target.suffix.lower()
    target.parent.mkdir(parents=True, exist_ok=True)
    if suffix in {".jpg", ".jpeg"}:
        image.convert("RGB").save(target, format="JPEG", quality=95)
        return
    if suffix == ".webp":
        image.save(target, format="WEBP", quality=95)
        return
    if suffix == ".bmp":
        image.save(target, format="BMP")
        return
    image.save(target, format="PNG")


def _write_image_atomic(image: Image.Image, target: Path) -> None:
    """先写同目录临时文件再改名的原子保存（半截图不会被当成成图）。"""
    temp = target.with_name(f".{target.name}.tmp")
    _save_image(image, temp)
    temp.replace(target)


# ---------------------------------------------------------------------------
# 裁剪 / 还原
# ---------------------------------------------------------------------------
def _normalize_box(box: Sequence[float]) -> tuple[float, float, float, float]:
    if len(tuple(box)) != 4:
        raise PanelEditError("框选坐标必须是 [x1, y1, x2, y2] 四个归一化数值")
    try:
        x1, y1, x2, y2 = (float(value) for value in box)
    except (TypeError, ValueError) as exc:
        raise PanelEditError("框选坐标必须是归一化数值") from exc
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        raise PanelEditError("框选坐标越界：要求 0 ≤ x1 < x2 ≤ 1、0 ≤ y1 < y2 ≤ 1")
    return x1, y1, x2, y2


def crop_panel_image(
    panels_dir: str | Path, panel_id: str, box: Sequence[float]
) -> dict[str, Any]:
    """按归一化框选裁剪某一格，覆盖原图并同步清单。

    首次裁剪前把**当前原图**复制进 ``.originals/{panel_id}.png``；已存在备份时
    绝不覆盖——连续裁剪多次后点「恢复原图」仍能回到 S2 切出来的那一张。
    """
    root = Path(panels_dir)
    data = load_manifest(root)
    items = manifest_items(data)
    entry = find_manifest_entry(items, panel_id) or {}
    target = panel_image_path(root, panel_id, entry)
    x1, y1, x2, y2 = _normalize_box(box)

    with Image.open(target) as source:
        width, height = int(source.width), int(source.height)
        left, right = round(x1 * width), round(x2 * width)
        top, bottom = round(y1 * height), round(y2 * height)
        left, right = max(0, left), min(width, right)
        top, bottom = max(0, top), min(height, bottom)
        if right - left < MIN_PANEL_EDGE_PX or bottom - top < MIN_PANEL_EDGE_PX:
            raise PanelEditError(
                f"框选区域太小：宽高都要至少 {MIN_PANEL_EDGE_PX}px"
                f"（当前 {max(0, right - left)}×{max(0, bottom - top)}px）"
            )
        backup = original_backup_path(root, panel_id)
        if not backup.is_file():
            originals_dir(root).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(target, backup)
        cropped = source.crop((left, top, right, bottom))
        # Pillow 的 crop 是惰性的：先 load 出来，别在源图关闭后再去读像素。
        cropped.load()

    _write_image_atomic(cropped, target)
    clear_thumb_cache(root, panel_id)

    new_width, new_height = cropped.width, cropped.height
    if entry:
        entry["image_path"] = str(target.resolve())
        _apply_geometry(entry, new_width, new_height)
        _save_manifest(root, data, items)

    return {
        "panel_id": panel_id,
        "image_name": target.name,
        "width": int(new_width),
        "height": int(new_height),
        "source_slice_range": list(entry.get("source_slice_range") or [0, 0]),
        "is_transition_blank": bool(entry.get("is_transition_blank")),
        "has_original_backup": backup.is_file(),
    }


def restore_panel_image(panels_dir: str | Path, panel_id: str) -> dict[str, Any]:
    """把某一格还原成首次裁剪前的原图（并删除该备份）。"""
    root = Path(panels_dir)
    data = load_manifest(root)
    items = manifest_items(data)
    entry = find_manifest_entry(items, panel_id) or {}
    backup = original_backup_path(root, panel_id)
    if not backup.is_file():
        raise PanelEditError(f"分镜 {panel_id} 没有可还原的原图备份")
    target = panel_image_path(root, panel_id, entry)
    temp = target.with_name(f".{target.name}.tmp")
    shutil.copyfile(backup, temp)
    temp.replace(target)
    try:
        backup.unlink()
    except OSError:  # pragma: no cover - 删不掉备份不该阻断还原
        pass
    clear_thumb_cache(root, panel_id)

    with Image.open(target) as restored:
        width, height = int(restored.width), int(restored.height)
    if entry:
        entry["image_path"] = str(target.resolve())
        _apply_geometry(entry, width, height)
        _save_manifest(root, data, items)

    return {
        "panel_id": panel_id,
        "image_name": target.name,
        "width": width,
        "height": height,
        "source_slice_range": list(entry.get("source_slice_range") or [0, 0]),
        "is_transition_blank": bool(entry.get("is_transition_blank")),
        "has_original_backup": False,
    }


# ---------------------------------------------------------------------------
# 横向拆分 / 撤销
# ---------------------------------------------------------------------------
def _snapshot_for_split(root: Path, items: list[dict[str, Any]]) -> None:
    """把拆分前的整组面板图与清单快照到 ``.originals/last_split_backup/``。

    只保留最近一次（旧快照先整体删除），并连带快照单格备份目录
    ``.originals/*.png``——撤销后编号回到原样，备份的命名也必须一起回去。
    Patch v4.84：同时把会发生编号错位的话次 sidecar（核对进度 / 本格旁白 /
    人工镜头编排）快照到 ``_episode_sidecars/``，撤销时一起回滚。
    """
    backup = last_split_backup_dir(root)
    if backup.is_dir():
        shutil.rmtree(backup, ignore_errors=True)
    # 旧快照清空后，_episode_sidecars 也一并消失；无论是否真的有 sidecar，
    # 都建出这个目录作为「本次快照支持 sidecar 回滚」的标记（旧快照没有它）。
    sidecars_dir = backup / EPISODE_SIDECARS_BACKUP_DIRNAME
    sidecars_dir.mkdir(parents=True, exist_ok=True)
    (backup / ORIGINALS_DIRNAME).mkdir(parents=True, exist_ok=True)
    for item in items:
        try:
            source = panel_image_path(root, _entry_panel_id(item), item)
        except PanelEditError:  # pragma: no cover - 清单已过滤，理论进不来
            continue
        shutil.copyfile(source, backup / source.name)
        single = original_backup_path(root, _entry_panel_id(item))
        if single.is_file():
            shutil.copyfile(single, backup / ORIGINALS_DIRNAME / single.name)
    source_manifest = manifest_path(root)
    if source_manifest.is_file():
        shutil.copyfile(source_manifest, backup / PANELS_MANIFEST_FILENAME)
    else:  # pragma: no cover - 无清单时也留一份空壳，标记「有快照」
        write_json_atomic(
            backup / PANELS_MANIFEST_FILENAME,
            {"panels": [dict(item) for item in items]},
        )
    episode_root = root.parent
    for relative in EPISODE_SIDECAR_PATHS:
        source = episode_root / relative
        if not source.is_file():
            continue
        target = sidecars_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _restore_episode_sidecars(root: Path) -> int:
    """把拆分快照里的 sidecar 还原到话次根目录，返回还原的文件数。

    仅当快照里存在 ``_episode_sidecars/`` 时执行（旧版本快照没有该目录，
    无从判断拆分前是否存在这些文件，保守跳过）。备份里有就复制回去；备份里
    没有说明拆分前不存在，把当前目标文件清理掉——覆盖「拆分后新建」场景。
    """
    backup = last_split_backup_dir(root)
    sidecars_dir = backup / EPISODE_SIDECARS_BACKUP_DIRNAME
    if not sidecars_dir.is_dir():
        return 0
    episode_root = root.parent
    restored = 0
    for relative in EPISODE_SIDECAR_PATHS:
        target = episode_root / relative
        saved = sidecars_dir / relative
        if saved.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(saved, target)
            restored += 1
        else:
            target.unlink(missing_ok=True)
    return restored


def _is_panel_or_manifest_file(path: Path) -> bool:
    """是否是 ``02_panels`` 顶层应当被清理 / 搬运的面板图或清单。"""
    return path.is_file() and (
        path.suffix.lower() in PANEL_IMAGE_SUFFIXES
        or path.name == PANELS_MANIFEST_FILENAME
    )


def _restore_split_snapshot(root: Path) -> None:
    """拆分 / 撤销中途出现 ``OSError`` 时，从快照尽力恢复顶层与备份。

    绝不吞掉原始异常：调用方在 ``except OSError`` 里调用本函数后继续 ``raise``。
    恢复动作本身逐项兜底，避免二次失败遮蔽原始错误；重点是保证 ``02_panels``
    顶层不留下半空目录（原图与 ``panels.json`` 必须完整）。
    """
    backup = last_split_backup_dir(root)
    if not backup.is_dir():
        return
    for path in list(root.iterdir()):
        if _is_panel_or_manifest_file(path):
            try:
                path.unlink()
            except OSError:
                pass
    for path in backup.iterdir():
        if path.is_file():
            try:
                shutil.copyfile(path, root / path.name)
            except OSError:
                pass
    singles_backup = backup / ORIGINALS_DIRNAME
    if singles_backup.is_dir():
        singles_dir = originals_dir(root)
        try:
            singles_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        for path in list(singles_dir.glob("*.png")):
            try:
                path.unlink()
            except OSError:
                pass
        for path in singles_backup.iterdir():
            if path.is_file():
                try:
                    shutil.copyfile(path, singles_dir / path.name)
                except OSError:
                    pass
    staging = root / ".staging_rename"
    if staging.is_dir():
        shutil.rmtree(staging, ignore_errors=True)
    try:
        _restore_episode_sidecars(root)
    except OSError:
        pass


def _clear_originals_for_renamed(root: Path, keep: set[str]) -> None:
    """清掉不在 ``keep`` 里的单格备份（拆分后原格已不存在）。"""
    folder = originals_dir(root)
    if not folder.is_dir():
        return
    for path in folder.glob("*.png"):
        if path.stem in keep:
            continue
        try:
            path.unlink()
        except OSError:  # pragma: no cover
            pass


def split_panel_image(
    panels_dir: str | Path, panel_id: str, split_y: float
) -> dict[str, Any]:
    """在纵向 ``split_y`` 处把某一格一分为二，并对全目录重新编号。

    编号规则（铁律 2）：拆分后全部面板按新顺序重排成 ``p_001 … p_{N+1}.png``，
    **绝不产生** ``p_011a`` / ``p_011_1`` 这类带后缀的 ID。
    """
    root = Path(panels_dir)
    try:
        ratio = float(split_y)
    except (TypeError, ValueError) as exc:
        raise PanelEditError("切分点必须是 0~1 的归一化纵向比例") from exc
    if not (SPLIT_Y_MIN <= ratio <= SPLIT_Y_MAX):
        raise PanelEditError(
            f"切分点太靠边：要求在 {SPLIT_Y_MIN:.0%} ~ {SPLIT_Y_MAX:.0%} 之间"
        )

    data = load_manifest(root)
    items = ordered_entries(root, data)
    if not items:
        raise PanelEditError("该话还没有切好的分镜图，无法拆分")
    target_entry = find_manifest_entry(items, panel_id)
    if target_entry is None:
        raise PanelEditError(f"找不到分镜：{panel_id}")
    target_id = _entry_panel_id(target_entry)
    target_path = panel_image_path(root, target_id, target_entry)

    with Image.open(target_path) as source:
        width, height = int(source.width), int(source.height)
        cut = round(ratio * height)
        cut = max(0, min(height, cut))
        if cut < MIN_PANEL_EDGE_PX or height - cut < MIN_PANEL_EDGE_PX:
            raise PanelEditError(
                f"切分后上下两段都要至少 {MIN_PANEL_EDGE_PX}px"
                f"（当前 {cut}px / {max(0, height - cut)}px）"
            )

    _snapshot_for_split(root, items)

    new_items: list[dict[str, Any]] = []
    new_index = 0
    split_ids: list[str] = []
    id_mapping: dict[str, list[str]] = {}

    # 逐格搬进 .staging/，边搬边重编号；目标格搬成上下两张。
    staging = root / ".staging_rename"
    try:
        if staging.is_dir():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        # 单格备份也要随编号顺延，但**不能**就地 replace 到 .originals/：
        # 连续平移改名时 p_012 -> p_013 会先一步把还没处理的 p_013.png 覆盖掉，
        # 后面 p_013..p_N 的「恢复原图」就全错位了。先落暂存，最后统一搬回。
        staged_originals = staging / ORIGINALS_DIRNAME
        staged_originals.mkdir(parents=True, exist_ok=True)

        for item in items:
            current_id = _entry_panel_id(item)
            source_path = panel_image_path(root, current_id, item)
            if current_id == target_id:
                with Image.open(source_path) as image_obj:
                    image_obj.load()
                    top_img = image_obj.crop((0, 0, width, cut))
                    bottom_img = image_obj.crop((0, cut, width, height))
                    top_img.load()
                    bottom_img.load()
                split_ids_for_item: list[str] = []
                for part_img in (top_img, bottom_img):
                    new_index += 1
                    new_id = f"p_{new_index:03d}"
                    new_name = PANEL_FILENAME_TEMPLATE.format(index=new_index)
                    _save_image(part_img, staging / new_name)
                    entry = dict(item)
                    entry.update(
                        {
                            "panel_id": new_id,
                            "image_path": str((root / new_name).resolve()),
                            "source_slice_range": list(
                                item.get("source_slice_range") or [0, 0]
                            ),
                            "is_transition_blank": False,
                        }
                    )
                    _apply_geometry(entry, part_img.width, part_img.height)
                    new_items.append(entry)
                    split_ids.append(new_id)
                    split_ids_for_item.append(new_id)
                id_mapping[current_id] = split_ids_for_item
                continue

            new_index += 1
            new_id = f"p_{new_index:03d}"
            new_name = PANEL_FILENAME_TEMPLATE.format(index=new_index)
            if source_path.suffix.lower() == ".png":
                shutil.copyfile(source_path, staging / new_name)
            else:
                # 历史 / 手工放进来的 .jpg / .webp：目标名是 p_XXX.png，
                # 直接拷字节会让 PNG 扩展名装着 JPEG 流，交给 Pillow 真转一道。
                with Image.open(source_path) as image_obj:
                    image_obj.load()
                    _save_image(image_obj, staging / new_name)
            entry = dict(item)
            entry.update(
                {
                    "panel_id": new_id,
                    "image_path": str((root / new_name).resolve()),
                    "source_slice_range": list(item.get("source_slice_range") or [0, 0]),
                    "is_transition_blank": bool(item.get("is_transition_blank")),
                }
            )
            size = _image_size(staging / new_name)
            _apply_geometry(entry, size[0], size[1])
            new_items.append(entry)
            id_mapping[current_id] = [new_id]
            single = original_backup_path(root, current_id)
            if single.is_file():
                # 复制（不是移动）进暂存区：原备份要等旧图全部搬完再统一清。
                shutil.copyfile(single, staged_originals / f"{new_id}.png")

        # 清顶层旧图与旧清单，再把 staging 的成品搬回来（同目录 rename）。
        for path in list(root.iterdir()):
            if _is_panel_or_manifest_file(path):
                path.unlink()
        for path in staging.iterdir():
            if path.is_dir():
                continue
            path.replace(root / path.name)
        # 旧顶层图搬完后，旧单格备份才作废；此时再让暂存备份按新编号回填，
        # 顺序反过来就会砸掉还没读到的备份（正是 v4.70 收口要修的 Bug）。
        _clear_originals_for_renamed(root, set())
        for path in staged_originals.iterdir():
            path.replace(original_backup_path(root, path.stem))
        staged_originals.rmdir()
        staging.rmdir()
        clear_all_thumb_cache(root)

        _save_manifest(root, data, new_items)
    except OSError:
        # 清理 / 搬运中途失败：立刻用拆分前快照恢复顶层文件与 panels.json，
        # 清掉 staging 残留，再把异常原样抛给调用方（绝不吞掉）。
        _restore_split_snapshot(root)
        raise
    return {
        "panel_id": split_ids[0] if split_ids else "",
        "panel_ids": split_ids,
        "panel_count": len(new_items),
        "split_y": ratio,
        "can_undo": True,
        "id_mapping": id_mapping,
    }


def undo_split_panels(panels_dir: str | Path) -> dict[str, Any]:
    """撤销最近一次拆分：整目录图与 ``panels.json`` 回滚到拆分前的快照。"""
    root = Path(panels_dir)
    backup = last_split_backup_dir(root)
    if not has_split_backup(root):
        raise PanelEditError("没有可撤销的拆分记录")
    restored = 0
    try:
        for path in list(root.iterdir()):
            if _is_panel_or_manifest_file(path):
                path.unlink()
        for path in backup.iterdir():
            if path.is_file():
                shutil.copyfile(path, root / path.name)
                restored += 1
        # 单格备份也一起回滚（拆分时清掉/改了名的备份要回来）。
        singles_backup = backup / ORIGINALS_DIRNAME
        if singles_backup.is_dir():
            singles_dir = originals_dir(root)
            if singles_dir.is_dir():
                for path in singles_dir.glob("*.png"):
                    try:
                        path.unlink()
                    except OSError:  # pragma: no cover
                        pass
            singles_dir.mkdir(parents=True, exist_ok=True)
            for path in singles_backup.iterdir():
                if path.is_file():
                    shutil.copyfile(path, singles_dir / path.name)
                    restored += 1
        # Patch v4.84：sidecar（核对进度 / 本格旁白 / 人工编排）与图片一起回滚。
        _restore_episode_sidecars(root)
        clear_all_thumb_cache(root)
        data = load_manifest(root)
        panel_count = len(manifest_items(data))
    except OSError:
        _restore_split_snapshot(root)
        raise
    shutil.rmtree(backup, ignore_errors=True)
    return {"panel_count": panel_count, "restored_files": restored, "can_undo": False}
