"""PATCH v4.58：Stage 3 识图外貌一票否决 + 性别/出场核查护栏 + 格级纠偏。

全部离线（不触网、不调 LLM），覆盖三条链路：

1. **S3 去剧情状态注入**——``format_character_block(include_status=False)``
   不再把「正在某地调查某事件」喂给识图模型，且真实发给 VLM 的请求体里
   不含 ``current_status`` 文本；
2. **确定性后置核查与安全降级**——``audit_and_guard_vision_panels``
   的性别互斥 / 单格唯一可见人物 / 发长冲突 / 未出场说话人四类判定，
   以及「男女同框不误杀」「闪回格不误杀」「画外音只软告警」三条红线；
3. **Web API 扩展契约**——``PATCH /panels/{panel_id}`` 可改摘要与对白、
   ``POST /vision/replace-speaker`` 可按幕批量替换错认名并清空告警。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from core.schemas import CharacterProfile, DialogueBubble, PanelVisionInfo
from stages.s3_vision import audit_and_guard_vision_panels, format_character_block
from stages.s4_scriptwriter import format_panel_list


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _profile(
    name: str,
    *,
    gender: str = "unknown",
    traits: str = "",
    aliases: list[str] | None = None,
    status: str = "",
) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=aliases or [],
        visual_traits=traits,
        current_status=status,
        first_seen_ep=1,
        last_seen_ep=1,
        gender=gender,
    )


def _panel(
    panel_id: str,
    *,
    summary: str = "",
    dialogues: list[dict[str, Any]] | None = None,
    timeline_type: str = "present",
    is_transition_blank: bool = False,
) -> PanelVisionInfo:
    return PanelVisionInfo(
        panel_id=panel_id,
        scene_summary=summary,
        dialogues=[DialogueBubble.model_validate(d) for d in (dialogues or [])],
        sfx_list=[],
        focus_region=(0.0, 0.0, 1.0, 1.0),
        is_transition_blank=is_transition_blank,
        timeline_type=timeline_type,
    )


# ---------------------------------------------------------------------------
# 1. S3 去剧情状态注入
# ---------------------------------------------------------------------------


class TestModuleAS3StatusStripped:
    def test_include_status_false_drops_current_status(self) -> None:
        chars = [
            _profile(
                "角色甲",
                gender="female",
                traits="浅灰长发，红色连帽卫衣",
                aliases=["小甲"],
                status="正在侦探社调查某人",
            )
        ]
        text = format_character_block(chars, include_status=False)
        assert "正在侦探社调查某人" not in text
        assert "当前状态" not in text
        # 性别硬标签、别名与固有外貌必须保留。
        assert "[女]" in text
        assert "小甲" in text
        assert "浅灰长发" in text

    def test_include_status_true_keeps_legacy_behaviour(self) -> None:
        chars = [
            _profile(
                "角色甲",
                gender="male",
                traits="黑发",
                status="正在侦探社调查某人",
            )
        ]
        text = format_character_block(chars)
        assert "正在侦探社调查某人" in text
        assert "当前状态" in text
        assert "[男]" in text

    def test_blank_traits_gets_anti_guess_placeholder(self) -> None:
        chars = [_profile("角色乙", gender="male", traits="")]
        text = format_character_block(chars, include_status=False)
        assert "严禁仅凭剧情或场景硬猜该角色" in text

    def test_default_signature_is_backward_compatible(self) -> None:
        """老调用方（s3b_scenes）不传 include_status 时行为不变。"""
        chars = [_profile("角色丙", gender="unknown", traits="短发", status="在门口")]
        text = format_character_block(chars)
        assert "在门口" in text
        assert "[性别未知]" in text


# ---------------------------------------------------------------------------
# 2. 确定性后置核查与安全降级
# ---------------------------------------------------------------------------


class TestModuleAClauseGenderConflict:
    def test_male_visual_cue_on_female_character_downgrades(self) -> None:
        chars = [_profile("角色甲", gender="female", traits="浅灰长发，红色卫衣")]
        panels = [
            _panel(
                "p_001",
                summary="电脑前的短发男子角色甲惊呼。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "你怎么会在这。", "emotion": "shocked"},
                    {
                        "speaker_guess": "角色甲(内心独白)",
                        "text": "这里不对劲。",
                        "emotion": "tense",
                    },
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        panel = result[0]
        speakers = [d.speaker_guess for d in panel.dialogues]
        assert speakers == ["未知角色", "未知角色(内心独白)"]
        assert any("异性视觉特征" in w for w in panel.vision_warnings)
        assert any("安全降级" in w for w in panel.vision_warnings)

    def test_scene_summary_is_not_rewritten(self) -> None:
        """降级只动说话人，不正则篡改画面描述原文。"""
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_001",
                summary="电脑前的短发男子角色甲惊呼。",
                dialogues=[{"speaker_guess": "角色甲", "text": "你怎么会在这。", "emotion": "shocked"}],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert "短发男子角色甲" in result[0].scene_summary

    def test_alias_with_opposite_visual_cue_also_downgrades(self) -> None:
        """Patch v4.58 修复：摘要里写的是**别名**时同样要能检出。

        只比对主名的话，「电脑前的短发男子小彗惊呼」里的别名「小彗」
        会被漏掉，错名继续流进 Stage 4 剧本。
        """
        chars = [
            _profile(
                "角色甲",
                gender="female",
                traits="浅灰长发",
                aliases=["小彗"],
            )
        ]
        panels = [
            _panel(
                "p_003",
                summary="电脑前的短发男子小彗惊呼。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "你怎么会在这。", "emotion": "shocked"},
                    {
                        "speaker_guess": "角色甲(内心独白)",
                        "text": "这里不对劲。",
                        "emotion": "tense",
                    },
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        panel = result[0]
        assert [d.speaker_guess for d in panel.dialogues] == [
            "未知角色",
            "未知角色(内心独白)",
        ]
        assert any("异性视觉特征" in w for w in panel.vision_warnings)
        assert any("安全降级" in w for w in panel.vision_warnings)
        # 画面描述原文仍不改写。
        assert "短发男子小彗" in panel.scene_summary


class TestModuleASingleVisibleGender:
    def test_only_male_visible_but_female_speaker_downgrades(self) -> None:
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_002",
                summary="一名黑衣男子在操作电脑。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "文件在哪。", "emotion": "calm"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "未知角色"
        assert any("本格可见人物均为男性" in w for w in result[0].vision_warnings)

    def test_mixed_gender_frame_is_not_downgraded(self) -> None:
        """同框男女不误杀。"""
        chars = [
            _profile("角色甲", gender="female", traits="浅灰长发"),
            _profile("角色乙", gender="male", traits="黑发"),
        ]
        panels = [
            _panel(
                "p_003",
                summary="角色甲与一名黑衣男子并肩站在屏幕前。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "就是他。", "emotion": "tense"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "角色甲"
        assert result[0].vision_warnings == []


class TestModuleAHairConflict:
    def test_long_hair_archive_vs_short_hair_text_conflicts(self) -> None:
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_004",
                summary="角色甲今天换了短发造型。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "窗外有车。", "emotion": "calm"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "未知角色"
        assert any("发型" in w for w in result[0].vision_warnings)

    def test_flashback_panel_skips_hair_check(self) -> None:
        """闪回格不因发长误杀（回忆里的发型本就可能不同）。"""
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_005",
                summary="角色甲今天换了短发造型。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "窗外有车。", "emotion": "calm"}
                ],
                timeline_type="flashback",
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "角色甲"
        assert not any("发型" in w for w in result[0].vision_warnings)

    def test_hairstyle_change_marker_skips_hair_check(self) -> None:
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_006",
                summary="角色甲剪发后换上了短发造型。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "换个样子。", "emotion": "calm"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert not any("发型" in w for w in result[0].vision_warnings)


class TestModuleAAbsentSpeaker:
    def test_absent_speaker_only_soft_warning(self) -> None:
        """未出场说话人只软告警，不夺走原名（可能是合法画外音）。"""
        chars = [_profile("角色甲", gender="male", traits="黑发")]
        panels = [
            _panel(
                "p_007",
                summary="空荡的走廊里只有灯光。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "你终于来了。", "emotion": "calm"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "角色甲"
        assert any("未在本格及前后相邻格" in w for w in result[0].vision_warnings)

    def test_speaker_present_in_neighbour_panel_is_fine(self) -> None:
        chars = [_profile("角色甲", gender="male", traits="黑发")]
        panels = [
            _panel(
                "p_008",
                summary="角色甲站在门口。",
                dialogues=[{"speaker_guess": "角色甲", "text": "走吧。", "emotion": "calm"}],
            ),
            _panel(
                "p_009",
                summary="空荡的走廊。",
                dialogues=[{"speaker_guess": "角色甲", "text": "你终于来了。", "emotion": "calm"}],
            ),
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert not any("未在本格及前后相邻格" in w for w in result[1].vision_warnings)

    def test_remote_speech_marker_skips_gender_check(self) -> None:
        """画外音不在画面里，判性别必然误杀。"""
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_010",
                summary="空荡的走廊里响起电话里的声音。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "你终于来了。", "emotion": "calm"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "角色甲"
        assert not any("本格可见人物均为" in w for w in result[0].vision_warnings)


class TestModuleAAuditRobustness:
    def test_empty_inputs_are_noop(self) -> None:
        assert audit_and_guard_vision_panels([], []) == []
        panels = [_panel("p_011", summary="空。")]
        result = audit_and_guard_vision_panels(panels, [])
        assert result[0].vision_warnings == []

    def test_auto_downgrade_false_only_warns(self) -> None:
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_012",
                summary="电脑前的短发男子角色甲惊呼。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "你怎么会在这。", "emotion": "shocked"}
                ],
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars, auto_downgrade=False)
        assert result[0].dialogues[0].speaker_guess == "角色甲"
        assert any("异性视觉特征" in w for w in result[0].vision_warnings)

    def test_transition_blank_panel_is_skipped(self) -> None:
        chars = [_profile("角色甲", gender="female", traits="浅灰长发")]
        panels = [
            _panel(
                "p_013",
                summary="电脑前的短发男子角色甲惊呼。",
                dialogues=[
                    {"speaker_guess": "角色甲", "text": "你怎么会在这。", "emotion": "shocked"}
                ],
                is_transition_blank=True,
            )
        ]
        result = audit_and_guard_vision_panels(panels, chars)
        assert result[0].dialogues[0].speaker_guess == "角色甲"
        assert result[0].vision_warnings == []


class TestModuleAS4PanelListRendering:
    def test_warnings_rendered_as_marker(self) -> None:
        panel = _panel(
            "p_014",
            summary="电脑前的短发男子角色甲惊呼。",
            dialogues=[{"speaker_guess": "角色甲", "text": "你怎么会在这。", "emotion": "shocked"}],
        )
        panel.vision_warnings = ["画面描述「短发男子角色甲」含异性视觉特征"]
        text = format_panel_list([panel])
        assert "[⚠️识图存疑：" in text
        assert "含异性视觉特征" in text

    def test_old_panel_without_warnings_is_unchanged(self) -> None:
        """旧 vision.json 没有 vision_warnings 字段时行为与之前完全一致。"""
        panel = PanelVisionInfo(
            panel_id="p_015",
            scene_summary="一名女子站在窗边。",
            dialogues=[{"speaker_guess": "角色甲", "text": "窗外有车。", "emotion": "calm"}],
        )
        text = format_panel_list([panel])
        assert "识图存疑" not in text


# ---------------------------------------------------------------------------
# 3. Web API 扩展契约
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_workspace(tmp_path: Path) -> Path:
    return tmp_path / "ws"


@pytest.fixture()
def api_client(api_workspace: Path):
    from fastapi.testclient import TestClient

    from core.config import AppConfig, WorkspaceConfig
    from web.server import create_app

    config = AppConfig(workspace=WorkspaceConfig(root=api_workspace))
    with TestClient(create_app(config)) as client:
        yield client


def _register_series(client, workspace: Path) -> str:
    """注册一个只含一话的本���目录，返回 series_id。"""
    from PIL import Image, ImageDraw

    source = workspace / "src"
    folder = source / "ep_001"
    folder.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (400, 600), (40, 60, 90))
    draw = ImageDraw.Draw(image)
    draw.rectangle([30, 40, 330, 520], fill=(200, 180, 160))
    image.save(folder / "001.png")
    response = client.post("/api/series", json={"url": str(source)})
    assert response.status_code == 200, response.text
    return str(response.json()["series_id"])


def _write_vision(workspace: Path, series_id: str, episode_no: int = 1) -> Path:
    """铺出带识图告警的 Stage 3 视觉结果（两格同框 + 一格独白）。"""
    from PIL import Image, ImageDraw

    episode_dir = workspace / series_id / "episodes" / f"ep_{episode_no:03d}"
    panels_dir = episode_dir / "02_panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    for index in (1, 2):
        image = Image.new("RGB", (360, 640), (10, 20, 30))
        ImageDraw.Draw(image).rectangle([20, 30, 340, 600], fill=(120, 140, 160))
        image.save(panels_dir / f"panel_{index:03d}.png")
    vision_dir = episode_dir / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    vision_path = vision_dir / "vision.json"
    vision_path.write_text(
        json.dumps(
            {
                "panels": [
                    {
                        "panel_id": "panel_001",
                        "scene_summary": "电脑前的短发男子恩彗站在屏幕前。",
                        "dialogues": [
                            {
                                "speaker_guess": "恩彗",
                                "text": "你怎么会在这里。",
                                "emotion": "shocked",
                            },
                            {
                                "speaker_guess": "恩彗(内心独白)",
                                "text": "我该怎么办。",
                                "emotion": "tense",
                            },
                        ],
                        "sfx_list": [],
                        "focus_region": [0.0, 0.0, 1.0, 1.0],
                        "is_transition_blank": False,
                        "timeline_type": "present",
                        "vision_warnings": ["画面描述「短发男子恩彗」含异性视觉特征"],
                    },
                    {
                        "panel_id": "panel_002",
                        "scene_summary": "恩彗走进长廊。",
                        "dialogues": [
                            {
                                "speaker_guess": "恩彗",
                                "text": "这里到底是哪。",
                                "emotion": "tense",
                            }
                        ],
                        "sfx_list": [],
                        "focus_region": [0.0, 0.0, 1.0, 1.0],
                        "is_transition_blank": False,
                        "timeline_type": "present",
                        "vision_warnings": ["说话人「恩彗」未在本格及前后相邻格画面描述中出现"],
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return vision_path


# ---------------------------------------------------------------------------
# 2.5 真正发给 VLM 的请求体里不能有剧情状态
# ---------------------------------------------------------------------------


class _RecordingVisionLLM:
    """记录提示词并返回合规结果的假视觉客户端（离线）。"""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def chat(self, messages, **kwargs: Any):  # noqa: ANN003 - 鸭子类型
        from providers.llm_base import ChatResponse

        text = "\n".join(
            part.text for part in messages[0].content if part.type == "text"
        )
        self.prompts.append(text)
        single = re.search(r"面板编号是 `(p_\d{3})`", text)
        if single:
            panel_ids = [single.group(1)]
        else:
            match = re.search(r"待抽面板：([^\n]+)", text)
            panel_ids = [
                item for item in re.split(r"[,，、]\s*", match.group(1)) if item
            ]
        panels = [
            {
                "panel_id": panel_id,
                "scene_summary": f"{panel_id}：雨夜街头，少女握紧拳头抬头。",
                "dialogues": [
                    {"speaker_guess": "角色甲", "text": "你终于来了", "emotion": "tense"}
                ],
                "sfx_list": [],
                "is_transition_blank": False,
            }
            for panel_id in panel_ids
        ]
        return ChatResponse(
            content=json.dumps({"panels": panels}, ensure_ascii=False), model="fake"
        )


def _vision_panels_dir(tmp_path: Path, panel_ids: list[str]) -> Path:
    from PIL import Image

    panels_dir = tmp_path / "workspace" / "wt_v458" / "episodes" / "ep_001" / "02_panels"
    panels_dir.mkdir(parents=True)
    for index, panel_id in enumerate(panel_ids):
        Image.new("RGB", (1200, 900), (30 + index * 7, 60, 90)).save(
            panels_dir / f"{panel_id}.png"
        )
    return panels_dir


class TestModuleARequestBodyHasNoStoryState:
    @pytest.mark.anyio
    async def test_single_panel_request_has_no_current_status(self, tmp_path: Path) -> None:
        from stages import s3_vision

        panels_dir = _vision_panels_dir(tmp_path, ["p_001"])
        client = _RecordingVisionLLM()
        await s3_vision.extract_episode_vision(
            client,
            panels_dir=panels_dir,
            model="qwen3-vl-plus",
            characters=[
                _profile(
                    "角色甲",
                    gender="female",
                    traits="浅灰长发",
                    aliases=["小甲"],
                    status="正在侦探社调查某人",
                )
            ],
            series_title="测试漫画",
            episode_no=1,
        )
        assert client.prompts
        prompt = client.prompts[0]
        # 剧情状态不进请求体（它会诱发模型按剧情关系猜熟人）。
        assert "正在侦探社调查某人" not in prompt
        assert "当前状态" not in prompt
        # 性别硬标签与固有外貌仍在。
        assert "角色甲" in prompt
        assert "[女]" in prompt
        assert "浅灰长发" in prompt
        # 新版「外貌一票否决」规则已进提示词。
        assert "一票否决" in prompt

    @pytest.mark.anyio
    async def test_batch_request_has_no_current_status(self, tmp_path: Path) -> None:
        from stages import s3_vision

        panels_dir = _vision_panels_dir(tmp_path, ["p_001", "p_002"])
        client = _RecordingVisionLLM()
        await s3_vision.extract_episode_vision(
            client,
            panels_dir=panels_dir,
            model="qwen3.7-plus",
            characters=[
                _profile(
                    "角色甲",
                    gender="female",
                    traits="浅灰长发",
                    status="正在侦探社调查某人",
                )
            ],
            series_title="测试漫画",
            episode_no=1,
        )
        assert client.prompts
        prompt = client.prompts[0]
        assert "正在侦探社调查某人" not in prompt
        assert "当前状态" not in prompt
        assert "[女]" in prompt
        assert "一票否决" in prompt


class TestModuleAWebApiContract:
    def test_patch_panel_updates_summary_and_dialogues(self, api_client, api_workspace: Path) -> None:
        series_id = _register_series(api_client, api_workspace)
        vision_path = _write_vision(api_workspace, series_id)
        episode_id = f"{series_id}_ep_001"

        response = api_client.patch(
            f"/api/episodes/{episode_id}/panels/panel_001",
            json={
                "scene_summary": "电脑前的短发男子道振站在屏幕前。",
                "dialogues": [
                    {"speaker_guess": "道振", "text": "你怎么会在这里。", "emotion": "tense"}
                ],
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["panel_id"] == "panel_001"
        assert payload["scene_summary"] == "电脑前的短发男子道振站在屏幕前。"
        assert payload["dialogues"][0]["speaker_guess"] == "道振"
        # 人工刚校对过 → 识图存疑告警清空。
        assert payload["vision_warnings"] == []

        on_disk = json.loads(vision_path.read_text("utf-8"))
        assert on_disk["panels"][0]["scene_summary"] == "电脑前的短发男子道振站在屏幕前。"
        assert on_disk["panels"][0]["vision_warnings"] == []
        # 未被编辑的格子告警保留。
        assert on_disk["panels"][1]["vision_warnings"]

    def test_patch_panel_blank_flag_behavior_unchanged(self, api_client, api_workspace: Path) -> None:
        series_id = _register_series(api_client, api_workspace)
        _write_vision(api_workspace, series_id)
        episode_id = f"{series_id}_ep_001"

        response = api_client.patch(
            f"/api/episodes/{episode_id}/panels/panel_001",
            json={"is_transition_blank": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["is_transition_blank"] is True

    def test_replace_speaker_scoped_to_panel_ids(self, api_client, api_workspace: Path) -> None:
        series_id = _register_series(api_client, api_workspace)
        vision_path = _write_vision(api_workspace, series_id)
        episode_id = f"{series_id}_ep_001"

        response = api_client.post(
            f"/api/episodes/{episode_id}/vision/replace-speaker",
            json={
                "from_name": "恩彗",
                "to_name": "道振",
                "panel_ids": ["panel_001"],
                "replace_in_summary": True,
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["replaced_dialogues"] == 2
        assert payload["replaced_summaries"] == 1
        assert [item["panel_id"] for item in payload["updated_panels"]] == ["panel_001"]

        on_disk = json.loads(vision_path.read_text("utf-8"))
        first = on_disk["panels"][0]
        assert first["dialogues"][0]["speaker_guess"] == "道振"
        # 独白后缀随主名一起替换。
        assert first["dialogues"][1]["speaker_guess"] == "道振(内心独白)"
        assert first["scene_summary"] == "电脑前的短发男子道振站在屏幕前。"
        assert first["vision_warnings"] == []
        # 本幕之外的格子不受影响。
        assert on_disk["panels"][1]["dialogues"][0]["speaker_guess"] == "恩彗"
        assert on_disk["panels"][1]["vision_warnings"]

    def test_replace_speaker_rejects_same_name(self, api_client, api_workspace: Path) -> None:
        series_id = _register_series(api_client, api_workspace)
        _write_vision(api_workspace, series_id)
        episode_id = f"{series_id}_ep_001"

        response = api_client.post(
            f"/api/episodes/{episode_id}/vision/replace-speaker",
            json={"from_name": "恩彗", "to_name": "恩彗"},
        )
        assert response.status_code == 400

    def test_storyboard_and_series_expose_warnings(self, api_client, api_workspace: Path) -> None:
        series_id = _register_series(api_client, api_workspace)
        _write_vision(api_workspace, series_id)
        episode_id = f"{series_id}_ep_001"

        storyboard = api_client.get(f"/api/episodes/{episode_id}/storyboard").json()
        index = storyboard["panels_index"]
        assert index["panel_001"]["vision_warnings"]
        assert index["panel_001"]["scene_summary"] == "电脑前的短发男子恩彗站在屏幕前。"

        detail = api_client.get(f"/api/series/{series_id}").json()
        panels = detail["episodes"][0]["panels"]
        assert panels[0]["vision_warnings"]
        assert panels[0]["timeline_type"] == "present"
