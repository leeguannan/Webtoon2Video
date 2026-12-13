"""Patch v4.76：镜头编排「逐格核对进度」sidecar。

一个 65 话的作品一话常有 150~300 格，人工逐格核对译文要跨好几天。
浏览器 localStorage 会随换机器 / 清缓存丢失，所以进度必须落盘。

落盘位置是**话次根目录**的 ``panel_review_marks.json``，不是 ``03_vision/``：

* 它记录的是"人有没有看过这一格"，横跨 Stage 2（切图）与 Stage 3（识图），
  不属于任何一个阶段的产物；
* 重跑 Stage 3 会覆写 ``03_vision/``，而人工的核对进度不该被一次重跑清空；
* 反过来，如果复核后仍要重来，用户可以逐格取消勾选。

文件结构（``panels`` 只记录已核对的格子，未核对的不出现，避免文件随格数膨胀）::

    {
      "version": 1,
      "panel_count": 1,
      "panels": {
        "p_027": {"reviewed": true, "at": "2026-12-13T12:34:56+00:00"}
      }
    }

任何解析失败都按「全部未核对」降级——进度丢失可以重看，抛错会让人打不开
镜头编排页。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.io_utils import write_json_atomic

#: 核对进度 sidecar 文件名（位于话次根目录）。
REVIEW_MARKS_FILENAME = "panel_review_marks.json"

#: 文件结构版本。后续若改结构，靠它做兼容分支。
REVIEW_MARKS_VERSION = 1


def review_marks_path(episode_dir: str | Path) -> Path:
    """返回该话的核对进度文件路径。"""
    return Path(episode_dir) / REVIEW_MARKS_FILENAME


def load_review_marks(episode_dir: str | Path) -> dict[str, dict[str, Any]]:
    """读取已核对标记，返回 ``{panel_id: {"reviewed": True, "at": ...}}``。

    文件不存在、内容损坏、结构不对，一律返回空字典（不抛错）。
    """
    path = review_marks_path(episode_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 进度文件损坏不应阻断页面加载
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("panels")
    if not isinstance(raw, dict):
        # 兼容直接以 ``{panel_id: {...}}`` 平铺的写法（早期手写/外部产出）。
        raw = data
    marks: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        if not value.get("reviewed"):
            continue
        marks[str(key)] = {
            "reviewed": True,
            "at": str(value.get("at") or ""),
        }
    return marks


def reviewed_panel_ids(episode_dir: str | Path) -> set[str]:
    """已核对的分镜 ID 集合（供 payload 一次性打标，避免逐格读盘）。"""
    return set(load_review_marks(episode_dir))


def set_panel_reviewed(
    episode_dir: str | Path, panel_id: str, reviewed: bool
) -> dict[str, Any]:
    """写入 / 撤销单格核对标记，返回 ``{panel_id, reviewed, reviewed_count}``。

    全部撤销后直接删掉文件，不留一个空壳（让它保持"没有核对过"的原始状态）。
    """
    panel_key = str(panel_id)
    marks = load_review_marks(episode_dir)
    if reviewed:
        marks[panel_key] = {
            "reviewed": True,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    else:
        marks.pop(panel_key, None)

    path = review_marks_path(episode_dir)
    if marks:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            path,
            {
                "version": REVIEW_MARKS_VERSION,
                "panel_count": len(marks),
                "panels": marks,
            },
        )
    else:
        path.unlink(missing_ok=True)
    return {
        "panel_id": panel_key,
        "reviewed": bool(reviewed),
        "reviewed_count": len(marks),
    }
