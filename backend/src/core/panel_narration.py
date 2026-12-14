"""Patch v4.79：逐格「本格旁白」人工标注 sidecar。

## 为什么需要它

Stage 4 有一条硬契约（v3.2 Patch 12）：**纯字卡不进画面池**——白底黑字的
寻人启事 / 系统弹窗一旦被选进候选池，就会被念成 PPT 朗读。可这些格子常常
正是剧情关键（海报上写着谁失踪了），AI 自动跳过时人工想补一句就没处可写：
逐格检视器只改识图数据（描述 / 出镜人物 / 对白），旁白属于
``04_script/script.json`` 的 beat，而那个 beat 根本不存在。

## 两种标注

* **写了文字**：S4 定稿后**原样**生成一条 beat，人工原话不做任何改写；
* **只标记、不写文字**（``text`` 为空串）：由 S4 调一次小模型按这一格的
  画面摘要补一句口语解说。

两种情况都让这一格**作为画面出镜**（beat 的 ``target_panel_ids`` 就是它）。

## 落盘位置

话次根目录的 ``panel_narration.json``，与 ``panel_review_marks.json`` 同风格：

* 它是「人的意图」，不属于任何阶段产物；重跑 Stage 3 会覆写 ``03_vision/``，
  但人工写好的旁白不该被一次重跑清空；
* 反过来，删掉标记就等于「这一格按 AI 的判断走」。

文件结构（只记录被标注的格子）::

    {
      "version": 1,
      "panels": {
        "p_013": {"text": "墙上贴着一张寻人启事。", "at": "2026-12-14T01:00:00+00:00"},
        "p_020": {"text": "", "at": "2026-12-14T01:01:00+00:00"}
      }
    }

任何解析失败都按「没有标注」降级——S4 照常按 AI 判断跑，不会因为一个坏
sidecar 就写不出剧本。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.io_utils import write_json_atomic

__all__ = [
    "PANEL_NARRATION_FILENAME",
    "PANEL_NARRATION_VERSION",
    "clear_panel_narration",
    "load_panel_narration",
    "panel_narration_path",
    "save_panel_narration",
]

#: 本格旁白标注文件名（位于话次根目录）。
PANEL_NARRATION_FILENAME = "panel_narration.json"

#: 文件结构版本。后续若改结构，靠它做兼容分支。
PANEL_NARRATION_VERSION = 1


def panel_narration_path(episode_dir: str | Path) -> Path:
    """返回该话的本格旁白标注文件路径。"""
    return Path(episode_dir) / PANEL_NARRATION_FILENAME


def load_panel_narration(episode_dir: str | Path) -> dict[str, str]:
    """读取标注，返回 ``{panel_id: 人工旁白}``（空串 = 只标记要讲）。

    文件不存在、内容损坏、结构不对，一律返回空字典（不抛错）。
    """
    path = panel_narration_path(episode_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 标注文件损坏不应阻断 S4
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("panels")
    if not isinstance(raw, dict):
        # 兼容直接以 ``{panel_id: {...}}`` 或 ``{panel_id: "文本"}`` 平铺的写法。
        raw = data
    marks: dict[str, str] = {}
    for key, value in raw.items():
        panel_id = str(key or "").strip()
        if not panel_id:
            continue
        if isinstance(value, dict):
            text = value.get("text")
        else:
            text = value
        marks[panel_id] = str(text or "").strip()
    return marks


def _write_marks(episode_dir: str | Path, marks: dict[str, str]) -> None:
    """把整份标注写回（空表就删文件），保持"没标注"的原始状态。"""
    path = panel_narration_path(episode_dir)
    if not marks:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        path,
        {
            "version": PANEL_NARRATION_VERSION,
            "panel_count": len(marks),
            "panels": {
                panel_id: {
                    "text": text,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
                for panel_id, text in marks.items()
            },
        },
    )


def save_panel_narration(
    episode_dir: str | Path, panel_id: str, text: str
) -> dict[str, Any]:
    """写入 / 更新单格旁白标注，返回 ``{panel_id, text, marked_count}``。

    ``text`` 为空串也是合法标注——意思是「这一格要讲，但话由 AI 来写」。
    """
    panel_key = str(panel_id or "").strip()
    if not panel_key:
        raise ValueError("panel_id 不能为空")
    marks = load_panel_narration(episode_dir)
    marks[panel_key] = str(text or "").strip()
    _write_marks(episode_dir, marks)
    return {
        "panel_id": panel_key,
        "text": marks[panel_key],
        "marked_count": len(marks),
    }


def clear_panel_narration(episode_dir: str | Path, panel_id: str) -> dict[str, Any]:
    """撤销单格标注（该格回到「按 AI 判断」），返回 ``{panel_id, text, marked_count}``。"""
    panel_key = str(panel_id or "").strip()
    marks = load_panel_narration(episode_dir)
    marks.pop(panel_key, None)
    _write_marks(episode_dir, marks)
    return {
        "panel_id": panel_key,
        "text": "",
        "marked_count": len(marks),
    }
