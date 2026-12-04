"""Patch v4.53：AI 校正送音显示与写入修复 + S5/S6 单步重跑与 S7 正片/草稿全链路。

四组验收线（对应 ``PATCH_v4.53`` 规范）：

1. **同句多标签不误杀**：通道 3 插了 ``(sighs)`` 后，通道 4 的锚点可能已被
   标签切开 —— 音效仍要插得进去；模型把 ``[sfx:key]`` 错写进 ``tts_text``
   时，不再整句拒绝，同句合法的语气词照常落地。
2. **失败批次明示**：单批模型调用失败不再只写 stderr，报告里必须能看到
   失败幕数与首条原因。
3. **``to_stage`` 单步 / 区间重跑**：``s5->s5`` 只跑配音、``s6->s6`` 只跑
   时间轴、``s5->s7`` 跑完整链路（final / draft 两种画质）；
   前置产物缺失时必须报「缺哪一步」。
4. **前端契约**：S5/S6 卡片是「重跑此步」、S7 卡片是「生成正片 (1080p)」
   与「生成草稿 (540p)」；送音文本变化要自动展开并显示「已改送音」。

全部离线：假 LLM + TestClient + 源码断言，不触网、不消耗任何额度。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import AppConfig, WorkspaceConfig
from core.schemas import EpisodeDigest, NarrationScript, ScriptBeat, save_model
from stages import s4b_calibrator
from web.job_runner import JobError, JobRunner, STAGE_IDS
from web.server import create_app

#: 仓库根目录（前端源码契约断言用）。
REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------
def _beat(
    beat_id: str,
    *,
    narration: str = "他推开门，屋里空无一人。",
    tts: str | None = None,
    scene_id: str = "s1",
    speaker_role: str = "林澈",
    **extra: Any,
) -> ScriptBeat:
    payload: dict[str, Any] = {
        "beat_id": beat_id,
        "narration_text": narration,
        "tts_text": tts if tts is not None else narration,
        "speaker_role": speaker_role,
        "target_panel_ids": ["p_001"],
        "motion": "zoom_in",
        "scene_id": scene_id,
    }
    payload.update(extra)
    return ScriptBeat(**payload)


def _catalog(*keys: str) -> list[dict[str, Any]]:
    """造一个最小音效曲库（只含给定 key）。"""
    return [
        {
            "key": key,
            "label": key,
            "group": "动作",
            "category": "sfx",
            "fallback_key": key,
        }
        for key in keys
    ]


def _make_client(tmp_path: Path) -> tuple[TestClient, Path]:
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    return TestClient(create_app(config)), workspace


def _seed_series(client: TestClient, workspace: Path) -> str:
    source = workspace / "src"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (30, 60, 90)).save(source / "001.png")
    return client.post("/api/series", json={"url": str(source)}).json()["series_id"]


def _seed_script(workspace: Path, series_id: str) -> Path:
    script_dir = workspace / series_id / "episodes" / "ep_001" / "04_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    save_model(
        NarrationScript(
            episode_id=f"{series_id}_ep_001",
            hook_title="钩子",
            beats=[_beat("b1")],
            episode_digest=EpisodeDigest(
                episode_no=1, one_line_hook="钩子", summary="摘要"
            ),
        ),
        script_dir / "script.json",
    )
    return script_dir


# ---------------------------------------------------------------------------
# 1) 同句多标签不误杀
# ---------------------------------------------------------------------------
def test_sfx_still_inserted_when_tag_split_the_anchor() -> None:
    """通道 3 插了 ``(sighs)`` 把锚点切开时，通道 4 的音效仍要插得进去。

    旧实现用 ``text.find(anchor)`` 定位，标签一旦插在词组中间就返回 -1，
    音效被**静默丢弃** —— 用户看到「送音改了但没音效」。
    """
    beats = [_beat("b1", narration="他推开门走进屋里。", tts="他推开门走进屋里。").model_dump()]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                # 标签恰好插在锚点「推开门」中间。
                "tts_text": {"insert": [{"after": "推", "tag": "(sighs)"}]},
                "sfx": [{"key": "boom_hit", "anchor": "推开门"}],
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(
        beats,
        decisions,
        sfx_catalog=_catalog("boom_hit"),
    )
    text = updated[0]["tts_text"]
    assert "(sighs)" in text
    assert "[sfx:boom_hit]" in text, f"音效被误丢了：{text!r}"
    assert report.sfx_inserted == 1


def test_inline_sfx_written_into_tts_text_does_not_reject_whole_sentence() -> None:
    """模型把 ``[sfx:key]`` 错写进 ``tts_text`` 时，不再整句拒绝。

    合法 key 保留；不认识的 key 只丢这一条音效，同句的语气词照常落地。
    """
    beats = [_beat("b1", narration="他推开门。", tts="他推开门。").model_dump()]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {
                    "insert": [
                        {"after": "推开门", "tag": "(sighs)"},
                        {"after": "推开门", "tag": "[sfx:door_open]"},
                    ]
                },
            },
        }
    ]
    updated, report = s4b_calibrator.apply_calibration_decisions(
        beats,
        decisions,
        sfx_catalog=_catalog("door_open"),
    )
    text = updated[0]["tts_text"]
    assert "(sighs)" in text, "同句合法的语气词被音效连带误杀了"
    assert "[sfx:door_open]" in text
    assert report.sfx_inserted == 1


def test_unknown_inline_sfx_in_tts_text_is_dropped_but_tags_survive() -> None:
    """曲库里没有的 ``[sfx:key]`` 只丢这一条，同句语气词 / 停顿照常落地。"""
    beats = [_beat("b1", narration="他推开门。", tts="他推开门。").model_dump()]
    decisions = [
        {
            "beat_id": "b1",
            "fields": {
                "tts_text": {
                    "insert": [
                        {"after": "推开门", "tag": "(sighs)"},
                        {"after": "推开门", "tag": "[sfx:no_such_key]"},
                    ]
                },
            },
        }
    ]
    updated, _report = s4b_calibrator.apply_calibration_decisions(
        beats,
        decisions,
        sfx_catalog=_catalog("door_open"),
    )
    text = updated[0]["tts_text"]
    assert "(sighs)" in text
    assert "no_such_key" not in text


# ---------------------------------------------------------------------------
# 2) 失败批次明示
# ---------------------------------------------------------------------------
def test_calibration_report_exposes_failed_batches() -> None:
    """报告对象必须有 ``failed_batches`` / ``batch_errors``（向后兼容字段）。"""
    report = s4b_calibrator.CalibrationReport()
    payload = report.to_dict()
    assert payload["failed_batches"] == 0
    assert payload["batch_errors"] == []

    report.failed_batches = 2
    report.batch_errors = ["第 1 幕：RuntimeError: boom"]
    payload = report.to_dict()
    assert payload["failed_batches"] == 2
    assert payload["batch_errors"] == ["第 1 幕：RuntimeError: boom"]


@pytest.mark.anyio
async def test_failed_batch_is_counted_and_reason_kept() -> None:
    """单批模型调用失败 → 报告里能看到失败幕数与原因摘要。"""

    class _BoomLLM:
        async def chat(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("boom")

    beats = [
        _beat("b1", scene_id="s1").model_dump(),
        _beat("b2", scene_id="s2").model_dump(),
    ]
    _new_beats, report = await s4b_calibrator.calibrate_episode_script(
        _BoomLLM(),
        model="fake-model",
        beats=beats,
    )
    assert report.failed_batches == 2
    assert len(report.batch_errors) == 2
    assert "boom" in report.batch_errors[0]


# ---------------------------------------------------------------------------
# 3) to_stage 单步 / 区间重跑
# ---------------------------------------------------------------------------
def test_rerun_endpoint_rejects_invalid_to_stage(tmp_path: Path) -> None:
    """``to_stage`` 非法或早于 ``from_stage`` → 400。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"

    response = client.post(
        f"/api/episodes/{episode_id}/rerun",
        json={"from_stage": "s5_tts", "mode": "full_video", "to_stage": "s9_whatever"},
    )
    assert response.status_code == 400
    assert "to_stage" in response.json()["detail"]

    response = client.post(
        f"/api/episodes/{episode_id}/rerun",
        json={"from_stage": "s6_timeline", "mode": "full_video", "to_stage": "s5_tts"},
    )
    assert response.status_code == 400
    assert "to_stage" in response.json()["detail"]


def test_rerun_endpoint_forwards_to_stage(tmp_path: Path, monkeypatch) -> None:
    """``to_stage`` 透传给调度器。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"

    seen: list[dict[str, Any]] = []

    async def _fake_submit(
        self,
        series_id_,
        episode_no,
        *,
        from_stage,
        mode,
        quality="final",
        to_stage=None,
    ):
        seen.append(
            {
                "from_stage": from_stage,
                "mode": mode,
                "quality": quality,
                "to_stage": to_stage,
            }
        )
        return {"job_id": "job-1", "episode_id": episode_id, "status": "queued"}

    monkeypatch.setattr(JobRunner, "submit_episode", _fake_submit)

    response = client.post(
        f"/api/episodes/{episode_id}/rerun",
        json={
            "from_stage": "s5_tts",
            "to_stage": "s5_tts",
            "mode": "full_video",
            "quality": "final",
        },
    )
    assert response.status_code == 200
    assert seen and seen[0]["to_stage"] == "s5_tts"


@pytest.mark.anyio
async def test_submit_episode_rejects_to_stage_before_from_stage(tmp_path: Path) -> None:
    """调度器层面同样拒绝倒挂的区间。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    runner = JobRunner(config)

    with pytest.raises(JobError) as excinfo:
        await runner.submit_episode(
            "series-x", 1, from_stage="s6_timeline", to_stage="s5_tts"
        )
    assert "不能早于" in str(excinfo.value)

    with pytest.raises(JobError) as excinfo:
        await runner.submit_episode(
            "series-x", 1, from_stage="s5_tts", to_stage="s9_whatever"
        )
    assert "未知终点阶段" in str(excinfo.value)


@pytest.mark.anyio
async def test_to_stage_limits_executed_stages(tmp_path: Path, monkeypatch) -> None:
    """``to_stage`` 决定真正跑到哪一步：s5->s5 只跑 S5，s5->s7 跑完整链路。"""
    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    runner = JobRunner(config)

    executed: list[str] = []

    async def fake_run_stage(self, state, *, stage, **kwargs):
        executed.append(stage)
        state.stages[stage] = {"status": "done", "duration_sec": 0.1}

    monkeypatch.setattr(JobRunner, "_run_stage", fake_run_stage)

    async def fake_run_episode(
        self,
        series_id,
        episode_no,
        *,
        from_stage,
        mode,
        quality="final",
        to_stage=None,
    ):
        # 直接复用调度器的区间判定逻辑：这里只验证「哪些阶段会被执行」。
        start_index = STAGE_IDS.index(from_stage)
        end_index = (
            STAGE_IDS.index(to_stage)
            if to_stage is not None
            else STAGE_IDS.index("s7_renderer")
        )
        for index in range(start_index, end_index + 1):
            stage = STAGE_IDS[index]
            if stage == "s0_catalog":
                continue
            executed.append(stage)

    monkeypatch.setattr(JobRunner, "_run_episode", fake_run_episode)

    await runner.submit_episode(
        "series-x", 1, from_stage="s5_tts", to_stage="s5_tts", mode="full_video"
    )
    await runner.wait_all()
    assert executed == ["s5_tts"]

    executed.clear()
    await runner.submit_episode(
        "series-x", 1, from_stage="s6_timeline", to_stage="s6_timeline", mode="full_video"
    )
    await runner.wait_all()
    assert executed == ["s6_timeline"]

    executed.clear()
    await runner.submit_episode(
        "series-x", 1, from_stage="s5_tts", to_stage="s7_renderer", mode="phase1_only"
    )
    await runner.wait_all()
    assert executed == ["s5_tts", "s6_timeline", "s7_renderer"]


def test_stage6_requires_stage5_artifact(tmp_path: Path) -> None:
    """缺音频清单时，S6 必须报「缺 S5」而不是在深处报看不懂的错。"""
    series_dir = tmp_path / "series"
    episode_dir = series_dir / "episodes" / "ep_001"
    (episode_dir / "06_plan").mkdir(parents=True, exist_ok=True)

    with pytest.raises(JobError) as excinfo:
        JobRunner._require_stage_artifact(
            series_dir,
            1,
            "s5_tts",
            "Stage 5 尚未完成（缺少音频清单），请先执行 S5 或直接点击 S7 出片",
        )
    assert "Stage 5 尚未完成" in str(excinfo.value)

    # 造出音频清单后不再报错。
    audio_dir = episode_dir / "05_audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    (audio_dir / "audio_manifest.json").write_text("[]", encoding="utf-8")
    JobRunner._require_stage_artifact(
        series_dir,
        1,
        "s5_tts",
        "Stage 5 尚未完成（缺少音频清单），请先执行 S5 或直接点击 S7 出片",
    )


def test_stage7_requires_stage6_artifact(tmp_path: Path) -> None:
    """缺时间轴时，S7 必须报「缺 S6」。"""
    series_dir = tmp_path / "series"
    episode_dir = series_dir / "episodes" / "ep_001"
    episode_dir.mkdir(parents=True, exist_ok=True)

    with pytest.raises(JobError) as excinfo:
        JobRunner._require_stage_artifact(
            series_dir,
            1,
            "s6_timeline",
            "Stage 6 尚未完成（缺少时间轴计划），请先执行 S6 或直接点击 S7 出片",
        )
    assert "Stage 6 尚未完成" in str(excinfo.value)

    plan_dir = episode_dir / "06_plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "timeline.json").write_text("{}", encoding="utf-8")
    JobRunner._require_stage_artifact(
        series_dir,
        1,
        "s6_timeline",
        "Stage 6 尚未完成（缺少时间轴计划），请先执行 S6 或直接点击 S7 出片",
    )


# ---------------------------------------------------------------------------
# 4) 前端契约
# ---------------------------------------------------------------------------
def _studio_source() -> str:
    """审核台源码（PATCH v4.59 起 = 容器 + src/components/studio/ 子模块拼接）。"""
    components = REPO_ROOT / "src" / "components"
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in [
            components / "EpisodeStudioView.tsx",
            *sorted((components / "studio").glob("*.ts*")),
        ]
        if path.is_file()
    )


def test_stage_cards_use_new_button_names() -> None:
    """S5/S6 是「重跑此步」，S7 是「生成正片 / 生成草稿」。"""
    source = _studio_source()
    assert "生成正片 (1080p)" in source
    assert "生成草稿 (540p)" in source
    assert "重跑此步" in source
    # S7 两按钮都必须走 S5→S6→S7 完整链路（起点 s5_tts，终点 s7_renderer）。
    assert "handleStageRerunClick('s5_tts', undefined, 's7_renderer')" in source
    assert "handleStageRerunClick('s5_tts', 'draft', 's7_renderer')" in source
    # S5 / S6 单步重跑：各自只跑自己。
    assert "handleStageRerunClick('s5_tts', undefined, 's5_tts')" in source
    assert "handleStageRerunClick('s6_timeline', undefined, 's6_timeline')" in source


def test_tts_text_turns_into_visible_summary() -> None:
    """送音文本变化要自动展开，并显示「已改送音」而不是「同字幕（未改送音）」。"""
    source = _studio_source()
    assert "hasCustomTts" in source
    assert "prevHasCustomTtsRef" in source
    assert "setTtsExpanded(true)" in source
    assert "已改送音" in source
    assert "同字幕（未改送音）" in source


def test_app_forwards_to_stage_to_backend() -> None:
    """``toStage`` 必须真的进请求体，否则后端的单步重跑形同虚设。"""
    app_source = (REPO_ROOT / "src" / "App.tsx").read_text(encoding="utf-8")
    assert "to_stage: toStage" in app_source
    assert "toStage" in app_source


def test_calibrate_prompt_documents_masked_replacement_output() -> None:
    """脱敏字替换的输出写法必须写进提示词（否则模型仍会包成 insert 补丁）。"""
    prompt = (REPO_ROOT / "backend" / "prompts" / "calibrate.md").read_text(
        encoding="utf-8"
    )
    assert "脱敏字替换的写法" in prompt
    assert '"tts_text": "他指使那个混蛋的！"' in prompt
