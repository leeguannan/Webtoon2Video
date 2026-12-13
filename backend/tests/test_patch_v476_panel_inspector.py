"""Patch v4.76：镜头编排「逐格检视器」的契约与回归锁。

用户的核心场景是**逐格核对译文**：漫画可能不是中文，必须把「画面 / 画面描述 /
谁在说话 / 每句原文与译文」摆在同一个大屏里一格一格过。旧页面只有小卡片 +
两行摘要，做不了这件事；而更大的障碍是——**流水线根本不保留原文**：
``vision_extract*.md`` 的【硬约束零】要求外语原话直接意译为中文，且规定
``scene_summary / dialogues[].text / speaker_guess / sfx_list`` 四个字段
「零外文残留」，``DialogueBubble`` 里也没有任何地方能放原文。

本补丁因此新增 ``DialoguesBubble.original_text``（Patch v4.76）：

* 它是**全链路唯一允许残留外文**的字段，逐字照录、不翻译、不做繁简转换；
* **下游一律不读它**：Stage 4 只读 ``text``，字幕与配音仍走 ``text``，
  双文本分离（``narration_text`` / ``tts_text``）原则不变；
* 它是「漏译告警」的**白名单例外**——否则每一格都会因为韩文原句误报，
  把真正的漏译淹没掉。

同时锁定逐格检视器的数据面：

* ``GET /storyboard`` 的 ``panels_index`` 补齐尺寸/音效/时空/非剧情类型/核对状态，
  并且 ``vision.json`` **只解析一次**（旧实现扫两遍）；
* 核对进度落在 ``{episode}/panel_review_marks.json``（话次根目录），
  与 ``03_vision/`` 解耦，重跑识图不会把人几天的工作痕迹清空；
* 人工改摘要/说话人时，``original_text`` 必须原样带回，不能被保存动作抹掉。

全部离线：不触网、不依赖 ffmpeg。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core import review_marks
from core.normalize import normalize_panel_payload
from core.schemas import DialogueBubble, PanelVisionInfo
from core.config import AppConfig, WorkspaceConfig
from stages import s0_catalog, s3_vision
from web.job_runner import JobRunner
from web.server import create_app

SERIES_ID = "wt_v476"
EPISODE_SUFFIX = "ep_001"
PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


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


def _write_panels(
    series_dir: Path, sizes: list[tuple[int, int]]
) -> Path:
    """写出 ``02_panels/p_XXX.png`` 与 ``panels.json``（尺寸决定长宽比）。"""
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
    return panels_dir


def _write_vision(series_dir: Path, panels: list[dict]) -> Path:
    vision_dir = _episode_dir(series_dir) / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "episode_id": f"{series_dir.name}_{EPISODE_SUFFIX}",
        "model": "qwen-vl",
        "panels": panels,
    }
    path = vision_dir / "vision.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _vision_panel(panel_id: str, **overrides) -> dict:
    panel = {
        "panel_id": panel_id,
        "scene_summary": f"{panel_id} 的画面描述",
        "dialogues": [
            {
                "speaker_guess": "李泰琳",
                "text": "救命……",
                "original_text": "살려줘…",
                "emotion": "shocked",
            }
        ],
        "sfx_list": ["咚"],
        "is_transition_blank": False,
    }
    panel.update(overrides)
    return panel


def _write_storyboard(series_dir: Path, panel_ids: list[str]) -> Path:
    script_dir = _episode_dir(series_dir) / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "episode_id": f"{series_dir.name}_{EPISODE_SUFFIX}",
        "source": "auto",
        "scenes": [
            {
                "scene_id": "sc_001",
                "scene_index": 1,
                "title": "教室",
                "panel_ids": panel_ids,
                "enabled": True,
                "must_cover": True,
            }
        ],
    }
    path = script_dir / "storyboard.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _api(config: AppConfig) -> TestClient:
    runner = JobRunner(config, tts_factory=lambda: None)
    return TestClient(create_app(config, runner=runner))


def _build_episode(root: Path, sizes=None) -> tuple[str, Path, Path]:
    series_id, series_dir, _ = _register(root)
    sizes = sizes or [(690, 900), (690, 1400), (690, 700)]
    _write_panels(series_dir, sizes)
    panel_ids = [f"p_{index:03d}" for index in range(1, len(sizes) + 1)]
    _write_vision(series_dir, [_vision_panel(pid) for pid in panel_ids])
    _write_storyboard(series_dir, panel_ids)
    return series_id, series_dir, _episode_dir(series_dir)


# ---------------------------------------------------------------------------
# A. 契约：原文槽位
# ---------------------------------------------------------------------------
def test_dialogue_bubble_original_text_defaults_empty() -> None:
    """旧 vision.json 没有该键时必须按空串处理（向后兼容）。"""
    bubble = DialogueBubble(speaker_guess="旁白", text="天黑了")
    assert bubble.original_text == ""


def test_normalize_keeps_original_text_verbatim() -> None:
    """原文逐字照录：不翻译、不繁简转换、只去首尾空白。"""
    normalized = normalize_panel_payload(
        {
            "panel_id": "p_001",
            "scene_summary": "少女在呼喊",
            "dialogues": [
                {
                    "speaker_guess": "少女",
                    "text": "救我……",
                    "original_text": "  救我……（這裡有鬼） ",
                    "emotion": "shocked",
                }
            ],
        },
        panel_id="p_001",
    )
    assert normalized["dialogues"][0]["original_text"] == "救我……（這裡有鬼）"


def test_normalize_accepts_source_text_alias() -> None:
    """模型偶尔写成 source_text，按同一口径收下。"""
    normalized = normalize_panel_payload(
        {
            "panel_id": "p_001",
            "scene_summary": "画面",
            "dialogues": [
                {"speaker_guess": "男子", "text": "别过来", "source_text": "오지 마"}
            ],
        },
        panel_id="p_001",
    )
    assert normalized["dialogues"][0]["original_text"] == "오지 마"


def test_panel_info_from_payload_round_trips_original_text() -> None:
    """S3 的规整链路（含 pydantic 校验）不能把原文丢掉。"""
    panel = s3_vision._panel_info_from_payload(
        _vision_panel("p_001"), panel_id="p_001"
    )
    assert isinstance(panel, PanelVisionInfo)
    assert panel.dialogues[0].original_text == "살려줘…"


def test_merge_tile_payloads_keeps_original_text() -> None:
    """超长格切片合并时原文必须跟着走，且不被切片的文本覆盖。"""
    image = Image.new("RGB", (200, 200), (0, 0, 0))
    tiles = [
        (
            s3_vision.PanelTile(
                image=image, top=0, bottom=100, total_height=200, index=0, count=2
            ),
            {
                "panel_id": "p_001",
                "scene_summary": "第一段",
                "dialogues": [
                    {
                        "speaker_guess": "男子",
                        "text": "别过来",
                        "original_text": "오지 마",
                    }
                ],
            },
        ),
        (
            s3_vision.PanelTile(
                image=image, top=100, bottom=200, total_height=200, index=1, count=2
            ),
            {
                "panel_id": "p_001",
                "scene_summary": "第二段",
                "dialogues": [
                    {
                        "speaker_guess": "少女",
                        "text": "救命",
                        "original_text": "살려줘",
                    }
                ],
            },
        ),
    ]
    merged = s3_vision._merge_tile_payloads("p_001", tiles)
    originals = [item["original_text"] for item in merged["dialogues"]]
    assert originals == ["오지 마", "살려줘"]


# ---------------------------------------------------------------------------
# B. 「零外文残留」白名单：原文不算漏译
# ---------------------------------------------------------------------------
def test_hangul_guard_ignores_original_text() -> None:
    """原文留着韩文是**正确**的，绝不能报成漏译。"""
    panel = PanelVisionInfo(
        panel_id="p_009",
        scene_summary="少女在呼喊",
        dialogues=[
            DialogueBubble(
                speaker_guess="李泰琳", text="救命……", original_text="살려줘…"
            )
        ],
    )
    assert s3_vision.panel_untranslated_hangul_fields(panel) == []


def test_hangul_guard_still_catches_untranslated_text() -> None:
    """白名单只豁免原文本身；译文里残留韩文仍然要告警。"""
    panel = PanelVisionInfo(
        panel_id="p_010",
        scene_summary="少女在呼喊",
        dialogues=[
            DialogueBubble(
                speaker_guess="李泰琳", text="살려줘…", original_text="살려줘…"
            )
        ],
    )
    assert s3_vision.panel_untranslated_hangul_fields(panel) == ["dialogues[0].text"]


# ---------------------------------------------------------------------------
# C. Prompt：两个文件都要求输出原文
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", ["vision_extract.md", "vision_extract_batch.md"])
def test_vision_prompts_require_original_text(filename: str) -> None:
    text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
    assert "original_text" in text
    # 原文条款必须点明"唯一允许外文"，否则模型仍会把外文清干净。
    assert "唯一允许" in text
    assert "逐字照录" in text
    # 既有「零外文残留」铁律不能被削弱。
    assert "零外文残留" in text
    assert "简体中文" in text
    # v4.69 的老断言：全角繁体「轉寫」不得出现在 prompt 里。
    assert "轉寫" not in text


# ---------------------------------------------------------------------------
# D. Storyboard payload：字段补齐 + 只解析一次 vision.json
# ---------------------------------------------------------------------------
def test_storyboard_payload_carries_inspector_fields(tmp_path) -> None:
    series_id, _series_dir, episode_dir = _build_episode(
        tmp_path, [(690, 300), (690, 2000)]
    )
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.get(f"/api/episodes/{episode_id}/storyboard")
    assert response.status_code == 200
    index = response.json()["panels_index"]

    tall = index["p_002"]
    assert tall["width"] == 690
    assert tall["height"] == 2000
    assert tall["is_tall_panel"] is True
    assert tall["sfx_list"] == ["咚"]
    assert tall["timeline_type"] == "present"
    assert tall["non_story_type"] == "none"
    assert tall["has_vision"] is True
    assert tall["reviewed"] is False
    # 切片区间由 panels.json 决定，这里只锁「有下发且是两元组」。
    assert isinstance(tall["source_slice_range"], list)
    assert len(tall["source_slice_range"]) == 2
    # 原文必须随对白一起下发，否则弹窗无从核对。
    assert tall["dialogues"][0]["original_text"] == "살려줘…"
    assert tall["dialogues"][0]["text"] == "救命……"
    # 缩略图仍走 /api 缩略图端点（/workspace 静态目录不认 ?w=），并带 ?v= 击穿缓存。
    path_part, _, query = tall["image_url"].partition("?")
    assert path_part == f"/api/episodes/{episode_id}/panels/p_002.png"
    assert query.startswith("v=") and query[2:].isdigit()


def test_storyboard_payload_parses_vision_once(tmp_path, monkeypatch) -> None:
    """一次编排页加载只能读一遍 vision.json（旧实现扫两遍）。"""
    from web.workspace_views import WorkspaceView

    series_id, _series_dir, _episode_dir_path = _build_episode(tmp_path)
    real = WorkspaceView._vision_panels
    counter = {"n": 0}

    def counting(self, episode_dir):  # noqa: ANN001 - 测试替身
        counter["n"] += 1
        return real(self, episode_dir)

    monkeypatch.setattr(WorkspaceView, "_vision_panels", counting)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"
    assert client.get(f"/api/episodes/{episode_id}/storyboard").status_code == 200
    assert counter["n"] == 1


def test_storyboard_payload_marks_transition_and_text_card(tmp_path) -> None:
    """非剧情页信息要下发，弹窗据此解释「这一格为什么会被跳过」。"""
    series_id, series_dir, _ = _build_episode(tmp_path)
    _write_vision(
        series_dir,
        [
            _vision_panel(
                "p_001",
                is_transition_blank=True,
                non_story_type="copyright_notice",
            ),
            _vision_panel("p_002", is_pure_text_card=True),
            _vision_panel("p_003"),
        ],
    )
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"
    index = client.get(f"/api/episodes/{episode_id}/storyboard").json()["panels_index"]
    assert index["p_001"]["is_transition_blank"] is True
    assert index["p_001"]["non_story_type"] == "copyright_notice"
    assert index["p_002"]["is_pure_text_card"] is True


# ---------------------------------------------------------------------------
# E. 核对进度 sidecar
# ---------------------------------------------------------------------------
def test_review_marks_round_trip(tmp_path) -> None:
    episode_dir = tmp_path / "ep"
    episode_dir.mkdir()
    assert review_marks.load_review_marks(episode_dir) == {}

    result = review_marks.set_panel_reviewed(episode_dir, "p_007", True)
    assert result["reviewed"] is True
    assert result["reviewed_count"] == 1
    path = review_marks.review_marks_path(episode_dir)
    assert path.is_file()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["version"] == review_marks.REVIEW_MARKS_VERSION
    assert stored["panels"]["p_007"]["reviewed"] is True
    assert review_marks.reviewed_panel_ids(episode_dir) == {"p_007"}

    review_marks.set_panel_reviewed(episode_dir, "p_007", False)
    # 全部撤销后不留空壳文件。
    assert not path.is_file()
    assert review_marks.load_review_marks(episode_dir) == {}


def test_review_marks_degrade_on_corrupt_file(tmp_path) -> None:
    """进度文件损坏按「全部未核对」降级，绝不让人打不开镜头编排页。"""
    episode_dir = tmp_path / "ep"
    episode_dir.mkdir()
    path = review_marks.review_marks_path(episode_dir)
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    assert review_marks.load_review_marks(episode_dir) == {}


def test_review_marks_ignores_unreviewed_entries(tmp_path) -> None:
    episode_dir = tmp_path / "ep"
    episode_dir.mkdir()
    review_marks.review_marks_path(episode_dir).write_text(
        json.dumps(
            {
                "version": 1,
                "panels": {
                    "p_001": {"reviewed": True, "at": "2026-01-01T00:00:00+00:00"},
                    "p_002": {"reviewed": False},
                    "p_003": "垃圾数据",
                },
            }
        ),
        encoding="utf-8",
    )
    assert review_marks.load_review_marks(episode_dir) == {
        "p_001": {"reviewed": True, "at": "2026-01-01T00:00:00+00:00"}
    }


def test_review_marks_lives_at_episode_root(tmp_path) -> None:
    """必须落在话次根目录，不能在 03_vision/ 里（重跑识图会整目录清空）。"""
    episode_dir = tmp_path / "ep"
    episode_dir.mkdir()
    review_marks.set_panel_reviewed(episode_dir, "p_001", True)
    assert (episode_dir / review_marks.REVIEW_MARKS_FILENAME).is_file()
    assert not (episode_dir / "03_vision" / review_marks.REVIEW_MARKS_FILENAME).exists()


# ---------------------------------------------------------------------------
# F. 核对端点 + payload 回读
# ---------------------------------------------------------------------------
def test_review_endpoint_persists_and_flows_into_payload(tmp_path) -> None:
    series_id, _series_dir, episode_dir = _build_episode(tmp_path)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.patch(
        f"/api/episodes/{episode_id}/panels/p_002/review", json={"reviewed": True}
    )
    assert response.status_code == 200
    assert response.json() == {
        "panel_id": "p_002",
        "reviewed": True,
        "reviewed_count": 1,
    }
    index = client.get(f"/api/episodes/{episode_id}/storyboard").json()["panels_index"]
    assert index["p_002"]["reviewed"] is True
    assert index["p_001"]["reviewed"] is False

    undo = client.patch(
        f"/api/episodes/{episode_id}/panels/p_002/review", json={"reviewed": False}
    )
    assert undo.status_code == 200
    assert undo.json()["reviewed_count"] == 0
    index = client.get(f"/api/episodes/{episode_id}/storyboard").json()["panels_index"]
    assert index["p_002"]["reviewed"] is False


def test_review_endpoint_404_on_unknown_episode(tmp_path) -> None:
    _series_id, _series_dir, _episode_dir_path = _build_episode(tmp_path)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    response = client.patch(
        "/api/episodes/wt_nope_ep_001/panels/p_001/review", json={"reviewed": True}
    )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# G. 人工改摘要/说话人时原文不能被抹掉
# ---------------------------------------------------------------------------
def test_flag_panel_keeps_original_text(tmp_path) -> None:
    series_id, _series_dir, episode_dir = _build_episode(tmp_path)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001",
        json={
            "dialogues": [
                {
                    "speaker_guess": "李泰琳",
                    "text": "救救我……",
                    "original_text": "살려줘…",
                    "emotion": "shocked",
                }
            ]
        },
    )
    assert response.status_code == 200
    stored = json.loads(
        (episode_dir / "03_vision" / "vision.json").read_text(encoding="utf-8")
    )
    bubble = stored["panels"][0]["dialogues"][0]
    assert bubble["text"] == "救救我……"
    assert bubble["original_text"] == "살려줘…"


def test_flag_panel_without_original_text_stores_empty(tmp_path) -> None:
    """老前端不带原文时落空串，而不是 KeyError 或沿用脏值。"""
    series_id, _series_dir, episode_dir = _build_episode(tmp_path)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = _api(config)
    episode_id = f"{series_id}_{EPISODE_SUFFIX}"

    response = client.patch(
        f"/api/episodes/{episode_id}/panels/p_001",
        json={
            "dialogues": [
                {"speaker_guess": "李泰琳", "text": "救救我……", "emotion": "shocked"}
            ]
        },
    )
    assert response.status_code == 200
    stored = json.loads(
        (episode_dir / "03_vision" / "vision.json").read_text(encoding="utf-8")
    )
    assert stored["panels"][0]["dialogues"][0]["original_text"] == ""
