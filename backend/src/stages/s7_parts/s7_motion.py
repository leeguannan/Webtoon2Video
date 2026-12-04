"""Patch v4.60：Stage 7 画面表现力增强（亚像素缓动 / 2.5D 景深 / libass 探测）。

本模块承载三块**不引入重型依赖**的增强能力：

1. **OpenCV 亚像素缓动引擎**——用五次平滑曲线（quintic ease-in-out）逐帧做
   ``cv2.warpAffine``，取代 FFmpeg ``zoompan`` 的**整数坐标步进**，
   消除推拉过程中的微抖与锯齿。引擎输出逐帧 JPEG 序列，
   Stage 7 用「帧序列输入」替换「单张图片 + zoompan」这一路。
2. **2.5D 景深视差（可选）**——Depth-Anything-V2-Small ONNX 单次深度推理，
   归一化深度图缓存到 ``03_vision/depth_cache/{panel_id}.npy``，
   渲染时按深度权重用 ``cv2.remap`` 产生前景 / 背景错位。
3. **libass 能力探测**——判断当前 ffmpeg 是否编译了 libass，
   决定动态字幕走「单个 ``ass=`` 滤镜烧录」还是「Pillow PNG overlay」降级路径。

**硬约束**（与 v4.60 补丁说明一致）：

* 严禁 PyTorch 全量重型依赖——本地推理只用 ``onnxruntime``（CPU / CoreML）；
* ``onnxruntime`` 缺失、模型文件缺失、``cv2`` 缺失、深度推理异常
  一律**静默降级**（返回 ``None`` / 空结果），绝不打断渲染；
* 所有增强都由配置开关控制，默认关闭 → 历史行为逐字不变；
* 深度图与帧序列都做磁盘缓存，重跑不重复推理。
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

#: 支持「OpenCV 亚像素缓动引擎」的动效集合。
#:
#: 这些动效在 Stage 7 里由本模块逐帧烘焙；其余动效（``static`` / ``pan_*`` /
#: ``shake``）仍走既有 FFmpeg 链路（``scale+pad`` / 2x 超采样滑动 crop /
#: ``zoompan`` 抖动表达式）——``shake`` 的抖动本来就是设计意图，不该被平滑掉。
SUBPIXEL_MOTIONS: frozenset[str] = frozenset(
    {
        "zoom_in",
        "zoom_out",
        "tilt_left",
        "tilt_right",
        "breathing",
    }
)

#: 景深视差默认强度（占安全框宽度的比例）。
DEFAULT_DEPTH_STRENGTH: float = 0.012

#: 单场景烘焙帧序列的磁盘预算（字节）——超出即回退 FFmpeg zoompan。
MAX_SCENE_FRAME_BYTES: int = 48 * 1024 * 1024

#: 整话烘焙帧序列的总磁盘预算（字节）——超出后剩余场景回退 zoompan。
MAX_TOTAL_FRAME_BYTES: int = 256 * 1024 * 1024

#: 深度估计默认输入边长（Depth-Anything-V2-Small 的原生分辨率）。
DEFAULT_DEPTH_INPUT_SIZE: int = 518

#: ImageNet 均值 / 标准差（Depth-Anything-V2 的官方预处理）。
_IMAGENET_MEAN = (0.485, 0.456, 0.406)
_IMAGENET_STD = (0.229, 0.224, 0.225)


def quintic_ease_in_out(t: float) -> float:
    """五次平滑曲线（quintic ease-in-out）：``6t^5 - 15t^4 + 10t^3``。

    比三次 smoothstep（``3t^2 - 2t^3``）多两阶导数连续性，
    在起止与转折处的加速度变化更平滑——这正是消除 ``zoompan``
    整数坐标步进「一顿一顿」的关键。
    """
    value = min(1.0, max(0.0, float(t)))
    return value * value * value * (value * (value * 6.0 - 15.0) + 10.0)


@dataclass(frozen=True)
class MotionTransform:
    """某一时刻的镜头变换参数（像素 / 倍率）。"""

    zoom: float
    offset_x: float
    offset_y: float


def supports_subpixel(motion: str) -> bool:
    """该动效是否走 OpenCV 亚像素缓动引擎。"""
    return str(motion) in SUBPIXEL_MOTIONS


def motion_transform(
    motion: str,
    progress: float,
    *,
    safe_w: int,
    safe_h: int,
) -> MotionTransform:
    """按动效类型计算第 ``progress`` 时刻（0~1）的镜头变换。

    各动效的幅度与 Stage 7 既有 FFmpeg 表达式保持一致：
    ``zoom_in`` 是 ``1.0 + 0.08 * eased``、``zoom_out`` 是 ``1.08 - 0.08 * eased``，
    因此开启亚像素引擎后画面构图与历史链路**对齐**，只是轨迹更平滑。
    """
    key = str(motion)
    eased = quintic_ease_in_out(progress)
    if key == "zoom_in":
        return MotionTransform(1.0 + 0.08 * eased, 0.0, 0.0)
    if key == "zoom_out":
        return MotionTransform(1.08 - 0.08 * eased, 0.0, 0.0)
    if key == "tilt_left":
        # 镜头向右偏移即为「向左摇」（画面内容右移），幅度取安全框宽度的 2%。
        return MotionTransform(1.0, 0.02 * safe_w * (1.0 - 2.0 * eased), 0.0)
    if key == "tilt_right":
        return MotionTransform(1.0, 0.02 * safe_w * (2.0 * eased - 1.0), 0.0)
    if key == "breathing":
        # 呼吸感微动：一次完整的「推—回」，幅度 3%。
        breath = math.sin(math.pi * min(1.0, max(0.0, float(progress))))
        return MotionTransform(1.0 + 0.03 * breath, 0.0, 0.0)
    if key == "shake":
        # 抖动：两个不同频率的正弦叠加，幅度取安全框短边的 0.6%。
        amp = 0.006 * min(int(safe_w), int(safe_h))
        phase = float(progress)
        return MotionTransform(
            1.06,
            amp * math.sin(phase * math.tau * 6.0),
            amp * math.cos(phase * math.tau * 4.7),
        )
    return MotionTransform(1.0, 0.0, 0.0)


# --------------------------------------------------------------------------
# libass 能力探测
# --------------------------------------------------------------------------
@lru_cache(maxsize=32)
def probe_libass_support(ffmpeg_bin: str = "ffmpeg") -> bool:
    """探测当前 ffmpeg 是否带 libass（``ass`` / ``subtitles`` 滤镜）。

    结果在进程内缓存（``ffmpeg -filters`` 输出不随运行变化）。
    探测失败（ffmpeg 不存在、超时、输出异常）一律返回 ``False``，
    调用方据此走 PNG overlay 降级路径。

    注意：``ffmpeg`` 自带的 ``subtitles`` 滤镜同样依赖 libass，
    两者出现任意一个即认为支持。
    """
    exe = shutil.which(str(ffmpeg_bin)) or str(ffmpeg_bin)
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - 环境异常
        logger.debug("libass 探测失败（%s）：%s", exe, exc)
        return False
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("ass", "subtitles"):
            return True
    return False


def clear_libass_probe_cache() -> None:
    """清空 libass 探测缓存（测试与热切换 ffmpeg 路径时用）。"""
    probe_libass_support.cache_clear()


# --------------------------------------------------------------------------
# 2.5D 景深视差（Depth-Anything-V2-Small ONNX）
# --------------------------------------------------------------------------
def _import_onnxruntime() -> Any | None:
    """软导入 ``onnxruntime``；缺失返回 ``None``（不抛异常）。"""
    try:
        import onnxruntime  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - 取决于本机是否装了可选依赖
        return None
    return onnxruntime


class DepthEstimator:
    """Depth-Anything-V2-Small ONNX 深度估计器（可选依赖，缺失即不可用）。

    * **单次推理**：每个面板只推理一次，结果以 ``{panel_id}.npy`` 落盘缓存；
    * **零重型依赖**：只用 ``onnxruntime``（CPU / CoreML），不引入 PyTorch；
    * **静默降级**：模型缺失 / 依赖缺失 / 推理异常 → ``available`` 为 ``False``，
      ``estimate()`` 返回 ``None``，调用方回退到纯亚像素缓动。
    """

    def __init__(
        self,
        model_path: str | Path | None,
        *,
        cache_dir: str | Path | None = None,
        providers: tuple[str, ...] = ("CPUExecutionProvider",),
        input_size: int = DEFAULT_DEPTH_INPUT_SIZE,
        session: Any | None = None,
    ) -> None:
        self._model_path = Path(str(model_path)) if model_path else None
        self._cache_dir = Path(str(cache_dir)) if cache_dir else None
        self._providers = tuple(providers)
        self._input_size = int(input_size)
        self._session: Any | None = session
        self._input_name: str | None = None
        self._session_ready = False

    # -- 可用性 ----------------------------------------------------------
    @property
    def model_path(self) -> Path | None:
        return self._model_path

    @property
    def cache_dir(self) -> Path | None:
        return self._cache_dir

    @property
    def available(self) -> bool:
        """模型文件与 ``onnxruntime`` 是否齐备（不触发实际推理）。

        注入了假 session（离线测试用）时，只要模型路径非空即视为可用。
        """
        if self._model_path is None or not self._model_path.is_file():
            return False
        if self._session is not None:
            return True
        return _import_onnxruntime() is not None

    # -- 内部 ------------------------------------------------------------
    def _ensure_session(self) -> Any | None:
        if self._session_ready:
            return self._session
        self._session_ready = True
        if self._session is not None:
            return self._session
        if not self.available:
            return None
        ort = _import_onnxruntime()
        if ort is None:  # pragma: no cover - 依赖缺失
            return None
        providers = [
            p
            for p in self._providers
            if p in (getattr(ort, "get_available_providers", lambda: [])() or [])
        ] or None
        try:
            self._session = ort.InferenceSession(
                str(self._model_path),
                providers=providers or ["CPUExecutionProvider"],
            )
            inputs = self._session.get_inputs()
            if inputs:
                self._input_name = inputs[0].name
        except Exception as exc:  # pragma: no cover - 模型损坏等
            logger.debug("深度模型会话创建失败：%s", exc)
            self._session = None
        return self._session

    def _cache_path(self, panel_id: str) -> Path | None:
        if self._cache_dir is None:
            return None
        safe = "".join(ch for ch in str(panel_id) if ch.isalnum() or ch in "-_.")
        if not safe:
            return None
        return self._cache_dir / f"{safe}.npy"

    # -- 对外 ------------------------------------------------------------
    def estimate(
        self,
        image_path: str | Path,
        panel_id: str,
    ) -> np.ndarray | None:
        """估计面板深度图，返回归一化到 0~1 的 ``(H, W)`` float32 数组。

        缓存命中直接读盘（不重复推理）；未命中则推理一次并原子落盘。
        任何异常都返回 ``None``，不打断渲染。
        """
        cache_path = self._cache_path(panel_id)
        if cache_path is not None and cache_path.is_file():
            try:
                cached = np.load(cache_path)
                if cached.ndim == 2:
                    return cached.astype(np.float32, copy=False)
            except Exception as exc:  # pragma: no cover - 缓存损坏
                logger.debug("深度缓存读取失败（%s）：%s", cache_path, exc)

        session = self._ensure_session()
        if session is None:
            return None
        depth = self._run_inference(session, Path(str(image_path)))
        if depth is None:
            return None
        if cache_path is not None:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_suffix(".npy.tmp")
                # 用文件对象写：np.save 传路径时会自动补 ".npy" 后缀，
                # 那会让临时文件变成 "*.npy.tmp.npy"，os.replace 就找不到它。
                with open(tmp, "wb") as handle:
                    np.save(handle, depth)
                os.replace(tmp, cache_path)
            except Exception as exc:  # pragma: no cover - 磁盘异常
                logger.debug("深度缓存写入失败（%s）：%s", cache_path, exc)
        return depth

    def _run_inference(self, session: Any, image_path: Path) -> np.ndarray | None:
        try:
            import cv2  # type: ignore[import-not-found]
            from PIL import Image  # type: ignore[import-not-found]
        except Exception as exc:  # pragma: no cover - 依赖缺失
            logger.debug("深度推理依赖缺失：%s", exc)
            return None
        try:
            with Image.open(image_path) as img:
                rgb = img.convert("RGB")
                width, height = rgb.size
                resized = rgb.resize(
                    (self._input_size, self._input_size),
                    Image.Resampling.BILINEAR,
                )
                arr = np.asarray(resized, dtype=np.float32) / 255.0
            arr = (arr - np.asarray(_IMAGENET_MEAN, dtype=np.float32)) / np.asarray(
                _IMAGENET_STD, dtype=np.float32
            )
            tensor = np.transpose(arr, (2, 0, 1))[None, ...].astype(np.float32)
            name = self._input_name or session.get_inputs()[0].name
            outputs = session.run(None, {name: tensor})
            raw = np.asarray(outputs[0], dtype=np.float32)
            depth = raw.reshape(raw.shape[-2], raw.shape[-1])
            depth = cv2.resize(depth, (width, height), interpolation=cv2.INTER_LINEAR)
            lo = float(np.min(depth))
            hi = float(np.max(depth))
            if not math.isfinite(lo) or not math.isfinite(hi) or hi - lo < 1e-6:
                return None
            return ((depth - lo) / (hi - lo)).astype(np.float32)
        except Exception as exc:  # pragma: no cover - 模型异常
            logger.debug("深度推理失败：%s", exc)
            return None


# --------------------------------------------------------------------------
# 亚像素帧烘焙
# --------------------------------------------------------------------------
def estimate_frame_bytes(safe_w: int, safe_h: int, frames: int) -> int:
    """估算烘焙帧序列的磁盘占用（JPEG q92 的经验值）。"""
    return int(safe_w) * int(safe_h) * int(frames) // 4


def _load_rgb(path: Path) -> np.ndarray | None:
    """读图 → RGB ``uint8`` 数组；失败返回 ``None``。"""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - 依赖缺失
        return None
    try:
        with Image.open(path) as img:
            return np.asarray(img.convert("RGB"), dtype=np.uint8)
    except Exception as exc:  # pragma: no cover - 坏图
        logger.debug("读取图片失败（%s）：%s", path, exc)
        return None


def _contain_canvas(
    image: np.ndarray,
    *,
    safe_w: int,
    safe_h: int,
    crop_ratio: tuple[float, float, float, float] | None,
) -> tuple[np.ndarray, np.ndarray]:
    """把源图按「等比内接 + 居中补边」贴到 ``safe_w x safe_h`` 画布。

    返回 ``(RGB 画布, alpha 掩码)``；``crop_ratio`` 非空时先按比例裁切
    （复刻 FFmpeg ``crop=w='iw*{w}':h='ih*{h}':x='iw*{x}':y='ih*{y}'``）。
    """
    src = image
    if crop_ratio is not None:
        x_ratio, y_ratio, w_ratio, h_ratio = crop_ratio
        ih, iw = src.shape[:2]
        x = int(iw * float(x_ratio))
        y = int(ih * float(y_ratio))
        w = max(1, int(iw * float(w_ratio)))
        h = max(1, int(ih * float(h_ratio)))
        x = max(0, min(x, iw - 1))
        y = max(0, min(y, ih - 1))
        w = max(1, min(w, iw - x))
        h = max(1, min(h, ih - y))
        src = src[y : y + h, x : x + w]

    ih, iw = src.shape[:2]
    scale = min(safe_w / float(iw), safe_h / float(ih))
    new_w = max(1, int(round(iw * scale)))
    new_h = max(1, int(round(ih * scale)))
    try:
        import cv2  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - 依赖缺失
        return np.zeros((safe_h, safe_w, 3), dtype=np.uint8), np.zeros(
            (safe_h, safe_w), dtype=np.uint8
        )
    resized = cv2.resize(src, (new_w, new_h), interpolation=cv2.INTER_AREA)

    canvas = np.zeros((safe_h, safe_w, 3), dtype=np.uint8)
    alpha = np.zeros((safe_h, safe_w), dtype=np.uint8)
    off_x = (safe_w - new_w) // 2
    off_y = (safe_h - new_h) // 2
    canvas[off_y : off_y + new_h, off_x : off_x + new_w] = resized
    alpha[off_y : off_y + new_h, off_x : off_x + new_w] = 255
    return canvas, alpha


def bake_motion_frames(
    *,
    image_path: str | Path,
    background_path: str | Path | None,
    motion: str,
    frames: int,
    safe_w: int,
    safe_h: int,
    overlay_x: int,
    overlay_y: int,
    out_dir: str | Path,
    crop_ratio: tuple[float, float, float, float] | None = None,
    depth_map: np.ndarray | None = None,
    depth_strength: float = DEFAULT_DEPTH_STRENGTH,
    quality: int = 92,
) -> list[Path] | None:
    """逐帧烘焙运镜画面，返回帧文件列表；任何失败返回 ``None``（调用方回退 zoompan）。

    输出的是**已与背景合成**的 RGB JPEG 序列：前景层用 ``cv2.warpAffine``
    做亚像素变换，再按 alpha 混合回背景安全框区域。这样既保住了 FFmpeg 链路
    「透明补边」的观感，又不需要 PNG 序列（体积可控，16GB 内存机器也稳）。
    """
    try:
        import cv2  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - 依赖缺失
        logger.debug("亚像素引擎依赖缺失：%s", exc)
        return None

    frame_count = max(1, int(frames))
    source = _load_rgb(Path(str(image_path)))
    if source is None:
        return None
    canvas, alpha = _contain_canvas(
        source,
        safe_w=int(safe_w),
        safe_h=int(safe_h),
        crop_ratio=crop_ratio,
    )
    if not alpha.any():
        logger.debug("亚像素引擎跳过：源图裁切后为空（%s）", image_path)
        return None

    background: np.ndarray | None = None
    if background_path is not None:
        background = _load_rgb(Path(str(background_path)))
    if background is None:
        # 没有背景就没法做 alpha 合成（PNG 序列体积不可控）→ 交回调用方回退。
        return None

    out_root = Path(str(out_dir))
    try:
        out_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # pragma: no cover - 磁盘异常
        logger.debug("亚像素帧目录创建失败：%s", exc)
        return None

    depth = None
    if depth_map is not None:
        try:
            depth = cv2.resize(
                np.asarray(depth_map, dtype=np.float32),
                (int(safe_w), int(safe_h)),
                interpolation=cv2.INTER_LINEAR,
            )
        except Exception as exc:  # pragma: no cover - 深度图异常
            logger.debug("深度图缩放失败：%s", exc)
            depth = None

    # 背景安全框区域（前景最终要贴回的位置）。
    bx = int(overlay_x)
    by = int(overlay_y)
    region = background[by : by + int(safe_h), bx : bx + int(safe_w)]
    if region.shape[0] != int(safe_h) or region.shape[1] != int(safe_w):
        logger.debug("亚像素引擎跳过：背景安全框区域越界")
        return None

    cx = safe_w / 2.0
    cy = safe_h / 2.0
    written: list[Path] = []
    for index in range(frame_count):
        progress = index / float(frame_count - 1) if frame_count > 1 else 0.0
        transform = motion_transform(
            motion,
            progress,
            safe_w=int(safe_w),
            safe_h=int(safe_h),
        )
        scale = max(0.01, float(transform.zoom))
        matrix = np.array(
            [
                [scale, 0.0, cx * (1.0 - scale) + float(transform.offset_x)],
                [0.0, scale, cy * (1.0 - scale) + float(transform.offset_y)],
            ],
            dtype=np.float64,
        )
        warped = cv2.warpAffine(
            canvas,
            matrix,
            (int(safe_w), int(safe_h)),
            flags=cv2.INTER_LANCZOS4,
            borderMode=cv2.BORDER_REPLICATE,
        )
        warped_alpha = cv2.warpAffine(
            alpha,
            matrix,
            (int(safe_w), int(safe_h)),
            flags=cv2.INTER_LANCZOS4,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        if depth is not None:
            # 2.5D 视差：近景（depth≈1）相对背景位移更多。
            disp = (depth - 0.5) * float(depth_strength) * float(safe_w)
            map_x = np.arange(safe_w, dtype=np.float32)[None, :] + disp
            map_y = np.arange(safe_h, dtype=np.float32)[:, None] * np.ones(
                (1, safe_w), dtype=np.float32
            )
            warped = cv2.remap(
                warped,
                map_x,
                map_y,
                interpolation=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_REPLICATE,
            )
            warped_alpha = cv2.remap(
                warped_alpha,
                map_x,
                map_y,
                interpolation=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0,
            )

        a = warped_alpha.astype(np.float32)[:, :, None] / 255.0
        composed = (
            region.astype(np.float32) * (1.0 - a) + warped.astype(np.float32) * a
        ).clip(0, 255).astype(np.uint8)

        frame_path = out_root / f"frame_{index:06d}.jpg"
        try:
            Image.fromarray(composed, mode="RGB").save(
                frame_path, format="JPEG", quality=int(quality)
            )
        except Exception as exc:  # pragma: no cover - 写盘异常
            logger.debug("亚像素帧写入失败：%s", exc)
            return None
        written.append(frame_path)
    return written


__all__ = [
    "DEFAULT_DEPTH_INPUT_SIZE",
    "DEFAULT_DEPTH_STRENGTH",
    "MAX_SCENE_FRAME_BYTES",
    "MAX_TOTAL_FRAME_BYTES",
    "SUBPIXEL_MOTIONS",
    "DepthEstimator",
    "MotionTransform",
    "bake_motion_frames",
    "clear_libass_probe_cache",
    "estimate_frame_bytes",
    "motion_transform",
    "probe_libass_support",
    "quintic_ease_in_out",
    "supports_subpixel",
]
