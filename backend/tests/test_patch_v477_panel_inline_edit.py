"""PATCH v4.77：逐格检视器内联编辑（画面描述 / 出镜人物 / 对白归属）。

用户要求：「检视器里要能改描述、角色和角色对应的对白，而且改描述时需要给我
便捷选择角色的功能，方便我把画面中的人物标记为某个已经确定的角色。」
标注写法按用户指定：**保留描述性称呼、在其后补括号真名**——
``金发西装男子（白昌宇）``。

这条标注不是纯装饰，实测有两个下游真的读它（见 PATCH_v4.77 文档「标注为什么有用」）：

* ``s4_scriptwriter.format_panel_list`` 把 ``scene_summary`` 原文喂给撰稿模型；
* ``s4_parts/s4_memory_sync`` 用 ``role_name in row["scene_summary"]`` 判定
  该角色是否在场，并决定一句外貌描述归给谁（防串人）。

本补丁因此新增：

1. **契约**：``PanelVisionInfo.characters``（人工标记的出镜人物，可选、默认空，
   视觉 Prompt **不产出**，旧话次不必重跑）。
2. **写入**：``PATCH /api/episodes/{id}/panels/{panel_id}`` 支持 ``characters``，
   与描述/对白同一次保存；写空列表 = 显式清空。
3. **读取**：``panels_index`` 下发 ``characters``（``_VisionPayload`` 少字段会
   静默变空，v4.76 踩过同样的坑）。
4. **下游**：Stage 4 撰稿 Prompt 给有标记的格打 ``[出镜：A、B]``；没有标记时
   片段与 v4.76 逐字一致。

全部离线：不触网、不依赖 ffmpeg。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.normalize import normalize_panel_payload
from core.schemas import PanelVisionInfo
from stages import s0_catalog
from stages.s4_scriptwriter import format_panel_list
from web.job_runner import JobRunner
from web.server import create_app
from web.schemas import _VisionPayload

EPISODE_SUFFIX = "ep_001"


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


def _write_panels(series_dir: Path, sizes: list[tuple[int, int]]) -> None:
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
    manifest = {"panel_count": len(items), "panels": items}
    (panels_dir / "panels.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _write_vision(series_dir: Path, panels: list[dict]) -> Path:
    vision_dir = _episode_dir(series_dir) / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    path = vision_dir / "vision.json"
    path.write_text(
        json.dumps({"model": "qwen-vl", "panels": panels}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def _write_storyboard(series_dir: Path, panel_ids: list[str]) -> None:
    script_dir = _episode_dir(series_dir) / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "episode_id": f"{series_dir.name}_{EPISODE_SUFFIX}",
        "source": "auto",
        "scenes": [
            {
                "scene_id": "sc_001",
                "scene_index": 1,
                "title": "警局大厅",
                "panel_ids": panel_ids,
                "enabled": True,
                "must_cover": True,
            }
        ],
    }
    (script_dir / "storyboard.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _vision_panel(panel_id: str, **overrides) -> dict:
    panel = {
        "panel_id": panel_id,
        "scene_summary": "警局大厅内，金发西装男子一边看手机一边走下台阶。",
        "dialogues": [
            {
                "speaker_guess": "未知角色",
                "text": "喂，您好。",
                "emotion": "calm",
                "original_text": "여보세요.",
            }
        ],
        "sfx_list": ["嗒"],
        "vision_warnings": ["画面描述与「白昌宇」档案外貌冲突"],
    }
    panel.update(overrides)
    return panel


@pytest.fixture()
def episode(tmp_path: Path):
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(690, 1001)])
    _write_vision(series_dir, [_vision_panel("p_001")])
    _write_storyboard(series_dir, ["p_001"])
    runner = JobRunner(config, tts_factory=lambda: None)
    client = TestClient(create_app(config, runner=runner))
    return client, f"{series_id}_{EPISODE_SUFFIX}", _episode_dir(series_dir)


def _panel(**overrides: object) -> PanelVisionInfo:
    payload = {
        "panel_id": "p_005",
        "scene_summary": "警局大厅内，金发西装男子（白昌宇）一边看手机一边走下台阶。",
        "dialogues": [
            {
                "speaker_guess": "白昌宇",
                "text": "喂，您好。",
                "original_text": "여보세요.",
            }
        ],
        "sfx_list": ["嗒"],
    }
    payload.update(overrides)
    return PanelVisionInfo.model_validate(payload)


# ---------------------------------------------------------------------------
# 1. 数据层
# ---------------------------------------------------------------------------


def test_characters_defaults_to_empty_for_old_vision_json() -> None:
    """旧 vision.json 没有 characters 键 → 空列表，不报错。"""
    panel = PanelVisionInfo.model_validate(
        {"panel_id": "p_001", "scene_summary": "雨夜街头"}
    )
    assert panel.characters == []


def test_normalize_panel_payload_reads_characters_aliases() -> None:
    """三个别名都能读到，去空去重保序。"""
    for key in ("characters", "characters_present", "visible_characters"):
        data = normalize_panel_payload(
            {
                "panel_id": "p_005",
                "scene_summary": "两人并肩站着",
                "dialogues": [],
                key: ["白昌宇", "李泰琳", "白昌宇", "  "],
            },
            panel_id="p_005",
        )
        assert data["characters"] == ["白昌宇", "李泰琳"], key


def test_normalize_characters_keeps_manual_order() -> None:
    """出镜人物是作品角色档案里的名字：不转简体、不排序。"""
    data = normalize_panel_payload(
        {
            "panel_id": "p_009",
            "scene_summary": "甲",
            "characters": ["李泰琳", "白昌宇"],
        },
        panel_id="p_009",
    )
    assert data["characters"] == ["李泰琳", "白昌宇"]


def test_normalize_characters_absent_is_empty_list() -> None:
    data = normalize_panel_payload({"scene_summary": "甲"}, panel_id="p_010")
    assert data["characters"] == []


# ---------------------------------------------------------------------------
# 2. 写入层
# ---------------------------------------------------------------------------


def test_patch_writes_characters_and_summary_together(episode) -> None:
    client, episode_id, episode_dir = episode
    resp = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001",
        json={
            "scene_summary": "警局大厅内，金发西装男子（白昌宇）一边看手机一边走下台阶。",
            "characters": ["白昌宇", "白昌宇", ""],
            "clear_warnings": True,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["characters"] == ["白昌宇"]
    assert "（白昌宇）" in body["scene_summary"]
    assert body["vision_warnings"] == []
    # 只改描述与人物时，对白与原文必须原样保留。
    assert body["dialogues"][0]["original_text"] == "여보세요."
    stored = json.loads(
        (episode_dir / "03_vision" / "vision.json").read_text(encoding="utf-8")
    )
    assert stored["panels"][0]["characters"] == ["白昌宇"]


def test_patch_characters_empty_list_clears(episode) -> None:
    client, episode_id, episode_dir = episode
    first = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001", json={"characters": ["白昌宇"]}
    )
    assert first.json()["characters"] == ["白昌宇"]
    second = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001", json={"characters": []}
    )
    assert second.status_code == 200
    assert second.json()["characters"] == []
    stored = json.loads(
        (episode_dir / "03_vision" / "vision.json").read_text(encoding="utf-8")
    )
    assert stored["panels"][0]["characters"] == []


def test_patch_dialogue_speaker_keeps_original_text_and_characters(episode) -> None:
    """把某句对白归给某角色时，原文与已标记人物都不能丢。"""
    client, episode_id, _ = episode
    client.patch(
        f"/api/episodes/{episode_id}/panels/p_001", json={"characters": ["白昌宇"]}
    )
    resp = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001",
        json={
            "dialogues": [
                {
                    "speaker_guess": "白昌宇",
                    "text": "喂，您好。",
                    "original_text": "여보세요.",
                }
            ]
        },
    )
    body = resp.json()
    assert body["dialogues"][0]["speaker_guess"] == "白昌宇"
    assert body["dialogues"][0]["original_text"] == "여보세요."
    assert body["characters"] == ["白昌宇"]


def test_patch_without_vision_rejects_character_edit(tmp_path: Path) -> None:
    """Stage 2 之后、S3 之前没有可写的对象：明确拒绝而不是静默丢弃。"""
    series_id, series_dir, config = _register(tmp_path)
    _write_panels(series_dir, [(690, 1001)])
    runner = JobRunner(config, tts_factory=lambda: None)
    client = TestClient(create_app(config, runner=runner))
    resp = client.patch(
        f"/api/episodes/{series_id}_{EPISODE_SUFFIX}/panels/p_001",
        json={"characters": ["白昌宇"]},
    )
    assert resp.status_code == 400
    assert "出镜人物" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# 3. 读取层
# ---------------------------------------------------------------------------


def test_vision_payload_exposes_characters() -> None:
    """``_VisionPayload`` 少字段 → panels_index 里的 characters 会静默变空。"""
    payload = _VisionPayload.model_validate(
        {"panel_id": "p_005", "scene_summary": "甲", "characters": ["白昌宇"]}
    )
    assert payload.characters == ["白昌宇"]


def test_storyboard_payload_includes_characters(episode) -> None:
    """真机路径：vision.json 里有人物 → storyboard 响应的 panels_index 带出来。"""
    client, episode_id, _ = episode
    client.patch(
        f"/api/episodes/{episode_id}/panels/p_001",
        json={"characters": ["白昌宇", "李泰琳"]},
    )
    resp = client.get(f"/api/episodes/{episode_id}/storyboard")
    assert resp.status_code == 200
    index = resp.json()["panels_index"]
    assert index["p_001"]["characters"] == ["白昌宇", "李泰琳"]


# ---------------------------------------------------------------------------
# 4. 下游：Stage 4 撰稿 Prompt
# ---------------------------------------------------------------------------


def test_stage4_prompt_tags_marked_characters() -> None:
    rendered = format_panel_list([_panel(characters=["白昌宇", "李泰琳"])])
    assert "[出镜：白昌宇、李泰琳]" in rendered
    # 标签在分镜 ID 后面、描述前面，旧断言依赖的「- p_005：」前缀不变。
    line = rendered.splitlines()[0]
    assert line.startswith("- p_005：")
    assert line.index("[出镜：") < line.index("警局大厅")


def test_stage4_prompt_unchanged_without_characters() -> None:
    """没有标记的旧话次：片段里不出现任何新标签，与 v4.76 逐字一致。"""
    rendered = format_panel_list([_panel()])
    assert "[出镜：" not in rendered
    assert rendered.startswith("- p_005：")
    assert "对白：白昌宇：喂，您好。" in rendered


def test_stage4_prompt_tags_skip_blank_names() -> None:
    rendered = format_panel_list([_panel(characters=["  ", "白昌宇"])])
    assert "[出镜：白昌宇]" in rendered
