"""纯本地轻量 ONNX 视觉检测（可选依赖 ``onnxruntime``）。

用于 Stage 3 的「智能主体焦点精修」：在**本地**对单张面板图做两类检测——

* **漫画面部框**（``yolov8n_animeface.onnx``）：定位人物 / 动漫脸，判定画面主体；
* **对白气泡 / 文字块**（``comic-text-detector.onnx``）：定位气泡与文字区域，
  用于避开文字、划定字幕安全区。

设计约束（硬性，不可放宽）：

1. **不引入 PyTorch 等重型依赖**——只用 ``onnxruntime``（可选）+ Python 标准库
   + 项目已有的 ``numpy`` / ``Pillow``。``onnxruntime`` 缺失时全部公开方法
   **静默降级**：返回 ``None`` / 空列表，**不抛异常、不打印 traceback**。
2. **绝不联网**——模型文件必须由调用方以**本地路径**传入；文件不存在即视为不可用，
   本模块不下载任何权重。
3. **不重复推理**——内存缓存（进程内）+ 磁盘缓存（JSON）双层，缓存键由
   「模型指纹 × 图片指纹」决定，命中即跳过推理；磁盘写入走
   :func:`core.io_utils.write_json_atomic`（临时文件 + ``os.replace``），避免半截文件。
4. **可测试**——允许注入自定义 session（``sessions={"face": fake, "text": fake}``），
   单测完全离线跑通，不触碰网络与权重下载。

模型输出约定（YOLOv8 风格）::

    (1, 4 + 1 + nc, N)   # 或 (1, N, 4 + 1 + nc)，两种排布都支持
    # 前 4 行：cx, cy, w, h
    # 第 5 行：objectness
    # 第 6 行起：各类别分数
    # 最终得分：score = objectness * max(class_scores)

所有对外坐标一律是**原图归一化坐标**（0~1，左上角原点）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
from PIL import Image

from core.io_utils import write_json_atomic

logger = logging.getLogger(__name__)

__all__ = [
    "DetectionBox",
    "PanelDetection",
    "VisionDetector",
    "clear_memory_cache",
    "detect_panel",
    "onnxruntime_available",
]

#: 检测框在「原图归一化坐标」下的取值范围。
_COORD_MIN = 0.0
_COORD_MAX = 1.0

#: 属性维（4 个框坐标 + 1 个 objectness + 各类别分数）的合法范围。
#: 用来区分「(C, N) 需要转置」与「本身就是 (N, C)」两种排布。
_MIN_ATTR_COLUMNS = 5
_MAX_ATTR_COLUMNS = 256

#: 进程内推理结果缓存：``(kind, model_fingerprint, image_fingerprint) -> boxes``。
_MEMORY_CACHE: dict[tuple[str, str, str], tuple[DetectionBox, ...]] = {}

#: 进程级共享检测器（模块级便捷函数复用，避免重复加载模型）。
_SHARED_DETECTORS: dict[tuple[str, str, str], "VisionDetector"] = {}


# ---------------------------------------------------------------------------
# 可选依赖：onnxruntime
# ---------------------------------------------------------------------------
def _import_onnxruntime() -> Any | None:
    """导入可选依赖 ``onnxruntime``；不可用时返回 ``None``（静默降级）。

    刻意采用「函数内 import + ``try: import X except ImportError:``」的标准写法：
    既能在依赖缺失时优雅降级，也能让单测用
    ``monkeypatch.setitem(sys.modules, "onnxruntime", None)``
    精确模拟「未安装」，而无需真的卸载依赖。
    """
    try:
        import onnxruntime
    except ImportError:
        return None
    except Exception:  # pragma: no cover - 例如动态库缺失等非 ImportError 故障
        return None
    return onnxruntime


def onnxruntime_available() -> bool:
    """当前进程是否可用 ``onnxruntime``（上游可据此开关本地检测能力）。"""
    return _import_onnxruntime() is not None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _as_path(value: str | Path | None) -> Path | None:
    """把入参规整成 ``Path``；``None`` / 空串返回 ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return Path(text)


def _as_float(value: Any, default: float = 0.0) -> float:
    """容错地转 ``float``；非法值（含 NaN / inf）回落 ``default``。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _safe_name(value: str) -> str:
    """把任意字符串收敛成可安全用作文件名的片段。"""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip())
    return cleaned or "panel"


def _file_fingerprint(path: Path) -> str | None:
    """文件指纹：``文件名 + st_mtime_ns + st_size``；取不到 stat 返回 ``None``。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return f"{path.name}:{stat.st_mtime_ns}:{stat.st_size}"


def _image_fingerprint(path: Path) -> str | None:
    """图片指纹：``绝对路径 + st_mtime_ns + st_size``；取不到 stat 返回 ``None``。

    带上绝对路径是为了避免「不同目录里同名同尺寸同 mtime 的两张图」互相串缓存；
    mtime + size 仍是判定「图片是否被改过」的主体依据。
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    return f"{os.path.abspath(path)}:{stat.st_mtime_ns}:{stat.st_size}"


# ---------------------------------------------------------------------------
# 数据契约
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DetectionBox:
    """一个检测框（**原图归一化坐标**，0~1，左上角原点）。"""

    x: float
    y: float
    w: float
    h: float
    score: float = 0.0

    @property
    def area(self) -> float:
        """框面积（归一化面积，即占原图面积的比例）。"""
        return float(self.w) * float(self.h)

    @property
    def center(self) -> tuple[float, float]:
        """框中心点（归一化坐标）。"""
        half_w = float(self.w) / 2.0
        half_h = float(self.h) / 2.0
        return (float(self.x) + half_w, float(self.y) + half_h)

    def to_dict(self) -> dict[str, float]:
        """转成可 JSON 序列化的字典。"""
        return {
            "x": float(self.x),
            "y": float(self.y),
            "w": float(self.w),
            "h": float(self.h),
            "score": float(self.score),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DetectionBox":
        """从字典还原；缺字段 / 非法值一律回落 0.0，不抛异常。"""
        if not isinstance(data, Mapping):
            return cls(0.0, 0.0, 0.0, 0.0, 0.0)
        return cls(
            x=_as_float(data.get("x")),
            y=_as_float(data.get("y")),
            w=_as_float(data.get("w")),
            h=_as_float(data.get("h")),
            score=_as_float(data.get("score")),
        )


@dataclass(frozen=True)
class PanelDetection:
    """单个面板的检测结果。"""

    panel_id: str
    faces: tuple[DetectionBox, ...] = ()
    text_bubbles: tuple[DetectionBox, ...] = ()

    @property
    def has_face(self) -> bool:
        """是否检出人脸。"""
        return bool(self.faces)

    @property
    def face_count(self) -> int:
        """人脸数量。"""
        return len(self.faces)

    @property
    def text_count(self) -> int:
        """文字气泡数量。"""
        return len(self.text_bubbles)

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "panel_id": str(self.panel_id),
            "faces": [box.to_dict() for box in self.faces],
            "text_bubbles": [box.to_dict() for box in self.text_bubbles],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PanelDetection":
        """从字典还原；缺字段 / 非法结构一律回落空元组，不抛异常。"""
        if not isinstance(data, Mapping):
            return cls(panel_id="")
        panel_id = str(data.get("panel_id") or "")
        faces = _boxes_from_any(data.get("faces"))
        text_bubbles = _boxes_from_any(data.get("text_bubbles"))
        return cls(panel_id=panel_id, faces=faces, text_bubbles=text_bubbles)


def _boxes_from_any(raw: Any) -> tuple[DetectionBox, ...]:
    """把任意「列表 / 元组」结构规整成 ``tuple[DetectionBox, ...]``。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    boxes: list[DetectionBox] = []
    for item in raw:
        if isinstance(item, Mapping):
            boxes.append(DetectionBox.from_dict(item))
        elif isinstance(item, DetectionBox):
            boxes.append(item)
    return tuple(boxes)


# ---------------------------------------------------------------------------
# 预处理 / 推理 / 后处理
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _LetterboxInfo:
    """letterbox 参数：用于把模型输出坐标映射回原图归一化坐标。"""

    scale: float
    pad_x: float
    pad_y: float
    width: int
    height: int


def _letterbox_tensor(
    image: Image.Image,
    size: int,
) -> tuple[np.ndarray, _LetterboxInfo]:
    """等比缩放 + 居中填充到 ``size × size``，返回 NCHW float32 张量与 letterbox 参数。

    * 归一化到 0~1，通道顺序 RGB，形状 ``(1, 3, size, size)``；
    * 保持长宽比、不裁切内容，填充色为 YOLO 常用的中性灰 ``(114, 114, 114)``。
    """
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸非法")
    target = max(1, int(size))
    scale = target / float(max(width, height))
    new_w = max(1, min(target, int(round(width * scale))))
    new_h = max(1, min(target, int(round(height * scale))))
    resized = image.resize((new_w, new_h), Image.Resampling.BILINEAR)
    pad_x = (target - new_w) // 2
    pad_y = (target - new_h) // 2
    canvas = Image.new("RGB", (target, target), (114, 114, 114))
    canvas.paste(resized, (pad_x, pad_y))
    array = np.asarray(canvas, dtype=np.float32) / 255.0
    tensor = np.ascontiguousarray(array.transpose(2, 0, 1)[None, ...], dtype=np.float32)
    info = _LetterboxInfo(
        scale=scale,
        pad_x=float(pad_x),
        pad_y=float(pad_y),
        width=width,
        height=height,
    )
    return tensor, info


def _session_input_name(session: Any) -> str:
    """取 session 的第一个输入名；取不到时退回常见默认值。"""
    try:
        inputs = session.get_inputs()
        if inputs:
            name = getattr(inputs[0], "name", None)
            if name:
                return str(name)
    except Exception:  # pragma: no cover - 伪造 session 兼容
        pass
    return "images"


def _run_session(session: Any, tensor: np.ndarray) -> Any:
    """调用 ONNX session，失败抛异常由上层统一吞掉。"""
    name = _session_input_name(session)
    return session.run(None, {name: tensor})


def _first_array(outputs: Any) -> np.ndarray | None:
    """从 session 输出里取出第一个 ndarray。"""
    if outputs is None:
        return None
    if isinstance(outputs, Mapping):
        outputs = list(outputs.values())
    if isinstance(outputs, (list, tuple)):
        for item in outputs:
            if isinstance(item, np.ndarray):
                return item
        return None
    if isinstance(outputs, np.ndarray):
        return outputs
    return None


def _to_rows(array: np.ndarray) -> np.ndarray | None:
    """把模型输出规整成 ``(N, C)`` 矩阵（``C`` 为 4+1+nc 的属性维度）。

    同时兼容 ``(1, C, N)`` 与 ``(1, N, C)`` 两种排布：属性维度取值范围很窄
    （5 ~ 256），锚点数量通常远大于它，据此判断是否需要转置。
    """
    data = np.asarray(array, dtype=np.float32)
    if data.ndim == 3:
        data = data[0]
    elif data.ndim == 1:
        data = data.reshape(1, -1)
    if data.ndim != 2:
        return None
    rows, cols = data.shape
    rows_ok = _MIN_ATTR_COLUMNS <= rows <= _MAX_ATTR_COLUMNS
    cols_ok = _MIN_ATTR_COLUMNS <= cols <= _MAX_ATTR_COLUMNS
    if cols_ok and (not rows_ok or cols <= rows):
        return data
    if rows_ok:
        return data.T
    return None


def _iou(a: DetectionBox, b: DetectionBox) -> float:
    """两个框的 IoU（类别无关，按整体框算）。"""
    ax0, ay0 = a.x, a.y
    ax1, ay1 = a.x + a.w, a.y + a.h
    bx0, by0 = b.x, b.y
    bx1, by1 = b.x + b.w, b.y + b.h
    inter_w = min(ax1, bx1) - max(ax0, bx0)
    inter_h = min(ay1, by1) - max(ay0, by0)
    if inter_w <= 0 or inter_h <= 0:
        return 0.0
    inter = inter_w * inter_h
    union = a.area + b.area - inter
    if union <= 0:
        return 0.0
    return inter / union


def _nms(boxes: list[DetectionBox], iou_threshold: float) -> list[DetectionBox]:
    """类别无关的 NMS；按得分降序保留，重叠超过阈值的框被抑制。"""
    ordered = sorted(boxes, key=lambda item: (-item.score, item.x, item.y))
    kept: list[DetectionBox] = []
    for box in ordered:
        if any(_iou(box, other) > iou_threshold for other in kept):
            continue
        kept.append(box)
    return kept


def _clip_box(box: DetectionBox) -> DetectionBox | None:
    """把框裁剪到 0~1；完全越界返回 ``None``。"""
    x0 = max(_COORD_MIN, min(_COORD_MAX, box.x))
    y0 = max(_COORD_MIN, min(_COORD_MAX, box.y))
    x1 = max(_COORD_MIN, min(_COORD_MAX, box.x + box.w))
    y1 = max(_COORD_MIN, min(_COORD_MAX, box.y + box.h))
    if x1 <= x0 or y1 <= y0:
        return None
    return DetectionBox(x=x0, y=y0, w=x1 - x0, h=y1 - y0, score=box.score)


# ---------------------------------------------------------------------------
# 磁盘缓存
# ---------------------------------------------------------------------------
def _read_disk_cache(path: Path) -> list[DetectionBox] | None:
    """读磁盘缓存；文件缺失 / 损坏一律返回 ``None``（当作未命中）。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    boxes = _boxes_from_any(payload.get("boxes"))
    return list(boxes)


def _write_disk_cache(
    path: Path,
    *,
    panel_id: str,
    kind: str,
    model_fingerprint: str,
    image_fingerprint: str,
    boxes: list[DetectionBox],
) -> None:
    """原子写磁盘缓存；写失败只记 debug 日志，不影响主流程。"""
    payload = {
        "panel_id": str(panel_id),
        "kind": str(kind),
        "model_fingerprint": model_fingerprint,
        "image_fingerprint": image_fingerprint,
        "boxes": [box.to_dict() for box in boxes],
    }
    try:
        write_json_atomic(path, payload)
    except Exception as exc:  # pragma: no cover - 磁盘异常不应影响检测
        logger.debug("vision_detector: 缓存写入失败 %s（%s）", path, exc)


def clear_memory_cache() -> None:
    """清空进程内推理结果缓存（磁盘缓存不受影响）。"""
    _MEMORY_CACHE.clear()


# ---------------------------------------------------------------------------
# 检测器
# ---------------------------------------------------------------------------
class VisionDetector:
    """本地 ONNX 视觉检测器（面部框 / 文字气泡）。

    典型用法::

        detector = VisionDetector(
            face_model_path="/models/yolov8n_animeface.onnx",
            text_model_path="/models/comic-text-detector.onnx",
            cache_dir=work_dir / "03_vision_cache",
        )
        result = detector.detect(panel_png, panel_id="p_001")

    降级语义：

    * ``onnxruntime`` 不可用 / 模型文件不存在 → ``available`` 为 ``False``，
      ``detect()`` 返回 ``None``，``detect_faces()`` 返回 ``[]``；
    * 只有人脸模型可用时，``detect()`` 仍返回结果，``text_bubbles`` 为空元组；
    * 任一模型推理异常都不会冒泡到调用方（该类型结果为空）。
    """

    def __init__(
        self,
        face_model_path: str | Path | None = None,
        text_model_path: str | Path | None = None,
        *,
        cache_dir: str | Path | None = None,
        providers: Sequence[str] = ("CPUExecutionProvider",),
        input_size: int = 640,
        conf_threshold: float = 0.25,
        iou_threshold: float = 0.45,
        sessions: Mapping[str, Any] | None = None,
    ) -> None:
        """构造检测器。

        Args:
            face_model_path: 人脸模型本地路径（不存在即不可用）。
            text_model_path: 文字检测模型本地路径（不存在即不可用）。
            cache_dir: 磁盘缓存目录；``None`` 表示**只走内存缓存**，不落盘。
            providers: 传给 onnxruntime 的执行提供者列表。
            input_size: 模型输入边长（正方形）。
            conf_threshold: 置信度阈值。
            iou_threshold: NMS 的 IoU 阈值。
            sessions: 可选的注入 session，形如
                ``{"face": fake_session, "text": fake_session}``，
                用于离线单测；注入项优先于真实模型文件。
        """
        self._model_paths: dict[str, Path | None] = {
            "face": _as_path(face_model_path),
            "text": _as_path(text_model_path),
        }
        self._cache_dir: Path | None = _as_path(cache_dir)
        provider_list = tuple(str(item) for item in providers if str(item))
        self._providers: tuple[str, ...] = provider_list or ("CPUExecutionProvider",)
        self._input_size = max(1, int(input_size))
        self._conf_threshold = float(conf_threshold)
        self._iou_threshold = float(iou_threshold)
        self._injected: dict[str, Any] = {}
        for key, value in (sessions or {}).items():
            kind = str(key).strip().lower()
            if kind in ("face", "text") and value is not None:
                self._injected[kind] = value
        self._sessions: dict[str, Any] = {}
        self._failures: dict[str, str] = {}

    # -- 可用性 ---------------------------------------------------------
    @property
    def available(self) -> bool:
        """至少一类模型可用时为 ``True``。"""
        return self.face_available or self.text_available

    @property
    def face_available(self) -> bool:
        """人脸模型是否可用。"""
        return self._ensure_session("face") is not None

    @property
    def text_available(self) -> bool:
        """文字检测模型是否可用。"""
        return self._ensure_session("text") is not None

    # -- 对外 API --------------------------------------------------------
    def detect(
        self,
        image_path: str | Path,
        *,
        panel_id: str | None = None,
    ) -> PanelDetection | None:
        """检测整张面板图；完全不可用或图片不存在时返回 ``None``。"""
        if not self.available:
            return None
        path = Path(image_path)
        if not path.is_file():
            logger.debug("vision_detector: 图片不存在 %s", path)
            return None
        resolved_id = str(panel_id) if panel_id else path.stem
        faces = self._detect_kind("face", path, resolved_id)
        text_bubbles = self._detect_kind("text", path, resolved_id)
        return PanelDetection(
            panel_id=resolved_id,
            faces=tuple(faces),
            text_bubbles=tuple(text_bubbles),
        )

    def detect_faces(self, image_path: str | Path) -> list[DetectionBox]:
        """只检测人脸框；不可用时返回空列表。"""
        if not self.face_available:
            return []
        path = Path(image_path)
        if not path.is_file():
            return []
        return self._detect_kind("face", path, path.stem)

    def detect_text_bubbles(self, image_path: str | Path) -> list[DetectionBox]:
        """只检测文字气泡；不可用时返回空列表。"""
        if not self.text_available:
            return []
        path = Path(image_path)
        if not path.is_file():
            return []
        return self._detect_kind("text", path, path.stem)

    def reset_cache(self) -> None:
        """清空进程内推理结果缓存（磁盘缓存保留）。"""
        clear_memory_cache()

    @staticmethod
    def run_session(
        session: Any,
        image_path: str | Path,
        *,
        input_size: int = 640,
    ) -> np.ndarray | None:
        """用给定 session 对单张图片跑一次推理，返回原始输出数组。

        失败（图片损坏 / session 抛错）时返回 ``None``，**不抛异常**。
        """
        try:
            with Image.open(Path(image_path)) as handle:
                image = handle.convert("RGB")
            tensor, _info = _letterbox_tensor(image, int(input_size))
            outputs = _run_session(session, tensor)
        except Exception as exc:
            logger.debug("vision_detector: session 推理失败（%s）", exc)
            return None
        return _first_array(outputs)

    # -- 内部实现 --------------------------------------------------------
    def _model_fingerprint(self, kind: str) -> str | None:
        """模型指纹；注入 session 用固定哨兵（真实权重未知，仅测试路径）。"""
        if kind in self._injected:
            return f"injected:{kind}"
        path = self._model_paths.get(kind)
        if path is None:
            return None
        return _file_fingerprint(path)

    def _ensure_session(self, kind: str) -> Any | None:
        """拿到（或懒加载）指定类型的 session；失败返回 ``None``。"""
        if kind in self._sessions:
            return self._sessions[kind]
        fingerprint = self._model_fingerprint(kind)
        if fingerprint is not None and self._failures.get(kind) == fingerprint:
            return None
        session = self._injected.get(kind)
        if session is None:
            session = self._create_session(kind)
        if session is None:
            if fingerprint is not None:
                self._failures[kind] = fingerprint
            return None
        self._sessions[kind] = session
        return session

    def _create_session(self, kind: str) -> Any | None:
        """创建 onnxruntime session；任何异常都静默降级为 ``None``。"""
        path = self._model_paths.get(kind)
        if path is None:
            return None
        try:
            if not path.is_file():
                logger.debug("vision_detector: 模型文件不存在 %s", path)
                return None
        except OSError:
            return None
        runtime = _import_onnxruntime()
        if runtime is None:
            logger.debug("vision_detector: onnxruntime 不可用，跳过 %s 模型", kind)
            return None
        try:
            return runtime.InferenceSession(str(path), providers=list(self._providers))
        except Exception as exc:
            logger.debug("vision_detector: 模型加载失败 %s（%s）", path, exc)
            return None

    def _disk_cache_path(
        self,
        panel_id: str,
        kind: str,
        model_fingerprint: str,
        image_fingerprint: str,
    ) -> Path | None:
        """磁盘缓存文件路径；未配置 ``cache_dir`` 时返回 ``None``（不落盘）。"""
        if self._cache_dir is None:
            return None
        digest = hashlib.sha1(
            f"{model_fingerprint}|{image_fingerprint}".encode("utf-8")
        ).hexdigest()[:16]
        name = f"{_safe_name(panel_id)}__{kind}__{digest}.json"
        return self._cache_dir / name

    def _detect_kind(self, kind: str, path: Path, panel_id: str) -> list[DetectionBox]:
        """按类型检测：内存缓存 → 磁盘缓存 → 推理。"""
        session = self._ensure_session(kind)
        if session is None:
            return []
        model_fp = self._model_fingerprint(kind)
        image_fp = _image_fingerprint(path)
        if model_fp is None or image_fp is None:
            return []
        key = (kind, model_fp, image_fp)
        cached = _MEMORY_CACHE.get(key)
        if cached is not None:
            return list(cached)
        disk_path = self._disk_cache_path(panel_id, kind, model_fp, image_fp)
        if disk_path is not None:
            boxes = _read_disk_cache(disk_path)
            if boxes is not None:
                _MEMORY_CACHE[key] = tuple(boxes)
                return list(boxes)
        boxes = self._infer(session, path)
        if boxes is None:
            return []
        _MEMORY_CACHE[key] = tuple(boxes)
        if disk_path is not None:
            _write_disk_cache(
                disk_path,
                panel_id=panel_id,
                kind=kind,
                model_fingerprint=model_fp,
                image_fingerprint=image_fp,
                boxes=boxes,
            )
        return list(boxes)

    def _infer(self, session: Any, path: Path) -> list[DetectionBox] | None:
        """真正跑一次推理；异常时返回 ``None``（不落缓存）。"""
        try:
            with Image.open(path) as handle:
                image = handle.convert("RGB")
            tensor, info = _letterbox_tensor(image, self._input_size)
            outputs = _run_session(session, tensor)
        except Exception as exc:
            logger.debug("vision_detector: 推理失败 %s（%s）", path, exc)
            return None
        return self._postprocess(outputs, info)

    def _postprocess(self, outputs: Any, info: _LetterboxInfo) -> list[DetectionBox]:
        """解析模型输出 → 归一化坐标 → 置信度过滤 → NMS。"""
        array = _first_array(outputs)
        if array is None:
            return []
        rows = _to_rows(array)
        if rows is None:
            return []
        boxes: list[DetectionBox] = []
        for row in rows:
            cx = float(row[0])
            cy = float(row[1])
            bw = float(row[2])
            bh = float(row[3])
            obj = float(row[4])
            cls_scores = row[5:]
            if cls_scores.size:
                score = obj * float(cls_scores.max())
            else:
                score = obj
            if score < self._conf_threshold:
                continue
            # 模型输出的是「中心点 + 宽高」，先还原成左上角再换算到原图：
            # letterbox 像素 → 原图像素 → 原图归一化坐标
            center_x_px = (cx - info.pad_x) / info.scale
            center_y_px = (cy - info.pad_y) / info.scale
            w_px = bw / info.scale
            h_px = bh / info.scale
            left_px = center_x_px - w_px / 2.0
            top_px = center_y_px - h_px / 2.0
            raw = DetectionBox(
                x=left_px / float(info.width),
                y=top_px / float(info.height),
                w=w_px / float(info.width),
                h=h_px / float(info.height),
                score=score,
            )
            clipped = _clip_box(raw)
            if clipped is None:
                continue
            boxes.append(clipped)
        return _nms(boxes, self._iou_threshold)


# ---------------------------------------------------------------------------
# 模块级便捷入口
# ---------------------------------------------------------------------------
def detect_panel(
    image_path: str | Path,
    *,
    face_model_path: str | Path | None = None,
    text_model_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    panel_id: str | None = None,
) -> PanelDetection | None:
    """模块级便捷函数：检测单张面板图。

    内部复用**进程级共享**的 :class:`VisionDetector` 实例（按模型路径 + 缓存目录
    分组），避免重复加载模型。模型缺失 / ``onnxruntime`` 不可用时返回 ``None``。
    """
    key = (
        str(face_model_path) if face_model_path else "",
        str(text_model_path) if text_model_path else "",
        str(cache_dir) if cache_dir else "",
    )
    detector = _SHARED_DETECTORS.get(key)
    if detector is None:
        detector = VisionDetector(
            face_model_path=face_model_path,
            text_model_path=text_model_path,
            cache_dir=cache_dir,
        )
        _SHARED_DETECTORS[key] = detector
    return detector.detect(image_path, panel_id=panel_id)
