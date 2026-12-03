"""Patch v4.56：跨话记忆完整性——性别强注入、泛称防污染、后置归纳与快照防剧透。

背景（用户诉求）：根治「跨话角色串台 / 性别颠倒 / 闪回人物错认 / 幽灵记忆」，
为 v4.57 的每话记忆人工确认卡与跨话推进闸门打底座。本文件锁死五条链路的新契约：

A. 性别强注入（``[男]/[女]/[性别未知]``）+ 面板时空标记（present/flashback/dream）
   + 视觉/撰稿 prompt 去特定作品化与性别互斥硬约束；
B. 4B 定稿后置记忆归纳：零 LLM 的 ``reconcile_episode_memory_with_script`` 收口、
   ``synthesize_episode_memory_from_script`` 的 LLM 归纳与无感回退、
   ``POST .../memory/refresh`` 与 ``GET .../memory-audit`` 两个接口；
C. 防污染合并：跨性别拒绝合并、职业头衔/泛称不得进 aliases、乔装描述不覆写固有外貌；
D. ``PUT /memory`` 的 episodes_index 入参校验与按话快照全层防剧透同步；
E. ``audit_episode_memory`` 五类体检精确命中，干净剧本 ``passed=True``。

全部离线：不触网、不依赖 ffmpeg；LLM 路径用 FakeLLM 桩。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.character_unify import is_generic_alias_candidate
from core.config import AppConfig, WorkspaceConfig
from core.memory import (
    CharacterReference,
    Stage4Context,
    StoryBibleManager,
    gender_tag,
)
from core.memory_audit import MemoryAuditReport, audit_episode_memory
from core.normalize import normalize_panel_payload
from core.schemas import (
    ArcSummary,
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    PanelVisionInfo,
    PlotThread,
    ScriptBeat,
    StoryBibleV2,
    VisionWindowOutput,
    load_model,
    save_model,
)
from providers.llm_base import ChatResponse
from stages import s0_catalog
from stages.s3_vision import _merge_tile_payloads, format_character_block
from stages.s4_scriptwriter import (
    _format_character,
    _is_generic_speaker_name,
    format_panel_list,
    reconcile_episode_memory_with_script,
    synthesize_episode_memory_from_script,
)
from web.job_runner import JobRunner
from web.server import create_app

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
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


def _beat(
    beat_id: str,
    role: str,
    gender: str,
    text: str = "他开口说了一句话。",
    *,
    panels: Sequence[str] = ("p_1",),
    scene_id: str = "s1",
) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=text,
        tts_text=None,
        speaker_role=role,
        target_panel_ids=list(panels),
        speaker_gender=gender,  # type: ignore[arg-type]
        emotion="neutral",
        scene_id=scene_id,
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


def _script(
    *,
    beats: Sequence[ScriptBeat],
    digest: EpisodeDigest,
    updates: Sequence[CharacterProfile] = (),
    episode_id: str = "wt_ep_001",
) -> NarrationScript:
    return NarrationScript(
        episode_id=episode_id,
        hook_title="钩子",
        beats=list(beats),
        episode_digest=digest,
        character_updates=list(updates),
    )


def _panel(panel_id: str, summary: str, *, timeline_type: str = "present") -> PanelVisionInfo:
    return PanelVisionInfo(
        panel_id=panel_id,
        scene_summary=summary,
        timeline_type=timeline_type,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# A. 性别强注入 + 时空标记 + prompt 去偏置
# ---------------------------------------------------------------------------
class TestModuleAGenderAndTimeline:
    def test_gender_tag_three_states(self) -> None:
        assert gender_tag("male") == "男"
        assert gender_tag("female") == "女"
        assert gender_tag("unknown") == "性别未知"
        # 脏值 / None 一律收敛到「性别未知」，绝不抛错。
        assert gender_tag(None) == "性别未知"  # type: ignore[arg-type]
        assert gender_tag("weird") == "性别未知"  # type: ignore[arg-type]

    def test_character_reference_line_and_legacy_positional(self) -> None:
        ref = CharacterReference("恩彗", ("小彗",), "浅灰长发", "", "female")
        assert ref.line == "恩彗[女]（别名：小彗）：浅灰长发"
        assert CharacterReference("道振", (), "黑发", "", "male").line.startswith("道振[男]")
        # v4.55 及以前的四参数位置构造必须继续可用，gender 回落 unknown。
        legacy = CharacterReference("路人", (), "黑西装", "")
        assert legacy.gender == "unknown"
        assert legacy.line == "路人[性别未知]：黑西装"

    def test_stage4_context_prompt_block_carries_gender(self) -> None:
        context = Stage4Context(
            episode_no=2,
            base_source="snapshot:ep_001",
            characters=[
                _profile("恩彗", aliases=["小彗"], traits="浅灰长发", gender="female"),
                _profile("道振", traits="黑发", gender="male"),
            ],
        )
        block = context.prompt_block()
        assert "恩彗[女]" in block
        assert "道振[男]" in block

    def test_s3_character_block_renders_gender_tag(self) -> None:
        block = format_character_block(
            [_profile("道振", aliases=["南道振"], traits="黑发", gender="male")]
        )
        assert block == "- 道振[男]（别名：南道振）：黑发"
        # 没有 gender 属性的旧对象（鸭子类型）也要安全回落。
        class _Legacy:
            name = "前辈"
            aliases: list[str] = []
            visual_traits = "白发"
            current_status = ""

        assert "前辈[性别未知]" in format_character_block([_Legacy()])  # type: ignore[list-item]

    def test_s4_format_character_both_paths(self) -> None:
        profile = _profile("恩彗", aliases=["小彗"], traits="浅灰长发", gender="female")
        assert _format_character(profile) == "- 恩彗[女]（别名：小彗）：浅灰长发"
        ref = CharacterReference("道振", (), "黑发", "", "male")
        assert _format_character(ref) == "- 道振[男]：黑发"

    def test_normalize_panel_payload_timeline(self) -> None:
        # 大小写归一、非法值回落 present、布尔 is_flashback 兼容、默认 present。
        assert (
            normalize_panel_payload({"timeline_type": "FLASHBACK"}, panel_id="p")[
                "timeline_type"
            ]
            == "flashback"
        )
        assert (
            normalize_panel_payload({"timeline_type": "垃圾值"}, panel_id="p")[
                "timeline_type"
            ]
            == "present"
        )
        assert (
            normalize_panel_payload({"is_flashback": True}, panel_id="p")[
                "timeline_type"
            ]
            == "flashback"
        )
        assert normalize_panel_payload({}, panel_id="p")["timeline_type"] == "present"

    def test_merge_tile_payloads_timeline_priority(self) -> None:
        # flashback > dream > present > unknown；回忆段不被相邻 present 切片覆盖。
        merged = _merge_tile_payloads(
            "p_1",
            [
                (None, {"scene_summary": "现在", "timeline_type": "present"}),
                (None, {"scene_summary": "回忆", "timeline_type": "flashback"}),
            ],
        )
        assert merged["timeline_type"] == "flashback"

        merged = _merge_tile_payloads(
            "p_2",
            [
                (None, {"scene_summary": "梦境", "timeline_type": "dream"}),
                (None, {"scene_summary": "现在", "timeline_type": "present"}),
            ],
        )
        assert merged["timeline_type"] == "dream"

        # 旧切片只给布尔 is_flashback 也要被识别。
        merged = _merge_tile_payloads(
            "p_3",
            [
                (None, {"scene_summary": "现在"}),
                (None, {"scene_summary": "当年", "is_flashback": True}),
            ],
        )
        assert merged["timeline_type"] == "flashback"

        # 没有任何切片自报时空类型时不写键，交给 normalize 回落 present。
        merged = _merge_tile_payloads(
            "p_4", [(None, {"scene_summary": "现在"})]
        )
        assert "timeline_type" not in merged

    def test_format_panel_list_timeline_labels(self) -> None:
        rendered = format_panel_list(
            [
                _panel("p_1", "现在线"),
                _panel("p_2", "当年火灾", timeline_type="flashback"),
                _panel("p_3", "一场噩梦", timeline_type="dream"),
            ]
        )
        assert "[回忆/闪回]" in rendered
        assert "[梦境]" in rendered
        # present 面板不打时空标签。
        present_line = next(line for line in rendered.splitlines() if "p_1" in line)
        assert "[回忆/闪回]" not in present_line and "[梦境]" not in present_line

    def test_vision_prompts_debiased_and_document_timeline(self) -> None:
        for filename in ("vision_extract.md", "vision_extract_batch.md"):
            text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
            # 特定作品真名彻底清出通用 prompt。
            for banned in ("恩彗", "道振", "继母", "道玄"):
                assert banned not in text, f"{filename} 残留真名 {banned}"
            assert "timeline_type" in text
            assert "性别" in text and "互斥" in text
        single = (PROMPTS_DIR / "vision_extract.md").read_text(encoding="utf-8")
        # v4.0/v4.13 既有测试钉死的关键字一个都不能丢。
        for keyword in (
            "简体中文",
            "尾巴",
            "scene_summary",
            "is_transition_blank",
            "is_pure_text_card",
            "sfx_only",
        ):
            assert keyword in single

    def test_story_prompts_debiased_and_rule_locked(self) -> None:
        draft = (PROMPTS_DIR / "story_draft.md").read_text(encoding="utf-8")
        for banned in ("恩彗", "道振", "继母", "道玄"):
            assert banned not in draft
        assert "[回忆/闪回]" in draft or "回忆" in draft
        overview = (PROMPTS_DIR / "script_overview.md").read_text(encoding="utf-8")
        # 泛称不得入 aliases、乔装不得覆写 visual_traits 的硬约束必须成文。
        assert "别名" in overview and ("泛称" in overview or "头衔" in overview)
        assert "伪装" in overview or "乔装" in overview


# ---------------------------------------------------------------------------
# C. 泛称防污染 + 防跨性别/乔装合并
# ---------------------------------------------------------------------------
class TestModuleCGenericGuardAndMerge:
    @pytest.mark.parametrize(
        ("text", "owner"),
        [
            ("金秘书", ""),       # 带姓氏专称受保护
            ("林长老", ""),
            ("小林", "林墨"),     # 昵称且与主人共享汉字
            ("墨哥", "林墨"),
            ("阿白", "小白"),
            ("道振", "南道振"),   # 主名/简称关系
            ("恩慧", "恩彗"),     # 同音变体
            ("崔太守", "道振"),   # 独立专名（无头衔后缀命中）
            ("崔刑警", "崔太守"),  # 带姓氏且共享「崔」
        ],
    )
    def test_proper_names_allowed(self, text: str, owner: str) -> None:
        assert not is_generic_alias_candidate(text, owner_name=owner)

    @pytest.mark.parametrize(
        ("text", "owner"),
        [
            ("私家侦探", ""),     # 现代裸职业
            ("委托人", ""),
            ("外门弟子", ""),     # 古风头衔
            ("长老", ""),
            ("骑士", ""),         # 西幻头衔
            ("神秘女子", ""),     # 外貌/神秘泛称
            ("黑发男性", "道振"),  # 外貌脏词挂到角色名下
            ("崔刑警", "道振"),   # 跨实体的头衔称呼
            ("前刑警", "崔太守"),
        ],
    )
    def test_generic_titles_blocked(self, text: str, owner: str) -> None:
        assert is_generic_alias_candidate(text, owner_name=owner)

    def test_speaker_generic_blocks_fake_roles_but_keeps_surname_titles(self) -> None:
        assert _is_generic_speaker_name("私家侦探")
        assert _is_generic_speaker_name("神秘女子")
        assert not _is_generic_speaker_name("金秘书")
        assert not _is_generic_speaker_name("林长老")

    def test_merge_rejects_cross_gender_and_cleans_aliases(self, tmp_path: Path) -> None:
        manager = StoryBibleManager(tmp_path, series_id="wt", series_title="t")
        bible = StoryBibleV2(
            series_id="wt",
            series_title="t",
            characters=[_profile("道振", aliases=["南道振"], traits="黑发", gender="male")],
        )
        manager._merge_characters(
            bible,
            [
                _profile(
                    "道振",
                    aliases=["黑发男性", "私家侦探", "南道振"],
                    traits="黑色礼服（伪装）",
                    status="新状态",
                    gender="female",
                    first_seen_ep=2,
                    last_seen_ep=2,
                )
            ],
            2,
        )
        merged = next(c for c in bible.characters if c.name == "道振")
        # 跨性别：gender 与固有外貌都不被覆写；current_status 是事实仍更新。
        assert merged.gender == "male"
        assert merged.visual_traits == "黑发"
        assert merged.current_status == "新状态"
        # 泛称/外貌脏词清掉，专名保留。
        assert merged.aliases == ["南道振"]

    def test_merge_disguise_stripped_on_new_character(self, tmp_path: Path) -> None:
        manager = StoryBibleManager(tmp_path, series_id="wt", series_title="t")
        bible = StoryBibleV2(series_id="wt", series_title="t")
        manager._merge_characters(
            bible,
            [_profile("朴敏赫", traits="夜行衣（易容）", gender="male",
                      first_seen_ep=2, last_seen_ep=2)],
            2,
        )
        created = next(c for c in bible.characters if c.name == "朴敏赫")
        # 建档时乔装分句被剥离，没有固有特征就留空而不是污染档案。
        assert created.visual_traits == ""
        assert created.first_seen_ep == 2 and created.last_seen_ep == 2

    def test_merge_accepts_incremental_traits(self, tmp_path: Path) -> None:
        manager = StoryBibleManager(tmp_path, series_id="wt", series_title="t")
        bible = StoryBibleV2(
            series_id="wt",
            series_title="t",
            characters=[_profile("恩彗", traits="浅灰长发", gender="female")],
        )
        manager._merge_characters(
            bible,
            [_profile("恩彗", traits="浅灰长发，红瞳", gender="female")],
            2,
        )
        merged = next(c for c in bible.characters if c.name == "恩彗")
        # 旧基底是新值子串的纯增量合并放行。
        assert merged.visual_traits == "浅灰长发，红瞳"

    def test_unknown_gender_safely_filled(self, tmp_path: Path) -> None:
        manager = StoryBibleManager(tmp_path, series_id="wt", series_title="t")
        bible = StoryBibleV2(
            series_id="wt",
            series_title="t",
            characters=[_profile("金秘书", gender="unknown")],
        )
        manager._merge_characters(
            bible, [_profile("金秘书", gender="female")], 2
        )
        assert next(c for c in bible.characters if c.name == "金秘书").gender == "female"


# ---------------------------------------------------------------------------
# B. 后置记忆归纳（零 LLM 收口 + LLM 归纳/回退）
# ---------------------------------------------------------------------------
class _FakeLLM:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: Any,
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        self.calls.append({"model": model, "messages": messages})
        return ChatResponse(content=self.content, model=model, finish_reason="stop")


class TestModuleBReconcileAndSynthesize:
    def _script_with_gap(self) -> NarrationScript:
        return _script(
            beats=[
                _beat("b1", "narrator", "unknown", "夜色沉沉。"),
                _beat("b2", "崔太守", "male", "我已经查到他的下落了。"),
                _beat("b3", "恩彗", "female", "这件事我必须查清楚。"),
            ],
            digest=_digest(2, present=["恩彗"]),
            updates=[
                _profile(
                    "恩彗",
                    aliases=["神秘女子", "小彗"],
                    traits="",
                    gender="unknown",
                    first_seen_ep=2,
                    last_seen_ep=2,
                )
            ],
        )

    def test_reconcile_fills_present_cleans_aliases_backfills(self) -> None:
        script = self._script_with_gap()
        fixed = reconcile_episode_memory_with_script(
            script,
            existing_characters=[
                _profile("恩彗", traits="浅灰长发", gender="female")
            ],
        )
        # 具名说话人补登记，narrator 与泛称不进名单。
        assert fixed.episode_digest.characters_present == ["恩彗", "崔太守"]
        en_hui = next(c for c in fixed.character_updates if c.name == "恩彗")
        assert en_hui.aliases == ["小彗"]      # 泛称别名被清
        assert en_hui.gender == "female"       # 分句性别回填
        # 漏记的新具名角色幂等建档。
        assert any(c.name == "崔太守" for c in fixed.character_updates)

    def test_reconcile_is_pure_function(self) -> None:
        script = self._script_with_gap()
        original_present = list(script.episode_digest.characters_present)
        original_aliases = list(script.character_updates[0].aliases)
        reconcile_episode_memory_with_script(script)
        assert script.episode_digest.characters_present == original_present
        assert script.character_updates[0].aliases == original_aliases

    def test_synthesize_fallback_without_client(self) -> None:
        context = Stage4Context(episode_no=2, base_source="snapshot:ep_001")
        overview = {"hook_title": "旧钩子"}

        async def run() -> dict[str, Any]:
            return await synthesize_episode_memory_from_script(
                None,
                model="m",
                context=context,
                beats=[],
                vision=None,
                episode_id="wt_ep_002",
                series_title="t",
                overview=overview,
            )

        import asyncio

        assert asyncio.run(run()) is overview

    def test_synthesize_llm_overrides_overview(self) -> None:
        context = Stage4Context(episode_no=2, base_source="snapshot:ep_001")
        induced = {
            "hook_title": "新钩子",
            "episode_digest": {
                "episode_no": 2,
                "one_line_hook": "h",
                "summary": "s",
                "keywords": [],
                "characters_present": ["恩彗", "崔太守"],
            },
            "character_updates": [],
            "new_plot_threads": [],
            "resolved_thread_ids": [],
        }

        async def run() -> dict[str, Any]:
            return await synthesize_episode_memory_from_script(
                _FakeLLM(json.dumps(induced, ensure_ascii=False)),
                model="m",
                context=context,
                beats=[{"beat_id": "b1"}],
                vision=None,
                episode_id="wt_ep_002",
                series_title="t",
                overview={"hook_title": "旧钩子"},
            )

        import asyncio

        result = asyncio.run(run())
        assert result["hook_title"] == "新钩子"
        assert result["episode_digest"]["characters_present"] == ["恩彗", "崔太守"]

    def test_synthesize_bad_json_falls_back(self) -> None:
        context = Stage4Context(episode_no=2, base_source="snapshot:ep_001")
        overview = {"hook_title": "旧钩子"}

        async def run() -> dict[str, Any]:
            return await synthesize_episode_memory_from_script(
                _FakeLLM("not a json body"),
                model="m",
                context=context,
                beats=[],
                vision=None,
                episode_id="wt_ep_002",
                series_title="t",
                overview=overview,
            )

        import asyncio

        assert asyncio.run(run()) is overview


# ---------------------------------------------------------------------------
# E. 五类体检
# ---------------------------------------------------------------------------
class TestModuleEAudit:
    def test_audit_flags_all_five_codes(self) -> None:
        base = StoryBibleV2(
            series_id="wt",
            series_title="t",
            characters=[_profile("道振", traits="黑发", gender="male")],
        )
        # 道振：基线 male 却来 female 更新（1a + 色锚漂移）；分句男女混说（1b）；
        # 别名混进职业头衔（检查 2）；说两句但摘要不提（检查 5）。
        # 崔太守：开口却没登记（检查 4）；幽灵：登记了却全文没出现（检查 4 反向）。
        script = _script(
            beats=[
                _beat("b1", "道振", "male", "他冷静地开口。"),
                _beat("b2", "道振", "female", "她竟然这样回应。"),
                _beat("b3", "崔太守", "male", "我掌握了线索。"),
            ],
            digest=_digest(3, summary="这一话完全没提出场的任何人。", present=["幽灵"]),
            updates=[
                _profile(
                    "道振",
                    aliases=["私家侦探"],
                    traits="金发",
                    gender="female",
                    first_seen_ep=3,
                    last_seen_ep=3,
                )
            ],
        )
        vision = VisionWindowOutput(
            panels=[_panel("p_1", "一幕场景", timeline_type="flashback")]
        )
        report = audit_episode_memory(script, base_bible=base, vision=vision)
        assert isinstance(report, MemoryAuditReport)
        assert report.passed is False
        assert report.error_count >= 1 and report.warning_count >= 1
        codes = {issue.code for issue in report.issues}
        assert codes == {
            "gender_conflict",
            "generic_alias_pollution",
            "visual_trait_drift",
            "speaker_digest_alignment",
            "digest_coverage_and_timeline_check",
        }
        # gender_conflict 必须是 error 级，其余四类为 warning。
        severities = {(i.code, i.severity) for i in report.issues}
        assert ("gender_conflict", "error") in severities

    def test_audit_clean_script_passes(self) -> None:
        base = StoryBibleV2(
            series_id="wt",
            series_title="t",
            characters=[_profile("道振", traits="黑发", gender="male")],
        )
        script = _script(
            beats=[_beat("b1", "道振", "male", "道振在回忆当年火灾时下定决心。")],
            digest=_digest(
                1,
                summary="道振推进剧情，回忆当年火灾，锚点齐全。",
                present=["道振"],
            ),
            updates=[
                _profile(
                    "道振",
                    aliases=["南道振"],
                    traits="黑发",
                    gender="male",
                )
            ],
        )
        vision = VisionWindowOutput(panels=[_panel("p_1", "回忆")])
        report = audit_episode_memory(script, base_bible=base, vision=vision)
        assert report.passed is True
        assert report.error_count == 0 and report.warning_count == 0


# ---------------------------------------------------------------------------
# D / B 接口层：PUT memory 快照同步 + refresh / memory-audit 端点
# ---------------------------------------------------------------------------
@pytest.fixture()
def api_workspace(tmp_path: Path) -> tuple[TestClient, str, Path]:
    src = tmp_path / "src"
    ep_src = src / "ep_001"
    ep_src.mkdir(parents=True)
    Image.new("RGB", (400, 600), (40, 80, 120)).save(ep_src / "001.png")
    catalog = s0_catalog.import_local_catalog(src)
    s0_catalog.CatalogRegistry(tmp_path).register(catalog)
    series_id = catalog.series_id
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = TestClient(create_app(config, runner=JobRunner(config, tts_factory=lambda: None)))
    return client, series_id, tmp_path / series_id


def _digest_payload(no: int) -> dict[str, Any]:
    return _digest(no).model_dump()


class TestModuleDSnapshotSyncAPI:
    def test_episodes_index_validation_returns_400(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        client, series_id, _ = api_workspace
        # episode_no < 1。
        resp = client.put(
            f"/api/series/{series_id}/memory",
            json={"episodes_index": [{**_digest_payload(1), "episode_no": 0}]},
        )
        assert resp.status_code == 400
        # 重复话次。
        resp = client.put(
            f"/api/series/{series_id}/memory",
            json={"episodes_index": [_digest_payload(1), _digest_payload(1)]},
        )
        assert resp.status_code == 400
        # 结构非法（缺必填字段）收口成 400 中文提示而不是 pydantic 422。
        resp = client.put(
            f"/api/series/{series_id}/memory",
            json={"episodes_index": [{"episode_no": 1}]},
        )
        assert resp.status_code == 400

    def test_snapshot_spoiler_guard_across_layers(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        client, series_id, series_dir = api_workspace
        live = StoryBibleV2(
            series_id=series_id,
            series_title="t",
            plot_threads=[
                PlotThread(
                    thread_id="t1",
                    title="早期伏笔",
                    description="ep1 引入 ep3 解决",
                    introduced_ep=1,
                    status="resolved",
                    resolved_ep=3,
                ),
                PlotThread(
                    thread_id="t2",
                    title="中期伏笔",
                    description="ep2 引入",
                    introduced_ep=2,
                    status="open",
                    resolved_ep=None,
                ),
            ],
            arc_summaries=[
                ArcSummary(arc_name="第1-2话篇章", ep_range=(1, 2), summary="前两话")
            ],
        )
        save_model(live, series_dir / "story_bible.json")
        snap_dir = series_dir / "bible_snapshots"
        snap_dir.mkdir(parents=True)
        for no in (1, 2):
            save_model(
                StoryBibleV2(series_id=series_id, series_title="t"),
                snap_dir / f"ep_{no:03d}.json",
            )

        resp = client.put(
            f"/api/series/{series_id}/memory",
            json={
                # 乱序提交，服务端必须升序写回。
                "episodes_index": [_digest_payload(3), _digest_payload(1), _digest_payload(2)],
                "plot_threads": [t.model_dump() for t in live.plot_threads],
                "arc_summaries": [a.model_dump() for a in live.arc_summaries],
                "sync_snapshots": True,
            },
        )
        assert resp.status_code == 200, resp.text
        assert [d["episode_no"] for d in resp.json()["recent_digests"]] == [1, 2, 3]

        snap1 = load_model(StoryBibleV2, snap_dir / "ep_001.json")
        assert [d.episode_no for d in snap1.episodes_index] == [1]
        t1 = next(t for t in snap1.plot_threads if t.thread_id == "t1")
        # live 已解决但解决话次晚于快照话次 → 历史快照强制还原 open。
        assert t1.status == "open" and t1.resolved_ep is None
        assert all(t.thread_id != "t2" for t in snap1.plot_threads)
        assert snap1.arc_summaries == []

        snap2 = load_model(StoryBibleV2, snap_dir / "ep_002.json")
        assert [d.episode_no for d in snap2.episodes_index] == [1, 2]
        assert {t.thread_id for t in snap2.plot_threads} == {"t1", "t2"}
        assert len(snap2.arc_summaries) == 1

    def test_recent_digests_alias_and_episodes_index_priority(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        client, series_id, series_dir = api_workspace
        save_model(
            StoryBibleV2(series_id=series_id, series_title="t"),
            series_dir / "story_bible.json",
        )
        resp = client.put(
            f"/api/series/{series_id}/memory",
            json={"recent_digests": [_digest_payload(1)]},
        )
        assert resp.status_code == 200
        assert [d["episode_no"] for d in resp.json()["recent_digests"]] == [1]
        # 同传时 episodes_index 优先。
        resp = client.put(
            f"/api/series/{series_id}/memory",
            json={
                "episodes_index": [_digest_payload(1), _digest_payload(2)],
                "recent_digests": [_digest_payload(3)],
            },
        )
        assert resp.status_code == 200
        assert [d["episode_no"] for d in resp.json()["recent_digests"]] == [1, 2]


class TestModuleBRefreshAPI:
    def _seed_script(self, series_dir: Path, series_id: str) -> tuple[str, Path]:
        episode_id = f"{series_id}_ep_001"
        script = _script(
            episode_id=episode_id,
            beats=[
                _beat("b1", "narrator", "unknown", "夜色笼罩街道。"),
                _beat("b2", "崔太守", "male", "我已经查到他的下落了。"),
                _beat("b3", "恩彗", "female", "这件事我必须查清楚。"),
            ],
            digest=_digest(1, present=["恩彗"]),
            updates=[
                _profile(
                    "恩彗",
                    aliases=["神秘女子", "小彗"],
                    gender="unknown",
                )
            ],
        )
        script_dir = series_dir / "episodes" / "ep_001" / "04_script"
        script_dir.mkdir(parents=True)
        save_model(script, script_dir / "script.json")
        save_model(
            StoryBibleV2(
                series_id=series_id,
                series_title="t",
                characters=[_profile("恩彗", traits="浅灰长发", gender="female")],
            ),
            series_dir / "story_bible.json",
        )
        return episode_id, script_dir

    def test_refresh_deterministic_and_persists(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        client, series_id, series_dir = api_workspace
        episode_id, script_dir = self._seed_script(series_dir, series_id)
        # Patch v4.57.1：预置一条已锁定的送音文本，「重新归纳」不得清空。
        locked_tts = "夜色笼罩街道。[sfx:slap]"
        seeded = load_model(NarrationScript, script_dir / "script.json")
        seeded.beats[0].tts_text = locked_tts
        save_model(seeded, script_dir / "script.json")

        resp = client.post(
            f"/api/episodes/{episode_id}/memory/refresh",
            json={"use_llm": False, "apply_to_bible": True},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        present = data["script"]["episode_digest"]["characters_present"]
        assert "崔太守" in present and "恩彗" in present
        en_hui = next(
            c for c in data["script"]["character_updates"] if c["name"] == "恩彗"
        )
        assert en_hui["aliases"] == ["小彗"] and en_hui["gender"] == "female"
        assert data["memory_audit"]["episode_no"] == 1

        # 三件套落盘；Patch v4.57.1：tts_text 原样保留，不被「重新归纳」清空。
        on_disk = load_model(NarrationScript, script_dir / "script.json")
        assert "崔太守" in on_disk.episode_digest.characters_present
        assert on_disk.beats[0].tts_text == locked_tts
        assert all(beat.tts_text is None for beat in on_disk.beats[1:])
        assert (script_dir / "script_readable.md").is_file()
        assert (script_dir / "memory_audit.json").is_file()
        # apply_to_bible=True：live 记忆体建档新角色。
        live = load_model(StoryBibleV2, series_dir / "story_bible.json")
        assert {c.name for c in live.characters} >= {"恩彗", "崔太守"}

    def test_refresh_preserves_existing_tts_text(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        """Patch v4.57.1：「重新归纳」不得清空 Stage 5 之后人工锁定的送音文本。

        ``tts_text`` 承载音效标签 / 多音字 / AI 校正结果；一旦被清空，
        重跑 S5 会退回字幕原句，人工调整静默丢失。
        """
        client, series_id, series_dir = api_workspace
        episode_id, script_dir = self._seed_script(series_dir, series_id)
        locked = "这件事我必须查清楚。[sfx:slap]"
        seeded = load_model(NarrationScript, script_dir / "script.json")
        seeded.beats[2].tts_text = locked
        save_model(seeded, script_dir / "script.json")

        resp = client.post(
            f"/api/episodes/{episode_id}/memory/refresh",
            json={"use_llm": False, "apply_to_bible": True},
        )
        assert resp.status_code == 200, resp.text

        on_disk = load_model(NarrationScript, script_dir / "script.json")
        # 锁定的送音文本原样保留。
        assert on_disk.beats[2].tts_text == locked
        # 没写过的句子也不被凭空补写。
        assert all(beat.tts_text is None for beat in on_disk.beats[:2])

    def test_refresh_unknown_episode_404(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        client, series_id, _ = api_workspace
        resp = client.post(
            f"/api/episodes/{series_id}_ep_999/memory/refresh",
            json={"use_llm": False},
        )
        assert resp.status_code == 404

    def test_memory_audit_endpoint_readthrough_and_compute(
        self, api_workspace: tuple[TestClient, str, Path]
    ) -> None:
        client, series_id, series_dir = api_workspace
        episode_id, script_dir = self._seed_script(series_dir, series_id)

        # 先 refresh 落盘体检报告。
        client.post(
            f"/api/episodes/{episode_id}/memory/refresh",
            json={"use_llm": False, "apply_to_bible": False},
        )
        resp = client.get(f"/api/episodes/{episode_id}/memory-audit")
        assert resp.status_code == 200
        assert resp.json()["episode_no"] == 1

        # 删掉报告后接口即时计算，仍然可用。
        (script_dir / "memory_audit.json").unlink()
        resp = client.get(f"/api/episodes/{episode_id}/memory-audit")
        assert resp.status_code == 200
        assert "passed" in resp.json()

        # 没有剧本的话次 → 404。
        resp = client.get(f"/api/episodes/{series_id}_ep_002/memory-audit")
        assert resp.status_code == 404
