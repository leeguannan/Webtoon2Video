"""Patch v4.60：视频画面 / 运镜 / 字幕表现力增强的回归测试。

覆盖第三轮升级的四大子任务关键路径：

* **S3 本地 ONNX 面部焦点兜底**：缺失焦点 / 焦点落在气泡 / 焦点落在空白 → 纠偏；
  检测器不可用 → 静默跳过。
* **S7 幕间转场 xfade 的时长补偿**：重叠帧被精确补偿，音画毫秒级不漂移；
  无转场时逐字沿用历史 ``concat``。
* **S7 OpenCV 亚像素缓动引擎**：五次平滑曲线、逐帧 JPEG 烘焙、2.5D 深度视差、
  深度图磁盘缓存命中。
* **动态逐字字幕 + libass 探测**：``\\kf`` 扫色生成、事件时长不变、
  ffmpeg 有/无 libass 两条烧录路径（烧录 / PNG 降级）。

全部用例**完全离线**：不联网、不下载权重、不拉起 ffmpeg 编码。
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pytest

from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    PanelVisionInfo,
    RenderTimeline,
    SubtitleLine,
    TimelineScene,
    WordTimestamp,
)
from core.subtitle_render import build_dynamic_ass, dynamic_ass_has_karaoke
from core.vision_detector import DetectionBox, PanelDetection
from stages.s3_vision import apply_local_face_focus
from stages.s6_timeline import _assign_scene_transitions, render_dynamic_ass
from stages.s7_parts import s7_motion
from stages.s7_parts.s7_filters import build_transition_chain
from stages.s7_parts.s7_motion import (
    DepthEstimator,
    bake_motion_frames,
    motion_transform,
    probe_libass_support,
    quintic_ease_in_out,
)
from stages.s7_renderer import _render_segment

# --------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------
SAFE_W = 1020
SAFE_H = 1220
OVERLAY_X = 30
OVERLAY_Y = 180


def _write_png(path: Path, size: tuple[int, int], color: tuple[int, int, int] = (120, 90, 60)) -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _write_pattern_png(path: Path, size: tuple[int, int]) -> Path:
    """写一张有结构的图（便于断言帧内容确实变了）。"""
    from PIL import Image

    width, height = size
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    arr[:, : width // 2] = (200, 40, 40)
    arr[:, width // 2 :] = (40, 40, 200)
    arr[height // 3 : height // 2, :] = (250, 250, 250)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")
    return path


def _scene(
    index: int,
    duration_ms: int,
    *,
    transition_in: str = "none",
    transition_duration_ms: int = 0,
    start_ms: int = 0,
) -> TimelineScene:
    return TimelineScene(
        scene_index=index,
        beat_id=f"b{index}",
        panel_id=f"p_{index:03d}",
        image_path="/tmp/panel.png",
        start_ms=start_ms,
        end_ms=start_ms + duration_ms,
        duration_ms=duration_ms,
        motion=CameraMotion.ZOOM_IN,
        transition_in=transition_in,  # type: ignore[arg-type]
        transition_duration_ms=transition_duration_ms,
    )


# --------------------------------------------------------------------------
# 一、S3 智能主体焦点精修（面部兜底纠偏）
# --------------------------------------------------------------------------
class _FakeDetector:
    """替身检测器：只回放预置结果，不碰 onnxruntime。"""

    def __init__(self, *args, **kwargs) -> None:
        self.available = True
        self.detections: dict[str, PanelDetection | None] = {}
        self.calls: list[str] = []

    def detect(self, image_path, *, panel_id=None):
        key = str(panel_id or Path(image_path).stem)
        self.calls.append(key)
        return self.detections.get(key)


def _install_fake_detector(monkeypatch, detector: _FakeDetector) -> None:
    import core.vision_detector as vd

    monkeypatch.setattr(vd, "VisionDetector", lambda *a, **k: detector)


def _face(x=0.30, y=0.20, w=0.20, h=0.25, score=0.9) -> DetectionBox:
    return DetectionBox(x=x, y=y, w=w, h=h, score=score)


def _bubble(x=0.10, y=0.10, w=0.30, h=0.10) -> DetectionBox:
    return DetectionBox(x=x, y=y, w=w, h=h, score=0.8)


def test_face_focus_corrects_missing_focus_region(tmp_path, monkeypatch) -> None:
    """面板没有 focus_region → 锚定主面部框（外扩成头肩构图）。"""
    panels_dir = tmp_path / "02_panels"
    _write_png(panels_dir / "p_001.png", (120, 160))
    detector = _FakeDetector()
    detector.detections["p_001"] = PanelDetection(
        panel_id="p_001",
        faces=(_face(),),
        text_bubbles=(),
    )
    _install_fake_detector(monkeypatch, detector)

    panel = PanelVisionInfo(panel_id="p_001", scene_summary="测试")
    assert panel.focus_region is None

    corrected = apply_local_face_focus(
        [panel],
        panels_dir=panels_dir,
        face_model_path="/models/face.onnx",
    )

    assert corrected == 1
    assert panel.focus_region is not None
    x1, y1, x2, y2 = panel.focus_region
    # 焦点框必须罩住脸（外扩后更大），且不越界。
    assert x1 <= 0.30 and x2 >= 0.50
    assert y1 <= 0.20 and y2 >= 0.45
    assert 0.0 <= x1 < x2 <= 1.0
    assert 0.0 <= y1 < y2 <= 1.0


def test_face_focus_corrects_when_center_inside_bubble(tmp_path, monkeypatch) -> None:
    """VLM 焦点中心落在对白气泡里 → 改锚主面部。"""
    panels_dir = tmp_path / "02_panels"
    _write_png(panels_dir / "p_001.png", (120, 160))
    detector = _FakeDetector()
    detector.detections["p_001"] = PanelDetection(
        panel_id="p_001",
        faces=(_face(),),
        text_bubbles=(_bubble(),),
    )
    _install_fake_detector(monkeypatch, detector)

    panel = PanelVisionInfo(
        panel_id="p_001",
        scene_summary="测试",
        focus_region=(0.10, 0.10, 0.40, 0.20),
    )
    corrected = apply_local_face_focus([panel], panels_dir=panels_dir)

    assert corrected == 1
    assert panel.focus_region is not None
    assert panel.focus_region[0] < 0.30  # 已离开气泡区


def test_face_focus_keeps_valid_focus(tmp_path, monkeypatch) -> None:
    """焦点已经罩住主面部 → 不动它（零误伤）。"""
    panels_dir = tmp_path / "02_panels"
    _write_png(panels_dir / "p_001.png", (120, 160))
    detector = _FakeDetector()
    detector.detections["p_001"] = PanelDetection(
        panel_id="p_001",
        faces=(_face(),),
        text_bubbles=(_bubble(),),
    )
    _install_fake_detector(monkeypatch, detector)

    original = (0.28, 0.18, 0.52, 0.47)
    panel = PanelVisionInfo(
        panel_id="p_001",
        scene_summary="测试",
        focus_region=original,
    )
    corrected = apply_local_face_focus([panel], panels_dir=panels_dir)

    assert corrected == 0
    assert panel.focus_region == original


def test_face_focus_skips_when_detector_unavailable(tmp_path, monkeypatch) -> None:
    """检测器不可用（缺 onnxruntime / 缺模型）→ 静默返回 0，不抛异常。"""
    panels_dir = tmp_path / "02_panels"
    _write_png(panels_dir / "p_001.png", (120, 160))
    detector = _FakeDetector()
    detector.available = False
    _install_fake_detector(monkeypatch, detector)

    panel = PanelVisionInfo(panel_id="p_001", scene_summary="测试")
    assert apply_local_face_focus([panel], panels_dir=panels_dir) == 0
    assert panel.focus_region is None


def test_face_focus_skips_when_no_face_found(tmp_path, monkeypatch) -> None:
    """没检测到脸 → 不纠偏（不凭空造焦点）。"""
    panels_dir = tmp_path / "02_panels"
    _write_png(panels_dir / "p_001.png", (120, 160))
    detector = _FakeDetector()
    detector.detections["p_001"] = PanelDetection(
        panel_id="p_001",
        faces=(),
        text_bubbles=(_bubble(),),
    )
    _install_fake_detector(monkeypatch, detector)

    panel = PanelVisionInfo(panel_id="p_001", scene_summary="测试")
    assert apply_local_face_focus([panel], panels_dir=panels_dir) == 0
    assert panel.focus_region is None


# --------------------------------------------------------------------------
# 二、S7 正文镜头间轻量转场（FFmpeg xfade + 重叠帧补偿）
# --------------------------------------------------------------------------
def test_transition_chain_without_transition_is_legacy_concat() -> None:
    """一个转场都没有 → 逐字沿用历史 concat（行为零变化）。"""
    scenes = [_scene(0, 1000), _scene(1, 900, start_ms=1000)]
    chains, label = build_transition_chain(scenes, fps=30, out_label="vcat")

    assert label == "vcat"
    assert chains == ["[s0][s1]concat=n=2:v=1:a=0[vcat]"]


def test_transition_chain_uses_xfade_with_duration_compensation() -> None:
    """跨幕转场 → xfade + tpad 补偿，且 offset 落在累计时长上。"""
    scenes = [
        _scene(0, 1000),
        _scene(1, 800, transition_in="fadeblack", transition_duration_ms=250, start_ms=1000),
    ]
    chains, label = build_transition_chain(scenes, fps=30, out_label="vcat")
    text = ";".join(chains)

    assert "xfade=transition=fadeblack:duration=0.250:offset=1.000" in text
    # 左侧补长转场时长：xfade 会吃掉重叠帧，tpad 把它补回来 → 输出总长不变。
    assert "tpad=stop_duration=0.250:stop_mode=clone" in text
    assert label == "vcat"


def test_transition_chain_preserves_total_duration() -> None:
    """每次 xfade 都必须有等长 tpad —— 输出总长 == 原始场景时长之和。"""
    scenes = [
        _scene(0, 1000),
        _scene(1, 800, transition_in="fadeblack", transition_duration_ms=250, start_ms=1000),
        _scene(2, 600, transition_in="fadewhite", transition_duration_ms=200, start_ms=1800),
    ]
    chains, _label = build_transition_chain(scenes, fps=30, out_label="vcat")
    text = ";".join(chains)

    xfades = re.findall(
        r"xfade=transition=(\w+):duration=([0-9.]+):offset=([0-9.]+)", text
    )
    tpads = re.findall(r"tpad=stop_duration=([0-9.]+):stop_mode=clone", text)

    assert len(xfades) == 2
    assert len(tpads) == 2
    for (_kind, duration, _offset), tpad in zip(xfades, tpads):
        # 补偿量必须与重叠帧时长一致，否则音画会漂。
        assert duration == tpad

    # offset 落在「累计原始时长」上：第一处 1000ms，第二处 1800ms。
    assert float(xfades[0][2]) == pytest.approx(1.0, abs=1e-6)
    assert float(xfades[1][2]) == pytest.approx(1.8, abs=1e-6)


def test_transition_chain_mixes_hard_cut_and_transition() -> None:
    """硬切与转场混排 → 硬切走 concat=n=2，转场走 xfade。"""
    scenes = [
        _scene(0, 1000),
        _scene(1, 700, start_ms=1000),
        _scene(2, 600, transition_in="dissolve", transition_duration_ms=300, start_ms=1700),
    ]
    chains, _label = build_transition_chain(scenes, fps=30, out_label="vcat")
    text = ";".join(chains)

    assert "concat=n=2:v=1:a=0" in text
    assert "xfade=transition=dissolve:duration=0.300:offset=1.700" in text


def test_transition_chain_first_scene_never_transitions() -> None:
    """第一个场景没有「入点」，即使配了转场也不生效。"""
    scenes = [
        _scene(0, 1000, transition_in="fadeblack", transition_duration_ms=250),
        _scene(1, 800, start_ms=1000),
    ]
    chains, _label = build_transition_chain(scenes, fps=30, out_label="vcat")
    assert chains == ["[s0][s1]concat=n=2:v=1:a=0[vcat]"]


# --------------------------------------------------------------------------
# 二之二、Stage 6 的转场分配（决定，不执行）
# --------------------------------------------------------------------------
def _beat(beat_id: str, *, scene_id: str = "", narration_text: str = "", sfx_cue: str = "", focus_hint: str = ""):
    from types import SimpleNamespace

    return SimpleNamespace(
        beat_id=beat_id,
        scene_id=scene_id,
        narration_text=narration_text,
        sfx_cue=sfx_cue,
        focus_hint=focus_hint,
    )


def test_assign_scene_transitions_across_scenes_uses_default_kind() -> None:
    """跨幕 → 默认 fadeblack，时长向下对齐帧栅格。"""
    scenes = [_scene(0, 1200), _scene(1, 900, start_ms=1200)]
    beats = {
        "b0": _beat("b0", scene_id="sc1"),
        "b1": _beat("b1", scene_id="sc2"),
    }
    _assign_scene_transitions(
        scenes, beats_by_id=beats, default_kind="fadeblack", duration_ms=250, fps=30
    )

    assert scenes[0].transition_in == "none"
    assert scenes[1].transition_in == "fadeblack"
    assert 0 < scenes[1].transition_duration_ms <= 250
    assert scenes[1].transition_duration_ms % 33 == 0  # 30fps 的帧栅格


def test_assign_scene_transitions_keeps_hard_cut_within_same_beat() -> None:
    """同一 beat 内部（一句多格）→ 硬切。"""
    scenes = [_scene(0, 800), _scene(1, 700, start_ms=800)]
    scenes[1].beat_id = "b0"
    beats = {"b0": _beat("b0", scene_id="sc1")}
    _assign_scene_transitions(scenes, beats_by_id=beats)

    assert scenes[1].transition_in == "none"
    assert scenes[1].transition_duration_ms == 0


def test_assign_scene_transitions_keeps_hard_cut_for_pan_relay() -> None:
    """接力扫镜 → 硬切（转场会打断行程）。"""
    scenes = [_scene(0, 800), _scene(1, 700, start_ms=800)]
    scenes[0].pan_start_ratio = 0.0
    scenes[0].pan_end_ratio = 0.5
    beats = {
        "b0": _beat("b0", scene_id="sc1"),
        "b1": _beat("b1", scene_id="sc2"),
    }
    _assign_scene_transitions(scenes, beats_by_id=beats)

    assert scenes[1].transition_in == "none"


def test_assign_scene_transitions_keeps_hard_cut_for_action_beats() -> None:
    """高燃动作连招 → 硬切。"""
    scenes = [_scene(0, 800), _scene(1, 700, start_ms=800)]
    beats = {
        "b0": _beat("b0", scene_id="sc1"),
        "b1": _beat("b1", scene_id="sc2", sfx_cue="crash"),
    }
    _assign_scene_transitions(scenes, beats_by_id=beats)

    assert scenes[1].transition_in == "none"


def test_assign_scene_transitions_uses_memory_kind_for_flashback_turn() -> None:
    """回忆 / 独白转折 → 亮场转场 fadewhite。"""
    scenes = [_scene(0, 800), _scene(1, 700, start_ms=800)]
    beats = {
        "b0": _beat("b0", scene_id="sc1"),
        "b1": _beat("b1", scene_id="sc2", narration_text="他忽然想起当年那场雨"),
    }
    _assign_scene_transitions(
        scenes,
        beats_by_id=beats,
        default_kind="fadeblack",
        memory_kind="fadewhite",
    )

    assert scenes[1].transition_in == "fadewhite"


def test_assign_scene_transitions_drops_when_duration_below_one_frame() -> None:
    """转场时长不足一帧 → 退回硬切（不产生半帧）。"""
    scenes = [_scene(0, 1200), _scene(1, 10, start_ms=1200)]
    beats = {
        "b0": _beat("b0", scene_id="sc1"),
        "b1": _beat("b1", scene_id="sc2"),
    }
    _assign_scene_transitions(scenes, beats_by_id=beats, duration_ms=250, fps=30)

    assert scenes[1].transition_in == "none"
    assert scenes[1].transition_duration_ms == 0


# --------------------------------------------------------------------------
# 五、配置透出：开关与权重路径能落盘、能回显（前端不白填）
# --------------------------------------------------------------------------
def _client(tmp_path):
    from fastapi.testclient import TestClient

    from core.config import AppConfig, WorkspaceConfig
    from web.server import create_app

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path / "ws"))
    return TestClient(create_app(config))


def test_config_payload_exposes_v460_switches(tmp_path) -> None:
    """``GET /api/config`` 暴露全部 v4.60 开关与路径字段（默认值 = 关 / 空）。"""
    with _client(tmp_path) as client:
        payload = client.get("/api/config").json()

    assert payload["enableLocalFaceFocus"] is False
    assert payload["localFaceModelPath"] == ""
    assert payload["localTextDetectorModelPath"] == ""
    assert payload["enableSceneTransitions"] is False
    assert payload["sceneTransitionDefault"] == "fadeblack"
    assert payload["sceneTransitionDurationMs"] == 250
    assert payload["enableSubpixelMotion"] is False
    assert payload["enableDepthParallax"] is False
    assert payload["depthModelPath"] == ""
    assert payload["depthParallaxStrength"] == pytest.approx(0.012)
    assert payload["enableDynamicSubtitles"] is False


def test_put_config_persists_v460_switches(tmp_path) -> None:
    """``PUT /api/config`` 能把 v4.60 开关与路径写进配置并回显。"""
    with _client(tmp_path) as client:
        response = client.put(
            "/api/config",
            json={
                "enableLocalFaceFocus": True,
                "localFaceModelPath": "/models/face.onnx",
                "localTextDetectorModelPath": "/models/text.onnx",
                "enableSceneTransitions": True,
                "sceneTransitionDefault": "dissolve",
                "sceneTransitionDurationMs": 400,
                "enableSubpixelMotion": True,
                "enableDepthParallax": True,
                "depthModelPath": "/models/depth.onnx",
                "depthParallaxStrength": 0.03,
                "enableDynamicSubtitles": True,
            },
        )
        assert response.status_code == 200
        payload = client.get("/api/config").json()

    assert payload["enableLocalFaceFocus"] is True
    assert payload["localFaceModelPath"] == "/models/face.onnx"
    assert payload["localTextDetectorModelPath"] == "/models/text.onnx"
    assert payload["enableSceneTransitions"] is True
    assert payload["sceneTransitionDefault"] == "dissolve"
    assert payload["sceneTransitionDurationMs"] == 400
    assert payload["enableSubpixelMotion"] is True
    assert payload["enableDepthParallax"] is True
    assert payload["depthModelPath"] == "/models/depth.onnx"
    assert payload["depthParallaxStrength"] == pytest.approx(0.03)
    assert payload["enableDynamicSubtitles"] is True


def test_put_config_rejects_out_of_range_values(tmp_path) -> None:
    """越界值直接 400（转场时长 / 视差强度），不让脏值落盘。"""
    with _client(tmp_path) as client:
        too_long = client.put("/api/config", json={"sceneTransitionDurationMs": 99999})
        assert too_long.status_code == 400
        too_strong = client.put("/api/config", json={"depthParallaxStrength": 0.9})
        assert too_strong.status_code == 400


def test_put_config_can_clear_model_paths(tmp_path) -> None:
    """空串也能落盘 = 能清空权重路径（关掉本地检测）。"""
    with _client(tmp_path) as client:
        client.put("/api/config", json={"localFaceModelPath": "/models/face.onnx"})
        client.put("/api/config", json={"localFaceModelPath": ""})
        payload = client.get("/api/config").json()
    assert payload["localFaceModelPath"] == ""


def test_put_config_can_switch_ffmpeg_binary(tmp_path) -> None:
    """``ffmpegBin`` 能落盘（切 ffmpeg-full 才有 libass 烧录能力）；留空回落到 "ffmpeg"。"""
    with _client(tmp_path) as client:
        response = client.put(
            "/api/config",
            json={"ffmpegBin": "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"},
        )
        assert response.status_code == 200
        assert (
            client.get("/api/config").json()["ffmpegBin"]
            == "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
        )
        client.put("/api/config", json={"ffmpegBin": ""})
        # 空串 = 沿用 PATH 里的 ffmpeg（落盘成 "ffmpeg"，空路径会让子进程起不来）
        assert client.get("/api/config").json()["ffmpegBin"] == "ffmpeg"


def test_real_pysubs2_branch_is_used_not_silently_downgraded() -> None:
    """装了 pysubs2 时必须真的走 pysubs2 分支（防 API 变更导致的静默降级）。

    历史缺陷：pysubs2 1.x 的颜色类是 ``Color``、事件类是 ``SSAEvent``，
    序列化必须用 ``to_string("ass")``——写成旧名会抛异常并降级成纯 Python，
    功能看起来正常（\\kf 一样在），但声明的依赖等于没生效。
    """
    pytest.importorskip("pysubs2")
    from core import subtitle_render

    line = SubtitleLine(
        index=1, beat_id="b1", text="这是动态逐字字幕测试", start_ms=0, end_ms=3000
    )
    words = [
        WordTimestamp(text=ch, start_ms=i * 300, end_ms=(i + 1) * 300)
        for i, ch in enumerate("这是动态逐字字幕测试")
    ]
    ass = subtitle_render.build_dynamic_ass(
        [line], word_timestamps_by_beat={"b1": words}, width=1080, height=1920
    )
    assert "pysubs2" in ass, "应当由 pysubs2 序列化，而不是降级到纯 Python 实现"
    assert "[V4+ Styles]" in ass
    assert subtitle_render.dynamic_ass_has_karaoke(ass) is True


def test_real_pysubs2_matches_pure_python_semantics(monkeypatch) -> None:
    """真实 pysubs2 分支与纯 Python 兜底分支的事件时间 / 文本必须完全一致。"""
    pytest.importorskip("pysubs2")
    from core import subtitle_render

    line = SubtitleLine(
        index=1, beat_id="b1", text="你好世界", start_ms=1000, end_ms=2500
    )
    words = [
        WordTimestamp(text=ch, start_ms=1000 + i * 300, end_ms=1000 + (i + 1) * 300)
        for i, ch in enumerate("你好世界")
    ]
    ass_pysubs2 = subtitle_render.build_dynamic_ass(
        [line], word_timestamps_by_beat={"b1": words}
    )
    monkeypatch.setattr(subtitle_render, "pysubs2", None)
    ass_fallback = subtitle_render.build_dynamic_ass(
        [line], word_timestamps_by_beat={"b1": words}
    )

    def dialogue(ass_text: str) -> str:
        rows = [line for line in ass_text.splitlines() if line.startswith("Dialogue")]
        assert len(rows) == 1
        return rows[0]

    assert dialogue(ass_pysubs2) == dialogue(ass_fallback)


# --------------------------------------------------------------------------
# 三、S7 亚像素平滑运镜 + 2.5D 景深视差
# --------------------------------------------------------------------------
def test_quintic_ease_in_out_is_monotonic_and_bounded() -> None:
    """五次平滑曲线：端点精确、中点 0.5、单调递增。"""
    assert quintic_ease_in_out(0.0) == pytest.approx(0.0)
    assert quintic_ease_in_out(1.0) == pytest.approx(1.0)
    assert quintic_ease_in_out(0.5) == pytest.approx(0.5)
    values = [quintic_ease_in_out(i / 20) for i in range(21)]
    assert all(b >= a for a, b in zip(values, values[1:]))
    # 越界输入被夹到 [0, 1]
    assert quintic_ease_in_out(-3.0) == pytest.approx(0.0)
    assert quintic_ease_in_out(7.0) == pytest.approx(1.0)


def test_motion_transform_amplitude_matches_legacy_zoompan() -> None:
    """亚像素引擎的幅度与历史 zoompan 表达式对齐（构图不变、轨迹更平滑）。"""
    zoom_in_start = motion_transform("zoom_in", 0.0, safe_w=SAFE_W, safe_h=SAFE_H)
    zoom_in_end = motion_transform("zoom_in", 1.0, safe_w=SAFE_W, safe_h=SAFE_H)
    assert zoom_in_start.zoom == pytest.approx(1.0)
    assert zoom_in_end.zoom == pytest.approx(1.08)

    zoom_out_start = motion_transform("zoom_out", 0.0, safe_w=SAFE_W, safe_h=SAFE_H)
    zoom_out_end = motion_transform("zoom_out", 1.0, safe_w=SAFE_W, safe_h=SAFE_H)
    assert zoom_out_start.zoom == pytest.approx(1.08)
    assert zoom_out_end.zoom == pytest.approx(1.0)


def test_bake_motion_frames_writes_expected_frame_sequence(tmp_path) -> None:
    """逐帧烘焙：帧数、尺寸、命名都对，且帧内容确实在动。"""
    source = _write_pattern_png(tmp_path / "panel.png", (600, 900))
    background = _write_png(tmp_path / "bg.png", (1080, 1920), color=(20, 20, 30))

    frames = bake_motion_frames(
        image_path=source,
        background_path=background,
        motion="zoom_in",
        frames=5,
        safe_w=SAFE_W,
        safe_h=SAFE_H,
        overlay_x=OVERLAY_X,
        overlay_y=OVERLAY_Y,
        out_dir=tmp_path / "frames",
    )

    assert frames is not None
    assert len(frames) == 5
    assert frames[0].name == "frame_000000.jpg"
    assert frames[-1].name == "frame_000004.jpg"
    for path in frames:
        assert path.is_file() and path.stat().st_size > 0

    from PIL import Image

    with Image.open(frames[0]) as img:
        assert img.size == (SAFE_W, SAFE_H)

    # 推镜过程中画面必须变化（否则等于没做运镜）。
    assert frames[0].read_bytes() != frames[-1].read_bytes()


def test_bake_motion_frames_requires_background(tmp_path) -> None:
    """没有背景就无法做 alpha 合成 → 返回 None，调用方回退 zoompan。"""
    source = _write_pattern_png(tmp_path / "panel.png", (600, 900))
    frames = bake_motion_frames(
        image_path=source,
        background_path=None,
        motion="zoom_in",
        frames=3,
        safe_w=SAFE_W,
        safe_h=SAFE_H,
        overlay_x=OVERLAY_X,
        overlay_y=OVERLAY_Y,
        out_dir=tmp_path / "frames",
    )
    assert frames is None


def test_bake_motion_frames_applies_depth_parallax(tmp_path) -> None:
    """有深度图 vs 无深度图 → 画面不同（2.5D 视差确实生效）。"""
    source = _write_pattern_png(tmp_path / "panel.png", (600, 900))
    background = _write_png(tmp_path / "bg.png", (1080, 1920), color=(20, 20, 30))

    plain = bake_motion_frames(
        image_path=source,
        background_path=background,
        motion="breathing",
        frames=3,
        safe_w=SAFE_W,
        safe_h=SAFE_H,
        overlay_x=OVERLAY_X,
        overlay_y=OVERLAY_Y,
        out_dir=tmp_path / "plain",
    )
    assert plain is not None

    depth = np.zeros((SAFE_H, SAFE_W), dtype=np.float32)
    depth[:, : SAFE_W // 2] = 1.0  # 左半近景、右半远景

    with_depth = bake_motion_frames(
        image_path=source,
        background_path=background,
        motion="breathing",
        frames=3,
        safe_w=SAFE_W,
        safe_h=SAFE_H,
        overlay_x=OVERLAY_X,
        overlay_y=OVERLAY_Y,
        out_dir=tmp_path / "depth",
        depth_map=depth,
        depth_strength=0.05,
    )
    assert with_depth is not None
    assert plain[-1].read_bytes() != with_depth[-1].read_bytes()


class _FakeOrtSession:
    """最小 ONNX session 替身：记录调用次数，返回固定深度图。"""

    def __init__(self) -> None:
        self.run_calls = 0

    def get_inputs(self):
        class _Input:
            name = "pixel_values"

        return [_Input()]

    def run(self, _outputs, _feed):
        self.run_calls += 1
        return [np.linspace(0.0, 1.0, 16 * 16, dtype=np.float32).reshape(1, 1, 16, 16)]


def test_depth_estimator_caches_npy_and_hits_cache(tmp_path) -> None:
    """深度图只推理一次并落盘 {panel_id}.npy；第二次直接命中缓存。"""
    model = tmp_path / "depth.onnx"
    model.write_bytes(b"fake-onnx")
    cache_dir = tmp_path / "depth_cache"
    image = _write_png(tmp_path / "panel.png", (64, 64))

    session = _FakeOrtSession()
    estimator = DepthEstimator(model, cache_dir=cache_dir, session=session)
    assert estimator.available is True

    first = estimator.estimate(image, "p_001")
    assert first is not None
    assert first.ndim == 2
    assert float(first.min()) == pytest.approx(0.0)
    assert float(first.max()) == pytest.approx(1.0)
    assert session.run_calls == 1
    assert (cache_dir / "p_001.npy").is_file()

    second = estimator.estimate(image, "p_001")
    assert second is not None
    assert session.run_calls == 1  # 缓存命中，没有重复推理


def test_depth_estimator_without_model_is_unavailable(tmp_path) -> None:
    """模型文件缺失 → available=False、estimate 返回 None（静默降级）。"""
    estimator = DepthEstimator(tmp_path / "missing.onnx", cache_dir=tmp_path / "cache")
    assert estimator.available is False
    assert estimator.estimate(tmp_path / "nope.png", "p_001") is None


# --------------------------------------------------------------------------
# 四、动态逐字字幕（pysubs2 + \kf）与 libass 探测 / 降级
# --------------------------------------------------------------------------
def _subtitle_line(
    index: int = 1,
    text: str = "他一把抓住门把手",
    start_ms: int = 0,
    end_ms: int = 1500,
) -> SubtitleLine:
    return SubtitleLine(
        index=index,
        beat_id="b1",
        text=text,
        start_ms=start_ms,
        end_ms=end_ms,
    )


def test_build_dynamic_ass_emits_karaoke_when_word_timestamps_exist() -> None:
    """有字级时间戳 → 生成 {\\kf} 逐字扫色。"""
    words = [
        WordTimestamp(text="他", start_ms=0, end_ms=400),
        WordTimestamp(text="一把", start_ms=400, end_ms=800),
        WordTimestamp(text="抓住", start_ms=800, end_ms=1200),
        WordTimestamp(text="门把手", start_ms=1200, end_ms=1500),
    ]
    ass = build_dynamic_ass(
        [_subtitle_line()],
        word_timestamps_by_beat={"b1": words},
        width=1080,
        height=1920,
    )

    assert "\\kf" in ass
    assert dynamic_ass_has_karaoke(ass) is True
    assert "\\fad(80,80)" in ass


def test_build_dynamic_ass_without_word_timestamps_has_no_karaoke() -> None:
    """没有字级时间戳 → 退化为整句事件，不产 \\kf（与旧静态 ASS 兼容）。"""
    ass = build_dynamic_ass(
        [_subtitle_line()],
        word_timestamps_by_beat={},
        width=1080,
        height=1920,
    )
    assert "\\kf" not in ass
    assert dynamic_ass_has_karaoke(ass) is False


def test_build_dynamic_ass_keeps_event_duration() -> None:
    """切分只发生在正文内部：事件 Start/End 恒等于原字幕时长。"""
    words = [
        WordTimestamp(text="他", start_ms=0, end_ms=700),
        WordTimestamp(text="抓住", start_ms=700, end_ms=1500),
    ]
    ass = build_dynamic_ass(
        [_subtitle_line(start_ms=1000, end_ms=2500)],
        word_timestamps_by_beat={"b1": words},
        width=1080,
        height=1920,
    )
    dialogue = [line for line in ass.splitlines() if line.startswith("Dialogue:")][0]
    parts = dialogue.split(",")
    start_cs = parts[1]
    end_cs = parts[2]

    def _to_ms(stamp: str) -> int:
        hours, minutes, seconds = stamp.split(":")
        return int(hours) * 3600000 + int(minutes) * 60000 + int(float(seconds) * 1000)

    assert _to_ms(end_cs) - _to_ms(start_cs) == 1500


def test_build_dynamic_ass_never_leads_line_with_punctuation() -> None:
    """中文避头尾禁则：折行后标点绝不孤立出现在行首。"""
    text = "他一边说着，一边把门把手拧开，"
    text = text + "而屋里的那个人只是冷冷地看着他。"
    ass = build_dynamic_ass(
        [_subtitle_line(text=text)],
        word_timestamps_by_beat={},
        width=1080,
        height=1920,
        font_size=64,
    )
    dialogue = [line for line in ass.splitlines() if line.startswith("Dialogue:")][0]
    body = dialogue.split(",", 9)[-1]
    plain = re.sub(r"\{[^}]*\}", "", body).replace(r"\N", "\n")
    forbidden = "，。！？、；：）】》”"
    for line in plain.split("\n"):
        if line.strip():
            assert line.strip()[0] not in forbidden


def test_render_dynamic_ass_uses_beat_word_timestamps() -> None:
    """Stage 6 的 render_dynamic_ass 能把 beat 的字级时间戳喂进 ASS。"""
    timeline = RenderTimeline(
        episode_id="ep_001",
        aspect_ratio="9:16",
        width=1080,
        height=1920,
        fps=30,
        total_duration_ms=2000,
        scenes=[],
        audios=[
            AudioClipMeta(
                beat_id="b1",
                audio_path="/tmp/a.mp3",
                duration_ms=1500,
                pause_after_ms=0,
                word_timestamps=[
                    WordTimestamp(text="他", start_ms=0, end_ms=600),
                    WordTimestamp(text="抓住", start_ms=600, end_ms=1500),
                ],
            )
        ],
        subtitles=[_subtitle_line()],
        sfx_events=[],
    )
    ass = render_dynamic_ass(timeline)
    assert ass is not None
    assert dynamic_ass_has_karaoke(ass) is True


def test_render_dynamic_ass_returns_none_without_timestamps() -> None:
    """没有字级时间戳时不产 \\kf（且不抛异常）。"""
    timeline = RenderTimeline(
        episode_id="ep_001",
        aspect_ratio="9:16",
        width=1080,
        height=1920,
        fps=30,
        total_duration_ms=2000,
        scenes=[],
        audios=[],
        subtitles=[_subtitle_line()],
        sfx_events=[],
    )
    ass = render_dynamic_ass(timeline)
    assert ass is not None
    assert dynamic_ass_has_karaoke(ass) is False


def _probe_output(stdout: str):
    class _Proc:
        def __init__(self, text: str) -> None:
            self.stdout = text
            self.stderr = ""
            self.returncode = 0

    return _Proc(stdout)


def test_probe_libass_support_detects_ass_filter(monkeypatch) -> None:
    """ffmpeg 滤镜表里有 ass → 判定为支持。"""
    s7_motion.clear_libass_probe_cache()
    monkeypatch.setattr(
        s7_motion.subprocess,
        "run",
        lambda *a, **k: _probe_output(
            " Filters:\n"
            "  ... ass                V->V       Render ASS subtitles\n"
            "  ... subtitles           V->V       Render subtitles\n"
        ),
    )
    assert probe_libass_support("/opt/homebrew/bin/ffmpeg") is True
    s7_motion.clear_libass_probe_cache()


def test_probe_libass_support_without_ass_filter(monkeypatch) -> None:
    """滤镜表里没有 ass/subtitles → 判定为不支持（走 PNG 降级）。"""
    s7_motion.clear_libass_probe_cache()
    monkeypatch.setattr(
        s7_motion.subprocess,
        "run",
        lambda *a, **k: _probe_output(" Filters:\n  ... overlay  V->V  Overlay\n"),
    )
    assert probe_libass_support("/opt/homebrew/bin/ffmpeg") is False
    s7_motion.clear_libass_probe_cache()


def test_probe_libass_support_swallows_errors(monkeypatch) -> None:
    """ffmpeg 不存在 / 抛异常 → 返回 False，绝不冒泡。"""
    s7_motion.clear_libass_probe_cache()

    def _boom(*a, **k):
        raise OSError("no such file")

    monkeypatch.setattr(s7_motion.subprocess, "run", _boom)
    assert probe_libass_support("/nonexistent/ffmpeg") is False
    s7_motion.clear_libass_probe_cache()


def _segment_fixture(tmp_path: Path):
    """造一套最小可渲染的分段素材。"""
    timeline = RenderTimeline(
        episode_id="ep_001",
        aspect_ratio="9:16",
        width=1080,
        height=1920,
        fps=30,
        total_duration_ms=1000,
        scenes=[_scene(0, 1000)],
        audios=[],
        subtitles=[_subtitle_line()],
        sfx_events=[],
    )
    bg = _write_png(tmp_path / "bg.png", (1080, 1920))
    fg = _write_png(tmp_path / "fg.png", (600, 900))
    sub_png = _write_png(tmp_path / "sub.png", (400, 120), color=(250, 250, 250))
    voice = tmp_path / "voice.mp3"
    voice.write_bytes(b"fake-audio")
    return timeline, bg, fg, sub_png, voice


def _render_with_captured_args(tmp_path, monkeypatch, *, libass: bool):
    import stages.s7_renderer as s7_renderer

    captured: dict[str, list[str]] = {}

    def _fake_run_ffmpeg(args, ffmpeg_bin="ffmpeg"):
        captured["args"] = list(args)
        Path(args[-1]).write_bytes(b"fake-mp4")
        return 0

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _fake_run_ffmpeg)
    monkeypatch.setattr(s7_renderer, "probe_libass_support", lambda _bin: libass)

    timeline, bg, fg, sub_png, voice = _segment_fixture(tmp_path)
    out_path = tmp_path / "seg.mp4"
    _render_segment(
        timeline=timeline,
        scenes=timeline.scenes,
        backgrounds=[bg],
        foregrounds=[fg],
        subtitles=[(timeline.subtitles[0], sub_png, 30, 1500)],
        seg_start_ms=0,
        seg_len_ms=1000,
        voice_path=voice,
        bgm_path=None,
        fps=30,
        width=1080,
        height=1920,
        background_blur=40,
        background_darken=0.55,
        out_path=out_path,
        ffmpeg_bin="ffmpeg",
        enable_dynamic_subtitles=True,
    )
    return captured["args"]


def test_render_segment_falls_back_to_png_when_no_libass(tmp_path, monkeypatch) -> None:
    """ffmpeg 不含 libass → 自动回退 PNG overlay（观感不变）。"""
    args = _render_with_captured_args(tmp_path, monkeypatch, libass=False)
    filter_complex = args[args.index("-filter_complex") + 1]

    assert "ass=filename=" not in filter_complex
    # 字幕 PNG 仍在输入列表里，且以 overlay 方式逐条贴上去。
    assert str(tmp_path / "sub.png") in args
    assert "format=rgba[sub0]" in filter_complex
    assert "[vsub0]" in filter_complex


def test_render_segment_burns_ass_when_libass_available(tmp_path, monkeypatch) -> None:
    """ffmpeg 含 libass → 单个 ass= 滤镜烧录，PNG overlay 输入被省掉。"""
    args = _render_with_captured_args(tmp_path, monkeypatch, libass=True)
    filter_complex = args[args.index("-filter_complex") + 1]

    assert "ass=filename=" in filter_complex
    # 字幕 PNG 不再作为输入（省掉一路透明 PNG overlay）。
    assert str(tmp_path / "sub.png") not in args
    assert "format=rgba[sub0]" not in filter_complex


def test_render_segment_keeps_legacy_behaviour_without_dynamic_subtitles(
    tmp_path, monkeypatch
) -> None:
    """动态字幕关闭 → 字幕 PNG overlay 路径逐字不变（历史行为兼容）。"""
    import stages.s7_renderer as s7_renderer

    captured: dict[str, list[str]] = {}

    def _fake_run_ffmpeg(args, ffmpeg_bin="ffmpeg"):
        captured["args"] = list(args)
        Path(args[-1]).write_bytes(b"fake-mp4")
        return 0

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _fake_run_ffmpeg)
    monkeypatch.setattr(s7_renderer, "probe_libass_support", lambda _bin: True)

    timeline, bg, fg, sub_png, voice = _segment_fixture(tmp_path)
    out_path = tmp_path / "seg.mp4"
    _render_segment(
        timeline=timeline,
        scenes=timeline.scenes,
        backgrounds=[bg],
        foregrounds=[fg],
        subtitles=[(timeline.subtitles[0], sub_png, 30, 1500)],
        seg_start_ms=0,
        seg_len_ms=1000,
        voice_path=voice,
        bgm_path=None,
        fps=30,
        width=1080,
        height=1920,
        background_blur=40,
        background_darken=0.55,
        out_path=out_path,
        ffmpeg_bin="ffmpeg",
    )
    filter_complex = captured["args"][captured["args"].index("-filter_complex") + 1]
    assert "overlay=" in filter_complex
    assert "ass=filename=" not in filter_complex


def test_render_segment_uses_baked_motion_frame_sequence(tmp_path, monkeypatch) -> None:
    """亚像素引擎烘焙过的场景 → 前景输入换成帧序列（输入数量不变）。"""
    import stages.s7_renderer as s7_renderer

    captured: dict[str, list[str]] = {}

    def _fake_run_ffmpeg(args, ffmpeg_bin="ffmpeg"):
        captured["args"] = list(args)
        Path(args[-1]).write_bytes(b"fake-mp4")
        return 0

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _fake_run_ffmpeg)

    timeline, bg, fg, sub_png, voice = _segment_fixture(tmp_path)
    frames_dir = tmp_path / "motion_frames" / "scene_0000"
    frames_dir.mkdir(parents=True, exist_ok=True)
    _write_png(frames_dir / "frame_000000.jpg", (SAFE_W, SAFE_H))
    _write_png(frames_dir / "frame_000001.jpg", (SAFE_W, SAFE_H))

    out_path = tmp_path / "seg.mp4"
    _render_segment(
        timeline=timeline,
        scenes=timeline.scenes,
        backgrounds=[bg],
        foregrounds=[fg],
        subtitles=[(timeline.subtitles[0], sub_png, 30, 1500)],
        seg_start_ms=0,
        seg_len_ms=1000,
        voice_path=voice,
        bgm_path=None,
        fps=30,
        width=1080,
        height=1920,
        background_blur=40,
        background_darken=0.55,
        out_path=out_path,
        ffmpeg_bin="ffmpeg",
        motion_frame_dirs={0: frames_dir},
    )
    args = captured["args"]
    assert str(frames_dir / "frame_%06d.jpg") in args


# --------------------------------------------------------------------------
# 九、v4.60 复核修复：主入口实跑（render_timeline / render_episode）
# --------------------------------------------------------------------------
def _episode_workspace(root: Path):
    """造一话最小可渲染工作区（Stage 6 产物形态：时间轴 + 字幕 PNG + 面板）。"""
    from core.schemas import save_model

    episode_dir = root / "episodes" / "ep_001"
    plan_dir = episode_dir / "06_plan"
    (plan_dir / "subtitles").mkdir(parents=True, exist_ok=True)
    (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)

    _write_pattern_png(episode_dir / "02_panels" / "panel_000.png", (900, 1400))
    _write_png(plan_dir / "subtitles" / "0001.png", (400, 120), color=(250, 250, 250))

    scene = TimelineScene(
        scene_index=0,
        beat_id="b0",
        panel_id="p_000",
        image_path="02_panels/panel_000.png",
        start_ms=0,
        end_ms=1000,
        duration_ms=1000,
        motion=CameraMotion.ZOOM_IN,
    )
    timeline = RenderTimeline(
        episode_id="ep_001",
        aspect_ratio="9:16",
        width=1080,
        height=1920,
        fps=30,
        total_duration_ms=1000,
        scenes=[scene],
        audios=[],
        subtitles=[_subtitle_line()],
        sfx_events=[],
    )
    save_model(timeline, plan_dir / "timeline.json")
    return episode_dir, timeline


def _install_offline_render_mocks(monkeypatch, captured: dict) -> None:
    """把外部 ffmpeg 调用替换成假实现，只留「渲染主流程」真跑。

    * ``run_ffmpeg``：记录参数（含 ffmpeg_bin）并写出假 mp4；
    * ``_prepare_audio`` / ``_mix_and_master_audio``：备音与母带（真跑要拉 ffmpeg）；
    * ``_prepare_background``：背景预渲染（真跑要拉 ffmpeg，且产物得是真 PNG
      才能被 OpenCV 亚像素引擎读取）。
    """
    import stages.s7_renderer as s7_renderer

    def _fake_run_ffmpeg(args, *, ffmpeg_bin="ffmpeg", timeout_s=3600):
        captured.setdefault("ffmpeg_bins", []).append(ffmpeg_bin)
        captured.setdefault("args", []).append(list(args))
        Path(args[-1]).write_bytes(b"fake-mp4")
        return ""

    def _fake_prepare_audio(*args, **kwargs):
        work_dir = Path(kwargs["work_dir"])
        work_dir.mkdir(parents=True, exist_ok=True)
        voice = work_dir / "voice.wav"
        voice.write_bytes(b"fake-wav")
        return voice, None, None

    def _fake_mix_master(*args, **kwargs):
        work_dir = Path(kwargs["work_dir"])
        work_dir.mkdir(parents=True, exist_ok=True)
        master = work_dir / "master.wav"
        master.write_bytes(b"fake-wav")
        return master

    def _fake_prepare_background(image_path, out_path, **kwargs):
        _write_png(Path(out_path), (1080, 1920), color=(28, 28, 36))
        return Path(out_path)

    monkeypatch.setattr(s7_renderer, "run_ffmpeg", _fake_run_ffmpeg)
    monkeypatch.setattr(s7_renderer, "_prepare_audio", _fake_prepare_audio)
    monkeypatch.setattr(s7_renderer, "_mix_and_master_audio", _fake_mix_master)
    monkeypatch.setattr(s7_renderer, "_prepare_background", _fake_prepare_background)


def test_render_timeline_with_subpixel_motion_does_not_crash(
    tmp_path: Path, monkeypatch
) -> None:
    """复核修复 #1：开启亚像素运镜后，render_timeline 主入口不得抛 AttributeError。

    回归背景：``motion_frame_dirs`` 的键是 **int（scene_index）**，旧代码在
    ``_encode_segments`` 里把它当 ``TimelineScene`` 对象解包（``scene.scene_index``），
    只要本话有 1 个场景被烘焙就必现 ``AttributeError: 'int' object has no
    attribute 'scene_index'``。原单测直接调 ``_render_segment``，绕过了这段切片逻辑。
    """
    import stages.s7_renderer as s7_renderer

    captured: dict = {}
    _install_offline_render_mocks(monkeypatch, captured)

    segment_kwargs: list[dict] = []
    original_render_segment = s7_renderer._render_segment

    def _spy_render_segment(**kwargs):
        segment_kwargs.append(kwargs)
        return original_render_segment(**kwargs)

    monkeypatch.setattr(s7_renderer, "_render_segment", _spy_render_segment)

    episode_dir, timeline = _episode_workspace(tmp_path)
    out_path = tmp_path / "out" / "ep_001.mp4"
    s7_renderer.render_timeline(
        timeline,
        episode_dir=episode_dir,
        out_path=out_path,
        ffmpeg_bin="ffmpeg",
        work_dir=tmp_path / "work",
        video_encoder="libx264",
        enable_subpixel_motion=True,
    )

    assert out_path.is_file()
    # 1) 切片传下去的是 int 键（不是 TimelineScene 对象）。
    assert segment_kwargs, "分段渲染应该被调用"
    motion_dirs = segment_kwargs[0]["motion_frame_dirs"]
    assert list(motion_dirs) == [0]
    assert all(isinstance(key, int) for key in motion_dirs)
    # 2) 前景输入真的换成了烘焙出来的帧序列。
    joined = " ".join(" ".join(args) for args in captured["args"])
    assert "frame_%06d.jpg" in joined


def test_render_episode_prefers_config_ffmpeg_bin_then_explicit(
    tmp_path: Path, monkeypatch
) -> None:
    """复核修复 #2：``render_episode`` 的 ffmpeg 解析优先级。

    显式参数 > 作品配置（``config.render.ffmpeg_bin``）> 默认 "ffmpeg"。
    旧签名的默认值是非空字符串 ``"ffmpeg"``，``"ffmpeg" or settings...`` 恒取
    ``"ffmpeg"``，导致「只传 config、漏传 ffmpeg_bin」的调用方静默忽略配置里的
    ffmpeg 路径（例如配了 ffmpeg-full 想启用 libass 烧录，却悄悄走回系统 ffmpeg）。
    """
    from core.config import AppConfig

    import stages.s7_renderer as s7_renderer

    cfg = AppConfig()
    cfg.render = cfg.render.model_copy(update={"ffmpeg_bin": "/custom/ffmpeg-full"})

    # --- 省略 ffmpeg_bin → 用配置里的路径 ---
    captured: dict = {}
    _install_offline_render_mocks(monkeypatch, captured)
    root_a = tmp_path / "a"
    root_a.mkdir()
    _episode_workspace(root_a)
    s7_renderer.render_episode(root_a, 1, config=cfg)
    assert captured["ffmpeg_bins"], "render_episode 应该真的调用了 ffmpeg"
    assert set(captured["ffmpeg_bins"]) == {"/custom/ffmpeg-full"}

    # --- 显式传 ffmpeg_bin → 显式参数优先 ---
    captured_b: dict = {}
    _install_offline_render_mocks(monkeypatch, captured_b)
    root_b = tmp_path / "b"
    root_b.mkdir()
    _episode_workspace(root_b)
    s7_renderer.render_episode(root_b, 1, config=cfg, ffmpeg_bin="/explicit/ffmpeg")
    assert captured_b["ffmpeg_bins"]
    assert set(captured_b["ffmpeg_bins"]) == {"/explicit/ffmpeg"}

