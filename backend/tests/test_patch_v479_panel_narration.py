"""Patch v4.79：「本格旁白」——纯字卡也能人工加旁白并出镜。

## 用户场景

逐格核对时，一格是「寻人启事特写」这类**纯字卡**。按 v3.2 Patch 12 的契约，
纯字卡整格不进 Stage 4 的画面池（否则会被念成 PPT 朗读），于是：

* 模型不会为它写句子；
* 页面上只有识图字段（描述 / 出镜人物 / 对白），**没有旁白可改**；
* 用户要「这一格也讲」，却无处可写。

## 本补丁的四层

1. **sidecar** ``{episode}/panel_narration.json``：人工写一句 / 只标记「要讲」，
   重跑 Stage 3 不会被冲掉（与 ``panel_review_marks.json`` 同风格）；
2. **端点** ``PUT/DELETE /api/episodes/{id}/panels/{panel_id}/narration``，
   并把标注随 ``panels_index`` 下发；
3. **S4 注入** ``stages/s4_parts/s4_panel_narration``：定稿后确定性补一条 beat
   （``target_panel_ids=[该格]``，所以**这一格会出镜**）。人工写了文字就原样用；
   只标记没写就调一次小模型补一句，贴在该格序号对应的位置；
4. **前端**：检视器里多一块「本格旁白」，随「保存」一起落盘。

全部离线：假 LLM 客户端，不触网、不依赖 ffmpeg。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image

from core import panel_narration
from core.config import AppConfig, WorkspaceConfig
from core.schemas import (
    EpisodeStoryboard,
    NarrationScript,
    VisionWindowOutput,
)
from stages import s0_catalog
from stages.s4_parts.s4_panel_narration import (
    generate_marked_narrations,
    inject_marked_narrations,
    uncovered_marked_panels,
)
from stages.s4_scriptwriter import _inject_panel_narrations
from web.job_runner import JobRunner
from web.server import create_app

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
SERIES_ID = "wt_v479"
EPISODE_SUFFIX = "ep_001"


# ---------------------------------------------------------------------------
# 装置
# ---------------------------------------------------------------------------
def _vision(panel_ids: list[str], *, text_cards: set[str] | None = None) -> VisionWindowOutput:
    text_cards = text_cards or set()
    return VisionWindowOutput.model_validate(
        {
            "panels": [
                {
                    "panel_id": panel_id,
                    "scene_summary": f"{panel_id} 的画面描述",
                    "dialogues": [],
                    "is_pure_text_card": panel_id in text_cards,
                }
                for panel_id in panel_ids
            ]
        }
    )


def _storyboard(panel_ids: list[str]) -> EpisodeStoryboard:
    return EpisodeStoryboard.model_validate(
        {
            "episode_id": f"{SERIES_ID}_{EPISODE_SUFFIX}",
            "source": "auto",
            "scenes": [
                {
                    "scene_id": "sc_001",
                    "scene_index": 1,
                    "title": "街道",
                    "panel_ids": panel_ids,
                    "enabled": True,
                    "must_cover": True,
                }
            ],
        }
    )


def _script(beats: list[dict]) -> NarrationScript:
    return NarrationScript.model_validate(
        {
            "episode_id": f"{SERIES_ID}_{EPISODE_SUFFIX}",
            "hook_title": "寻人启事",
            "beats": beats,
            "episode_digest": {
                "episode_no": 1,
                "one_line_hook": "",
                "summary": "",
                "keywords": [],
                "characters_present": [],
            },
            "character_updates": [],
        }
    )


def _beat(beat_id: str, panel_ids: list[str], text: str = "他推开门走了进去。") -> dict:
    return {
        "beat_id": beat_id,
        "narration_text": text,
        "target_panel_ids": panel_ids,
        "speaker_role": "narrator",
    }


class _FakeLLM:
    """假客户端：按预设返回一条 narrations JSON。"""

    def __init__(self, payload: str | Exception) -> None:
        self.payload = payload
        self.calls = 0
        self.last_prompt = ""

    async def chat(self, messages, *, model, temperature=None, max_tokens=None, **kwargs):
        self.calls += 1
        self.last_prompt = str(getattr(messages[0], "content", ""))
        if isinstance(self.payload, Exception):
            raise self.payload
        return SimpleNamespace(
            content=self.payload,
            text=self.payload,
            model=model,
            finish_reason="stop",
        )


# ---------------------------------------------------------------------------
# A. sidecar
# ---------------------------------------------------------------------------
def test_sidecar_roundtrip_keeps_empty_text(tmp_path: Path) -> None:
    """空串是合法标注（只标记「要讲」），读回来必须还是空串而不是被丢掉。"""
    panel_narration.save_panel_narration(tmp_path, "p_013", "墙上贴着寻人启事。")
    panel_narration.save_panel_narration(tmp_path, "p_020", "  ")
    marks = panel_narration.load_panel_narration(tmp_path)
    assert marks == {"p_013": "墙上贴着寻人启事。", "p_020": ""}
    assert panel_narration.panel_narration_path(tmp_path) == (
        tmp_path / "panel_narration.json"
    )


def test_sidecar_clear_removes_file_when_empty(tmp_path: Path) -> None:
    panel_narration.save_panel_narration(tmp_path, "p_013", "一句话。")
    result = panel_narration.clear_panel_narration(tmp_path, "p_013")
    assert result["marked_count"] == 0
    assert not panel_narration.panel_narration_path(tmp_path).exists()
    assert panel_narration.load_panel_narration(tmp_path) == {}


def test_sidecar_tolerates_broken_file(tmp_path: Path) -> None:
    """坏文件按「没有标注」降级：一个坏 sidecar 不该让整话写不出剧本。"""
    path = panel_narration.panel_narration_path(tmp_path)
    path.write_text("{ 不是 JSON", encoding="utf-8")
    assert panel_narration.load_panel_narration(tmp_path) == {}


def test_sidecar_accepts_flat_string_map(tmp_path: Path) -> None:
    """兼容手写 / 外部产出的平铺写法。"""
    path = panel_narration.panel_narration_path(tmp_path)
    path.write_text(json.dumps({"p_013": "手写一句。"}, ensure_ascii=False), encoding="utf-8")
    assert panel_narration.load_panel_narration(tmp_path) == {"p_013": "手写一句。"}


# ---------------------------------------------------------------------------
# B. S4 注入
# ---------------------------------------------------------------------------
def test_inserts_beat_at_panel_order_with_scene() -> None:
    """没有覆盖这一格的 beat → 新建一条，插在该格序号对应的位置，并带上所属幕。"""
    script = _script(
        [
            _beat("b1", ["p_001"], "第一格讲完了。"),
            _beat("b2", ["p_005"], "第五格也讲完了。"),
        ]
    )
    rows = inject_marked_narrations(
        script,
        {"p_003": "墙上贴着一张寻人启事。"},
        panels=list(_vision(["p_001", "p_003", "p_005"]).panels),
        storyboard=_storyboard(["p_001", "p_003", "p_005"]),
    )
    assert rows == [
        {
            "panel_id": "p_003",
            "mode": "insert",
            "source": "manual",
            "text": "墙上贴着一张寻人启事。",
        }
    ]
    texts = [beat.narration_text for beat in script.beats]
    assert texts == ["第一格讲完了。", "墙上贴着一张寻人启事。", "第五格也讲完了。"]
    inserted = script.beats[1]
    assert inserted.target_panel_ids == ["p_003"]
    assert inserted.scene_id == "sc_001"
    assert inserted.tts_text is None
    # 与拆拍产物同口径重编号，落盘后 beat_id 与数组位置一致。
    assert [beat.beat_id for beat in script.beats] == ["b1", "b2", "b3"]


def test_replaces_sole_beat_instead_of_duplicating() -> None:
    """这条 beat 本来就只讲这一格 → 直接换正文，不能同一格被讲两遍。"""
    script = _script([_beat("b1", ["p_013"], "模型自己写的一句。")])
    script.beats[0].tts_text = "旧的送音文本"
    rows = inject_marked_narrations(
        script,
        {"p_013": "墙上贴着一张寻人启事。"},
        panels=list(_vision(["p_013"]).panels),
    )
    assert [row["mode"] for row in rows] == ["replace"]
    assert len(script.beats) == 1
    assert script.beats[0].narration_text == "墙上贴着一张寻人启事。"
    # 换了字幕文本，送音文本必须作废（S4B 重新生成），否则配音与字幕对不上。
    assert script.beats[0].tts_text is None


def test_inserts_when_existing_beat_covers_several_panels() -> None:
    """一条 beat 讲了一串画面时不能整句替换（会丢掉别的格），改成单独加一句。"""
    script = _script([_beat("b1", ["p_012", "p_013"], "两格连着讲完了。")])
    rows = inject_marked_narrations(
        script,
        {"p_013": "镜头推近那张寻人启事。"},
        panels=list(_vision(["p_012", "p_013"]).panels),
    )
    assert [row["mode"] for row in rows] == ["insert"]
    assert [beat.narration_text for beat in script.beats] == [
        "两格连着讲完了。",
        "镜头推近那张寻人启事。",
    ]


def test_inserts_when_several_beats_each_cover_only_that_panel() -> None:
    """一格被多条独占 beat 讲（真话次里一格一句台词一条）→ 只能插入，不能换掉第一条。

    真实数据 `wt_3924/ep_003` 的 `p_021` 就挂着 3 条独占 beat，早期实现取
    `next(...)` 直接换正文，会静默吞掉原有解说。
    """
    script = _script(
        [
            _beat("b1", ["p_020", "p_021"], "他接起电话。"),
            _beat("b2", ["p_021"], "“怎么突然打电话来？”"),
            _beat("b3", ["p_021"], "“他打电话前通常都会先知会一声啊？”"),
        ]
    )
    rows = inject_marked_narrations(
        script,
        {"p_021": "他推开门，屋里一个人也没有。"},
        panels=list(_vision(["p_020", "p_021"]).panels),
    )
    assert [row["mode"] for row in rows] == ["insert"]
    texts = [beat.narration_text for beat in script.beats]
    # 原有三句一个字都不动，人工那句作为新 beat 插在这一格的位置上。
    assert "“怎么突然打电话来？”" in texts
    assert "“他打电话前通常都会先知会一声啊？”" in texts
    assert texts.count("他推开门，屋里一个人也没有。") == 1
    assert len(script.beats) == 4


def test_empty_mark_uses_generated_text() -> None:
    """只标记没写字 → 用小模型补出来的那句。"""
    script = _script([_beat("b1", ["p_001"])])
    rows = inject_marked_narrations(
        script,
        {"p_013": ""},
        panels=list(_vision(["p_001", "p_013"]).panels),
        generated={"p_013": "墙上那张寻人启事写着李秀贞的名字。"},
    )
    assert rows[0]["source"] == "ai"
    assert rows[0]["mode"] == "insert"
    assert script.beats[-1].narration_text == "墙上那张寻人启事写着李秀贞的名字。"


def test_empty_mark_without_generated_is_skipped() -> None:
    """补写失败时宁可不动：不猜、不塞空句（剧本正文有 2 字下限）。"""
    script = _script([_beat("b1", ["p_001"])])
    rows = inject_marked_narrations(
        script, {"p_013": ""}, panels=list(_vision(["p_001", "p_013"]).panels)
    )
    assert rows == [{"panel_id": "p_013", "mode": "skip", "source": "ai"}]
    assert len(script.beats) == 1


def test_long_manual_text_is_truncated_to_beat_limit() -> None:
    """一条 beat 就是一句解说：超 120 字按上限截断（人工全文仍留在 sidecar）。"""
    script = _script([_beat("b1", ["p_001"])])
    long_text = "墙" * 150
    inject_marked_narrations(
        script, {"p_009": long_text}, panels=list(_vision(["p_001", "p_009"]).panels)
    )
    assert len(script.beats[-1].narration_text) == 120


def test_uncovered_marked_panels_skips_covered_and_written() -> None:
    script = _script([_beat("b1", ["p_002"])])
    marks = {"p_002": "", "p_003": "", "p_004": "人工写好了。"}
    assert uncovered_marked_panels(script, marks) == ["p_003"]


# ---------------------------------------------------------------------------
# C. 小模型补写
# ---------------------------------------------------------------------------
def test_generate_marked_narrations_parses_json() -> None:
    client = _FakeLLM(
        json.dumps(
            {"narrations": {"p_013": "墙上贴着一张寻人启事。", "p_999": "不该出现。"}},
            ensure_ascii=False,
        )
    )
    import asyncio

    out = asyncio.run(
        generate_marked_narrations(
            client,
            model="qwen-plus",
            panel_ids=["p_013"],
            panel_map={"p_013": _vision(["p_013"], text_cards={"p_013"}).panels[0]},
            series_title="测试作品",
            episode_no=1,
        )
    )
    assert out == {"p_013": "墙上贴着一张寻人启事。"}
    assert client.calls == 1
    # Prompt 必须带上这一格，且要求点名（v4.78 的口径不能在这里破功）。
    assert "p_013" in client.last_prompt
    assert "点名" in client.last_prompt


def test_generate_marked_narrations_survives_model_error() -> None:
    import asyncio

    client = _FakeLLM(RuntimeError("模型抖了一下"))
    out = asyncio.run(
        generate_marked_narrations(
            client,
            model="qwen-plus",
            panel_ids=["p_013"],
            panel_map={"p_013": _vision(["p_013"]).panels[0]},
        )
    )
    assert out == {}


def test_generate_marked_narrations_accepts_list_payload() -> None:
    import asyncio

    client = _FakeLLM(
        json.dumps(
            {"narrations": [{"panel_id": "p_013", "text": "镜头停在那张寻人启事上。"}]},
            ensure_ascii=False,
        )
    )
    out = asyncio.run(
        generate_marked_narrations(
            client,
            model="qwen-plus",
            panel_ids=["p_013"],
            panel_map={"p_013": _vision(["p_013"]).panels[0]},
        )
    )
    assert out == {"p_013": "镜头停在那张寻人启事上。"}


# ---------------------------------------------------------------------------
# D. S4 收口入口（sidecar → 注入）
# ---------------------------------------------------------------------------
def test_s4_hook_reads_sidecar_and_injects(tmp_path: Path) -> None:
    import asyncio

    episode_dir = tmp_path / "episodes" / EPISODE_SUFFIX
    episode_dir.mkdir(parents=True)
    panel_narration.save_panel_narration(episode_dir, "p_013", "墙上贴着一张寻人启事。")
    panel_narration.save_panel_narration(episode_dir, "p_020", "")
    script = _script([_beat("b1", ["p_001"], "第一格讲完了。")])
    vision = _vision(["p_001", "p_013", "p_020"])
    client = _FakeLLM(
        json.dumps({"narrations": {"p_020": "屏幕上弹出一条陌生短信。"}}, ensure_ascii=False)
    )
    rows = asyncio.run(
        _inject_panel_narrations(
            script,
            client=client,
            model="qwen-plus",
            context=SimpleNamespace(episode_no=1),
            vision=vision,
            storyboard=_storyboard(["p_001", "p_013", "p_020"]),
            series_dir=tmp_path,
            series_title="测试作品",
        )
    )
    assert {row["panel_id"]: row["mode"] for row in rows} == {
        "p_013": "insert",
        "p_020": "insert",
    }
    assert [beat.narration_text for beat in script.beats] == [
        "第一格讲完了。",
        "墙上贴着一张寻人启事。",
        "屏幕上弹出一条陌生短信。",
    ]
    # 只有「只标记没写字」的那一格才需要额外调用模型。
    assert client.calls == 1


def test_s4_hook_without_sidecar_does_nothing(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "episodes" / EPISODE_SUFFIX).mkdir(parents=True)
    script = _script([_beat("b1", ["p_001"])])
    client = _FakeLLM("{}")
    rows = asyncio.run(
        _inject_panel_narrations(
            script,
            client=client,
            model="qwen-plus",
            context=SimpleNamespace(episode_no=1),
            vision=_vision(["p_001"]),
            storyboard=_storyboard(["p_001"]),
            series_dir=tmp_path,
        )
    )
    assert rows == []
    assert client.calls == 0
    assert len(script.beats) == 1


# ---------------------------------------------------------------------------
# E. HTTP 端点 + 下发
# ---------------------------------------------------------------------------
def _build_episode(root: Path) -> tuple[AppConfig, Path, str]:
    src = root / "src"
    ep_src = src / EPISODE_SUFFIX
    ep_src.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (690, 900), (40, 80, 120)).save(ep_src / "001.png")
    catalog = s0_catalog.import_local_catalog(src)
    s0_catalog.CatalogRegistry(root).register(catalog)
    series_dir = root / catalog.series_id
    episode_dir = series_dir / "episodes" / EPISODE_SUFFIX
    panels_dir = episode_dir / "02_panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for index, panel_id in enumerate(["p_001", "p_013"], start=1):
        name = f"{panel_id}.png"
        Image.new("RGB", (690, 900), (30, 90, 160)).save(panels_dir / name)
        items.append(
            {
                "panel_id": panel_id,
                "image_path": str((panels_dir / name).resolve()),
                "source_slice_range": [index, index],
                "is_transition_blank": False,
                "width": 690,
                "height": 900,
                "aspect_ratio": round(690 / 900, 6),
                "is_tall_panel": False,
            }
        )
    (panels_dir / "panels.json").write_text(
        json.dumps({"panel_count": len(items), "panels": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    vision_dir = episode_dir / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    (vision_dir / "vision.json").write_text(
        json.dumps(
            {
                "episode_id": f"{catalog.series_id}_{EPISODE_SUFFIX}",
                "model": "qwen-vl",
                "panels": [
                    {
                        "panel_id": "p_001",
                        "scene_summary": "街道",
                        "dialogues": [],
                        "is_transition_blank": False,
                    },
                    {
                        "panel_id": "p_013",
                        "scene_summary": "墙上贴着一张寻人启事。",
                        "dialogues": [],
                        "is_transition_blank": False,
                        "is_pure_text_card": True,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return (
        AppConfig(workspace=WorkspaceConfig(root=root)),
        episode_dir,
        catalog.series_id,
    )


def _client(config: AppConfig) -> TestClient:
    runner = JobRunner(config, tts_factory=lambda: None)
    return TestClient(create_app(config, runner=runner))


def test_put_narration_writes_sidecar_and_echoes(tmp_path: Path) -> None:
    config, episode_dir, series_id = _build_episode(tmp_path)
    client = _client(config)
    episode_id = f"{series_id}_ep_001"
    res = client.put(
        f"/api/episodes/{episode_id}/panels/p_013/narration",
        json={"text": "墙上贴着一张寻人启事。"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["text"] == "墙上贴着一张寻人启事。"
    assert panel_narration.load_panel_narration(episode_dir) == {
        "p_013": "墙上贴着一张寻人启事。"
    }
    # 随编排下发，检视器据此回显。
    board = client.get(f"/api/episodes/{episode_id}/storyboard").json()
    assert board["panels_index"]["p_013"]["manual_narration"] == "墙上贴着一张寻人启事。"
    # 没标注的格子不下发这个键（空串 = 只标记要讲，两者语义不同）。
    assert "manual_narration" not in board["panels_index"]["p_001"]


def test_put_empty_text_marks_only(tmp_path: Path) -> None:
    config, episode_dir, series_id = _build_episode(tmp_path)
    client = _client(config)
    episode_id = f"{series_id}_ep_001"
    res = client.put(
        f"/api/episodes/{episode_id}/panels/p_013/narration", json={"text": "   "}
    )
    assert res.status_code == 200
    # 空串 = 只标记「要讲」，键必须存在（区别于「没标注」）。
    assert panel_narration.load_panel_narration(episode_dir) == {"p_013": ""}


def test_put_narration_rejects_unknown_panel(tmp_path: Path) -> None:
    config, _, series_id = _build_episode(tmp_path)
    client = _client(config)
    res = client.put(
        f"/api/episodes/{series_id}_ep_001/panels/p_999/narration", json={"text": "x"}
    )
    assert res.status_code == 404


def test_delete_narration_clears_mark(tmp_path: Path) -> None:
    config, episode_dir, series_id = _build_episode(tmp_path)
    client = _client(config)
    episode_id = f"{series_id}_ep_001"
    client.put(
        f"/api/episodes/{episode_id}/panels/p_013/narration", json={"text": "一句话。"}
    )
    res = client.delete(f"/api/episodes/{episode_id}/panels/p_013/narration")
    assert res.status_code == 200
    assert panel_narration.load_panel_narration(episode_dir) == {}
    board = client.get(f"/api/episodes/{episode_id}/storyboard").json()
    assert "manual_narration" not in board["panels_index"]["p_013"]


# ---------------------------------------------------------------------------
# F. Prompt 契约
# ---------------------------------------------------------------------------
def test_prompt_requires_naming_and_colloquial_speech() -> None:
    text = (PROMPTS_DIR / "panel_narration.md").read_text(encoding="utf-8")
    assert "{{PANELS}}" in text
    assert "点名" in text
    assert "口语" in text
    # 输出契约：必须能按画面 ID 取值。
    assert "narrations" in text
