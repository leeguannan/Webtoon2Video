"""PATCH v4.60：``core.vision_detector``（本地 ONNX 视觉检测）离线单测。

全部用例**完全离线**：不安装 / 不下载 ``onnxruntime``，不访问网络，
只用注入的假 session 验证解析、映射、NMS 与缓存行为。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image

from core import vision_detector
from core.vision_detector import (
    DetectionBox,
    PanelDetection,
    VisionDetector,
    detect_panel,
)


class FakeSession:
    """最小 ONNX session 替身：记录调用次数并返回预置输出。"""

    def __init__(self, outputs: list[np.ndarray]) -> None:
        self._outputs = outputs
        self.calls = 0
        self.feeds: list[np.ndarray] = []

    def get_inputs(self) -> list[Any]:
        return [SimpleNamespace(name="images")]

    def run(self, _output_names: Any, feed: dict[str, Any]) -> list[np.ndarray]:
        self.calls += 1
        for value in feed.values():
            self.feeds.append(np.asarray(value))
        return list(self._outputs)


class BoomSession(FakeSession):
    """推理时抛异常的 session（验证异常不外冒）。"""

    def run(self, _output_names: Any, feed: dict[str, Any]) -> list[np.ndarray]:
        self.calls += 1
        raise RuntimeError("inference exploded")


@pytest.fixture(autouse=True)
def _isolate_memory_cache() -> Any:
    """用例之间隔离进程内缓存，避免互相串味。"""
    vision_detector.clear_memory_cache()
    yield
    vision_detector.clear_memory_cache()


def _write_image(
    tmp_path: Path,
    name: str = "p_001.png",
    size: tuple[int, int] = (200, 100),
) -> Path:
    """写一张纯色测试图。"""
    path = tmp_path / name
    Image.new("RGB", size, (255, 255, 255)).save(path)
    return path


def _yolo_output(rows: list[tuple[float, ...]]) -> np.ndarray:
    """构造 ``(1, 4+1+nc, N)`` 的 YOLOv8 风格输出。"""
    data = np.asarray(rows, dtype=np.float32).T
    return data.reshape(1, *data.shape)


def _yolo_output_transposed(rows: list[tuple[float, ...]]) -> np.ndarray:
    """构造 ``(1, N, 4+1+nc)`` 排布的输出。"""
    data = np.asarray(rows, dtype=np.float32)
    return data.reshape(1, *data.shape)


# ---------------------------------------------------------------------------
# 1. 降级：onnxruntime 缺失 / 模型文件缺失
# ---------------------------------------------------------------------------
def test_missing_model_file_degrades_silently(tmp_path: Path) -> None:
    """模型文件不存在 → available False，公开方法返回 None / []，不抛异常。"""
    image = _write_image(tmp_path)
    detector = VisionDetector(face_model_path=tmp_path / "missing.onnx")

    assert detector.available is False
    assert detector.face_available is False
    assert detector.text_available is False
    assert detector.detect(image) is None
    assert detector.detect_faces(image) == []
    assert detector.detect_text_bubbles(image) == []


def test_onnxruntime_missing_degrades_silently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``onnxruntime`` 不可导入 → 静默降级（不抛异常、不打印 traceback）。"""
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    model = tmp_path / "yolov8n_animeface.onnx"
    model.write_bytes(b"not-a-real-onnx-model")
    image = _write_image(tmp_path)

    detector = VisionDetector(face_model_path=model, text_model_path=model)

    assert detector.available is False
    assert detector.detect(image) is None
    assert detector.detect_faces(image) == []
    assert detector.detect_text_bubbles(image) == []


def test_broken_model_file_degrades_silently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型损坏导致 session 创建失败 → 静默降级。"""

    class _BrokenRuntime:
        @staticmethod
        def InferenceSession(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("corrupted onnx")

    monkeypatch.setattr(
        vision_detector,
        "_import_onnxruntime",
        lambda: _BrokenRuntime(),
    )
    model = tmp_path / "broken.onnx"
    model.write_bytes(b"broken")
    image = _write_image(tmp_path)

    detector = VisionDetector(face_model_path=model)

    assert detector.available is False
    assert detector.detect(image) is None


# ---------------------------------------------------------------------------
# 2. 注入 session：解析 + letterbox 回映射
# ---------------------------------------------------------------------------
def test_injected_session_parses_boxes_and_maps_back(tmp_path: Path) -> None:
    """注入固定输出 → 框数量 / 坐标 / 得分正确，且已回映射到原图归一化坐标。"""
    image = _write_image(tmp_path, size=(200, 100))
    session = FakeSession(
        [
            _yolo_output(
                [
                    (384.0, 384.0, 128.0, 128.0, 0.9, 0.8),
                    (96.0, 272.0, 64.0, 64.0, 0.8, 0.75),
                ]
            )
        ]
    )
    detector = VisionDetector(sessions={"face": session})

    assert detector.available is True
    assert detector.face_available is True
    assert detector.text_available is False

    boxes = detector.detect_faces(image)
    assert len(boxes) == 2

    top = boxes[0]
    assert top.x == pytest.approx(0.5)
    assert top.y == pytest.approx(0.5)
    assert top.w == pytest.approx(0.2)
    assert top.h == pytest.approx(0.4)
    assert top.score == pytest.approx(0.72)
    assert top.area == pytest.approx(0.08)
    assert top.center == pytest.approx((0.6, 0.7))

    second = boxes[1]
    assert second.x == pytest.approx(0.1)
    assert second.y == pytest.approx(0.25)
    assert second.w == pytest.approx(0.1)
    assert second.h == pytest.approx(0.2)
    assert second.score == pytest.approx(0.6)

    # 送进模型的张量：NCHW float32、0~1 归一化、RGB
    assert session.calls == 1
    tensor = session.feeds[0]
    assert tensor.shape == (1, 3, 640, 640)
    assert tensor.dtype == np.float32
    assert float(tensor.min()) >= 0.0
    assert float(tensor.max()) <= 1.0


def test_transposed_output_layout_supported(tmp_path: Path) -> None:
    """``(1, N, 4+1+nc)`` 排布同样能解析（与 ``(1, 4+1+nc, N)`` 等价）。"""
    image = _write_image(tmp_path, size=(200, 100))
    session = FakeSession(
        [_yolo_output_transposed([(384.0, 384.0, 128.0, 128.0, 0.9, 0.8)])]
    )
    detector = VisionDetector(sessions={"face": session})

    boxes = detector.detect_faces(image)

    assert len(boxes) == 1
    assert boxes[0].x == pytest.approx(0.5)
    assert boxes[0].y == pytest.approx(0.5)
    assert boxes[0].score == pytest.approx(0.72)


def test_conf_threshold_filters_low_scores(tmp_path: Path) -> None:
    """低于 conf_threshold 的框被过滤掉。"""
    image = _write_image(tmp_path, size=(200, 100))
    session = FakeSession(
        [_yolo_output([(384.0, 384.0, 128.0, 128.0, 0.1, 0.1)])]
    )
    detector = VisionDetector(sessions={"face": session}, conf_threshold=0.25)

    assert detector.detect_faces(image) == []


# ---------------------------------------------------------------------------
# 3. NMS
# ---------------------------------------------------------------------------
def test_nms_suppresses_overlapping_boxes(tmp_path: Path) -> None:
    """重叠框被抑制，不重叠的保留。"""
    image = _write_image(tmp_path, size=(100, 100))
    session = FakeSession(
        [
            _yolo_output(
                [
                    (192.0, 192.0, 256.0, 256.0, 0.9, 0.9),
                    (204.8, 204.8, 256.0, 256.0, 0.6, 0.6),
                    (480.0, 480.0, 192.0, 192.0, 0.8, 0.8),
                ]
            )
        ]
    )
    detector = VisionDetector(sessions={"face": session})

    boxes = detector.detect_faces(image)

    assert len(boxes) == 2
    assert boxes[0].score == pytest.approx(0.81)
    assert boxes[0].x == pytest.approx(0.1)
    assert boxes[1].score == pytest.approx(0.64)
    assert boxes[1].x == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# 4. 磁盘缓存
# ---------------------------------------------------------------------------
def test_disk_cache_avoids_repeat_inference(tmp_path: Path) -> None:
    """磁盘缓存命中不重复推理；图片 mtime 变化后重新推理。"""
    image = _write_image(tmp_path)
    cache_dir = tmp_path / "cache"
    session = FakeSession([_yolo_output([(384.0, 384.0, 128.0, 128.0, 0.9, 0.8)])])
    detector = VisionDetector(sessions={"face": session}, cache_dir=cache_dir)

    first = detector.detect_faces(image)
    assert len(first) == 1
    assert session.calls == 1

    cache_files = sorted(cache_dir.glob("*.json"))
    assert len(cache_files) == 1
    assert cache_files[0].name.startswith("p_001__face__")

    # 清掉内存缓存后仍应命中磁盘缓存（不再推理）
    detector.reset_cache()
    second = detector.detect_faces(image)
    assert session.calls == 1
    assert second == first

    # 图片 mtime 变化 → 指纹变化 → 重新推理
    stat = image.stat()
    os.utime(image, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    third = detector.detect_faces(image)
    assert session.calls == 2
    assert third == first


def test_no_disk_cache_without_cache_dir(tmp_path: Path) -> None:
    """未配置 cache_dir 时不落盘（不写到未知位置）。"""
    image = _write_image(tmp_path)
    session = FakeSession([_yolo_output([(384.0, 384.0, 128.0, 128.0, 0.9, 0.8)])])
    detector = VisionDetector(sessions={"face": session})

    detector.detect_faces(image)

    assert list(tmp_path.glob("*.json")) == []
    assert not (tmp_path / "cache").exists()


# ---------------------------------------------------------------------------
# 5. 内存缓存
# ---------------------------------------------------------------------------
def test_memory_cache_and_reset_cache(tmp_path: Path) -> None:
    """同一张图在进程内只推理一次；reset_cache() 后重新推理。"""
    image = _write_image(tmp_path)
    session = FakeSession([_yolo_output([(384.0, 384.0, 128.0, 128.0, 0.9, 0.8)])])
    detector = VisionDetector(sessions={"face": session})

    detector.detect_faces(image)
    assert session.calls == 1
    detector.detect_faces(image)
    assert session.calls == 1

    # 换一个新实例：进程级内存缓存依然生效
    other = VisionDetector(sessions={"face": session})
    other.detect_faces(image)
    assert session.calls == 1

    # 清缓存后重新推理
    detector.reset_cache()
    detector.detect_faces(image)
    assert session.calls == 2


# ---------------------------------------------------------------------------
# 6. 序列化往返
# ---------------------------------------------------------------------------
def test_panel_detection_roundtrip() -> None:
    """``to_dict`` / ``from_dict`` 往返一致。"""
    box = DetectionBox(x=0.1, y=0.2, w=0.3, h=0.4, score=0.9)
    detection = PanelDetection(
        panel_id="p_001",
        faces=(box,),
        text_bubbles=(box,),
    )

    payload = detection.to_dict()
    assert payload["panel_id"] == "p_001"
    assert payload["faces"][0]["x"] == pytest.approx(0.1)
    assert payload["text_bubbles"][0]["score"] == pytest.approx(0.9)

    restored = PanelDetection.from_dict(payload)
    assert restored == detection
    assert restored.panel_id == "p_001"
    assert restored.face_count == 1
    assert restored.text_count == 1
    assert restored.has_face is True

    # 空结构与缺字段也要能吃下
    empty = PanelDetection.from_dict({"panel_id": "p_002"})
    assert empty.faces == ()
    assert empty.text_bubbles == ()
    assert empty.has_face is False
    assert empty.face_count == 0
    assert empty.text_count == 0


def test_detection_box_from_dict_tolerates_bad_input() -> None:
    """非法字段回落 0.0，不抛异常。"""
    box = DetectionBox.from_dict({"x": "bad", "y": None, "w": 0.5})
    assert box.x == 0.0
    assert box.y == 0.0
    assert box.w == pytest.approx(0.5)
    assert box.h == 0.0
    assert box.score == 0.0


# ---------------------------------------------------------------------------
# 7. 模块级便捷函数
# ---------------------------------------------------------------------------
def test_detect_panel_returns_none_when_models_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型缺失时 ``detect_panel()`` 返回 None。"""
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    image = _write_image(tmp_path)

    assert detect_panel(image) is None
    assert detect_panel(image, face_model_path=tmp_path / "missing.onnx") is None


# ---------------------------------------------------------------------------
# 8. 其它降级语义
# ---------------------------------------------------------------------------
def test_only_face_model_available_leaves_text_empty(tmp_path: Path) -> None:
    """只有人脸模型可用时，``detect()`` 仍返回结果，文字气泡为空元组。"""
    image = _write_image(tmp_path)
    session = FakeSession([_yolo_output([(384.0, 384.0, 128.0, 128.0, 0.9, 0.8)])])
    detector = VisionDetector(sessions={"face": session})

    result = detector.detect(image, panel_id="p_001")

    assert result is not None
    assert result.panel_id == "p_001"
    assert result.face_count == 1
    assert result.text_bubbles == ()
    assert result.text_count == 0


def test_inference_exception_is_swallowed(tmp_path: Path) -> None:
    """推理抛异常不外冒到调用方。"""
    image = _write_image(tmp_path)
    detector = VisionDetector(sessions={"face": BoomSession([])})

    assert detector.detect_faces(image) == []
    result = detector.detect(image)
    assert result is not None
    assert result.faces == ()


def test_run_session_helper(tmp_path: Path) -> None:
    """``run_session`` 返回原始输出；图片损坏时返回 None。"""
    image = _write_image(tmp_path)
    payload = _yolo_output([(384.0, 384.0, 128.0, 128.0, 0.9, 0.8)])
    session = FakeSession([payload])

    out = VisionDetector.run_session(session, image)
    assert out is not None
    assert out.shape == payload.shape
    assert session.calls == 1

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"definitely-not-a-png")
    assert VisionDetector.run_session(session, broken) is None
