"""Patch v4.48：四层跨话记忆库自动记录新角色（+ 旁白净化的后端契约）。

覆盖三条断点：

1. **确定性补录**：Stage 4A 的概览产出**早于** 4B 的剧本，4B 才冒出来的
   新说话人永远没进过 ``character_updates``，于是第 2 话起新角色持续漏进
   ``story_bible.json`` 与按话快照。这里验证按剧本实况的兜底补录：具名新角色
   建档、泛称与匿名槽位绝不污染记忆库。
2. **审核台登记同步**：``PUT /api/episodes/{id}/script`` 带
   ``register_character`` 后，新角色不仅写进 ``story_bible.json``，
   已有 ``bible_snapshots/ep_*.json`` 也要同步补齐（后续话次立即生效，
   且不违反 ``first_seen_ep <= ep_no`` 的防剧透红线）。
3. **存量补扫**：``POST /api/series/{id}/memory/backfill-characters`` 零 LLM
   成本地重扫已落盘的剧本，把漏记角色补进档案并对齐快照。

全部离线：不触网、不消耗任何额度。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.memory import StoryBibleManager
from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    ScriptBeat,
    StoryBibleV2,
    load_model,
    save_model,
)
from stages.s4_scriptwriter import collect_missing_characters_from_script
from web.server import create_app


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------
def _beat(
    beat_id: str,
    *,
    narration: str,
    speaker_role: str = "narrator",
    speaker_gender: str = "unknown",
    scene_id: str = "s1",
    panel_ids: Sequence[str] = ("p_001",),
    **extra: Any,
) -> ScriptBeat:
    payload: dict[str, Any] = {
        "beat_id": beat_id,
        "narration_text": narration,
        "tts_text": narration,
        "speaker_role": speaker_role,
        "speaker_gender": speaker_gender,
        "target_panel_ids": list(panel_ids),
        "scene_id": scene_id,
    }
    payload.update(extra)
    return ScriptBeat(**payload)


def _script(
    series_id: str,
    episode_no: int,
    beats: Sequence[ScriptBeat],
    *,
    characters_present: Sequence[str] = (),
    character_updates: Sequence[CharacterProfile] = (),
) -> NarrationScript:
    return NarrationScript(
        episode_id=f"{series_id}_ep_{episode_no:03d}",
        hook_title="钩子",
        beats=list(beats),
        episode_digest=EpisodeDigest(
            episode_no=episode_no,
            one_line_hook="钩子",
            summary="摘要",
            characters_present=list(characters_present),
        ),
        character_updates=list(character_updates),
    )


def _seed_series(client: TestClient, workspace: Path) -> str:
    """登记一部作品（落一张源图即可），返回 series_id。"""
    source = workspace / "src"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (30, 60, 90)).save(source / "001.png")
    return str(client.post("/api/series", json={"url": str(source)}).json()["series_id"])


def _write_script(workspace: Path, series_id: str, script: NarrationScript) -> Path:
    path = (
        workspace
        / series_id
        / "episodes"
        / f"ep_{script.episode_digest.episode_no:03d}"
        / "04_script"
        / "script.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    save_model(script, path)
    return path


def _character_names(path: Path) -> list[str]:
    if not path.is_file():
        return []
    bible = load_model(StoryBibleV2, path)
    return [profile.name for profile in bible.characters]


# ---------------------------------------------------------------------------
# 1) 确定性补录：只收具名新角色
# ---------------------------------------------------------------------------
def test_collect_missing_characters_keeps_only_named_new_roles() -> None:
    """具名新角色建档；泛称 / 匿名槽位 / 槽位名一律不进记忆库。"""
    beats = [
        _beat("b1", narration="他推开门，屋里空无一人。"),
        _beat(
            "b2",
            narration="金秘书低声汇报。",
            speaker_role="金秘书",
            speaker_gender="female",
        ),
        _beat(
            "b3",
            narration="黑衣人站在门口。",
            speaker_role="神秘黑衣男",
            speaker_gender="male",
        ),
        _beat(
            "b4",
            narration="侍从递上茶盏。",
            speaker_role="侍从",
            speaker_gender="male",
        ),
    ]
    missing = collect_missing_characters_from_script(
        beats,
        characters_present=["金秘书"],
        existing_characters=[],
        character_updates=[],
        episode_no=2,
    )
    assert [profile.name for profile in missing] == ["金秘书"]
    profile = missing[0]
    assert profile.gender == "female"
    assert profile.first_seen_ep == 2
    assert profile.last_seen_ep == 2
    assert profile.visual_traits == ""
    assert profile.current_status == ""


def test_collect_missing_characters_skips_registered_and_generic_names() -> None:
    """已登记角色（主名 / 别名 / 同音异写）不重复建档。"""
    existing = [
        CharacterProfile(
            name="林澈",
            aliases=["小林"],
            visual_traits="黑发",
            current_status="",
            first_seen_ep=1,
            last_seen_ep=1,
        )
    ]
    beats = [
        _beat("b1", narration="林澈推开门。", speaker_role="林澈"),
        _beat("b2", narration="小林点点头。", speaker_role="小林"),
        _beat("b3", narration="林澈走近了。", speaker_role="林澈"),
        _beat("b4", narration="路人甲经过。", speaker_role="路人甲"),
    ]
    missing = collect_missing_characters_from_script(
        beats,
        existing_characters=existing,
        character_updates=[],
        episode_no=2,
    )
    assert missing == []


def test_backfilled_character_lands_in_bible_and_snapshot(tmp_path: Path) -> None:
    """补录后的角色既要进 story_bible.json，也要进 ep_002 快照。"""
    workspace = tmp_path / "ws"
    series_id = "wt_test"
    series_dir = workspace / series_id
    series_dir.mkdir(parents=True, exist_ok=True)

    script = _script(
        series_id,
        2,
        [
            _beat("b1", narration="他推开门，屋里空无一人。"),
            _beat(
                "b2",
                narration="金秘书低声汇报。",
                speaker_role="金秘书",
                speaker_gender="female",
            ),
            _beat(
                "b3",
                narration="黑衣人站在门口。",
                speaker_role="神秘黑衣男",
                speaker_gender="male",
            ),
        ],
        characters_present=["金秘书"],
    )
    missing = collect_missing_characters_from_script(
        script.beats,
        characters_present=script.episode_digest.characters_present,
        existing_characters=[],
        character_updates=script.character_updates,
        episode_no=2,
    )
    assert [profile.name for profile in missing] == ["金秘书"]
    script.character_updates = [*script.character_updates, *missing]

    manager = StoryBibleManager(
        series_dir,
        series_id=series_id,
        series_title="测试作品",
    )
    manager.apply_episode_result(script)

    bible_path = series_dir / "story_bible.json"
    bible = load_model(StoryBibleV2, bible_path)
    names = [profile.name for profile in bible.characters]
    assert "金秘书" in names
    assert "神秘黑衣男" not in names
    secretary = next(p for p in bible.characters if p.name == "金秘书")
    assert secretary.first_seen_ep == 2
    assert secretary.gender == "female"

    snapshot_path = series_dir / "bible_snapshots" / "ep_002.json"
    snapshot = load_model(StoryBibleV2, snapshot_path)
    snapshot_names = [profile.name for profile in snapshot.characters]
    assert "金秘书" in snapshot_names
    assert "神秘黑衣男" not in snapshot_names


# ---------------------------------------------------------------------------
# 2) 审核台登记 → 档案与快照同步
# ---------------------------------------------------------------------------
def test_register_character_sync_updates_existing_snapshots(
    tmp_path: Path,
) -> None:
    """审核台登记新角色后，story_bible.json 与已有 ep_002.json 都要有它。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    with TestClient(create_app(config)) as client:
        series_id = _seed_series(client, workspace)
        series_dir = workspace / series_id

        # 已有档案：只有老角色。
        save_model(
            StoryBibleV2(
                series_id=series_id,
                series_title="测试作品",
                characters=[
                    CharacterProfile(
                        name="林澈",
                        aliases=[],
                        visual_traits="黑发",
                        current_status="",
                        first_seen_ep=1,
                        last_seen_ep=1,
                    )
                ],
            ),
            series_dir / "story_bible.json",
        )
        # 已有按话快照：缺新角色。
        snapshot_dir = series_dir / "bible_snapshots"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        save_model(
            StoryBibleV2(
                series_id=series_id,
                series_title="测试作品",
                characters=[
                    CharacterProfile(
                        name="林澈",
                        aliases=[],
                        visual_traits="黑发",
                        current_status="",
                        first_seen_ep=1,
                        last_seen_ep=1,
                    )
                ],
            ),
            snapshot_dir / "ep_002.json",
        )

        script = _script(
            series_id,
            2,
            [_beat("b1", narration="金秘书低声汇报。", speaker_role="金秘书")],
        )
        _write_script(workspace, series_id, script)

        response = client.put(
            f"/api/episodes/{series_id}_ep_002/script",
            json={
                "beats": [beat.model_dump() for beat in script.beats],
                "sync_character_updates": [
                    {"action": "register_character", "found_name": "金秘书"}
                ],
            },
        )
        assert response.status_code == 200

        bible = load_model(StoryBibleV2, series_dir / "story_bible.json")
        assert "金秘书" in [profile.name for profile in bible.characters]

        snapshot = load_model(StoryBibleV2, snapshot_dir / "ep_002.json")
        assert "金秘书" in [profile.name for profile in snapshot.characters]
        secretary = next(p for p in snapshot.characters if p.name == "金秘书")
        # 防剧透红线：首次登场不能晚于本话。
        assert secretary.first_seen_ep <= 2


# ---------------------------------------------------------------------------
# 3) 存量补扫接口
# ---------------------------------------------------------------------------
def test_backfill_characters_endpoint_scans_all_episodes(tmp_path: Path) -> None:
    """``POST /api/series/{id}/memory/backfill-characters`` 扫全部存量剧本。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    with TestClient(create_app(config)) as client:
        series_id = _seed_series(client, workspace)
        series_dir = workspace / series_id

        _write_script(
            workspace,
            series_id,
            _script(
                series_id,
                1,
                [_beat("b1", narration="林澈推开门。", speaker_role="林澈")],
            ),
        )
        _write_script(
            workspace,
            series_id,
            _script(
                series_id,
                2,
                [
                    _beat("b1", narration="林澈站在窗前。", speaker_role="林澈"),
                    _beat(
                        "b2",
                        narration="金秘书低声汇报。",
                        speaker_role="金秘书",
                        speaker_gender="female",
                    ),
                    _beat(
                        "b3",
                        narration="黑衣人站在门口。",
                        speaker_role="神秘黑衣男",
                        speaker_gender="male",
                    ),
                ],
            ),
        )

        response = client.post(
            f"/api/series/{series_id}/memory/backfill-characters"
        )
        assert response.status_code == 200
        payload = response.json()
        added = payload["added_characters"]
        assert "金秘书" in added
        assert "神秘黑衣男" not in added

        bible = load_model(StoryBibleV2, series_dir / "story_bible.json")
        names = [profile.name for profile in bible.characters]
        assert "林澈" in names
        assert "金秘书" in names
        assert "神秘黑衣男" not in names
        secretary = next(p for p in bible.characters if p.name == "金秘书")
        # 首次登场 = 该角色最早出现的话次。
        assert secretary.first_seen_ep == 2
        assert secretary.gender == "female"


def test_backfill_characters_endpoint_is_idempotent(tmp_path: Path) -> None:
    """重复补扫不应重复建档。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    with TestClient(create_app(config)) as client:
        series_id = _seed_series(client, workspace)
        _write_script(
            workspace,
            series_id,
            _script(
                series_id,
                1,
                [
                    _beat(
                        "b1",
                        narration="金秘书低声汇报。",
                        speaker_role="金秘书",
                        speaker_gender="female",
                    )
                ],
            ),
        )
        first = client.post(
            f"/api/series/{series_id}/memory/backfill-characters"
        ).json()
        assert "金秘书" in first["added_characters"]
        second = client.post(
            f"/api/series/{series_id}/memory/backfill-characters"
        ).json()
        assert second["added_characters"] == []
        assert "金秘书" in [
            profile["name"] for profile in second["story_bible"]["characters"]
        ]


# ---------------------------------------------------------------------------
# 4) 泛称过滤的边界
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "role",
    ["narrator", "旁白", "解说", "讲解者", "路人甲", "侍从", "神秘黑衣男", "", "male_supporting"],
)
def test_generic_speaker_names_never_enter_the_bible(role: str) -> None:
    """泛称 / 槽位 / 匿名占位绝不建档。"""
    missing = collect_missing_characters_from_script(
        [_beat("b1", narration="一句话。", speaker_role=role)],
        existing_characters=[],
        character_updates=[],
        episode_no=3,
    )
    assert missing == []
