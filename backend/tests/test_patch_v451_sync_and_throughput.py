"""PATCH v4.51 离线回归测试：S3 批窗防错位 + S4 抢跑回拉 / 并发局部重试 + S7 硬件编码与分段缓存。

覆盖四组断言：

1. Stage 3：批窗请求里**待抽主图在前**、每张主图前紧邻 ``【待抽取面板 i/N：`panel_id`】``
   文本锚点、参考前格缩略图在**最后一张**；模型把参考前格误写进输出时该异常项
   直接丢弃，缺失格交外层逐格补抽，绝不污染目标格；
2. Stage 4：单条解说「抢跑」绑定后格时，:func:`_repair_isolated_lookahead_beats`
   把这一条平滑回拉，随后的 :func:`_clamp_regressive_beats` 不会再把后文整段
   连锁前推（画面比解说快 1~2 格的根因修复）；
3. Stage 4B：多幕**并发**拆拍（峰值并发 > 1），且只有出错的那一幕被重跑，
   已通过校验的幕零重复请求；
4. Stage 7：硬件编码器自动探测与回退、分段级内容寻址增量缓存命中。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import re
import shutil
import struct
import wave
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    CharacterProfile,
    EpisodeDigest,
    EpisodeStoryboard,
    RenderTimeline,
    StoryBibleV2,
    SubtitleLine,
    TimelineScene,
    VisionWindowOutput,
    save_model,
)
from providers.llm_base import ChatMessage, ChatResponse
from stages import s3_vision, s4_scriptwriter, s7_renderer


@pytest.fixture(autouse=True)
def _disable_v456_memory_induction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch v4.56：本文件锁定既有 LLM 调用契约，后置记忆归纳走零 HTTP 回退桩。

    归纳本身的覆盖在 ``test_patch_v456_memory_integrity_and_audit.py``；
    确定性收口 reconcile 仍照常执行（零 LLM）。
    """

    async def _induction_fallback(
        client: object,
        *,
        model: str,
        context: object,
        beats: object,
        vision: object,
        episode_id: str,
        series_title: str,
        overview: dict,
        story_text: str = "",
    ) -> dict:
        return overview

    monkeypatch.setattr(
        s4_scriptwriter,
        "synthesize_episode_memory_from_script",
        _induction_fallback,
    )


#: 主图尺寸（``encode_image_data_url`` 默认 1280px，源图更小就不缩）。
_MAIN_SIZE = (1200, 900)
#: 参考前格缩略图尺寸（``NEIGHBOR_MAX_EDGE = 640``）。
_NEIGHBOR_SIZE = (640, 480)
#: 批窗提示词里的「待抽面板：p_001, p_002」。
_BATCH_TARGETS_RE = re.compile(r"待抽面板：([^\n]+)")


# ---------------------------------------------------------------------------
# 公共装置
# ---------------------------------------------------------------------------
def _text_of(message: ChatMessage) -> str:
    content = message.content
    if isinstance(content, str):
        # 概览 / 故事反写这类纯文本请求。
        return content
    return "\n".join(part.text for part in content if part.type == "text")


def _image_sizes(message: ChatMessage) -> list[tuple[int, int]]:
    sizes: list[tuple[int, int]] = []
    for part in message.content:
        if part.type != "image_url":
            continue
        _, _, encoded = part.image_url.partition(",")
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
            sizes.append(image.size)
    return sizes


def _panel_anchors(message: ChatMessage) -> list[str]:
    """每张图片**之前**紧邻的 `【待抽取面板 i/N：`panel_id`】` 锚点。"""
    anchors: list[str] = []
    for index, part in enumerate(message.content):
        if part.type != "image_url":
            continue
        prev_text = ""
        for back in range(index - 1, -1, -1):
            if message.content[back].type == "text":
                prev_text = message.content[back].text or ""
                break
        match = re.search(r"【待抽取面板 \d+/\d+：`(p_\d{3})`", prev_text)
        if match:
            anchors.append(match.group(1))
    return anchors


def _batch_targets(prompt_text: str) -> list[str]:
    match = _BATCH_TARGETS_RE.search(prompt_text)
    assert match, f"批窗提示词里没有待抽面板清单：{prompt_text[:200]}"
    return [item for item in re.split(r"[,，、]\s*", match.group(1)) if item]


def _panel_payload(panel_id: str) -> dict[str, Any]:
    return {
        "panel_id": panel_id,
        "scene_summary": f"{panel_id}：雨夜街头，少年握紧拳头抬头望天。",
        "dialogues": [{"speaker_guess": "小白", "text": "你终于来了", "emotion": "tense"}],
        "sfx_list": [],
        "is_transition_blank": False,
    }


def _make_panels_dir(tmp_path: Path, panel_ids: list[str]) -> Path:
    panels_dir = tmp_path / "workspace" / "wt_v451" / "episodes" / "ep_001" / "02_panels"
    panels_dir.mkdir(parents=True)
    for index, panel_id in enumerate(panel_ids):
        image = Image.new("RGB", _MAIN_SIZE, (30 + index * 7, 60, 90))
        image.save(panels_dir / f"{panel_id}.png")
    return panels_dir


class _MixPrevLLM:
    """批窗返回里**混入参考前格**并少返回一格（Patch v4.51 的错位场景）。"""

    def __init__(self, prev_id: str, *, drop: str) -> None:
        self.prev_id = prev_id
        self.drop = drop
        self.calls: list[ChatMessage] = []

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        message = messages[0]
        self.calls.append(message)
        text = _text_of(message)
        targets = _batch_targets(text)
        panels = [_panel_payload(item) for item in targets if item != self.drop]
        # 模型把「仅作参考的前格」当成一个待抽面板写了出来。
        panels.insert(0, _panel_payload(self.prev_id))
        return ChatResponse(
            content=json.dumps({"panels": panels}, ensure_ascii=False), model=model
        )


# ---------------------------------------------------------------------------
# 1) Stage 3：批窗图序 + 参考前格防污染
# ---------------------------------------------------------------------------
@pytest.mark.anyio
async def test_batch_window_keeps_main_images_first_with_panel_anchors(tmp_path) -> None:
    panels_dir = _make_panels_dir(tmp_path, ["p_000", "p_001", "p_002"])
    client = _MixPrevLLM("p_000", drop="p_002")

    result = await s3_vision._analyze_panel_batch(
        client,
        paths=[panels_dir / "p_001.png", panels_dir / "p_002.png"],
        panel_ids=["p_001", "p_002"],
        model="qwen3.7-plus",
        prev_context_path=panels_dir / "p_000.png",
    )

    message = client.calls[0]
    # 主图在前、参考前格在最后一张。
    assert _image_sizes(message) == [_MAIN_SIZE, _MAIN_SIZE, _NEIGHBOR_SIZE]
    # 每张主图前紧邻自己的 panel_id 锚点。
    assert _panel_anchors(message) == ["p_001", "p_002"]
    # 最后一张图的文本标签说明它是「仅作参考的前格」。
    last_label = ""
    for index, part in enumerate(message.content):
        if part.type != "image_url":
            continue
        for back in range(index - 1, -1, -1):
            if message.content[back].type == "text":
                last_label = message.content[back].text or ""
                break
    assert last_label.startswith("【仅作参考的前格")
    # 参考前格被模型写进输出 → 直接丢弃；缺失格不在结果里，交外层逐格补抽。
    assert "p_000" not in result
    assert "p_001" in result
    assert "p_002" not in result


# ---------------------------------------------------------------------------
# 2) Stage 4：单条抢跑回拉（画面比解说快 1~2 格的根因）
# ---------------------------------------------------------------------------
def _beat(beat_id: str, panel_id: str, scene_id: str = "sc_001") -> dict[str, Any]:
    return {
        "beat_id": beat_id,
        "scene_id": scene_id,
        "narration_text": f"{beat_id} 的解说句要写够十个字以上才够长。",
        "target_panel_ids": [panel_id],
        "motion": "static",
        "pause_after_ms": 200,
    }


def test_repair_isolated_lookahead_beats_pulls_back_the_single_runner() -> None:
    ordered = ["p_001", "p_002", "p_003", "p_004"]
    beats = [
        _beat("b1", "p_001"),
        _beat("b2", "p_003"),  # 抢跑：单独跳到了第 3 格
        _beat("b3", "p_002"),
        _beat("b4", "p_002"),
    ]

    # 对照组：没有回拉时，顺位钳制会把后文整段前推到 p_003（画面快 1~2 格）。
    naive = [dict(beat) for beat in beats]
    s4_scriptwriter._clamp_regressive_beats(naive, ordered, scenes=None)
    assert naive[2]["target_panel_ids"][0] == "p_003"

    logs = s4_scriptwriter._repair_isolated_lookahead_beats(beats, ordered, scenes=None)
    assert logs, "应当记录一条抢跑回拉日志"
    # 抢跑的那条被平滑回拉，后文两句仍留在 p_002。
    assert beats[1]["target_panel_ids"] == ["p_002"]
    s4_scriptwriter._clamp_regressive_beats(beats, ordered, scenes=None)
    assert beats[2]["target_panel_ids"][0] == "p_002"
    assert beats[3]["target_panel_ids"][0] == "p_002"


# ---------------------------------------------------------------------------
# 3) Stage 4B：多幕并发拆拍 + 只重跑出错的那一幕
# ---------------------------------------------------------------------------
class _ConcurrentLLM:
    """离线假客户端：记录章节请求的**并发峰值**，并按提示词内容分派响应。"""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.scene_requests: list[list[str]] = []
        self._scene_visits: dict[str, int] = {}

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        text = _text_of(messages[0])
        if "story_prose" in text:
            return ChatResponse(
                content=json.dumps(self._story_payload(), ensure_ascii=False), model=model
            )
        if "target_panel_ids" in text:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.05)
                candidates = _scene_candidates(text)
                self.scene_requests.append(candidates)
                scene_key = candidates[0] if candidates else ""
                visits = self._scene_visits.get(scene_key, 0)
                self._scene_visits[scene_key] = visits + 1
                payload = self._beats_payload(candidates, second_visit=visits >= 1)
            finally:
                self.active -= 1
            return ChatResponse(
                content=json.dumps(payload, ensure_ascii=False), model=model
            )
        return ChatResponse(
            content=json.dumps(self._overview_payload(), ensure_ascii=False), model=model
        )

    @staticmethod
    def _overview_payload() -> dict[str, Any]:
        return {
            "hook_title": "整话通读钩子",
            "episode_digest": {
                "one_line_hook": "一句话钩子",
                "summary": "整话通读后得到的剧情摘要",
                "keywords": ["雨夜"],
                "characters_present": ["小白"],
            },
            "character_updates": [],
            "new_plot_threads": [],
            "resolved_thread_ids": [],
        }

    @staticmethod
    def _story_payload() -> dict[str, Any]:
        return {
            "episode_id": "wt_v451_ep_002",
            "hook_opening": "雨夜有人敲门，来者不善。",
            "full_story_markdown": "## 第一章\n\n起\n\n## 第二章\n\n承\n\n## 第三章\n\n合",
            "chapters": [
                {
                    "chapter_index": 1,
                    "chapter_title": "第一章 · 起",
                    "panel_hint_range": ["panel_001", "panel_010"],
                    "story_prose": "开端。",
                },
                {
                    "chapter_index": 2,
                    "chapter_title": "第二章 · 承",
                    "panel_hint_range": ["panel_011", "panel_021"],
                    "story_prose": "对峙。",
                },
                {
                    "chapter_index": 3,
                    "chapter_title": "第三章 · 合",
                    "panel_hint_range": ["panel_022", "panel_032"],
                    "story_prose": "结局。",
                },
            ],
        }

    @staticmethod
    def _beats_payload(candidates: list[str], *, second_visit: bool) -> dict[str, Any]:
        """按候选窗口给合法 / 违规的分镜绑定。

        每幕至少要给 2 条 beat（``validate_storyboard_coverage``：分镜 >= 3 格的幕
        至少 2 条），否则会被判「镜头组覆盖不足」而触发额外的定向补写。
        """
        first = candidates[0]
        second = candidates[1] if len(candidates) > 1 else candidates[0]
        if first <= "panel_010" or first >= "panel_022":
            panels = [first, second]
        elif second_visit:
            # 第 2 轮：修好顺位，只绑本幕首两格（合法且单调递增）。
            panels = [first, second]
        else:
            # 第 1 轮故意回头（panel_015 → panel_011）触发顺位错误。
            panels = [second, first]
        return {
            "beats": [
                {
                    "beat_id": f"b{index}",
                    "narration_text": f"{panel_id} 的解说句要写够十个字以上才够长。",
                    "target_panel_ids": [panel_id],
                    "motion": "static",
                    "pause_after_ms": 200,
                }
                for index, panel_id in enumerate(panels, start=1)
            ]
        }


def _scene_candidates(prompt_text: str) -> list[str]:
    """从 4B 提示词里取出本幕的候选分镜区间（按 ``panel_001`` 这类标记）。"""
    found = re.findall(r"panel_(\d{3})", prompt_text)
    if not found:
        return []
    numbers = sorted({int(item) for item in found})
    return [f"panel_{number:03d}" for number in numbers]


def _make_series(tmp_path: Path) -> tuple[Path, Path]:
    """构造带记忆体 + 分镜编排的漫画目录（3 幕）。"""
    series_dir = tmp_path / "workspace" / "wt_v451"
    series_dir.mkdir(parents=True)
    bible = StoryBibleV2(
        series_id="wt_v451",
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
        plot_threads=[],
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

    vision_dir = series_dir / "episodes" / "ep_002" / "03_vision"
    vision_dir.mkdir(parents=True)
    panel_ids = [f"panel_{index:03d}" for index in range(1, 33)]
    save_model(
        VisionWindowOutput.model_validate(
            {
                "panels": [
                    {
                        "panel_id": panel_id,
                        "scene_summary": f"画面{index}",
                        "dialogues": [],
                        "sfx_list": [],
                    }
                    for index, panel_id in enumerate(panel_ids, start=1)
                ]
            }
        ),
        vision_dir / "vision.json",
    )

    board_path = series_dir / "episodes" / "ep_002" / "03_storyboard" / "storyboard.json"
    board_path.parent.mkdir(parents=True, exist_ok=True)
    save_model(
        EpisodeStoryboard.model_validate(
            {
                "episode_id": "wt_v451_ep_002",
                "source": "auto",
                "scenes": [
                    {
                        "scene_id": "sc_001",
                        "scene_index": 1,
                        "title": "第 1 幕",
                        "panel_ids": panel_ids[0:10],
                    },
                    {
                        "scene_id": "sc_002",
                        "scene_index": 2,
                        "title": "第 2 幕",
                        "panel_ids": panel_ids[10:21],
                    },
                    {
                        "scene_id": "sc_003",
                        "scene_index": 3,
                        "title": "第 3 幕",
                        "panel_ids": panel_ids[21:32],
                    },
                ],
            }
        ),
        board_path,
    )
    return series_dir, board_path


@pytest.mark.anyio
async def test_stage4b_runs_scenes_concurrently_and_retries_only_failing_scene(
    tmp_path,
) -> None:
    series_dir, board_path = _make_series(tmp_path)
    client = _ConcurrentLLM()

    script, _script_path = await s4_scriptwriter.run_stage4(
        series_dir,
        2,
        client,
        model="qwen-plus",
        episode_id="wt_v451_ep_002",
        series_title="测试漫画",
        storyboard_path=board_path,
    )

    # 三幕并发拆拍：峰值并发必须 > 1（串行就退化成旧行为）。
    assert client.max_active >= 2
    # 第 1 轮三幕 + 第 2 轮只重跑第 2 幕 = 4 次章节请求。
    assert len(client.scene_requests) == 4
    retry_candidates = client.scene_requests[-1]
    assert retry_candidates, "重跑请求必须带候选分镜"
    assert retry_candidates[0] <= "panel_021"
    assert retry_candidates[-1] >= "panel_011"
    # 已通过校验的两幕零重复请求：重跑那一轮不含第 1 / 第 3 幕的候选分镜。
    assert not any(
        candidate <= "panel_010" for candidate in retry_candidates
    ), "第 1 幕已通过校验，不该重复请求"
    assert not any(
        candidate >= "panel_022" for candidate in retry_candidates
    ), "第 3 幕已通过校验，不该重复请求"
    assert script.beats


class _FlakyChapterLLM(_ConcurrentLLM):
    """第 2 幕第一次请求直接抛异常（模拟网络抖动 / 模型报错）。"""

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        text = _text_of(messages[0])
        if "target_panel_ids" in text:
            candidates = _scene_candidates(text)
            key = candidates[0] if candidates else ""
            if "panel_011" <= key <= "panel_021":
                visits = self._scene_visits.get(key, 0)
                self._scene_visits[key] = visits + 1
                self.scene_requests.append(candidates)
                if visits == 0:
                    raise RuntimeError("模拟第 2 幕网络抖动")
                payload = self._beats_payload(candidates, second_visit=True)
                return ChatResponse(
                    content=json.dumps(payload, ensure_ascii=False), model=model
                )
        return await super().chat(
            messages, model=model, temperature=temperature, max_tokens=max_tokens, **kwargs
        )


@pytest.mark.anyio
async def test_stage4b_single_scene_exception_does_not_kill_the_episode(
    tmp_path,
) -> None:
    """某一幕直接抛异常：整话不崩，只重跑那一幕，其余幕的结果保留。"""
    series_dir, board_path = _make_series(tmp_path)
    client = _FlakyChapterLLM()

    script, _script_path = await s4_scriptwriter.run_stage4(
        series_dir,
        2,
        client,
        model="qwen-plus",
        episode_id="wt_v451_ep_002",
        series_title="测试漫画",
        storyboard_path=board_path,
    )

    # 第 1 轮三幕（其中第 2 幕抛异常）+ 第 2 轮只重跑第 2 幕 = 4 次章节请求。
    assert len(client.scene_requests) == 4
    retry_candidates = client.scene_requests[-1]
    assert retry_candidates[0] <= "panel_021" and retry_candidates[-1] >= "panel_011"
    assert not any(
        candidate <= "panel_010" for candidate in retry_candidates
    ), "第 1 幕没出错，不该重复请求"
    assert not any(
        candidate >= "panel_022" for candidate in retry_candidates
    ), "第 3 幕没出错，不该重复请求"
    # 整话仍然产出剧本（第 1 / 第 3 幕 + 重跑成功的第 2 幕）。
    assert script.beats


# ---------------------------------------------------------------------------
# Stage 7：硬件编码器探测回退 + 参数契约 + 分段缓存命中（Patch v4.51）
# ---------------------------------------------------------------------------
#: 假的 ``ffmpeg -encoders`` 输出：只有 libx264 与 VideoToolbox，**没有 nvenc**。
_FAKE_ENCODER_LISTING = (
    " Encoders:\n"
    " V....D libx264             H.264 (codec h264)\n"
    " V....D h264_videotoolbox   Video H.264 via VideoToolbox (codec h264)\n"
)


def test_hardware_encoder_auto_falls_back_to_libx264_and_args_are_encoder_safe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """硬件编码器探测全失败 → auto 回退 libx264；三档编码参数各守自己的规矩。"""
    probe_calls: list[str] = []

    def _fake_probe(ffmpeg_bin: str, encoder: str) -> bool:
        probe_calls.append(encoder)
        # 本机没有硬件编码器：只有 libx264 能过空测。
        return encoder == "libx264"

    monkeypatch.setattr(
        s7_renderer, "_ffmpeg_encoder_listing", lambda ffmpeg_bin: _FAKE_ENCODER_LISTING
    )
    monkeypatch.setattr(s7_renderer, "_encoder_probe", _fake_probe)

    s7_renderer.reset_video_encoder_cache()
    assert s7_renderer.detect_video_encoder("ffmpeg", "auto") == "libx264"
    assert "h264_videotoolbox" in probe_calls and "h264_nvenc" in probe_calls

    # 显式 libx264：直接返回，不做任何探测。
    probe_calls.clear()
    s7_renderer.reset_video_encoder_cache()
    assert s7_renderer.detect_video_encoder("ffmpeg", "libx264") == "libx264"
    assert probe_calls == []

    # 显式硬件编码器但空测失败 → 告警 + 回退 libx264。
    probe_calls.clear()
    s7_renderer.reset_video_encoder_cache()
    assert s7_renderer.detect_video_encoder("ffmpeg", "h264_videotoolbox") == "libx264"
    captured = capsys.readouterr()
    assert "警告" in captured.err and "h264_videotoolbox" in captured.err

    # libx264：沿用历史参数（码率 + aq-mode=3；无码率才回落 crf）。
    x264_args = s7_renderer._build_video_encode_args(
        "libx264",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate="5500k",
        video_bufsize="7000k",
        video_crf=17,
    )
    assert x264_args[:6] == ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "medium"]
    assert "-minrate" in x264_args and "-maxrate" in x264_args and "-bufsize" in x264_args
    assert "-x264-params" in x264_args and "aq-mode=3" in x264_args

    crf_args = s7_renderer._build_video_encode_args(
        "libx264",
        video_preset="medium",
        video_bitrate=None,
        video_maxrate=None,
        video_bufsize=None,
        video_crf=17,
    )
    assert crf_args[-2:] == ["-crf", "17"]
    assert "-b:v" not in crf_args

    # h264_videotoolbox：绝不吃 x264 专属参数；没码率时用 -q:v。
    vt_args = s7_renderer._build_video_encode_args(
        "h264_videotoolbox",
        video_preset="medium",
        video_bitrate=None,
        video_maxrate=None,
        video_bufsize=None,
        video_crf=17,
    )
    assert vt_args[:8] == [
        "-c:v",
        "h264_videotoolbox",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "high",
        "-allow_sw",
        "1",
    ]
    assert "-preset" not in vt_args and "-x264-params" not in vt_args and "-crf" not in vt_args
    assert vt_args[-2:] == ["-q:v", "65"]

    vt_br_args = s7_renderer._build_video_encode_args(
        "h264_videotoolbox",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate=None,
        video_bufsize=None,
        video_crf=None,
    )
    assert "-b:v" in vt_br_args and "3500k" in vt_br_args
    assert "-q:v" not in vt_br_args

    # h264_nvenc：用 NVENC 自己的 preset / 码率控制参数。
    nvenc_args = s7_renderer._build_video_encode_args(
        "h264_nvenc",
        video_preset="medium",
        video_bitrate="3500k",
        video_maxrate=None,
        video_bufsize=None,
        video_crf=None,
    )
    assert nvenc_args[:8] == [
        "-c:v",
        "h264_nvenc",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "p4",
        "-rc",
        "vbr",
    ]
    assert "-cq" in nvenc_args and "19" in nvenc_args
    assert "-x264-params" not in nvenc_args


def _write_wav(path: Path, seconds: float, freq: float = 440.0, amp: float = 0.25) -> None:
    """写一段单声道正弦 wav。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 44100
    frames = bytearray()
    for index in range(int(rate * seconds)):
        value = amp * math.sin(2 * math.pi * freq * index / rate)
        frames += struct.pack("<h", int(value * 32767))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


def _make_render_workspace(root: Path, *, scene_count: int = 2, duration_ms: int = 400):
    """造一话的 Stage 6 产物（时间轴 + 字幕 PNG + 面板图 + 配音 wav）。"""
    episode_dir = root / "episodes" / "ep_001"
    plan_dir = episode_dir / "06_plan"
    (plan_dir / "subtitles").mkdir(parents=True, exist_ok=True)
    (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
    (episode_dir / "05_audio").mkdir(parents=True, exist_ok=True)

    scenes: list[TimelineScene] = []
    audios: list[AudioClipMeta] = []
    subtitles: list[SubtitleLine] = []
    for index in range(scene_count):
        name = f"{index + 1:03d}"
        panel_path = episode_dir / "02_panels" / f"panel_{name}.png"
        image = Image.new("RGB", (800, 1400), (18, 22, 38))
        image.save(panel_path)
        _write_wav(episode_dir / "05_audio" / f"a{name}.wav", 0.3, 300.0 + index * 5)
        subtitle_path = plan_dir / "subtitles" / f"{index + 1:04d}.png"
        Image.new("RGBA", (1080, 1920), (255, 0, 0, 255)).save(subtitle_path)
        start = index * duration_ms
        scenes.append(
            TimelineScene(
                scene_index=index,
                beat_id=f"beat_{name}",
                panel_id=f"panel_{name}",
                image_path=f"02_panels/panel_{name}.png",
                start_ms=start,
                end_ms=start + duration_ms,
                duration_ms=duration_ms,
                motion=CameraMotion.ZOOM_IN,
            )
        )
        audios.append(
            AudioClipMeta(
                beat_id=f"beat_{name}",
                audio_path=f"a{name}.wav",
                duration_ms=300,
                pause_after_ms=100,
            )
        )
        subtitles.append(
            SubtitleLine(
                index=index + 1,
                beat_id=f"beat_{name}",
                text=f"第{index + 1}句",
                start_ms=start,
                end_ms=start + duration_ms,
            )
        )

    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=scene_count * duration_ms,
        scenes=scenes,
        audios=audios,
        subtitles=subtitles,
    )
    save_model(timeline, plan_dir / "timeline.json")
    return episode_dir, timeline


@pytest.mark.slow
def test_segment_cache_second_pass_is_all_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """真跑两遍：第二遍全部分段命中 ``_seg_cache``，零次视频编码。"""
    if shutil.which("ffmpeg") is None:
        pytest.skip("本机没有 ffmpeg，跳过真实渲染")

    episode_dir, timeline = _make_render_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"
    cache_dir = tmp_path / "out" / "_seg_cache"

    calls: list[list[str]] = []
    real_run_ffmpeg = s7_renderer.run_ffmpeg

    def _counting(args, *, ffmpeg_bin="ffmpeg", timeout_s=3600):
        calls.append(list(args))
        return real_run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin, timeout_s=timeout_s)

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _counting)

    def _render() -> None:
        s7_renderer.render_timeline(
            timeline,
            episode_dir=episode_dir,
            out_path=out_path,
            ffmpeg_bin="ffmpeg",
            work_dir=tmp_path / "work",
            video_preset="ultrafast",
            video_encoder="libx264",
        )

    _render()
    cached = sorted(cache_dir.glob("seg_v_*.mp4"))
    assert cached, "第一遍必须落盘分段缓存"
    assert all(re.fullmatch(r"seg_v_[0-9a-f]{64}\.mp4", path.name) for path in cached)
    assert sum(1 for call in calls if "-an" in call) >= 1, "分段应走纯视频流编码"
    assert out_path.is_file() and out_path.stat().st_size > 0

    calls.clear()
    _render()
    assert [call for call in calls if "-an" in call] == [], "第二遍必须全段命中缓存"
    assert sorted(cache_dir.glob("seg_v_*.mp4")) == cached
    assert out_path.is_file() and out_path.stat().st_size > 0


# ---------------------------------------------------------------------------
# 配置 API：Stage 4B 章节并发（s4Chapters）往返（Patch v4.51 收尾）
# ---------------------------------------------------------------------------
def test_config_api_exposes_and_persists_s4_chapters(tmp_path: Path) -> None:
    """GET /api/config 回显 s4Chapters；PUT 落 config.yaml 的 concurrency 段。"""
    from fastapi.testclient import TestClient

    from core.config import AppConfig, WorkspaceConfig
    from web.server import create_app

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    client = TestClient(create_app(config))

    # 默认值：4（与后端 ConcurrencyConfig.s4_chapters 一致）。
    resp = client.get("/api/config")
    assert resp.status_code == 200
    assert resp.json()["s4Chapters"] == 4

    # PUT 改成 8 → 回显 + 落盘。
    resp = client.put("/api/config", json={"s4Chapters": 8})
    assert resp.status_code == 200
    assert resp.json()["s4Chapters"] == 8
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["concurrency"]["s4_chapters"] == 8

    # 越界值直接 400，不写盘。
    for bad in (0, 17):
        resp = client.put("/api/config", json={"s4Chapters": bad})
        assert resp.status_code == 400
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["concurrency"]["s4_chapters"] == 8


@pytest.mark.anyio
async def test_stage4b_honors_chapter_concurrency_override(tmp_path) -> None:
    """Patch v4.51 收尾：chapter_concurrency=1 时章节串行，峰值并发为 1。"""
    series_dir, board_path = _make_series(tmp_path)
    client = _ConcurrentLLM()

    script, _script_path = await s4_scriptwriter.run_stage4(
        series_dir,
        2,
        client,
        model="qwen-plus",
        episode_id="wt_v451_ep_002",
        series_title="测试漫画",
        storyboard_path=board_path,
        chapter_concurrency=1,
    )

    assert client.max_active == 1, "并发上限 1 时章节必须串行"
    assert script.beats
