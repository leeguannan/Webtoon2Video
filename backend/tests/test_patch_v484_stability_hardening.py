"""PATCH v4.84 第一阶段稳定性、安全与数据一致性加固：验收回归测试。

合并覆盖 9 项修复：

* P0-1 引导句归并主语判定与跨幕边界（``s4_beat_invariants``）
* P0-2 拆分重编号 sidecar 同步迁移与快照回滚（``panel_edit`` + ``routes/storyboard``）
* P0-3 ZIP 解压安全（Zip Slip / 压缩炸弹）与上传临时文件名清洗
* P0-4 代词守卫同句反杀与汉字复合词误伤（``pronoun_guard``）
* P1-5 ``compute_script_content_hash`` 补全出片指纹字段
* P1-6 本格旁白 ``replace`` 覆盖保护 + 注入后代词/动效/节奏联动
* P1-7 过期 ``pronoun_report.json`` 清理
* P1-8 单话级编辑互斥锁 + 后台运行态 409 冲突防护
* P2-9 前端伏笔列表稳定 key（由 ``npx tsc --noEmit`` 与 build 验证）

全部离线：不触网、不依赖 ffmpeg。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import pytest
import stat
import struct
import tempfile
import zipfile
from PIL import Image
from concurrent.futures import ThreadPoolExecutor
from core import panel_edit
from core.config import AppConfig, WorkspaceConfig
from core.manifest import ManifestManager
from core.memory_draft import compute_script_content_hash
from core.panel_narration import save_panel_narration
from core.pronoun_guard import sanitize_text
from core.schemas import (
    CameraMotion,
    EpisodeDigest,
    NarrationScript,
    PanelMeta,
    RenderTimeline,
    ScriptBeat,
    VisionWindowOutput,
    save_model,
)
from core.schemas import CharacterProfile
from core.schemas import EpisodeCatalogItem, SeriesCatalog
from fastapi.testclient import TestClient
from pathlib import Path
from stages import episode_source
from stages import s0_catalog
from stages import s7_renderer
from stages.s0_catalog import CatalogRegistry
from stages.s4_parts.s4_beat_invariants import merge_lead_into_previous_narration
from stages.s4_parts.s4_motion import apply_auto_motions
from stages.s4_parts.s4_pacing import (
    PACE_PANEL_SWITCH_MS,
    apply_narrative_pacing,
)
from stages.s4_parts.s4_panel_narration import (
    _can_replace_sole_beat,
    inject_marked_narrations,
)
from stages.s4_scriptwriter import (
    PRONOUN_REPORT_FILENAME,
    _inject_panel_narrations,
    _panel_narration_beats,
    _refresh_inserted_narration_style,
    _sanitize_pronouns_protecting_manual,
    _sync_pronoun_report,
    _write_pronoun_report,
    script_dir_for,
)
from stages.s7_parts.s7_filters import RenderError
from types import SimpleNamespace
from typing import Any
from web.job_runner import JobRunner
from web.server import create_app


# ##########################################################################
# 来源分测：beat_pronoun
# ##########################################################################
# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
def _beat(
    beat_id: str,
    text: str,
    panels: list[str],
    role: str = "narrator",
    **extra: Any,
) -> dict[str, Any]:
    beat: dict[str, Any] = {
        "beat_id": beat_id,
        "narration_text": text,
        "tts_text": None,
        "speaker_role": role,
        "speaker_gender": "unknown",
        "target_panel_ids": list(panels),
        "pause_after_ms": 200,
    }
    beat.update(extra)
    return beat


def _character(name: str, aliases: list[str] | None = None) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=list(aliases or []),
        visual_traits="",
        current_status="",
        first_seen_ep=1,
        last_seen_ep=1,
        gender="unknown",
    )


# ---------------------------------------------------------------------------
# 1. P0-1 引导句归并
# ---------------------------------------------------------------------------
def test_lead_merge_keeps_subject_of_another_character() -> None:
    """上一句点名的是别人（道振）→ 本句主语（徐元）必须完整保留，不能被误删。"""
    beats = [
        _beat("b1", "道振冷冷地看着对面", ["p_001"]),
        _beat("b2", "徐元笑着说道：", ["p_001"]),
        _beat("b3", "“你来了。”", ["p_001"], role="徐元"),
    ]
    merged, issues = merge_lead_into_previous_narration(
        beats, characters=[_character("道振"), _character("徐元")]
    )
    assert len(merged) == 2
    assert merged[0]["narration_text"] == "道振冷冷地看着对面，徐元笑着说道："
    assert issues == []


def test_lead_merge_still_dedups_same_character_among_other_names() -> None:
    """上一句同时出现了两个角色，其中包含本句主语所属角色 → 仍按同角色去重。"""
    beats = [
        _beat("b1", "徐元和道振对视一眼。", ["p_001"]),
        _beat("b2", "徐元说道：", ["p_001"]),
        _beat("b3", "“你来了。”", ["p_001"], role="徐元"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("道振"), _character("徐元")]
    )
    assert merged[0]["narration_text"] == "徐元和道振对视一眼，说道："


def test_lead_merge_is_blocked_across_scene_boundary() -> None:
    """跨幕（sc_001 末句 + sc_002 首句）禁止合并——两层叙事不能揉成一句。"""
    beats = [
        _beat("b1", "道振冷冷地看着对面", ["p_001"], scene_id="sc_001"),
        _beat("b2", "徐元笑着说道：", ["p_002"], scene_id="sc_002"),
        _beat("b3", "“你来了。”", ["p_002"], role="徐元", scene_id="sc_002"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("道振"), _character("徐元")]
    )
    assert len(merged) == 3
    assert merged[1]["narration_text"] == "徐元笑着说道："


def test_lead_merge_allowed_within_same_scene() -> None:
    """同幕（scene_id 相同）仍正常归并，同幕约束不是误禁。"""
    beats = [
        _beat("b1", "道振冷冷地看着对面", ["p_001"], scene_id="sc_001"),
        _beat("b2", "徐元笑着说道：", ["p_001"], scene_id="sc_001"),
        _beat("b3", "“你来了。”", ["p_001"], role="徐元", scene_id="sc_001"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("道振"), _character("徐元")]
    )
    assert len(merged) == 2
    assert merged[0]["narration_text"] == "道振冷冷地看着对面，徐元笑着说道："


def test_lead_merge_keeps_next_sfx_cue_and_emotion() -> None:
    """合并时上一条无 sfx_cue/emotion → 继承下一条的，避免音效与情绪提示丢失。"""
    beats = [
        _beat(
            "b1",
            "道振冷冷地看着对面",
            ["p_001"],
            sfx_cue=None,
            emotion=None,
        ),
        _beat(
            "b2",
            "徐元笑着说道：",
            ["p_001"],
            sfx_cue="door_slam",
            emotion="angry",
        ),
        _beat("b3", "“你来了。”", ["p_001"], role="徐元"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("道振"), _character("徐元")]
    )
    assert merged[0]["sfx_cue"] == "door_slam"
    assert merged[0]["emotion"] == "angry"


def test_lead_merge_keeps_current_sfx_cue_and_emotion() -> None:
    """上一条已有 sfx_cue / 非 neutral 情绪时不覆盖。"""
    beats = [
        _beat(
            "b1",
            "道振冷冷地看着对面",
            ["p_001"],
            sfx_cue="whoosh",
            emotion="tense",
        ),
        _beat(
            "b2",
            "徐元笑着说道：",
            ["p_001"],
            sfx_cue="door_slam",
            emotion="angry",
        ),
        _beat("b3", "“你来了。”", ["p_001"], role="徐元"),
    ]
    merged, _ = merge_lead_into_previous_narration(
        beats, characters=[_character("道振"), _character("徐元")]
    )
    assert merged[0]["sfx_cue"] == "whoosh"
    assert merged[0]["emotion"] == "tense"


# ---------------------------------------------------------------------------
# 2. P0-4 代词守卫：同句反杀
# ---------------------------------------------------------------------------
def test_same_scene_two_male_candidates_do_not_reverse_substitute() -> None:
    """句内先点道振、后出「他」：两人同性在场 → 「他」保持并记 unresolved，不反杀成道振。"""
    text = "道振冲进来，随后一脚踹向他。"
    new_text, report = sanitize_text(
        text,
        candidates=["道振", "徐元"],
        genders={"道振": "male", "徐元": "male"},
    )
    assert new_text == text
    assert report.replaced == []
    assert "他" in report.unresolved


# ---------------------------------------------------------------------------
# 3. P0-4 代词守卫：汉字复合词误伤
# ---------------------------------------------------------------------------
def test_compound_ta_words_are_not_replaced() -> None:
    """只替换句首真正的「他」；「吉他」「别无他法（含无他）」原样保留。"""
    text = "他弹着吉他，心中别无他法。"
    new_text, report = sanitize_text(
        text,
        candidates=["道振"],
        genders={"道振": "male"},
    )
    assert new_text == "道振弹着吉他，心中别无他法。"
    assert report.replaced == [("他", "道振")]


def test_li_ta_and_pai_ta_compounds_are_not_replaced() -> None:
    """「利他」「排他」里的「他」不是人称代词。"""
    text = "他选择了利他，而不是排他。"
    new_text, report = sanitize_text(
        text,
        candidates=["道振"],
        genders={"道振": "male"},
    )
    assert new_text == "道振选择了利他，而不是排他。"
    assert report.replaced == [("他", "道振")]


# ##########################################################################
# 来源分测：script
# ##########################################################################
# ---------------------------------------------------------------------------
# 造数助手
# ---------------------------------------------------------------------------
def _script_beat(
    beat_id: str,
    text: str,
    panels: list[str],
    *,
    speaker_role: str = "narrator",
    motion: CameraMotion = CameraMotion.ZOOM_IN,
    pause_after_ms: int = 150,
    tts_text: str | None = None,
    sfx_cue: str | None = None,
    speaker_gender: str = "unknown",
) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=text,
        tts_text=tts_text,
        speaker_role=speaker_role,
        speaker_gender=speaker_gender,
        target_panel_ids=list(panels),
        motion=motion,
        pause_after_ms=pause_after_ms,
        sfx_cue=sfx_cue,
    )


def _script(
    beats: list[ScriptBeat],
    *,
    hook_title: str = "第 1 话",
    summary: str = "",
    characters_present: list[str] | None = None,
    character_updates: list[dict] | None = None,
) -> NarrationScript:
    return NarrationScript(
        episode_id="wt_v484_ep_001",
        hook_title=hook_title,
        beats=list(beats),
        episode_digest=EpisodeDigest(
            episode_no=1,
            one_line_hook="",
            summary=summary,
            keywords=[],
            characters_present=list(characters_present or []),
        ),
        character_updates=list(character_updates or []),
    )


def _panel_vision(panel_id: str, characters: list[str] | None = None) -> dict:
    return {
        "panel_id": panel_id,
        "scene_summary": f"{panel_id} 的画面描述",
        "characters": list(characters or []),
        "dialogues": [],
    }


def _vision(*panels: dict) -> VisionWindowOutput:
    return VisionWindowOutput.model_validate({"panels": list(panels)})


def _profile(name: str, gender: str) -> dict:
    return {
        "name": name,
        "gender": gender,
        "visual_traits": "黑色短发",
        "current_status": "在场",
        "first_seen_ep": 1,
        "last_seen_ep": 1,
    }


def _panel_meta(panel_id: str, width: int = 360, height: int = 640) -> PanelMeta:
    return PanelMeta(
        panel_id=panel_id,
        image_path=f"02_panels/{panel_id}.png",
        width=width,
        height=height,
        aspect_ratio=round(width / height, 6),
        source_slice_range=(0, height),
        is_tall_panel=height / width >= 1.35,
    )


class _FakeLLM:
    """假客户端：按预设返回一条 narrations JSON。"""

    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls = 0

    async def chat(self, messages, *, model, temperature=None, max_tokens=None, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            content=self.payload,
            text=self.payload,
            model=model,
            finish_reason="stop",
        )


# ---------------------------------------------------------------------------
# 1. P1-5 出片指纹扩展
# ---------------------------------------------------------------------------
def test_content_hash_stable_for_same_render_fields() -> None:
    script = _script([_script_beat("b1", "第一句。", ["p_001"], sfx_cue="door_slam")])
    assert compute_script_content_hash(script) == compute_script_content_hash(script)


@pytest.mark.parametrize(
    "overrides",
    [
        {"tts_text": "[sfx:knock]第一句。"},
        {"pause_after_ms": 420},
        {"motion": CameraMotion.SHAKE},
        {"speaker_role": "白昌宇"},
        {"sfx_cue": "door_slam"},
    ],
    ids=["tts_text", "pause_after_ms", "motion", "speaker_role", "sfx_cue"],
)
def test_content_hash_changes_with_render_fields(overrides: dict) -> None:
    before = compute_script_content_hash(_script([_script_beat("b1", "第一句。", ["p_001"])]))
    after = compute_script_content_hash(
        _script([_script_beat("b1", "第一句。", ["p_001"], **overrides)])
    )
    assert before != after


def _write_script(episode_dir: Path, script: NarrationScript) -> Path:
    path = episode_dir / "04_script" / "script.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    save_model(script, path)
    return path


@pytest.mark.parametrize(
    "overrides",
    [
        {"tts_text": "[sfx:knock]第一句。"},
        {"pause_after_ms": 420},
        {"motion": CameraMotion.SHAKE},
        {"speaker_role": "白昌宇"},
        {"sfx_cue": "door_slam"},
    ],
    ids=["tts_text", "pause_after_ms", "motion", "speaker_role", "sfx_cue"],
)
def test_render_gate_rejects_when_render_field_changes(
    tmp_path: Path, overrides: dict
) -> None:
    """审核台只改了音效 / 停顿 / 动效 / 说话人 → 旧时间轴也必须被拒绝出片。"""
    episode_dir = tmp_path / "episodes" / "ep_001"
    old_script = _script([_script_beat("b1", "第一句。", ["p_001"])])
    _write_script(episode_dir, old_script)
    timeline = RenderTimeline(
        episode_id="wt_v484_ep_001",
        total_duration_ms=1000,
        scenes=[],
        audios=[],
        subtitles=[],
        script_hash=compute_script_content_hash(old_script),
    )
    new_script = _script([_script_beat("b1", "第一句。", ["p_001"], **overrides)])
    _write_script(episode_dir, new_script)

    with pytest.raises(RenderError) as excinfo:
        s7_renderer._assert_timeline_matches_script(timeline, episode_dir)
    assert "不是同一版" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 2. P1-6 本格旁白覆盖保护
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("marks", "generated", "expected_text", "source"),
    [
        ({"p_013": "门外传来急促的敲门声。"}, None, "门外传来急促的敲门声。", "manual"),
        ({"p_013": ""}, {"p_013": "门外传来急促的敲门声。"}, "门外传来急促的敲门声。", "ai"),
    ],
    ids=["manual", "ai"],
)
def test_dialogue_sole_beat_is_inserted_not_replaced(
    marks: dict,
    generated: dict | None,
    expected_text: str,
    source: str,
) -> None:
    """唯一覆盖本格的是角色台词 beat（speaker_role=角色名）→ 不能替换，改为插入。"""
    script = _script(
        [
            _script_beat(
                "b1",
                "“谁在外面？”",
                ["p_013"],
                speaker_role="白昌宇",
                speaker_gender="male",
            )
        ]
    )
    panels = list(_vision(_panel_vision("p_013", ["白昌宇"])).panels)
    rows = inject_marked_narrations(
        script, marks, panels=panels, generated=generated
    )
    assert rows == [
        {
            "panel_id": "p_013",
            "mode": "insert",
            "source": source,
            "text": expected_text,
        }
    ]
    assert len(script.beats) == 2
    dialogue = next(b for b in script.beats if b.narration_text == "“谁在外面？”")
    assert dialogue.speaker_role == "白昌宇"
    assert dialogue.speaker_gender == "male"
    inserted = next(b for b in script.beats if b is not dialogue)
    assert inserted.narration_text == expected_text
    assert inserted.target_panel_ids == ["p_013"]
    assert inserted.speaker_role == "narrator"
    assert [beat.beat_id for beat in script.beats] == ["b1", "b2"]


@pytest.mark.parametrize("role", ["narrator", "旁白", ""], ids=["narrator", "cn", "empty"])
def test_narrator_sole_beat_still_replaced(role: str) -> None:
    """纯旁白 beat 保持旧行为：直接替换正文，不重复讲同一格。"""
    script = _script([_script_beat("b1", "模型自己写的一句。", ["p_013"], speaker_role=role)])
    script.beats[0].tts_text = "旧的送音文本"
    rows = inject_marked_narrations(
        script,
        {"p_013": "墙上贴着一张寻人启事。"},
        panels=list(_vision(_panel_vision("p_013")).panels),
    )
    assert [row["mode"] for row in rows] == ["replace"]
    assert len(script.beats) == 1
    assert script.beats[0].narration_text == "墙上贴着一张寻人启事。"
    assert script.beats[0].tts_text is None


def test_can_replace_sole_beat_honours_is_dialogue_flag() -> None:
    """ScriptBeat 当前无 is_dialogue 字段；若未来补上，该标记同样必须挡住替换。"""
    assert _can_replace_sole_beat(SimpleNamespace(is_dialogue=True, speaker_role="narrator")) is False
    assert _can_replace_sole_beat(SimpleNamespace(is_dialogue=False, speaker_role="narrator")) is True
    assert _can_replace_sole_beat(SimpleNamespace(speaker_role="旁白")) is True
    assert _can_replace_sole_beat(SimpleNamespace(speaker_role="白昌宇")) is False


# ---------------------------------------------------------------------------
# 3. P1-6 注入后处理联动
# ---------------------------------------------------------------------------
def test_ai_injected_narration_sanitized_and_manual_exempt(tmp_path: Path) -> None:
    """AI 补写走同一套代词收口并合并进报告；人工原文原样保留、也不产生告警。"""
    episode_dir = tmp_path / "episodes" / "ep_001"
    episode_dir.mkdir(parents=True)
    save_panel_narration(episode_dir, "p_003", "")  # 只标记 → AI 补写
    save_panel_narration(episode_dir, "p_004", "她站在门口。")  # 人工原文

    vision = _vision(
        _panel_vision("p_001", ["白昌宇"]),
        _panel_vision("p_002"),
        _panel_vision("p_003", ["白昌宇"]),
        _panel_vision("p_004", ["李泰琳"]),
    )
    profiles = [_profile("白昌宇", "male"), _profile("李泰琳", "female")]
    script = _script(
        [
            _script_beat("b1", "他把门推开。", ["p_001"]),
            _script_beat("b2", "屋里一片安静。", ["p_002"]),
        ]
    )
    client = _FakeLLM(
        json.dumps({"narrations": {"p_003": "他推开门走进屋里。"}}, ensure_ascii=False)
    )
    pre_injection_beats = list(script.beats)
    rows = asyncio.run(
        _inject_panel_narrations(
            script,
            client=client,
            model="qwen-plus",
            context=SimpleNamespace(episode_no=1),
            vision=vision,
            storyboard=None,
            series_dir=tmp_path,
        )
    )
    assert {row["panel_id"]: (row["mode"], row["source"]) for row in rows} == {
        "p_003": ("insert", "ai"),
        "p_004": ("insert", "manual"),
    }
    manual_beats = _panel_narration_beats(
        script, rows, pre_injection_beats, source="manual"
    )
    issues = _sanitize_pronouns_protecting_manual(
        script, manual_beats, vision=vision, profiles=profiles
    )

    by_panel = {beat.target_panel_ids[0]: beat for beat in script.beats}
    assert by_panel["p_003"].narration_text == "白昌宇推开门走进屋里。"
    assert by_panel["p_004"].narration_text == "她站在门口。"
    assert by_panel["p_001"].narration_text == "白昌宇把门推开。"

    ai_issue_fields = {item["field"] for item in issues}
    assert "beat:b1" in ai_issue_fields
    assert f"beat:{by_panel['p_003'].beat_id}" in ai_issue_fields
    assert f"beat:{by_panel['p_004'].beat_id}" not in ai_issue_fields
    ai_issue = next(
        item for item in issues if item["field"] == f"beat:{by_panel['p_003'].beat_id}"
    )
    assert ai_issue["replaced"] == [{"pronoun": "他", "name": "白昌宇"}]
    assert ai_issue["before"] == "他推开门走进屋里。"
    assert ai_issue["after"] == "白昌宇推开门走进屋里。"

    # 最终报告统一写一次，内容包含原有 + AI 注入新增。
    _sync_pronoun_report(tmp_path, 1, issues)
    report_path = script_dir_for(tmp_path, 1) / PRONOUN_REPORT_FILENAME
    assert report_path.is_file()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert {item["field"] for item in data["issues"]} == ai_issue_fields
    assert data["replaced_count"] == 2


def test_manual_replaced_narration_is_exempt_from_sanitize(tmp_path: Path) -> None:
    """人工替换纯旁白 beat 的正文同样豁免：即便候选可消歧也不能改写原文。"""
    script = _script([_script_beat("b1", "模型自己写的一句。", ["p_010"])])
    vision = _vision(_panel_vision("p_010", ["李泰琳"]))
    profiles = [_profile("李泰琳", "female")]
    pre_injection_beats = list(script.beats)
    rows = inject_marked_narrations(
        script,
        {"p_010": "她站在门口。"},
        panels=list(vision.panels),
    )
    assert [row["mode"] for row in rows] == ["replace"]
    manual_beats = _panel_narration_beats(
        script, rows, pre_injection_beats, source="manual"
    )
    issues = _sanitize_pronouns_protecting_manual(
        script, manual_beats, vision=vision, profiles=profiles
    )
    assert script.beats[0].narration_text == "她站在门口。"
    assert issues == []

    # 有旧报告时，本轮无告警 → 过期报告被清掉。
    _write_pronoun_report(
        tmp_path,
        1,
        [{"field": "beat:old", "before": "x", "after": "x", "replaced": [], "unresolved": ["他"]}],
    )
    report_path = script_dir_for(tmp_path, 1) / PRONOUN_REPORT_FILENAME
    assert report_path.is_file()
    _sync_pronoun_report(tmp_path, 1, issues)
    assert not report_path.exists()


def test_inserted_narration_matches_auto_motions_and_pacing() -> None:
    """新插入 beat 的动效 / 停顿与全量链路一致；已有 beat 的取值不被改写。"""
    script = _script(
        [
            _script_beat(
                f"b{i}",
                f"第{i}句话讲完了。",
                [f"p_00{(i % 2) + 1}"],
                motion=CameraMotion.STATIC,
            )
            for i in range(1, 5)
        ]
        + [
            # 让 p_003 插在中间：新 beat 后仍有跨格切换，才会触发停顿规则。
            _script_beat("b5", "最后一格讲完了。", ["p_004"], motion=CameraMotion.STATIC)
        ]
    )
    panels = list(
        _vision(
            _panel_vision("p_001"),
            _panel_vision("p_002"),
            _panel_vision("p_003"),
            _panel_vision("p_004"),
        ).panels
    )
    panel_metas = [
        _panel_meta("p_001"),
        _panel_meta("p_002"),
        _panel_meta("p_003", width=1600, height=900),  # 横向宽格 → 触发横扫
        _panel_meta("p_004"),
    ]
    pre_injection_beats = list(script.beats)
    inject_marked_narrations(
        script,
        {"p_003": "门外传来急促的敲门声。"},
        panels=panels,
    )
    assert len(script.beats) == 6
    inserted = next(
        beat
        for beat in script.beats
        if all(beat is not old for old in pre_injection_beats)
    )
    assert inserted.target_panel_ids == ["p_003"]
    inserted_index = script.beats.index(inserted)
    assert 0 < inserted_index < len(script.beats) - 1

    # 独立跑同一套全量链路得到期望值（与 helper 的实现同源）。
    expected_dicts = [beat.model_dump(mode="json") for beat in script.beats]
    expected_dicts, _ = apply_narrative_pacing(
        expected_dicts, scenes=None, style_profile=None
    )
    expected_dicts, _ = apply_auto_motions(
        expected_dicts,
        panel_metas=panel_metas,
        scenes=None,
        style_profile=None,
    )
    expected = expected_dicts[inserted_index]

    _refresh_inserted_narration_style(
        script,
        pre_injection_beats,
        panel_metas=panel_metas,
        scenes=None,
        style_profile=None,
        pacing_enabled=True,
    )
    assert inserted.motion == CameraMotion(expected["motion"])
    assert inserted.pause_after_ms == expected["pause_after_ms"]

    # 具体可观测结果：宽格横扫、跨分镜切换底线 400ms。
    assert inserted.motion in {CameraMotion.PAN_LEFT, CameraMotion.PAN_RIGHT}
    assert inserted.pause_after_ms == PACE_PANEL_SWITCH_MS
    # 已有 beat 保持原值（即便全量链路会改它们）。
    for old in pre_injection_beats:
        assert old.motion == CameraMotion.STATIC
        assert old.pause_after_ms == 150


# ---------------------------------------------------------------------------
# 4. P1-7 清理过期 pronoun_report.json
# ---------------------------------------------------------------------------
def test_pronoun_report_removed_on_clean_rerun_and_written_when_issues(
    tmp_path: Path,
) -> None:
    report_path = script_dir_for(tmp_path, 1) / PRONOUN_REPORT_FILENAME
    issue = {
        "field": "beat:b3",
        "before": "他推开门。",
        "after": "他推开门。",
        "replaced": [],
        "unresolved": ["他"],
    }
    _sync_pronoun_report(tmp_path, 1, [issue])
    assert report_path.is_file()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["issues"][0]["field"] == "beat:b3"
    assert data["unresolved_count"] == 1

    # 无告警重跑：旧报告删除（幂等）。
    _sync_pronoun_report(tmp_path, 1, [])
    assert not report_path.exists()
    _sync_pronoun_report(tmp_path, 1, [])
    assert not report_path.exists()


def test_sync_pronoun_report_tolerates_none_series_dir() -> None:
    _sync_pronoun_report(None, 1, [])
    _sync_pronoun_report(
        None,
        1,
        [{"field": "beat:b1", "before": "x", "after": "x", "replaced": [], "unresolved": ["他"]}],
    )


def test_manifest_reset_s4_clears_pronoun_report(tmp_path: Path) -> None:
    assert "pronoun_report.json" in ManifestManager.SCRIPT_STAGE_TRANSIENT_FILES
    series_dir = tmp_path / "series"
    script_dir = series_dir / "episodes" / "ep_001" / "04_script"
    script_dir.mkdir(parents=True)
    (script_dir / "script.json").write_text("{}", encoding="utf-8")
    report_path = script_dir / PRONOUN_REPORT_FILENAME
    report_path.write_text("{}", encoding="utf-8")

    manager = ManifestManager(series_dir, series_id="wt_v484")
    summary = manager.reset_from_stage(1, "s4_scriptwriter")
    assert "s4_scriptwriter" in summary["cleared_stages"]
    assert not report_path.exists()
    assert not (script_dir / "script.json").exists()


# ##########################################################################
# 来源分测：split
# ##########################################################################
SERIES_ID = "wt_v484"
EPISODE_SUFFIX = "ep_001"
MARK_AT = "2026-12-13T12:00:00+00:00"
MARK_AT_2 = "2026-12-13T12:05:00+00:00"
NARRATION_AT = "2026-12-14T01:00:00+00:00"
NARRATION_AT_2 = "2026-12-14T01:05:00+00:00"


# ---------------------------------------------------------------------------
# 装置
# ---------------------------------------------------------------------------
def _register(root: Path) -> tuple[str, Path, AppConfig]:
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


def _write_panels(series_dir: Path, sizes: list[tuple[int, int]]) -> Path:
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
                "is_transition_blank": False,
                "width": width,
                "height": height,
                "aspect_ratio": round(width / height, 6),
                "is_tall_panel": bool(height >= 2 * width),
            }
        )
    (panels_dir / "panels.json").write_text(
        json.dumps({"panel_count": len(items), "panels": items}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return panels_dir


def _write_vision(series_dir: Path, panel_ids: list[str]) -> Path:
    vision_dir = _episode_dir(series_dir) / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "episode_id": f"{series_dir.name}_{EPISODE_SUFFIX}",
        "model": "qwen-vl",
        "panels": [
            {
                "panel_id": panel_id,
                "scene_summary": "旧描述",
                "dialogues": [],
                "sfx_list": [],
                "is_transition_blank": False,
            }
            for panel_id in panel_ids
        ],
    }
    path = vision_dir / "vision.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _write_review_marks(episode_dir: Path, panels: dict[str, dict]) -> Path:
    path = episode_dir / "panel_review_marks.json"
    path.write_text(
        json.dumps(
            {"version": 1, "panel_count": 3, "panels": panels},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _write_narration(episode_dir: Path, panels: dict[str, dict]) -> Path:
    path = episode_dir / "panel_narration.json"
    path.write_text(
        json.dumps(
            {"version": 1, "panel_count": 3, "panels": panels},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _write_human_storyboard(series_dir: Path) -> tuple[Path, dict]:
    path = _episode_dir(series_dir) / "04_script" / "storyboard.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "episode_id": f"{series_dir.name}_{EPISODE_SUFFIX}",
        "source": "human",
        "scenes": [
            {
                "scene_id": "sc_001",
                "title": "第一幕",
                "panel_ids": ["p_001", "p_002", "p_003"],
                "locked_quotes": [
                    {"panel_id": "p_002", "text": "这句台词是锁定的"}
                ],
                "user_note": "人工备注：不要动",
            }
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path, payload


def _make_runner(config: AppConfig) -> JobRunner:
    return JobRunner(config, tts_factory=lambda: None)


def _client(config: AppConfig, runner: JobRunner | None = None) -> TestClient:
    return TestClient(create_app(config, runner=runner or _make_runner(config)))


def _episode_id(series_id: str) -> str:
    return f"{series_id}_{EPISODE_SUFFIX}"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _panel_names(panels_dir: Path) -> list[str]:
    return sorted(path.stem for path in panels_dir.glob("*.png"))


# ---------------------------------------------------------------------------
# 0. id_mapping 契约
# ---------------------------------------------------------------------------
def test_split_panel_image_returns_id_mapping(tmp_path) -> None:
    series_id, series_dir, _config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 1200), (600, 1200), (600, 900)])

    result = panel_edit.split_panel_image(panels_dir, "p_002", 0.5)

    assert result["id_mapping"] == {
        "p_001": ["p_001"],
        "p_002": ["p_002", "p_003"],
        "p_003": ["p_004"],
    }
    # 原有返回字段不能破坏
    assert result["panel_ids"] == ["p_002", "p_003"]
    assert result["panel_count"] == 4
    assert result["can_undo"] is True


# ---------------------------------------------------------------------------
# 1. 拆分侧同步三份 sidecar
# ---------------------------------------------------------------------------
def test_split_syncs_sidecars_and_flattens_human_storyboard(tmp_path) -> None:
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 1200), (600, 1200), (600, 900)])
    episode_dir = _episode_dir(series_dir)
    _write_vision(series_dir, ["p_001", "p_002", "p_003"])
    marks_path = _write_review_marks(
        episode_dir,
        {
            "p_002": {"reviewed": True, "at": MARK_AT},
            "p_003": {"reviewed": True, "at": MARK_AT_2},
            "p_099": {"reviewed": True, "at": MARK_AT},
        },
    )
    narration_path = _write_narration(
        episode_dir,
        {
            "p_002": {"text": "手写的本格旁白", "at": NARRATION_AT},
            "p_003": {"text": "后面一格的旁白", "at": NARRATION_AT_2},
            "p_099": {"text": "过期残留", "at": NARRATION_AT},
        },
    )
    storyboard_path, _original_storyboard = _write_human_storyboard(series_dir)

    client = _client(config)
    episode_id = _episode_id(series_id)
    response = client.post(
        f"/api/episodes/{episode_id}/panels/p_002/split",
        json={"split_y": 0.5},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["panel_ids"] == ["p_002", "p_003"]
    assert body["panel_count"] == 4
    assert body["reset_downstream"] is True
    # 旧识图失效被清掉，但人工分镜与两张 sidecar 必须保留
    assert not (episode_dir / "03_vision" / "vision.json").exists()
    assert _panel_names(panels_dir) == ["p_001", "p_002", "p_003", "p_004"]

    # --- panel_review_marks.json ---
    marks = _read_json(marks_path)
    assert marks["panel_count"] == 4
    # 被拆分的 p_002 取消已核对
    assert "p_002" not in marks["panels"]
    assert "p_003" not in marks["panels"]  # 旧 p_003 已平移到 p_004
    # 未拆分格精确平移，at 保留
    assert marks["panels"]["p_004"] == {"reviewed": True, "at": MARK_AT_2}
    # 未知 / 过期条目保守保留
    assert marks["panels"]["p_099"] == {"reviewed": True, "at": MARK_AT}

    # --- panel_narration.json ---
    narration = _read_json(narration_path)
    assert narration["panel_count"] == 4
    # 被拆分格的旁白迁移到首格 split_ids[0]（p_002），文案与时间戳不丢
    assert narration["panels"]["p_002"] == {
        "text": "手写的本格旁白",
        "at": NARRATION_AT,
    }
    # 拆出的第二格没有旁白
    assert "p_003" not in narration["panels"]
    # 顺延格精确平移
    assert narration["panels"]["p_004"] == {
        "text": "后面一格的旁白",
        "at": NARRATION_AT_2,
    }
    assert narration["panels"]["p_099"] == {
        "text": "过期残留",
        "at": NARRATION_AT,
    }

    # --- 04_script/storyboard.json（human）---
    storyboard = _read_json(storyboard_path)
    scene = storyboard["scenes"][0]
    assert scene["panel_ids"] == ["p_001", "p_002", "p_003", "p_004"]
    assert scene["locked_quotes"] == [
        {"panel_id": "p_002", "text": "这句台词是锁定的"}
    ]
    assert scene["user_note"] == "人工备注：不要动"
    assert scene["scene_id"] == "sc_001" and scene["title"] == "第一幕"
    assert storyboard["source"] == "human"


def test_split_drops_empty_review_marks_file(tmp_path) -> None:
    """拆分后唯一的 mark 被取消 → 删除文件（与 review_marks 语义一致）。"""
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(600, 1200), (600, 1200), (600, 900)])
    episode_dir = _episode_dir(series_dir)
    marks_path = _write_review_marks(
        episode_dir, {"p_002": {"reviewed": True, "at": MARK_AT}}
    )
    client = _client(config)
    response = client.post(
        f"/api/episodes/{_episode_id(series_id)}/panels/p_002/split",
        json={"split_y": 0.5},
    )
    assert response.status_code == 200, response.text
    assert not marks_path.exists()


# ---------------------------------------------------------------------------
# 2. 撤销回滚三份 sidecar + 图片
# ---------------------------------------------------------------------------
def test_undo_split_restores_sidecars_and_images(tmp_path) -> None:
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 1200), (600, 1200), (600, 900)])
    episode_dir = _episode_dir(series_dir)
    _write_vision(series_dir, ["p_001", "p_002", "p_003"])
    marks_path = _write_review_marks(
        episode_dir,
        {
            "p_002": {"reviewed": True, "at": MARK_AT},
            "p_003": {"reviewed": True, "at": MARK_AT_2},
        },
    )
    narration_path = _write_narration(
        episode_dir,
        {
            "p_002": {"text": "拆分前的旁白", "at": NARRATION_AT},
            "p_003": {"text": "第三格的旁白", "at": NARRATION_AT_2},
        },
    )
    storyboard_path, original_storyboard = _write_human_storyboard(series_dir)
    original_marks = _read_json(marks_path)
    original_narration = _read_json(narration_path)

    client = _client(config)
    episode_id = _episode_id(series_id)
    split = client.post(
        f"/api/episodes/{episode_id}/panels/p_002/split",
        json={"split_y": 0.5},
    )
    assert split.status_code == 200, split.text
    assert _panel_names(panels_dir) == ["p_001", "p_002", "p_003", "p_004"]

    # 拆分清掉了识图；撤销前再写一份旧识图，验证撤销后的 reset 也不会吃掉人工分镜。
    _write_vision(series_dir, ["p_001", "p_002", "p_003", "p_004"])
    undone = client.post(f"/api/episodes/{episode_id}/panels/undo-split")
    assert undone.status_code == 200, undone.text
    body = undone.json()
    assert body["panel_count"] == 3
    assert body["can_undo"] is False
    assert body["reset_downstream"] is True
    assert not (episode_dir / "03_vision" / "vision.json").exists()

    # 图片与清单完全回到拆分前
    assert _panel_names(panels_dir) == ["p_001", "p_002", "p_003"]
    with Image.open(panels_dir / "p_002.png") as restored:
        assert (restored.width, restored.height) == (600, 1200)
    manifest = _read_json(panels_dir / "panels.json")
    assert manifest["panel_count"] == 3
    assert sorted(item["panel_id"] for item in manifest["panels"]) == [
        "p_001",
        "p_002",
        "p_003",
    ]
    assert not (panels_dir / ".originals" / "last_split_backup").exists()

    # 三份 sidecar 无损回滚
    assert _read_json(marks_path) == original_marks
    assert _read_json(narration_path) == original_narration
    assert _read_json(storyboard_path) == original_storyboard
    assert not (panels_dir / "p_004.png").exists()


def test_undo_split_cleans_sidecar_created_after_split(tmp_path) -> None:
    """拆分前不存在的 sidecar，拆分后新建了，撤销也要清理掉。"""
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(600, 1200), (600, 900)])
    episode_dir = _episode_dir(series_dir)
    client = _client(config)
    episode_id = _episode_id(series_id)

    split = client.post(
        f"/api/episodes/{episode_id}/panels/p_002/split",
        json={"split_y": 0.5},
    )
    assert split.status_code == 200, split.text
    created = _write_narration(
        episode_dir,
        {"p_002": {"text": "拆分后才写的标注", "at": NARRATION_AT}},
    )
    assert created.is_file()

    undone = client.post(f"/api/episodes/{episode_id}/panels/undo-split")
    assert undone.status_code == 200, undone.text
    assert not created.exists()
    assert not marks_path_for(episode_dir).exists()
    assert not (episode_dir / "04_script" / "storyboard.json").exists()


def marks_path_for(episode_dir: Path) -> Path:
    return episode_dir / "panel_review_marks.json"


# ---------------------------------------------------------------------------
# 3. 顶层清理 OSError 兜底：从快照恢复后原样抛错
# ---------------------------------------------------------------------------
def _install_unlink_failure(monkeypatch, panels_dir: Path, fail_name: str) -> None:
    original_unlink = Path.unlink

    def failing_unlink(self: Path, *args, **kwargs):
        if self.parent == panels_dir and self.name == fail_name:
            raise OSError(f"模拟清理失败：{self.name}")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)


def test_split_cleanup_oserror_restores_top_files(tmp_path, monkeypatch) -> None:
    series_id, series_dir, _config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 1200), (600, 1200), (600, 900)])
    episode_dir = _episode_dir(series_dir)
    marks_path = _write_review_marks(
        episode_dir, {"p_002": {"reviewed": True, "at": MARK_AT}}
    )
    original_marks = _read_json(marks_path)
    _install_unlink_failure(monkeypatch, panels_dir, "p_002.png")

    with pytest.raises(OSError):
        panel_edit.split_panel_image(panels_dir, "p_002", 0.5)

    # 顶层回到拆分前（图片 + panels.json），不留下半空目录
    assert _panel_names(panels_dir) == ["p_001", "p_002", "p_003"]
    manifest = _read_json(panels_dir / "panels.json")
    assert manifest["panel_count"] == 3
    assert sorted(item["panel_id"] for item in manifest["panels"]) == [
        "p_001",
        "p_002",
        "p_003",
    ]
    with Image.open(panels_dir / "p_002.png") as image:
        assert (image.width, image.height) == (600, 1200)
    assert not (panels_dir / ".staging_rename").exists()
    # sidecar 也从快照恢复（未被动过）
    assert _read_json(marks_path) == original_marks


def test_undo_cleanup_oserror_restores_top_files(tmp_path, monkeypatch) -> None:
    series_id, series_dir, _config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 1200), (600, 1200), (600, 900)])
    panel_edit.split_panel_image(panels_dir, "p_002", 0.5)
    assert _panel_names(panels_dir) == ["p_001", "p_002", "p_003", "p_004"]
    _install_unlink_failure(monkeypatch, panels_dir, "p_003.png")

    with pytest.raises(OSError):
        panel_edit.undo_split_panels(panels_dir)

    assert _panel_names(panels_dir) == ["p_001", "p_002", "p_003"]
    manifest = _read_json(panels_dir / "panels.json")
    assert manifest["panel_count"] == 3
    assert not (panels_dir / "p_004.png").exists()


# ---------------------------------------------------------------------------
# 4. 并发写不丢写 + 运行态 409
# ---------------------------------------------------------------------------
def test_concurrent_sidecar_and_panel_writes_keep_all_updates(tmp_path) -> None:
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(600, 1200), (600, 900), (600, 800)])
    _write_vision(series_dir, ["p_001", "p_002", "p_003"])
    episode_dir = _episode_dir(series_dir)
    runner = _make_runner(config)
    episode_id = _episode_id(series_id)

    # 同一 TestClient 复用同一个事件循环，asyncio.Lock 才能在请求间生效。
    with _client(config, runner) as client:
        requests = [
            (
                "patch",
                f"/api/episodes/{episode_id}/panels/p_001/review",
                {"json": {"reviewed": True}},
            ),
            (
                "patch",
                f"/api/episodes/{episode_id}/panels/p_003/review",
                {"json": {"reviewed": True}},
            ),
            (
                "put",
                f"/api/episodes/{episode_id}/panels/p_001/narration",
                {"json": {"text": "第一格旁白"}},
            ),
            (
                "put",
                f"/api/episodes/{episode_id}/panels/p_002/narration",
                {"json": {"text": "第二格旁白"}},
            ),
            (
                "patch",
                f"/api/episodes/{episode_id}/panels/p_002",
                {"json": {"scene_summary": "并发写入的画面描述"}},
            ),
            (
                "patch",
                f"/api/episodes/{episode_id}/panels/p_003",
                {"json": {"characters": ["甲", "乙"]}},
            ),
        ]

        def send(item):
            method, url, kwargs = item
            return getattr(client, method)(url, **kwargs)

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            responses = list(pool.map(send, requests))

        for response in responses:
            assert response.status_code == 200, response.text

    # 两份 mark 都在
    marks = _read_json(episode_dir / "panel_review_marks.json")
    assert set(marks["panels"]) == {"p_001", "p_003"}
    # 两份旁白都在
    narration = _read_json(episode_dir / "panel_narration.json")
    assert narration["panels"]["p_001"]["text"] == "第一格旁白"
    assert narration["panels"]["p_002"]["text"] == "第二格旁白"
    # 对同一 vision.json 的两次 flag 写都没有丢
    vision = _read_json(episode_dir / "03_vision" / "vision.json")
    panels = {item["panel_id"]: item for item in vision["panels"]}
    assert panels["p_002"]["scene_summary"] == "并发写入的画面描述"
    assert panels["p_003"]["characters"] == ["甲", "乙"]


def test_busy_episode_rejects_edit_endpoints_with_409(tmp_path) -> None:
    series_id, series_dir, config = _register(tmp_path)
    panels_dir = _write_panels(series_dir, [(600, 1200), (600, 900)])
    episode_dir = _episode_dir(series_dir)
    vision_path = _write_vision(series_dir, ["p_001", "p_002"])
    _write_human_storyboard(series_dir)
    _write_review_marks(episode_dir, {"p_001": {"reviewed": True, "at": MARK_AT}})
    _write_narration(
        episode_dir, {"p_001": {"text": "原旁白", "at": NARRATION_AT}}
    )
    before_vision = vision_path.read_text(encoding="utf-8")
    before_marks = _read_json(episode_dir / "panel_review_marks.json")
    before_narration = _read_json(episode_dir / "panel_narration.json")
    storyboard_path = episode_dir / "04_script" / "storyboard.json"
    before_storyboard = storyboard_path.read_text(encoding="utf-8")
    runner = _make_runner(config)
    state = runner.state_of(series_id, 1)
    state.status = "running"
    episode_id = _episode_id(series_id)

    with _client(config, runner) as client:
        calls = [
            ("put", f"/api/episodes/{episode_id}/storyboard", {"json": {"scenes": []}}),
            (
                "patch",
                f"/api/episodes/{episode_id}/panels/p_001/review",
                {"json": {"reviewed": False}},
            ),
            (
                "put",
                f"/api/episodes/{episode_id}/panels/p_001/narration",
                {"json": {"text": "不该写入"}},
            ),
            (
                "delete",
                f"/api/episodes/{episode_id}/panels/p_001/narration",
                {},
            ),
            (
                "patch",
                f"/api/episodes/{episode_id}/panels/p_001",
                {"json": {"is_transition_blank": True}},
            ),
            (
                "post",
                f"/api/episodes/{episode_id}/panels/p_001/crop",
                {"json": {"box": [0.0, 0.0, 0.5, 0.5]}},
            ),
            (
                "post",
                f"/api/episodes/{episode_id}/panels/p_001/restore",
                {},
            ),
            (
                "post",
                f"/api/episodes/{episode_id}/panels/p_002/split",
                {"json": {"split_y": 0.5}},
            ),
            ("post", f"/api/episodes/{episode_id}/panels/undo-split", {}),
            (
                "post",
                f"/api/episodes/{episode_id}/vision/replace-speaker",
                {"json": {"from_name": "甲", "to_name": "乙"}},
            ),
            ("post", f"/api/episodes/{episode_id}/storyboard/reset", {}),
            (
                "post",
                f"/api/episodes/{episode_id}/storyboard/generate",
                {"json": {"mode": "phase1_only"}},
            ),
            ("post", f"/api/episodes/{episode_id}/storyboard/suggest-bgm", {}),
        ]
        for method, url, kwargs in calls:
            response = getattr(client, method)(url, **kwargs)
            assert response.status_code == 409, f"{method.upper()} {url}: {response.text}"
            assert "正在后台处理中" in response.json()["detail"]

        # 锁内 409 拒绝后磁盘完全没动
        assert vision_path.read_text(encoding="utf-8") == before_vision
        assert _read_json(episode_dir / "panel_review_marks.json") == before_marks
        assert _read_json(episode_dir / "panel_narration.json") == before_narration
        assert storyboard_path.read_text(encoding="utf-8") == before_storyboard
        assert _panel_names(panels_dir) == ["p_001", "p_002"]
        assert not (panels_dir / ".originals" / "last_split_backup").exists()

        # queued 同样拒绝（即使当前没有阶段）
        state.status = "queued"
        queued = client.patch(
            f"/api/episodes/{episode_id}/panels/p_001", json={"scene_summary": "x"}
        )
        assert queued.status_code == 409
        assert vision_path.read_text(encoding="utf-8") == before_vision

        # PATCH v4.85 P0-1：真实 job_runner 生命周期里 done/failed/idle 会保留
        # 最后停留的 current_stage 供前端展示，必须放行人工编辑并正确落盘。
        state.status = "done"
        state.current_stage = "s3_vision"
        done_resp = client.patch(
            f"/api/episodes/{episode_id}/panels/p_001",
            json={"scene_summary": "done 后可编辑"},
        )
        assert done_resp.status_code == 200, done_resp.text
        assert _read_json(vision_path)["panels"][0]["scene_summary"] == "done 后可编辑"

        state.status = "failed"
        state.current_stage = "s4_scriptwriter"
        failed_resp = client.patch(
            f"/api/episodes/{episode_id}/panels/p_001",
            json={"scene_summary": "failed 后可编辑"},
        )
        assert failed_resp.status_code == 200, failed_resp.text
        assert _read_json(vision_path)["panels"][0]["scene_summary"] == "failed 后可编辑"

        state.status = "idle"
        state.current_stage = "s3_vision"
        idle_resp = client.patch(
            f"/api/episodes/{episode_id}/panels/p_001",
            json={"scene_summary": "idle 后可编辑"},
        )
        assert idle_resp.status_code == 200, idle_resp.text
        assert _read_json(vision_path)["panels"][0]["scene_summary"] == "idle 后可编辑"

        # 防御性兜底：仅当 status 缺失/为空且 current_stage 落在 S2/S3/S4 时才拦。
        state.status = ""
        state.current_stage = "s4_scriptwriter"
        uninitialized = client.patch(
            f"/api/episodes/{episode_id}/panels/p_001", json={"scene_summary": "x"}
        )
        assert uninitialized.status_code == 409
        assert _read_json(vision_path)["panels"][0]["scene_summary"] == "idle 后可编辑"

        # 清空状态后仍可正常写入，证明锁不会被一次 409 卡死
        state.status = "idle"
        state.current_stage = ""
        resumed = client.patch(
            f"/api/episodes/{episode_id}/panels/p_001",
            json={"scene_summary": "恢复后写入"},
        )
        assert resumed.status_code == 200, resumed.text
        assert _read_json(vision_path)["panels"][0]["scene_summary"] == "恢复后写入"


# ##########################################################################
# 来源分测：zip
# ##########################################################################
# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _image_bytes(
    size: tuple[int, int] = (800, 1000), color: tuple[int, int, int] = (5, 5, 5)
) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def _make_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return path


def _forge_uncompressed_size(archive_bytes: bytes, size: int) -> bytes:
    """把单条目 ZIP 的 local header 与 central directory 里的 uncompressed size
    都改写成 ``size``，让 ZIP 头声明的解压大小远小于实际解压输出。"""
    raw = bytearray(archive_bytes)
    local = raw.find(b"PK\x03\x04")
    assert local >= 0, "缺 local file header"
    struct.pack_into("<I", raw, local + 22, size)
    central = raw.find(b"PK\x01\x02")
    assert central >= 0, "缺 central directory header"
    struct.pack_into("<I", raw, central + 24, size)
    return bytes(raw)


def _seed_series(
    workspace: Path,
    *,
    series_id: str = "nv_test",
    total: int = 3,
) -> Path:
    series_dir = workspace / series_id
    episodes = [
        EpisodeCatalogItem(
            episode_no=no,
            episode_id=f"{series_id}_ep_{no:03d}",
            title=f"第 {no} 话",
            viewer_url=f"https://comic.naver.com/x/{no}",
            publish_date="2026-01-01",
            is_locked=False,
        )
        for no in range(1, total + 1)
    ]
    catalog = SeriesCatalog(
        series_id=series_id,
        series_title="分测素材源作品",
        list_url="",
        episodes=episodes,
    )
    registry = CatalogRegistry(workspace)
    registry.register(catalog)
    registry.save_catalog(catalog)
    return series_dir


def _make_client(tmp_path: Path):


    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    runner = JobRunner(config)
    client = TestClient(create_app(config, workspace=str(workspace), runner=runner))
    return client, workspace, runner


def _write_series_images(folder: Path, names: list[str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(_image_bytes())


# --------------------------------------------------------------------------
# 1. Zip Slip：恶意路径条目全部拦截
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "member",
    [
        "/tmp/evil.jpg",
        "../evil.jpg",
        "a\\..\\..\\evil.jpg",
        "..\\evil.jpg",
        "a//b.jpg",
        "./../evil.jpg",
        "a/./b.jpg",
        "./a//b.jpg",
        "C:/evil.jpg",
        "C:\\evil.jpg",
        "/abs.jpg",
        "../evil.txt",  # 非图片后缀的恶意路径也必须直接拒绝
    ],
)
def test_zip_slip_paths_are_rejected(tmp_path: Path, member: str) -> None:
    tmp_evil = Path("/tmp/evil.jpg")
    tmp_evil_existed = tmp_evil.exists()
    dest = tmp_path / "out"
    dest.mkdir()
    archive = _make_zip(tmp_path / "slip.zip", {member: b"evil-bytes"})

    with pytest.raises(episode_source.EpisodeSourceError):
        episode_source._extract_zip_images(archive, dest)

    # 目标目录内没有解出任何文件，目录外也没有被写出 evil.jpg。
    assert list(dest.rglob("*")) == []
    assert not (tmp_path / "evil.jpg").exists()
    assert tmp_evil.exists() == tmp_evil_existed


def test_zip_slip_mixed_with_valid_image_rejects_whole_archive(tmp_path: Path) -> None:
    """恶意条目排在有效图片之后也必须拒绝整个压缩包。"""
    dest = tmp_path / "out"
    dest.mkdir()
    archive = _make_zip(
        tmp_path / "mixed.zip",
        {
            "1.jpg": _image_bytes(),
            "../evil.jpg": b"evil-bytes",
        },
    )
    with pytest.raises(episode_source.EpisodeSourceError):
        episode_source._extract_zip_images(archive, dest)
    assert not (tmp_path / "evil.jpg").exists()


# --------------------------------------------------------------------------
# 2. 压缩炸弹：靠实际流式字节计数熔断（声明值被伪造为 10 字节）
# --------------------------------------------------------------------------
def test_zip_bomb_streaming_cutoff_ignores_forged_declared_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"\x00" * (2 * 1024 * 1024)  # 2MB，deflate 后极小
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bomb.jpg", payload)
    forged = _forge_uncompressed_size(buffer.getvalue(), 10)

    bomb_zip = tmp_path / "bomb.zip"
    bomb_zip.write_bytes(forged)
    # 确认 ZIP 头声明的解压大小确实被改成了 10（声明值早拒不可能触发）。
    with zipfile.ZipFile(bomb_zip) as archive:
        info = archive.infolist()[0]
        assert info.file_size == 10
        assert info.compress_size < 1024 * 1024

    monkeypatch.setattr(episode_source, "MAX_IMPORT_BYTES", 1024 * 1024)
    dest = tmp_path / "out"
    dest.mkdir()

    with pytest.raises(episode_source.EpisodeSourceError, match="超过 1MB 上限"):
        episode_source._extract_zip_images(bomb_zip, dest)

    # 超限时半成品被清理，不留下失控的大文件。
    assert not (dest / "bomb.jpg").exists()


# --------------------------------------------------------------------------
# 3. 正常 ZIP：子目录图片保留层级，垃圾条目忽略
# --------------------------------------------------------------------------
def test_normal_zip_extracts_images_and_ignores_junk(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    archive = _make_zip(
        tmp_path / "ok.zip",
        {
            "subdir/1.jpg": b"img-1",
            "2.png": b"img-2",
            "win\\3.webp": b"img-3",  # Windows 反斜杠分隔规范为子目录
            "__MACOSX/._1.jpg": b"junk",
            ".DS_Store": b"junk",
            "README.txt": b"readme",
        },
    )

    ignored = episode_source._extract_zip_images(archive, dest)

    assert (dest / "subdir" / "1.jpg").read_bytes() == b"img-1"
    assert (dest / "2.png").read_bytes() == b"img-2"
    assert (dest / "win" / "3.webp").read_bytes() == b"img-3"
    assert not (dest / "__MACOSX").exists()
    assert not (dest / ".DS_Store").exists()
    assert not (dest / "README.txt").exists()
    assert set(ignored) == {"__MACOSX/._1.jpg", ".DS_Store", "README.txt"}


# --------------------------------------------------------------------------
# 4. upload 端点：filename 清洗后只落在临时目录内
# --------------------------------------------------------------------------
def test_upload_sanitizes_traversal_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, workspace, _runner = _make_client(tmp_path)
    _seed_series(workspace, series_id="nv_test")
    archive = _make_zip(
        tmp_path / "ep.zip", {"1.jpg": _image_bytes(), "2.jpg": _image_bytes()}
    )
    payload = base64.b64encode(archive.read_bytes()).decode("ascii")

    captured: list[Path] = []
    real_import = episode_source.import_episode_source

    def _spy(series_dir, episode_no, source_path, **kwargs):
        path = Path(source_path)
        captured.append(path)
        # import 被调用时临时 ZIP 已落盘，且位于专属临时目录内。
        assert path.is_file()
        return real_import(series_dir, episode_no, source_path, **kwargs)

    monkeypatch.setattr(episode_source, "import_episode_source", _spy)

    for filename in ("../../../evil.zip", "..\\..\\evil.zip"):
        response = client.post(
            "/api/series/nv_test/episodes/2/source/upload",
            json={"filename": filename, "content_base64": payload, "dry_run": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["image_count"] == 2

    assert len(captured) == 2
    temp_root = Path(tempfile.gettempdir())
    for path in captured:
        assert path.name == "evil.zip"
        assert path.parent.name.startswith("w2v-source-zip-")
        assert path.parent.parent == temp_root
        assert not path.exists()  # 请求结束后临时目录已清理
        assert not (temp_root / "evil.zip").exists()
    assert not (tmp_path / "evil.zip").exists()
    assert not (workspace / "evil.zip").exists()


# --------------------------------------------------------------------------
# 5. 运行态冲突：running / queued / 阶段冲突一律 409，idle 恢复正常
# --------------------------------------------------------------------------
def test_material_source_endpoints_conflict_while_running(tmp_path: Path) -> None:
    client, workspace, runner = _make_client(tmp_path)
    series_dir = _seed_series(workspace, series_id="nv_test")
    source = tmp_path / "dl"
    _write_series_images(source, ["1.jpg", "2.jpg"])

    # 先正常导入一份素材，供 delete 端点测试。
    seeded = client.post(
        "/api/series/nv_test/episodes/2/source",
        json={"path": str(source), "dry_run": False},
    )
    assert seeded.status_code == 200, seeded.text
    assert episode_source.load_source(series_dir, 2) is not None

    archive = _make_zip(tmp_path / "up.zip", {"1.jpg": _image_bytes()})
    upload_payload = base64.b64encode(archive.read_bytes()).decode("ascii")

    state = runner.state_of("nv_test", 2)
    state.status = "running"
    assert (
        client.post(
            "/api/series/nv_test/episodes/2/source",
            json={"path": str(source), "overwrite": True},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/series/nv_test/episodes/2/source/upload",
            json={"filename": "a.zip", "content_base64": upload_payload},
        ).status_code
        == 409
    )
    assert client.delete("/api/series/nv_test/episodes/2/source").status_code == 409
    # 409 之后磁盘素材原样保留。
    assert episode_source.load_source(series_dir, 2) is not None

    # queued 同样拒绝。
    state.status = "queued"
    assert client.delete("/api/series/nv_test/episodes/2/source").status_code == 409

    # PATCH v4.85 P0-1：done/failed/idle 即使保留 current_stage 也必须放行。
    state.status = "idle"
    state.current_stage = "s3_vision"
    allowed_idle = client.post(
        "/api/series/nv_test/episodes/2/source",
        json={"path": str(source), "overwrite": True, "dry_run": False},
    )
    assert allowed_idle.status_code == 200, allowed_idle.text
    assert episode_source.load_source(series_dir, 2) is not None

    # 防御性兜底：status 为空且 current_stage 在 S2/S3/S4 时才拦截。
    state.status = ""
    state.current_stage = "s3_vision"
    assert (
        client.post(
            "/api/series/nv_test/episodes/2/source",
            json={"path": str(source), "overwrite": True, "dry_run": False},
        ).status_code
        == 409
    )
    assert episode_source.load_source(series_dir, 2) is not None

    state.status = "done"
    state.current_stage = "s3_vision"
    deleted_done = client.delete("/api/series/nv_test/episodes/2/source")
    assert deleted_done.status_code == 200, deleted_done.text
    assert episode_source.load_source(series_dir, 2) is None

    state.status = "failed"
    state.current_stage = "s4_scriptwriter"
    allowed_failed = client.post(
        "/api/series/nv_test/episodes/2/source",
        json={"path": str(source), "overwrite": True, "dry_run": False},
    )
    assert allowed_failed.status_code == 200, allowed_failed.text
    assert episode_source.load_source(series_dir, 2) is not None

    # 回到空闲后恢复正常：覆盖导入 + 删除都成功。
    state.status = "idle"
    state.current_stage = ""
    ok = client.post(
        "/api/series/nv_test/episodes/2/source",
        json={"path": str(source), "overwrite": True, "dry_run": False},
    )
    assert ok.status_code == 200, ok.text
    deleted = client.delete("/api/series/nv_test/episodes/2/source")
    assert deleted.status_code == 200, deleted.text
    assert episode_source.load_source(series_dir, 2) is None


def test_delete_endpoint_busy_check_falls_back_to_conventional_episode_id(
    tmp_path: Path,
) -> None:
    """目录里没有该话时仍按 ``{series_id}_ep_{episode_no:03d}`` 做运行态检查。"""
    client, workspace, runner = _make_client(tmp_path)
    _seed_series(workspace, series_id="nv_test", total=3)
    runner.state_of("nv_test", 99).status = "running"

    response = client.delete("/api/series/nv_test/episodes/99/source")
    assert response.status_code == 409, response.text

    runner.state_of("nv_test", 99).status = "idle"
    # 空闲时保持原有「磁盘源不存在抛 404」语义。
    missing = client.delete("/api/series/nv_test/episodes/99/source")
    assert missing.status_code == 404


# ##########################################################################
# 来源分测：PATCH v4.85（编辑锁生命周期 / 分镜三端点锁 / ZIP ./ 前缀）
# ##########################################################################


def test_storyboard_three_write_endpoints_guarded_and_work_when_done(
    tmp_path, monkeypatch
) -> None:
    """reset / generate / suggest-bgm 在 running 时 409，在 done 时正常 200。"""
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(600, 1200), (600, 900)])
    _write_vision(series_dir, ["p_001", "p_002"])
    storyboard_path, _ = _write_human_storyboard(series_dir)
    episode_dir = _episode_dir(series_dir)
    before_storyboard = storyboard_path.read_text(encoding="utf-8")
    runner = _make_runner(config)
    state = runner.state_of(series_id, 1)
    episode_id = _episode_id(series_id)

    async def _fake_submit(*args, **kwargs):
        return {"job_id": "job_test_v485", "args": args, "kwargs": kwargs}

    monkeypatch.setattr(runner, "submit_episode", _fake_submit)

    with _client(config, runner) as client:
        state.status = "running"
        state.current_stage = "s3_vision"
        for url, kwargs in [
            (f"/api/episodes/{episode_id}/storyboard/reset", {}),
            (
                f"/api/episodes/{episode_id}/storyboard/generate",
                {"json": {"mode": "phase1_only"}},
            ),
            (f"/api/episodes/{episode_id}/storyboard/suggest-bgm", {}),
        ]:
            response = client.post(url, **kwargs)
            assert response.status_code == 409, f"{url}: {response.text}"
        # 409 之后 storyboard.json 原样未动
        assert storyboard_path.read_text(encoding="utf-8") == before_storyboard

        # 参数错误提前 400，不因运行态先返回 409
        bad_mode = client.post(
            f"/api/episodes/{episode_id}/storyboard/generate",
            json={"mode": "bogus"},
        )
        assert bad_mode.status_code == 400

        # done + 残留 current_stage 时三个端点都能正常执行（P0-1 + P1-2）
        state.status = "done"
        state.current_stage = "s3_vision"
        reset_resp = client.post(
            f"/api/episodes/{episode_id}/storyboard/reset"
        )
        assert reset_resp.status_code == 200, reset_resp.text
        assert (episode_dir / "04_script" / "storyboard.json").is_file()

        bgm_resp = client.post(
            f"/api/episodes/{episode_id}/storyboard/suggest-bgm"
        )
        assert bgm_resp.status_code == 200, bgm_resp.text
        assert bgm_resp.json()["scenes"]

        generate_resp = client.post(
            f"/api/episodes/{episode_id}/storyboard/generate",
            json={"mode": "phase1_only"},
        )
        assert generate_resp.status_code == 200, generate_resp.text
        assert generate_resp.json()["job"]["job_id"] == "job_test_v485"


def test_zip_allows_dot_slash_relative_paths(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    archive = tmp_path / "dotslash.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("./", b"")
        zf.writestr("./chapter1/", b"")
        zf.writestr("./001.jpg", b"img-1")
        zf.writestr("./chapter1/002.jpg", b"img-2")

    episode_source._extract_zip_images(archive, dest)

    assert (dest / "001.jpg").read_bytes() == b"img-1"
    assert (dest / "chapter1" / "002.jpg").read_bytes() == b"img-2"


@pytest.mark.parametrize("member", ["link.jpg", "./link.jpg"])
def test_zip_symlink_entries_are_rejected(tmp_path: Path, member: str) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    archive = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        info = zipfile.ZipInfo(member)
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")

    with pytest.raises(episode_source.EpisodeSourceError, match="符号链接"):
        episode_source._extract_zip_images(archive, dest)
    assert list(dest.rglob("*")) == []
