"""Stage 7 分段级内容寻址缓存：段哈希计算、缓存目录与原子写入、LRU 式淘汰。

本模块从 ``stages.s7_renderer`` 拆出，函数体逐字搬移，行为与原单体文件完全一致；
``stages.s7_renderer`` 继续以门面方式重导出这里的全部符号。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

from core.schemas import SubtitleLine, TimelineScene
from stages.s7_parts.s7_filters import _motion_of

#: 分段缓存目录名（相对成片所在目录，即 ``07_out/_seg_cache/``）。
#:
#: **为什么不能放进 ``07_out/_work``**：``render_episode`` 的 ``finally`` 会在
#: 渲染结束时（成功或失败）整目录删掉 ``_work``，缓存放进去会被一起清掉。
_SEG_CACHE_DIR_NAME = "_seg_cache"
#: 分段缓存文件名前缀（``seg_v_{seg_hash}.mp4``）。
_SEG_CACHE_PREFIX = "seg_v_"
#: 分段缓存上限（个分段文件）；超出后按最近访问时间淘汰最久未访问的。
_SEG_CACHE_MAX_FILES = 160
#: 缓存键版本号：任何影响画面的实现变更都要 bump，否则旧缓存会被误复用。
_SEG_HASH_VERSION = "s7-seg-cache-v1"


# --------------------------------------------------------------------------
# Patch v4.51：分段级内容寻址缓存（seg_hash / 落盘 / 淘汰）
# --------------------------------------------------------------------------
def _sha256_file(path: str | Path) -> str:
    """文件内容的 SHA-256（十六进制）。

    读不到文件时返回 ``"-"``：调用方已经校验过素材存在，这里再抛异常只会
    把「素材缺失」变成更难懂的编码错误。
    """
    target = Path(path)
    try:
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return "-"


def _compute_segment_hash(
    *,
    width: int,
    height: int,
    fps: int,
    background_blur: int,
    background_darken: float,
    video_encoder: str,
    video_preset: str,
    video_crf: int | None,
    video_bitrate: str | None,
    video_maxrate: str | None,
    video_bufsize: str | None,
    scenes: Sequence[TimelineScene],
    scene_images: Sequence[Path],
    seg_begin_ms: int,
    subtitles: Sequence[tuple[SubtitleLine, Path, int, int]],
    subtitle_shift_ms: int,
    cover_png: Path | None,
    cover_duration_ms: int,
    cover_fade_in_ms: int,
    cover_fade_out_ms: int,
    outro_png: Path | None,
    outro_duration_ms: int,
    outro_fade_in_ms: int,
    outro_fade_out_ms: int,
    quality: str = "final",
    fast_draft: bool = False,
    extra: str = "",
) -> str:
    """算分段缓存键（内容寻址）。

    **覆盖清单**（任何一项变了，画面就可能变，必须进哈希）：

    1. 画幅与帧率：``width`` / ``height`` / ``fps``；
    2. 背景相关参数：``background_blur`` / ``background_darken``；
    3. 编码器与码率参数：``video_encoder`` / ``video_preset`` / ``video_crf`` /
       ``video_bitrate`` / ``video_maxrate`` / ``video_bufsize``；
    4. 段内每个场景：图片文件内容 SHA-256、``duration_ms``、运镜 ``motion``、
       ``focus_region``、``focus_band``、``pan_start_ratio`` / ``pan_end_ratio``、
       相对起点 ``start_ms - seg_begin_ms``；
    5. 段内每条字幕：相对起止 ``(start_ms - seg_begin_ms, end_ms - seg_begin_ms)``、
       overlay 位置 ``(x, y)``、字幕 PNG 内容 SHA-256；
    6. 字幕整体位移 ``subtitle_shift_ms``（片头时长）；
    7. 首段封页 / 末段片包：PNG 内容 SHA-256 + 时长 + 淡入淡出参数。

    段内相对时间用 ``seg_begin_ms`` 作基准，所以分段切分点变了哈希也会变。

    **Patch v4.60**：新增 ``extra`` 开关位（默认空串 → **哈希逐字不变**）。
    幕间转场、OpenCV 亚像素运镜、动态字幕这些「不进 scene 数据但会改画面」的新
    能力，由调用方把差异拼成 ``extra`` 传进来——空串时完全不影响历史缓存键。
    """
    parts: list[str] = [f"v={_SEG_HASH_VERSION}"]
    # Patch v4.52：画质档位进哈希——草稿分段缓存与正式高清分段缓存互不污染。
    parts.append(f"quality={str(quality or 'final')}|draft={int(bool(fast_draft))}")
    if extra:
        parts.append(f"extra={extra}")
    parts.append(f"canvas={int(width)}x{int(height)}@{int(fps)}")
    parts.append(f"bg={int(background_blur)}/{float(background_darken)}")
    parts.append(
        "enc={}|preset={}|crf={}|br={}|max={}|buf={}".format(
            video_encoder,
            video_preset,
            video_crf,
            video_bitrate,
            video_maxrate,
            video_bufsize,
        )
    )
    for scene, image in zip(scenes, scene_images):
        parts.append(
            "scene|{}|{}|{}|{}|{}|{}|{}|{}|{}".format(
                int(scene.scene_index),
                _sha256_file(image),
                int(scene.duration_ms),
                _motion_of(scene),
                repr(getattr(scene, "focus_region", None)),
                bool(getattr(scene, "focus_band", False)),
                repr(getattr(scene, "pan_start_ratio", None)),
                repr(getattr(scene, "pan_end_ratio", None)),
                int(scene.start_ms) - int(seg_begin_ms),
            )
        )
    for line, png, offset_x, offset_y in subtitles:
        parts.append(
            "sub|{}|{}|{}|{}|{}|{}".format(
                int(line.index),
                int(line.start_ms) - int(seg_begin_ms),
                int(line.end_ms) - int(seg_begin_ms),
                int(offset_x),
                int(offset_y),
                _sha256_file(png),
            )
        )
    parts.append(f"shift={int(subtitle_shift_ms)}")
    parts.append(
        "cover|{}|{}|{}|{}".format(
            _sha256_file(cover_png) if cover_png is not None else "-",
            int(cover_duration_ms),
            int(cover_fade_in_ms),
            int(cover_fade_out_ms),
        )
    )
    parts.append(
        "outro|{}|{}|{}|{}".format(
            _sha256_file(outro_png) if outro_png is not None else "-",
            int(outro_duration_ms),
            int(outro_fade_in_ms),
            int(outro_fade_out_ms),
        )
    )
    return hashlib.sha256(";".join(parts).encode("utf-8")).hexdigest()


def _segment_cache_dir(out_path: Path) -> Path:
    """分段缓存目录：``<成片所在目录>/_seg_cache``（在 ``_work`` 之外，不会被清）。"""
    return Path(out_path).parent / _SEG_CACHE_DIR_NAME


def _prune_segment_cache(
    cache_dir: Path,
    *,
    limit: int = _SEG_CACHE_MAX_FILES,
    keep: Sequence[Path] = (),
) -> list[Path]:
    """按最近访问时间淘汰分段缓存，返回被删掉的文件。

    排序键用 **atime**（访问时间）：命中缓存时 :func:`os.utime` 会刷新它，
    所以「最近真正用过的分段」会被留在最后。``keep`` 里的文件本轮正在用，
    永不淘汰。
    """
    directory = Path(cache_dir)
    if not directory.is_dir():
        return []
    protected = {Path(path).resolve() for path in keep}
    files = [
        path
        for path in directory.glob(f"{_SEG_CACHE_PREFIX}*.mp4")
        if path.is_file()
    ]
    if len(files) <= int(limit):
        return []
    files.sort(key=lambda path: path.stat().st_atime)
    excess = len(files) - int(limit)
    removed: list[Path] = []
    for path in files:
        if excess <= 0:
            break
        try:
            if path.resolve() in protected:
                continue
            path.unlink()
        except OSError:
            continue
        removed.append(path)
        excess -= 1
    return removed
