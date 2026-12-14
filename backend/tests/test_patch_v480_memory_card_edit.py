"""Patch v4.80：记忆确认卡的「本话新增伏笔」支持人工增删（全离线）。

锁定三条契约：

1. ``core.memory_draft.allocate_thread_ids``：人工新增行（``thread_id`` 为空）
   由后端分配下一个空闲 ``tN``，**避开基线记忆体里已占的号**（含已解决的历史
   伏笔，它们不在 ``open_threads`` 里但占着 id）；标题为空的行视为半填空行丢弃；
2. ``web.server._apply_memory_draft_edits``：``new_plot_threads`` 是全量待入库
   列表——删掉的伏笔不出现，加进来的拿到 id，人工给过的 id 原样保留；
3. ``PUT /api/episodes/{id}/memory-draft``：带空 id 新增 → 响应里是 ``tN``；
   删掉一条 → 响应里没有它（＝不写进记忆库）。

为什么必须后端分配：``StoryBibleManager._merge_threads`` 用 ``thread_id`` 做身份键，
撞上既有 ``tN`` 会被当成「更新那条已有伏笔」，把别人的标题描述改掉。
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.memory import StoryBibleManager
from core.memory_draft import (
    allocate_thread_ids,
    build_draft_from_script,
)
from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    PlotThread,
    ScriptBeat,
    save_model,
)
from stages import s0_catalog
from web.job_runner import JobRunner
from web.server import _apply_memory_draft_edits, create_app
from web.schemas import MemoryDraftUpdateRequest


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
def _beat(beat_id: str, text: str) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=text,
        tts_text=text,
        speaker_role="narrator",
        target_panel_ids=["panel_001"],
        speaker_gender="unknown",
        emotion="neutral",
        scene_id="s1",
    )


def _digest(no: int, *, present: Sequence[str] = ("恩彗",)) -> EpisodeDigest:
    return EpisodeDigest(
        episode_no=no,
        one_line_hook=f"第{no}话钩子",
        summary=f"第{no}话梗概。",
        keywords=[],
        characters_present=list(present),
    )


def _profile(name: str, *, first_seen_ep: int, last_seen_ep: int) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=[],
        visual_traits="黑发",
        current_status="神色平静",
        first_seen_ep=first_seen_ep,
        last_seen_ep=last_seen_ep,
        gender="unknown",
    )


def _thread(thread_id: str, introduced_ep: int, title: str) -> PlotThread:
    return PlotThread(
        thread_id=thread_id,
        title=title,
        description=f"{title}的描述",
        introduced_ep=introduced_ep,
    )


def _script(
    episode_no: int,
    series_id: str,
    *,
    threads: Sequence[PlotThread] = (),
    resolved: Sequence[str] = (),
) -> NarrationScript:
    return NarrationScript(
        episode_id=f"{series_id}_ep_{episode_no:03d}",
        hook_title=f"第{episode_no}话",
        beats=[_beat("b1", f"第{episode_no}话的旁白。")],
        episode_digest=_digest(episode_no),
        character_updates=[_profile("恩彗", first_seen_ep=1, last_seen_ep=episode_no)],
        new_plot_threads=list(threads),
        resolved_thread_ids=list(resolved),
    )


# ---------------------------------------------------------------------------
# A. id 分配（纯函数）
# ---------------------------------------------------------------------------
def test_blank_thread_id_gets_next_free_number() -> None:
    got = allocate_thread_ids(
        [
            PlotThread(thread_id="", title="人工补的伏笔", description="", introduced_ep=2),
            PlotThread(thread_id="", title="再来一条", description="", introduced_ep=2),
        ],
        reserved={"t1", "t2"},
    )
    assert [item.thread_id for item in got] == ["t3", "t4"]


def test_allocation_skips_reserved_numbers_including_resolved_history() -> None:
    """已解决的历史伏笔不在 open_threads 里，但仍然占着号，不能被复用。"""
    got = allocate_thread_ids(
        [PlotThread(thread_id="", title="新伏笔", description="", introduced_ep=3)],
        reserved={"t1", "t2", "t5"},
    )
    assert [item.thread_id for item in got] == ["t6"]


def test_manual_ids_are_kept_and_do_not_collide_with_new_ones() -> None:
    got = allocate_thread_ids(
        [
            PlotThread(thread_id="t9", title="人工指定过 id 的", description="", introduced_ep=3),
            PlotThread(thread_id="", title="自动分配的", description="", introduced_ep=3),
        ],
        reserved={"t1"},
    )
    assert [item.thread_id for item in got] == ["t9", "t10"]


def test_blank_title_rows_are_dropped_as_half_filled() -> None:
    got = allocate_thread_ids(
        [
            PlotThread(thread_id="", title="   ", description="只写了描述", introduced_ep=3),
            PlotThread(thread_id="", title="有标题", description="", introduced_ep=3),
        ],
        reserved=set(),
    )
    assert [item.title for item in got] == ["有标题"]
    assert got[0].thread_id == "t1"


def test_no_threads_returns_empty_without_allocating() -> None:
    assert allocate_thread_ids([], reserved={"t1"}) == []


# ---------------------------------------------------------------------------
# B. 草稿合入（删 / 增 / 保留人工 id）
# ---------------------------------------------------------------------------
def _build_draft(*threads: PlotThread):
    return build_draft_from_script(_script(2, "wt_test", threads=list(threads)))


def test_deleting_a_thread_removes_it_from_the_draft() -> None:
    draft = _build_draft(
        _thread("t1", 2, "AI 判对的伏笔"),
        _thread("t2", 2, "AI 理解错的伏笔"),
    )
    payload = MemoryDraftUpdateRequest(
        new_plot_threads=[_thread("t1", 2, "AI 判对的伏笔").model_dump()]
    )
    updated, edited = _apply_memory_draft_edits(
        draft, payload, episode_no=2, reserved_thread_ids=["t1", "t2"]
    )
    assert edited is True
    assert [item.thread_id for item in updated.new_plot_threads] == ["t1"]


def test_adding_a_thread_assigns_id_from_reserved_baseline() -> None:
    draft = _build_draft(_thread("t1", 2, "AI 给的伏笔"))
    payload = MemoryDraftUpdateRequest(
        new_plot_threads=[
            _thread("t1", 2, "AI 给的伏笔").model_dump(),
            {
                "thread_id": "",
                "title": "人工补的伏笔",
                "description": "",
                "introduced_ep": 2,
            },
        ]
    )
    updated, _ = _apply_memory_draft_edits(
        draft, payload, episode_no=2, reserved_thread_ids=["t1", "t2"]
    )
    assert [(item.thread_id, item.title) for item in updated.new_plot_threads] == [
        ("t1", "AI 给的伏笔"),
        ("t3", "人工补的伏笔"),
    ]


def test_apply_edits_without_payload_threads_keeps_draft_threads() -> None:
    draft = _build_draft(_thread("t1", 2, "原样保留"))
    updated, edited = _apply_memory_draft_edits(
        draft, MemoryDraftUpdateRequest(), episode_no=2
    )
    assert edited is False
    assert [item.thread_id for item in updated.new_plot_threads] == ["t1"]


# ---------------------------------------------------------------------------
# C. HTTP 端点
# ---------------------------------------------------------------------------
@pytest.fixture()
def api_workspace(tmp_path: Path) -> tuple[TestClient, str, Path]:
    src = tmp_path / "src"
    for folder in ("ep_001", "ep_002"):
        ep_src = src / folder
        ep_src.mkdir(parents=True)
        Image.new("RGB", (300, 500), (30, 60, 90)).save(ep_src / "001.png")
    catalog = s0_catalog.import_local_catalog(src)
    s0_catalog.CatalogRegistry(tmp_path).register(catalog)
    series_id = catalog.series_id
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    runner = JobRunner(config, tts_factory=lambda: None)
    client = TestClient(create_app(config, runner=runner))
    series_dir = tmp_path / series_id

    manager = StoryBibleManager(series_dir, series_id=series_id)
    manager.apply_episode_result(
        _script(
            1,
            series_id,
            threads=[_thread("t1", 1, "旧日来信"), _thread("t2", 1, "一直没解决的")],
            resolved=["t1"],
        )
    )
    script_dir = series_dir / "episodes" / "ep_002" / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    save_model(_script(2, series_id, threads=[_thread("t3", 2, "本话新伏笔")]), script_dir / "script.json")
    return client, series_id, series_dir


def test_put_draft_adds_manual_thread_with_assigned_id(
    api_workspace: tuple[TestClient, str, Path]
) -> None:
    client, series_id, _series_dir = api_workspace
    episode_id = f"{series_id}_ep_002"
    resp = client.put(
        f"/api/episodes/{episode_id}/memory-draft",
        json={
            "new_plot_threads": [
                {
                    "thread_id": "t3",
                    "title": "本话新伏笔",
                    "description": "本话新伏笔的描述",
                    "introduced_ep": 2,
                },
                {"thread_id": "", "title": "人工补的伏笔", "description": "", "introduced_ep": 2},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    threads = resp.json()["draft"]["new_plot_threads"]
    assert [item["thread_id"] for item in threads] == ["t3", "t4"]
    assert threads[1]["title"] == "人工补的伏笔"


def test_put_draft_deletion_leaves_thread_out_of_the_draft(
    api_workspace: tuple[TestClient, str, Path]
) -> None:
    client, series_id, _series_dir = api_workspace
    episode_id = f"{series_id}_ep_002"
    resp = client.put(
        f"/api/episodes/{episode_id}/memory-draft",
        json={"new_plot_threads": []},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["draft"]["new_plot_threads"] == []


def test_new_thread_avoids_ids_already_in_live_bible(
    api_workspace: tuple[TestClient, str, Path]
) -> None:
    """已确认话次的伏笔在 live 记忆体里，不在基线快照里——分配 id 必须两边都避开。

    只按基线快照（ep_001 的 t1/t2）分配会把 t3 分给人工新增的伏笔，而 t3 属于
    本话已入库的「本话新伏笔」；合并时 ``_merge_threads`` 命中 ``existing`` 分支，
    会把那条伏笔的标题描述就地改掉。
    """
    client, series_id, series_dir = api_workspace
    manager = StoryBibleManager(series_dir, series_id=series_id)
    manager.apply_episode_result(_script(2, series_id, threads=[_thread("t3", 2, "本话新伏笔")]))
    live_ids = [thread.thread_id for thread in manager.reload().plot_threads]
    assert "t3" in live_ids

    episode_id = f"{series_id}_ep_002"
    resp = client.put(
        f"/api/episodes/{episode_id}/memory-draft",
        json={
            "new_plot_threads": [
                {"thread_id": "", "title": "人工补的伏笔", "description": "", "introduced_ep": 2}
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    threads = resp.json()["draft"]["new_plot_threads"]
    assert [item["thread_id"] for item in threads] == ["t4"]


def test_put_draft_drops_blank_title_row(
    api_workspace: tuple[TestClient, str, Path]
) -> None:
    client, series_id, _series_dir = api_workspace
    episode_id = f"{series_id}_ep_002"
    resp = client.put(
        f"/api/episodes/{episode_id}/memory-draft",
        json={
            "new_plot_threads": [
                {"thread_id": "", "title": "   ", "description": "只写了描述", "introduced_ep": 2}
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["draft"]["new_plot_threads"] == []
