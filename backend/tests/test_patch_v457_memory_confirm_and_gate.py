"""Patch v4.57：单话记忆确认卡 + 跨话推进闸门 + 4B 联动刷新（全离线）。

锁定五条新契约：

1. ``run_stage4(commit_memory=False)`` 只落 ``memory_draft.json(pending)`` 与
   ``memory_audit.json``，不碰 ``story_bible.json`` / 快照；默认 ``True`` 行为
   完全不变（直接入库 + confirmed/auto 草稿）；
2. ``GET/PUT /memory-draft``：草稿缺失兜底构建、历史快照话次标 legacy、
   人工编辑保留并重算体检、已确认草稿被改自动退回 pending；
3. ``POST /memory/confirm``：体检 error 未放行返回 422，force 后放行；确认后
   同步 script/bible/ep_K 快照并正向级联已存在的 ep_{K+1} 快照；
4. 跨话闸门：上一话 pending 时下一话 S3/S4 被拦（409），S1/S2 与 S5+ 不拦，
   同批次运行中（情况 B）拦截，legacy/关开关/第 1 话一律放行；
5. ``core/memory_draft.py`` 纯函数：四级状态判定、稳定哈希、草稿合回剧本。

全部离线：不触网、不依赖 ffmpeg；唯一的真实 ``run_stage4`` 用 respx 桩掉 LLM。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.memory_draft import (
    apply_draft_to_script,
    build_draft_from_script,
    compute_script_memory_hash,
    draft_path_for,
    load_memory_draft,
    resolve_episode_memory_status,
    save_memory_draft,
)
from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    PlotThread,
    ScriptBeat,
    StoryBibleV2,
    VisionWindowOutput,
    load_model,
    save_model,
)
from providers.llm_bailian import BailianClient
from stages import s0_catalog, s4_scriptwriter
from web.job_runner import JobRunner, MemoryGateError
from web.server import create_app

CHAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
def _beat(
    beat_id: str,
    role: str,
    gender: str,
    text: str = "他开口说了一句话。",
    *,
    panels: Sequence[str] = ("p_1",),
) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=text,
        tts_text=None,
        speaker_role=role,
        target_panel_ids=list(panels),
        speaker_gender=gender,  # type: ignore[arg-type]
        emotion="neutral",
        scene_id="s1",
    )


def _digest(
    no: int,
    *,
    summary: str = "本话梗概。",
    present: Sequence[str] = (),
) -> EpisodeDigest:
    return EpisodeDigest(
        episode_no=no,
        one_line_hook=f"第{no}话钩子",
        summary=summary,
        keywords=[],
        characters_present=list(present),
    )


def _profile(
    name: str,
    *,
    aliases: Sequence[str] = (),
    traits: str = "",
    status: str = "",
    gender: str = "unknown",
    first_seen_ep: int = 1,
    last_seen_ep: int = 1,
) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=list(aliases),
        visual_traits=traits,
        current_status=status,
        first_seen_ep=first_seen_ep,
        last_seen_ep=last_seen_ep,
        gender=gender,  # type: ignore[arg-type]
    )


def _script(
    *,
    beats: Sequence[ScriptBeat],
    digest: EpisodeDigest,
    updates: Sequence[CharacterProfile] = (),
    episode_id: str = "wt_local_src_ep_001",
) -> NarrationScript:
    return NarrationScript(
        episode_id=episode_id,
        hook_title="钩子",
        beats=list(beats),
        episode_digest=digest,
        character_updates=list(updates),
    )


async def _no_sleep(_seconds: float) -> None:
    return None


def _script_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ]
        },
    )


def _stage4_payload() -> str:
    """与 test_s4_scriptwriter 同构的最小合法 Stage 4 响应。"""
    return json.dumps(
        {
            "episode_id": "模型乱填的ID",
            "hook_title": "雨夜来客",
            "beats": [
                {
                    "beat_id": "b1",
                    "narration_text": "他把信纸攥成一团，指节发白。",
                    "tts_text": "他把信纸攥成一团，指节发白。",
                    "target_panel_ids": ["panel_001"],
                    "motion": "zoom_in",
                    "pause_after_ms": 320,
                },
                {
                    "beat_id": "b2",
                    "narration_text": "银行行长缓缓开口，声音很冷。",
                    "tts_text": "银行行长缓缓开口，声音十分冰冷。",
                    "target_panel_ids": ["panel_002"],
                    "motion": "static",
                    "pause_after_ms": 200,
                },
            ],
            "episode_digest": {
                "episode_no": 999,
                "one_line_hook": "雨夜有人来访",
                "summary": "小白收到一封匿名信，来客自称银行行长。",
                "keywords": ["雨夜", "匿名信"],
                "characters_present": ["小白"],
            },
            "character_updates": [
                {
                    "name": "小白",
                    "aliases": ["阿白"],
                    "visual_traits": "白发红瞳，左颊有疤",
                    "current_status": "神情紧张",
                    "first_seen_ep": 1,
                    "last_seen_ep": 2,
                }
            ],
            "new_plot_threads": [
                {
                    "thread_id": "t_2",
                    "title": "黑色信封",
                    "description": "信封上有一枚奇怪印章",
                    "introduced_ep": 2,
                }
            ],
            "resolved_thread_ids": [],
        },
        ensure_ascii=False,
    )


def _make_stage4_series(tmp_path: Path, *, episode_no: int = 2) -> Path:
    """搭一部带 live 记忆体、ep_001 快照与 ep_002 vision 的漫画目录。"""
    series_dir = tmp_path / "workspace" / "wt_test"
    series_dir.mkdir(parents=True)
    bible = StoryBibleV2(
        series_id="wt_test",
        series_title="测试漫画",
        characters=[
            CharacterProfile(
                name="小白",
                aliases=["阿白"],
                visual_traits="白发红瞳，左颊有疤",
                current_status="浑身湿透",
                first_seen_ep=1,
                last_seen_ep=1,
            )
        ],
        plot_threads=[
            PlotThread(
                thread_id="t_1",
                title="母亲的旧账本",
                description="账本最后一页被撕掉了",
                introduced_ep=1,
            )
        ],
        episodes_index=[
            EpisodeDigest(
                episode_no=1,
                one_line_hook="雨夜里的信",
                summary="小白在雨夜收到一封匿名信。",
                keywords=["雨夜", "匿名信"],
                characters_present=["小白"],
            )
        ],
    )
    save_model(bible, series_dir / "story_bible.json")
    snapshot_dir = series_dir / "bible_snapshots"
    snapshot_dir.mkdir(parents=True)
    save_model(bible, snapshot_dir / "ep_001.json")
    vision_dir = series_dir / "episodes" / f"ep_{episode_no:03d}" / "03_vision"
    vision_dir.mkdir(parents=True)
    save_model(
        VisionWindowOutput.model_validate(
            {
                "panels": [
                    {
                        "panel_id": "panel_001",
                        "scene_summary": "雨夜街头，少年攥紧信纸",
                        "dialogues": [
                            {"speaker_guess": "小白", "text": "谁寄的？", "emotion": "tense"}
                        ],
                        "sfx_list": ["雨声"],
                    },
                    {
                        "panel_id": "panel_002",
                        "scene_summary": "黑衣人撑伞而立",
                        "dialogues": [],
                        "sfx_list": [],
                    },
                ]
            }
        ),
        vision_dir / "vision.json",
    )
    return series_dir


# ---------------------------------------------------------------------------
# 1. memory_draft 纯函数：状态判定 / 哈希 / 合回
# ---------------------------------------------------------------------------
class TestMemoryDraftCore:
    def test_status_none_when_no_artifacts(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_x"
        (series_dir / "episodes" / "ep_001").mkdir(parents=True)
        assert resolve_episode_memory_status(series_dir, 1) == ("none", None)

    def test_status_pending_for_orphan_script(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_x"
        script_dir = series_dir / "episodes" / "ep_001" / "04_script"
        script_dir.mkdir(parents=True)
        save_model(
            _script(beats=[_beat("b1", "narrator", "unknown")], digest=_digest(1)),
            script_dir / "script.json",
        )
        status, draft = resolve_episode_memory_status(series_dir, 1)
        assert status == "pending" and draft is None

    def test_status_confirmed_legacy_via_snapshot(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_x"
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        save_model(
            StoryBibleV2(series_id="wt_x", series_title="t"),
            snap_dir / "ep_001.json",
        )
        # 有快照、无草稿 → 历史已确认。
        assert resolve_episode_memory_status(series_dir, 1)[0] == "confirmed"

    def test_pending_draft_takes_precedence_over_snapshot(self, tmp_path: Path) -> None:
        series_dir = tmp_path / "wt_x"
        script = _script(beats=[_beat("b1", "narrator", "unknown")], digest=_digest(1))
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        save_model(StoryBibleV2(series_id="wt_x", series_title="t"), snap_dir / "ep_001.json")
        draft = build_draft_from_script(script, status="pending")
        save_memory_draft(series_dir, draft)
        status, loaded = resolve_episode_memory_status(series_dir, 1)
        assert status == "pending" and loaded is not None
        assert loaded.status == "pending"

    def test_hash_stable_and_detects_change(self) -> None:
        script = _script(beats=[_beat("b1", "恩彗", "female", "我必须查清楚。")], digest=_digest(1))
        h1 = compute_script_memory_hash(script)
        h2 = compute_script_memory_hash(script.model_copy(deep=True))
        assert h1 == h2 and len(h1) == 16
        changed = script.model_copy(deep=True)
        changed.beats[0].narration_text = "我必须立刻查清楚这件事。"
        assert compute_script_memory_hash(changed) != h1

    def test_apply_draft_keeps_beats_and_pins_episode_no(self) -> None:
        script = _script(beats=[_beat("b1", "narrator", "unknown")], digest=_digest(1))
        draft = build_draft_from_script(script)
        draft.episode_digest.episode_no = 999  # 手工编辑错位
        merged = apply_draft_to_script(script, draft)
        assert merged.episode_digest.episode_no == draft.episode_no == 1
        assert merged.beats[0].beat_id == "b1"  # beats 原样保留
        assert script.episode_digest.episode_no == 1  # 入参不被改


# ---------------------------------------------------------------------------
# 2. run_stage4 的 commit_memory 分支（真实 Stage 4 + respx 离线 LLM）
# ---------------------------------------------------------------------------
@pytest.mark.anyio
@respx.mock
async def test_stage4_commit_memory_false_skips_bible(tmp_path: Path) -> None:
    series_dir = _make_stage4_series(tmp_path)
    live_before = (series_dir / "story_bible.json").read_text(encoding="utf-8")
    respx.post(CHAT_URL).mock(return_value=_script_response(_stage4_payload()))
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        script, _ = await s4_scriptwriter.run_stage4(
            series_dir,
            2,
            client,
            model="qwen-plus",
            episode_id="wt_test_ep_002",
            series_title="测试漫画",
            induce_memory=False,
            commit_memory=False,
        )
    script_dir = series_dir / "episodes" / "ep_002" / "04_script"
    # 待确认草稿 + 体检报告落盘。
    loaded = load_memory_draft(series_dir, 2)
    assert loaded is not None and loaded.status == "pending" and loaded.confirmed_by == ""
    assert (script_dir / "memory_audit.json").is_file()
    # live 记忆体与快照原封不动。
    assert (series_dir / "story_bible.json").read_text(encoding="utf-8") == live_before
    assert not (series_dir / "bible_snapshots" / "ep_002.json").is_file()
    live = load_model(StoryBibleV2, series_dir / "story_bible.json")
    assert live.characters[0].last_seen_ep == 1  # 没有被推进到第 2 话
    assert script.episode_id == "wt_test_ep_002"


@pytest.mark.anyio
@respx.mock
async def test_stage4_commit_memory_true_default_applies(tmp_path: Path) -> None:
    series_dir = _make_stage4_series(tmp_path)
    respx.post(CHAT_URL).mock(return_value=_script_response(_stage4_payload()))
    async with BailianClient(api_key="sk-test", sleep=_no_sleep) as client:
        await s4_scriptwriter.run_stage4(
            series_dir,
            2,
            client,
            model="qwen-plus",
            episode_id="wt_test_ep_002",
            series_title="测试漫画",
            induce_memory=False,
        )  # 默认 commit_memory=True
    loaded = load_memory_draft(series_dir, 2)
    assert loaded is not None and loaded.status == "confirmed"
    assert loaded.confirmed_by == "auto" and loaded.confirmed_at
    # live 与 ep_002 快照均已入库。
    live = load_model(StoryBibleV2, series_dir / "story_bible.json")
    assert live.characters[0].last_seen_ep == 2
    assert (series_dir / "bible_snapshots" / "ep_002.json").is_file()


# ---------------------------------------------------------------------------
# API 夹具（两话作品）
# ---------------------------------------------------------------------------
@pytest.fixture()
def api_workspace(tmp_path: Path) -> tuple[TestClient, JobRunner, AppConfig, str, Path]:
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
    return client, runner, config, series_id, tmp_path / series_id


def _seed_episode_script(
    series_dir: Path,
    series_id: str,
    episode_no: int,
    *,
    updates: Sequence[CharacterProfile] = (),
    present: Sequence[str] = ("恩彗",),
) -> tuple[str, Path]:
    episode_id = f"{series_id}_ep_{episode_no:03d}"
    script = _script(
        episode_id=episode_id,
        beats=[
            _beat("b1", "narrator", "unknown", "夜色笼罩整条街道。"),
            _beat("b2", "恩彗", "female", "这件事我必须亲自查清楚。"),
        ],
        digest=_digest(episode_no, present=list(present)),
        updates=list(updates),
    )
    script_dir = series_dir / "episodes" / f"ep_{episode_no:03d}" / "04_script"
    script_dir.mkdir(parents=True)
    save_model(script, script_dir / "script.json")
    return episode_id, script_dir


# ---------------------------------------------------------------------------
# 3. GET / PUT memory-draft
# ---------------------------------------------------------------------------
class TestMemoryDraftAPI:
    def test_get_builds_pending_draft_and_flags_stale_script(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        episode_id, script_dir = _seed_episode_script(series_dir, series_id, 1)
        resp = client.get(f"/api/episodes/{episode_id}/memory-draft")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["memory_status"] == "pending"
        assert data["draft"]["status"] == "pending"
        assert data["script_modified_since_draft"] is False
        assert data["next_episode_id"] == f"{series_id}_ep_002"

        # 先 PUT 把草稿落盘（GET 只读、不落盘），再改剧本 → 哈希不一致提醒。
        client.put(
            f"/api/episodes/{episode_id}/memory-draft",
            json={"hook_title": "草稿里的钩子"},
        )
        script = load_model(NarrationScript, script_dir / "script.json")
        script.hook_title = "改过的新钩子"
        save_model(script, script_dir / "script.json")
        resp = client.get(f"/api/episodes/{episode_id}/memory-draft")
        assert resp.json()["script_modified_since_draft"] is True

    def test_get_marks_legacy_confirmed(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        episode_id, _ = _seed_episode_script(series_dir, series_id, 1)
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        save_model(
            StoryBibleV2(series_id=series_id, series_title="t"),
            snap_dir / "ep_001.json",
        )
        resp = client.get(f"/api/episodes/{episode_id}/memory-draft")
        assert resp.status_code == 200
        body = resp.json()
        assert body["memory_status"] == "confirmed"
        assert body["draft"]["status"] == "confirmed"
        assert body["draft"]["confirmed_by"] == "legacy"

    def test_get_unknown_episode_404(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, _ = api_workspace
        resp = client.get(f"/api/episodes/{series_id}_ep_999/memory-draft")
        assert resp.status_code == 404

    def test_put_preserves_edits_recomputes_audit_without_touching_script(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        episode_id, script_dir = _seed_episode_script(
            series_dir,
            series_id,
            1,
            updates=[_profile("恩彗", aliases=["神秘女子", "小彗"], gender="unknown")],
        )
        before = (script_dir / "script.json").read_text(encoding="utf-8")
        digest_payload = _digest(1, present=["恩彗"]).model_dump()
        digest_payload["summary"] = "人工修订后的本话摘要。"
        resp = client.put(
            f"/api/episodes/{episode_id}/memory-draft",
            json={
                "hook_title": "人工改的钩子",
                "episode_digest": digest_payload,
                "character_updates": [
                    _profile("恩彗", aliases=["小彗"], gender="female").model_dump()
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["draft"]["hook_title"] == "人工改的钩子"
        assert body["draft"]["episode_digest"]["summary"] == "人工修订后的本话摘要。"
        assert body["draft"]["character_updates"][0]["aliases"] == ["小彗"]
        assert "memory_audit" in body
        # script.json 不被 PUT 改动，草稿与体检落盘。
        assert (script_dir / "script.json").read_text(encoding="utf-8") == before
        assert draft_path_for(series_dir, 1).is_file()
        assert (script_dir / "memory_audit.json").is_file()

    def test_put_confirmed_draft_reverts_to_pending(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        episode_id, _ = _seed_episode_script(series_dir, series_id, 1)
        confirmed = build_draft_from_script(
            load_model(
                NarrationScript,
                series_dir / "episodes" / "ep_001" / "04_script" / "script.json",
            ),
            status="confirmed",
            confirmed_by="human",
            confirmed_at="2026-12-03T10:00:00Z",
        )
        save_memory_draft(series_dir, confirmed)
        resp = client.put(
            f"/api/episodes/{episode_id}/memory-draft",
            json={"hook_title": "入库后又改了一版"},
        )
        assert resp.status_code == 200
        draft = resp.json()["draft"]
        assert draft["status"] == "pending"
        assert draft["confirmed_by"] == "" and draft["confirmed_at"] == ""


# ---------------------------------------------------------------------------
# 4. POST memory/confirm
# ---------------------------------------------------------------------------
class TestMemoryConfirmAPI:
    def test_confirm_clean_script_persists_all_layers(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        episode_id, script_dir = _seed_episode_script(series_dir, series_id, 1)
        resp = client.post(f"/api/episodes/{episode_id}/memory/confirm", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["draft"]["status"] == "confirmed"
        assert body["draft"]["confirmed_by"] == "human" and body["draft"]["confirmed_at"]
        # script / 可读稿 / 体检 / live / ep_001 快照五件套齐备。
        assert (script_dir / "script_readable.md").is_file()
        assert (script_dir / "memory_audit.json").is_file()
        assert (series_dir / "story_bible.json").is_file()
        assert (series_dir / "bible_snapshots" / "ep_001.json").is_file()
        assert body["story_bible"]["series_id"] == series_id
        assert body["episode"]["memory_status"] == "confirmed"

    def test_confirm_blocks_on_audit_error_422_then_force(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        # ep_001 基线（live + 快照）里恩彗是 female；第 2 话更新却给 male。
        # 用第 2 话做确认，resolve_base_bible(2) 才能真正读到 ep_001 基线，
        # 触发 audit 检查 1a 的跨话性别互斥（第 1 话基线按 first_seen_ep<1 过滤为空）。
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        base_bible = StoryBibleV2(
            series_id=series_id,
            series_title="t",
            characters=[
                _profile("恩彗", gender="female", first_seen_ep=1, last_seen_ep=1)
            ],
        )
        save_model(base_bible, series_dir / "story_bible.json")
        save_model(base_bible, snap_dir / "ep_001.json")
        episode_id, _ = _seed_episode_script(
            series_dir,
            series_id,
            2,
            updates=[
                _profile(
                    "恩彗", gender="male", first_seen_ep=1, last_seen_ep=2
                )
            ],
        )
        resp = client.post(f"/api/episodes/{episode_id}/memory/confirm", json={})
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "MEMORY_AUDIT_ERRORS"
        # 阻断时不入库、不写 ep_002 快照。
        assert not (snap_dir / "ep_002.json").is_file()
        # 强制放行。
        resp = client.post(
            f"/api/episodes/{episode_id}/memory/confirm",
            json={"force_ignore_errors": True},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["draft"]["status"] == "confirmed"
        assert (snap_dir / "ep_002.json").is_file()

    def test_confirm_cascades_forward_to_later_snapshot(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        # 带上本话角色更新（真实 S4 由 reconcile 兜底，手动 seed 需显式给出），
        # 否则草稿 character_updates 为空，apply 无角色可建档。
        episode_id, _ = _seed_episode_script(
            series_dir,
            series_id,
            1,
            updates=[_profile("恩彗", gender="female")],
        )
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        # 预置一份不含新角色的 ep_002 旧快照。
        save_model(
            StoryBibleV2(series_id=series_id, series_title="t"),
            snap_dir / "ep_002.json",
        )
        resp = client.post(f"/api/episodes/{episode_id}/memory/confirm", json={})
        assert resp.status_code == 200, resp.text
        later = load_model(StoryBibleV2, snap_dir / "ep_002.json")
        # 正向级联：ep_002 快照已含本话确认入库的角色。
        assert {c.name for c in later.characters} >= {"恩彗"}

    def test_confirm_without_script_404(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, _ = api_workspace
        resp = client.post(f"/api/episodes/{series_id}_ep_002/memory/confirm", json={})
        assert resp.status_code == 404

    def test_confirm_preserves_existing_tts_text(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        """Patch v4.57.1：确认入库不得清空已有 ``beat.tts_text``。

        Stage 5 之后 ``tts_text`` 承载人工锁定的送音文本（音效标签 / 多音字 /
        AI 校正）；确认入库时若清空，这些改动会静默丢失，重跑 S5 也会退回字幕原句。
        """
        client, _, _, series_id, series_dir = api_workspace
        episode_id, script_dir = _seed_episode_script(series_dir, series_id, 1)
        script = load_model(NarrationScript, script_dir / "script.json")
        locked = "夜色笼罩整条街道。[sfx:slap]"
        script.beats[0].tts_text = locked
        save_model(script, script_dir / "script.json")

        resp = client.post(f"/api/episodes/{episode_id}/memory/confirm", json={})
        assert resp.status_code == 200, resp.text

        persisted = load_model(NarrationScript, script_dir / "script.json")
        # 锁定的送音文本原样保留。
        assert persisted.beats[0].tts_text == locked
        # 没写过的句子也不被凭空补写。
        assert persisted.beats[1].tts_text is None


# ---------------------------------------------------------------------------
# 5. 跨话推进闸门
# ---------------------------------------------------------------------------
class TestMemoryGate:
    def _seed_pending_prev(self, series_dir: Path, series_id: str) -> None:
        """ep_001 只有 script.json（无快照/草稿）→ resolve 状态 pending。"""
        _seed_episode_script(series_dir, series_id, 1)

    def test_gate_blocks_s3_s4_when_prev_pending(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        _, runner, _, series_id, series_dir = api_workspace
        self._seed_pending_prev(series_dir, series_id)
        with pytest.raises(MemoryGateError) as exc_info:
            runner.check_memory_gate(
                series_id=series_id,
                episode_no=2,
                start_index=3,  # s3_vision
                end_index=4,    # s4_scriptwriter
            )
        assert exc_info.value.blocking_episode_no == 1

    def test_gate_allows_s1_s2_and_s5_plus(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        _, runner, _, series_id, series_dir = api_workspace
        self._seed_pending_prev(series_dir, series_id)
        # S1/S2（索引 1~2）不依赖记忆，放行。
        runner.check_memory_gate(
            series_id=series_id, episode_no=2, start_index=1, end_index=2
        )
        # S5+（索引 5 起）同样放行。
        runner.check_memory_gate(
            series_id=series_id, episode_no=2, start_index=5, end_index=7
        )

    def test_gate_allows_legacy_confirmed_and_first_episode(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        _, runner, _, series_id, series_dir = api_workspace
        self._seed_pending_prev(series_dir, series_id)
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        save_model(
            StoryBibleV2(series_id=series_id, series_title="t"),
            snap_dir / "ep_001.json",
        )
        # legacy 已确认 → 放行。
        runner.check_memory_gate(
            series_id=series_id, episode_no=2, start_index=3, end_index=4
        )
        # 第 1 话没有上一话 → 永远放行。
        runner.check_memory_gate(
            series_id=series_id, episode_no=1, start_index=3, end_index=4
        )

    def test_gate_blocked_when_prev_running_in_same_batch(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        _, runner, _, series_id, series_dir = api_workspace
        # ep_001 磁盘上什么都没有（none），但同批次正在运行 → 情况 B 拦截。
        prev_state = runner.state_of(series_id, 1)
        prev_state.status = "running"
        with pytest.raises(MemoryGateError):
            runner.check_memory_gate(
                series_id=series_id, episode_no=2, start_index=3, end_index=4
            )

    def test_gate_disabled_by_config_switch(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        _, runner, config, series_id, series_dir = api_workspace
        self._seed_pending_prev(series_dir, series_id)
        config.require_memory_confirmation = False
        # 开关关闭：即便上一话 pending 也直接放行（恢复全自动）。
        runner.check_memory_gate(
            series_id=series_id, episode_no=2, start_index=3, end_index=4
        )

    def test_rerun_api_returns_409_with_confirmation_code(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, _, _, series_id, series_dir = api_workspace
        self._seed_pending_prev(series_dir, series_id)
        ep2 = f"{series_id}_ep_002"
        resp = client.post(
            f"/api/episodes/{ep2}/rerun",
            json={"from_stage": "s3_vision", "mode": "phase1_only"},
        )
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "MEMORY_CONFIRMATION_REQUIRED"
        assert detail["blocking_episode_no"] == 1

    def test_rerun_api_allows_s1_s2_when_pending(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, runner, _, series_id, series_dir = api_workspace
        self._seed_pending_prev(series_dir, series_id)
        ep2 = f"{series_id}_ep_002"
        resp = client.post(
            f"/api/episodes/{ep2}/rerun",
            json={
                "from_stage": "s1_crawler",
                "to_stage": "s2_segmenter",
                "mode": "phase1_only",
            },
        )
        # 闸门不拦 S1/S2：成功入队（200），后台任务的网络成败与本断言无关。
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "queued"
        # 清理后台任务，避免事件循环残留。
        runner._tasks.clear()

    def test_gate_releases_after_confirmation(
        self, api_workspace: tuple[TestClient, JobRunner, AppConfig, str, Path]
    ) -> None:
        client, runner, _, series_id, series_dir = api_workspace
        ep1, _ = _seed_episode_script(series_dir, series_id, 1)
        # 确认前：ep2 的 S3 被拦。
        with pytest.raises(MemoryGateError):
            runner.check_memory_gate(
                series_id=series_id, episode_no=2, start_index=3, end_index=4
            )
        # 人工确认 ep1。
        resp = client.post(f"/api/episodes/{ep1}/memory/confirm", json={})
        assert resp.status_code == 200, resp.text
        # 确认后：同一检查放行。
        runner.check_memory_gate(
            series_id=series_id, episode_no=2, start_index=3, end_index=4
        )
