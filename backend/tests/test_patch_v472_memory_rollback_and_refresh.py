"""Patch v4.72：S4 清理时记忆体回滚 + 记忆确认卡自动刷新（全离线）。

锁定四条契约：

1. ``StoryBibleManager.rollback_episode``：撤掉本话详摘 / 本话新建角色 /
   本话新埋伏笔，并把**本话勾选回收**的旧伏笔还原为 ``open``；
2. ``ManifestManager.reset_from_stage`` 清理 S4 时自动调用回滚——
   清掉剧本后不会留下一段并不存在的历史；
3. ``_filtered_live`` 兜底：没有 ``ep_{K-1}`` 快照时，重跑第 K 话也
   不会把「上一轮在第 K 话解决的旧伏笔」当成已解决；
4. ``GET /memory-draft`` 的 ``open_threads`` 只给本话之前遗留的 ``open``
   伏笔，本话新埋与未来话次的伏笔都不出现在候选里。

全部离线：纯 tmp_path 文件读写 + FastAPI TestClient，不触网、不调 LLM。
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.manifest import ManifestManager
from core.memory import StoryBibleManager
from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    PlotThread,
    ScriptBeat,
    StoryBibleV2,
    load_model,
    save_model,
)
from stages import s0_catalog
from web.job_runner import JobRunner
from web.server import create_app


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


def _profile(
    name: str,
    *,
    first_seen_ep: int,
    last_seen_ep: int,
    traits: str = "黑发",
    status: str = "神色平静",
) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=[],
        visual_traits=traits,
        current_status=status,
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
    updates: Sequence[CharacterProfile] = (),
) -> NarrationScript:
    return NarrationScript(
        episode_id=f"{series_id}_ep_{episode_no:03d}",
        hook_title=f"第{episode_no}话",
        beats=[_beat("b1", f"第{episode_no}话的旁白。")],
        episode_digest=_digest(episode_no),
        character_updates=list(updates),
        new_plot_threads=list(threads),
        resolved_thread_ids=list(resolved),
    )


def _seed_two_episodes(series_dir: Path, series_id: str) -> StoryBibleManager:
    """第 1 话埋伏笔 A；第 2 话埋 B、新增角色 C、并勾选解决 A。"""
    manager = StoryBibleManager(series_dir, series_id=series_id)
    manager.apply_episode_result(
        _script(
            1,
            series_id,
            threads=[_thread("t1", 1, "旧日来信")],
            updates=[_profile("恩彗", first_seen_ep=1, last_seen_ep=1)],
        )
    )
    manager.apply_episode_result(
        _script(
            2,
            series_id,
            threads=[_thread("t2", 2, "病房疑云")],
            resolved=["t1"],
            updates=[
                _profile("恩彗", first_seen_ep=1, last_seen_ep=2, traits="黑发，左颊有疤"),
                _profile("道振", first_seen_ep=2, last_seen_ep=2),
            ],
        )
    )
    return manager


# ---------------------------------------------------------------------------
# 1. rollback_episode
# ---------------------------------------------------------------------------
class TestRollbackEpisode:
    def test_rollback_removes_new_and_restores_resolved(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_test"
        series_id = "wt_test"
        manager = _seed_two_episodes(series_dir, series_id)

        before = load_model(StoryBibleV2, series_dir / "story_bible.json")
        assert {t.thread_id for t in before.plot_threads} == {"t1", "t2"}
        assert next(t for t in before.plot_threads if t.thread_id == "t1").resolved_ep == 2
        assert {c.name for c in before.characters} == {"恩彗", "道振"}
        assert before.snapshots_ep_nos == [1, 2]
        assert (series_dir / "bible_snapshots" / "ep_002.json").is_file()

        assert manager.rollback_episode(2) is True

        live = load_model(StoryBibleV2, series_dir / "story_bible.json")
        # 本话新埋的伏笔 B 已撤回；旧伏笔 A 回到 open。
        assert [t.thread_id for t in live.plot_threads] == ["t1"]
        thread_a = live.plot_threads[0]
        assert thread_a.status == "open" and thread_a.resolved_ep is None
        # 本话新建角色 C 已撤回；恩彗的档案从 ep_001 快照恢复。
        assert [c.name for c in live.characters] == ["恩彗"]
        en_hui = live.characters[0]
        assert en_hui.last_seen_ep == 1
        assert en_hui.visual_traits == "黑发"
        # 本话详摘与快照登记均已撤回。
        assert [d.episode_no for d in live.episodes_index] == [1]
        assert live.snapshots_ep_nos == [1]

    def test_rollback_without_bible_file_returns_false(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "empty_series"
        series_dir.mkdir()
        manager = StoryBibleManager(series_dir, series_id="wt_test")
        assert manager.rollback_episode(1) is False
        # 不创建空文件：没有记忆体时保持没有。
        assert not (series_dir / "story_bible.json").exists()

    def test_rollback_is_noop_for_untouched_episode(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_test"
        series_id = "wt_test"
        manager = _seed_two_episodes(series_dir, series_id)
        # 第 9 话从没入库过：不应发生任何写入。
        assert manager.rollback_episode(9) is False


# ---------------------------------------------------------------------------
# 2. reset_from_stage 联动回滚
# ---------------------------------------------------------------------------
class TestResetFromStageRollsBackMemory:
    def test_reset_s4_rolls_back_story_bible(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_test"
        series_id = "wt_test"
        _seed_two_episodes(series_dir, series_id)
        script_dir = series_dir / "episodes" / "ep_002" / "04_script"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "script.json").write_text("{}", encoding="utf-8")

        summary = ManifestManager(series_dir, series_id=series_id).reset_from_stage(
            2, "s4_scriptwriter"
        )
        assert summary["from_stage"] == "s4_scriptwriter"

        live = load_model(StoryBibleV2, series_dir / "story_bible.json")
        assert [t.thread_id for t in live.plot_threads] == ["t1"]
        assert live.plot_threads[0].status == "open"
        assert live.plot_threads[0].resolved_ep is None
        assert [c.name for c in live.characters] == ["恩彗"]
        assert [d.episode_no for d in live.episodes_index] == [1]
        # 本话快照文件被删除，snapshots_ep_nos 也不再登记第 2 话。
        assert not (series_dir / "bible_snapshots" / "ep_002.json").exists()
        assert live.snapshots_ep_nos == [1]

    def test_reset_later_stage_keeps_memory(self, tmp_path: Path) -> None:
        """从 S5 起清时 S4 产物还在，本话记忆必须保留。"""
        series_dir = tmp_path / "wt_test"
        series_id = "wt_test"
        _seed_two_episodes(series_dir, series_id)
        ManifestManager(series_dir, series_id=series_id).reset_from_stage(2, "s5_tts")

        live = load_model(StoryBibleV2, series_dir / "story_bible.json")
        assert {t.thread_id for t in live.plot_threads} == {"t1", "t2"}
        assert {c.name for c in live.characters} == {"恩彗", "道振"}


# ---------------------------------------------------------------------------
# 3. _filtered_live 无快照兜底
# ---------------------------------------------------------------------------
class TestFilteredLiveFallback:
    def test_restores_thread_resolved_in_target_episode(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_test"
        series_id = "wt_test"
        manager = _seed_two_episodes(series_dir, series_id)
        # 模拟「没有第 1 话快照」的历史数据。
        (series_dir / "bible_snapshots" / "ep_001.json").unlink()

        base, source = manager.resolve_base_bible(2)
        assert source == "live:filtered"
        assert [t.thread_id for t in base.plot_threads] == ["t1"]
        assert base.plot_threads[0].status == "open"
        assert base.plot_threads[0].resolved_ep is None
        # 第 2 话新埋的伏笔与角色不得倒灌进基线。
        assert all(t.thread_id != "t2" for t in base.plot_threads)
        assert all(c.name != "道振" for c in base.characters)

    def test_keeps_thread_resolved_before_target_episode(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_test"
        series_id = "wt_test"
        manager = StoryBibleManager(series_dir, series_id=series_id)
        manager.apply_episode_result(_script(1, series_id, threads=[_thread("t1", 1, "旧日来信")]))
        manager.apply_episode_result(_script(2, series_id, resolved=["t1"]))
        (series_dir / "bible_snapshots" / "ep_002.json").unlink()

        base, _ = manager.resolve_base_bible(3)
        # 第 2 话就已回收的伏笔，到第 3 话基线里仍是 resolved。
        assert base.plot_threads[0].status == "resolved"
        assert base.plot_threads[0].resolved_ep == 2


# ---------------------------------------------------------------------------
# 4. GET /memory-draft 的 open_threads 口径
# ---------------------------------------------------------------------------
@pytest.fixture()
def api_workspace(tmp_path: Path) -> tuple[TestClient, AppConfig, str, Path]:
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
    return client, config, series_id, tmp_path / series_id


class TestMemoryDraftOpenThreads:
    def test_open_threads_only_from_pre_episode_baseline(
        self, api_workspace: tuple[TestClient, AppConfig, str, Path]
    ) -> None:
        client, _config, series_id, series_dir = api_workspace
        manager = StoryBibleManager(series_dir, series_id=series_id)
        manager.apply_episode_result(_script(1, series_id, threads=[_thread("t1", 1, "旧日来信")]))
        manager.apply_episode_result(
            _script(
                2,
                series_id,
                threads=[_thread("t2", 2, "病房疑云")],
                updates=[],
            )
        )
        # 未来话次的伏笔（直接塞进 live，模拟「已入库第 3 话」的脏数据）。
        live = manager.reload()
        live.plot_threads.append(_thread("t3", 3, "尚未发生的伏笔"))
        manager.save_bible(live)
        # 让第 2 话有剧本，端点才会返回 200。
        script_dir = series_dir / "episodes" / "ep_002" / "04_script"
        script_dir.mkdir(parents=True, exist_ok=True)
        save_model(_script(2, series_id), script_dir / "script.json")

        episode_id = f"{series_id}_ep_002"
        resp = client.get(f"/api/episodes/{episode_id}/memory-draft")
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        thread_ids = [item["thread_id"] for item in payload["open_threads"]]
        # 只有第 1 话遗留的 open 伏笔；本话新埋的 t2 与未来话的 t3 都不出现。
        assert thread_ids == ["t1"]
