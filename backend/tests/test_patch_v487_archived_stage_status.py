"""Patch v4.87：归档话次的**阶段级**状态与话次级对齐。

真实事故（v4.86 上线后用户反馈）：《唯一的希望》EP.001（``wt_5081_ep_001``）
成片已出、已归档、话次状态 ``done``，侧边栏进度却显示 ``7/8``——
``S1 本地下载`` 被判成 ``pending``，于是 v4.86 的「8/8 才折叠」把它当成
未完成话次留在快切列表最上方。

根因：``web.workspace_views.WorkspaceView.stage_progress`` 的阶段状态是
「manifest 记录 → 内存运行态 → 磁盘产物」三方合并。EP.001 当年从 S2 起步，
manifest 里没有 ``s1_crawler`` 记录；归档清理又清空了 ``01_raw``，
磁盘推断同样判不出 S1 → ``pending``。而 v4.11 已经把
「归档 + 成片还在 → 话次状态保持 done」兜住了，**却只修话次级**，
阶段级没做对称修正，于是出现「话次 done / 阶段 7/8」的自相矛盾。

修复：阶段级同样应用 v4.11 的语义——归档且成片还在时，仍为 ``pending``
的阶段视为已完成（``failed`` / ``running`` 等真实状态一律不动）。
"""

from __future__ import annotations

import json
from pathlib import Path

from core.config import AppConfig, WorkspaceConfig
from web.server import WorkspaceView

SERIES_ID = "wt_stage"

#: EP.001 同型：manifest 从 S2 开始记录（没有 s1_crawler 条目），S2~S7 全 done。
DONE_FROM_S2: dict[str, str] = {
    "s2_segmenter": "done",
    "s3_vision": "done",
    "s4_scriptwriter": "done",
    "s5_tts": "done",
    "s6_timeline": "done",
    "s7_renderer": "done",
}

_STAGE_DIRS = (
    "01_raw",
    "02_panels",
    "03_vision",
    "04_script",
    "05_audio",
    "06_plan",
    "07_out",
)


def _write_episode(
    root: Path,
    episode_no: int,
    *,
    stages: dict[str, str],
    archived: bool = False,
    with_video: bool = False,
    with_raw_images: bool = False,
) -> Path:
    """在临时工作区里搭出一话的真实目录与 manifest。"""
    ep_dir = root / SERIES_ID / "episodes" / f"ep_{episode_no:03d}"
    ep_dir.mkdir(parents=True, exist_ok=True)
    for name in _STAGE_DIRS:
        (ep_dir / name).mkdir(parents=True, exist_ok=True)
    if with_raw_images:
        (ep_dir / "01_raw" / "001.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    if with_video:
        (ep_dir / "07_out" / f"{SERIES_ID}_ep_{episode_no:03d}.mp4").write_bytes(b"\x00" * 1024)
    manifest = {
        "episode_id": f"{SERIES_ID}_ep_{episode_no:03d}",
        "series_id": SERIES_ID,
        "episode_no": episode_no,
        "stages": {
            stage: {
                "stage": stage,
                "status": status,
                "artifact": None,
                "error": None,
                "updated_at": "2026-11-18T07:23:39+00:00",
            }
            for stage, status in stages.items()
        },
        "created_at": "2026-11-16T06:43:19+00:00",
        "updated_at": "2026-11-20T05:20:31+00:00",
        "archived": archived,
        "archived_at": "2026-11-20T05:20:31+00:00" if archived else None,
        "archived_duration_ms": 322993 if archived else 0,
    }
    (ep_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return ep_dir


def _view(root: Path) -> WorkspaceView:
    return WorkspaceView(AppConfig(workspace=WorkspaceConfig(root=root)))


def _stage_map(view: WorkspaceView, episode_no: int) -> dict[str, str]:
    stages = view.stage_progress(SERIES_ID, episode_no, None)
    return {item["id"]: item["status"] for item in stages}


def test_archived_episode_with_video_marks_pending_stage_done(tmp_path: Path) -> None:
    """核心复现：归档 + 成片还在 + manifest 无 S1 记录 → S1 判为 done（8/8）。"""
    _write_episode(
        tmp_path, 1, stages=DONE_FROM_S2, archived=True, with_video=True
    )
    statuses = _stage_map(_view(tmp_path), 1)
    assert statuses["s1_crawler"] == "done"
    assert all(status == "done" for status in statuses.values())


def test_archived_episode_keeps_failed_stage(tmp_path: Path) -> None:
    """真实失败状态不受兜底影响（failed 不能被改写成 done）。"""
    stages = dict(DONE_FROM_S2)
    stages["s3_vision"] = "failed"
    _write_episode(tmp_path, 1, stages=stages, archived=True, with_video=True)
    statuses = _stage_map(_view(tmp_path), 1)
    assert statuses["s3_vision"] == "failed"
    assert statuses["s1_crawler"] == "done"


def test_archived_episode_without_video_keeps_pending(tmp_path: Path) -> None:
    """归档了但成片不在 → 不套用兜底，S1 仍是 pending。"""
    _write_episode(
        tmp_path, 1, stages=DONE_FROM_S2, archived=True, with_video=False
    )
    statuses = _stage_map(_view(tmp_path), 1)
    assert statuses["s1_crawler"] == "pending"


def test_unarchived_episode_keeps_pending(tmp_path: Path) -> None:
    """未归档话次行为不变：仍按 manifest / 磁盘产物判定。"""
    _write_episode(
        tmp_path, 1, stages=DONE_FROM_S2, archived=False, with_video=True
    )
    statuses = _stage_map(_view(tmp_path), 1)
    assert statuses["s1_crawler"] == "pending"


def test_unarchived_episode_with_raw_images_is_done(tmp_path: Path) -> None:
    """正常路径回归：S1 产物在盘上时判 done（原有行为不变）。"""
    _write_episode(
        tmp_path,
        1,
        stages=DONE_FROM_S2,
        archived=False,
        with_video=False,
        with_raw_images=True,
    )
    statuses = _stage_map(_view(tmp_path), 1)
    assert statuses["s1_crawler"] == "done"


def test_archived_episode_status_stays_done(tmp_path: Path) -> None:
    """v4.11 回归：归档 + 成片还在 → 话次级状态仍是 done。"""
    _write_episode(
        tmp_path, 1, stages=DONE_FROM_S2, archived=True, with_video=True
    )
    item = _view(tmp_path).episode_item(SERIES_ID, 1)
    assert item["status"] == "done"
    assert item["archived"] is True


def test_fresh_episode_stays_idle(tmp_path: Path) -> None:
    """全新话次：阶段全 pending、话次级 idle（未被兜底误判成完成）。"""
    _write_episode(tmp_path, 3, stages={}, archived=False, with_video=False)
    view = _view(tmp_path)
    statuses = _stage_map(view, 3)
    assert all(status == "pending" for status in statuses.values())
    assert view.episode_item(SERIES_ID, 3)["status"] == "idle"
