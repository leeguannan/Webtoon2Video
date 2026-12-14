"""Stage 1 附属：单话「人工素材」导入与留存（Patch v4.75）。

**为什么需要**：``catalog.json`` 是站点目录的**快照**。某一话在源站被付费墙 /
地区锁挡掉时，目录里只有 ``is_locked=true`` 且没有 ``viewer_url``，Stage 1 会
直接跳过，下游全部不可用。用户手上其实有素材（自己买的、自己下载的），只是
流水线里没有地方放。

**本模块只做一件事**：把用户指定的本地目录 / ZIP 收进作品的「人工素材层」，
并据此产出 Stage 1 的 ``01_raw/``。它**不改写** ``catalog.json``，也不碰 Stage 2
之后任何产物 —— 锁定的真相仍以站点快照为准，人工层只是**叠加**在它上面。
导入完成即停止，S2 之后一律由用户手动触发。

存储布局::

    workspace/{series_id}/sources/ep_009/
        source.json        # EpisodeSourceRecord：来源、导入时间、张数
        001.jpg 002.jpg    # 按自然序重命名的原图（永久保留）

``01_raw/`` 里的文件是从这里**硬链接**过去的（同盘零额外占用）。这样
``ManifestManager.reset_from_stage("s1_crawler")`` 清空 ``01_raw`` 之后，
Stage 1 仍能从人工素材层原样重建，用户不必重新导入一次 —— 这是把素材另存一
份、而不是直接写 ``01_raw`` 的唯一原因。
"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from core.manifest import ManifestManager
from stages.s0_catalog import IMAGE_SUFFIXES
from stages.s1_crawler import (
    MAX_IMAGE_BYTES,
    ImageValidationError,
    image_filename,
    validate_image_bytes,
)

#: 作品目录下存放人工素材的目录名。
SOURCES_DIRNAME = "sources"

#: 每话素材目录里的元数据文件名。
SOURCE_META_NAME = "source.json"

#: 素材来源类型：目前只有「人工导入」。
SOURCE_TYPE_MANUAL = "manual"

#: 单话素材张数上限（正常条漫一话几十张，防御异常输入）。
MAX_IMPORT_IMAGES = 1200

#: 单话素材总字节上限（防御误选整个下载目录）。
MAX_IMPORT_BYTES = 1536 * 1024 * 1024

#: ZIP 内条目数上限（防御压缩炸弹）。
MAX_ZIP_MEMBERS = 5000

#: 浏览器上传 ZIP 的大小上限（base64 传输，超过这个量级基本是选错了文件）。
MAX_ZIP_BYTES = 256 * 1024 * 1024

#: 采集时整目录跳过的名字（macOS 资源分支 / 系统垃圾）。
_IGNORED_PARTS = frozenset({"__MACOSX", ".DS_Store", "Thumbs.db"})

#: ``ep_009`` → 9。
_EP_DIR_RE = re.compile(r"^ep_(?P<no>\d{1,4})$")

_NATURAL_RE = re.compile(r"(\d+)")

#: ZIP 分块流式读取的块大小（64KB）。
_ZIP_READ_CHUNK = 64 * 1024

#: Windows 绝对路径盘符（``C:`` / ``C:\``）。
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class EpisodeSourceError(RuntimeError):
    """人工素材导入失败（路径不对 / 图片不可用 / 已存在且未允许覆盖）。"""


def natural_key(name: str) -> tuple[object, ...]:
    """自然序排序键：``2.jpg`` 排在 ``10.jpg`` 前面（字典序会反过来）。"""
    parts = _NATURAL_RE.split(name)
    return tuple(int(part) if index % 2 else part.lower() for index, part in enumerate(parts))


def utc_now() -> str:
    """当前 UTC 时间（ISO-8601，秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# 元数据
# --------------------------------------------------------------------------
class EpisodeSourceRecord(BaseModel):
    """一话人工素材的落盘元数据（``sources/ep_009/source.json``）。"""

    model_config = ConfigDict(extra="ignore")

    episode_no: int
    episode_id: str = ""
    source_type: str = SOURCE_TYPE_MANUAL
    #: 导入时的原始路径（目录绝对路径，或 ZIP 文件名）。
    origin: str = ""
    imported_at: str = ""
    image_count: int = 0
    total_bytes: int = 0
    formats: list[str] = Field(default_factory=list)


@dataclass
class SourceImportResult:
    """导入 / 预检的返回结果（``dry_run`` 时只填不落盘的那部分）。"""

    episode_no: int
    dry_run: bool = True
    image_count: int = 0
    total_bytes: int = 0
    formats: list[str] = field(default_factory=list)
    sample_names: list[str] = field(default_factory=list)
    sample_width: int = 0
    sample_height: int = 0
    failures: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    overwritten: bool = False
    record: EpisodeSourceRecord | None = None
    raw_dir: str = ""

    def to_payload(self) -> dict[str, object]:
        """转成 API 响应（前端预览 / 结果提示共用一套字段）。"""
        return {
            "episode_no": self.episode_no,
            "dry_run": self.dry_run,
            "image_count": self.image_count,
            "total_bytes": self.total_bytes,
            "formats": list(self.formats),
            "sample_names": list(self.sample_names),
            "sample_width": self.sample_width,
            "sample_height": self.sample_height,
            "failures": list(self.failures),
            "warnings": list(self.warnings),
            "overwritten": self.overwritten,
            "record": self.record.model_dump() if self.record is not None else None,
            "raw_dir": self.raw_dir,
        }


# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
def sources_root(series_dir: str | Path) -> Path:
    """作品的素材层根目录：``workspace/{series_id}/sources/``。"""
    return Path(series_dir) / SOURCES_DIRNAME


def source_dir(series_dir: str | Path, episode_no: int) -> Path:
    """某话的素材目录：``sources/ep_009/``。"""
    return sources_root(series_dir) / f"ep_{int(episode_no):03d}"


def load_source(series_dir: str | Path, episode_no: int) -> EpisodeSourceRecord | None:
    """读取某话的人工素材元数据；没有或损坏一律返回 ``None``。"""
    path = source_dir(series_dir, episode_no) / SOURCE_META_NAME
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    payload.setdefault("episode_no", int(episode_no))
    try:
        return EpisodeSourceRecord.model_validate(payload)
    except ValueError:
        return None


def _episode_no_of_dir(name: str) -> int | None:
    match = _EP_DIR_RE.match(name)
    return int(match.group("no")) if match else None


def list_sources(series_dir: str | Path) -> dict[int, EpisodeSourceRecord]:
    """列出作品下所有已导入素材的话次（``{话号: 元数据}``）。"""
    root = sources_root(series_dir)
    if not root.is_dir():
        return {}
    records: dict[int, EpisodeSourceRecord] = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        episode_no = _episode_no_of_dir(child.name)
        if episode_no is None:
            continue
        record = load_source(series_dir, episode_no)
        if record is not None:
            records[int(record.episode_no)] = record
    return records


def _source_images(folder: Path) -> list[Path]:
    """素材目录里的图片（按自然序，忽略 ``source.json`` 与隐藏文件）。"""
    if not folder.is_dir():
        return []
    images = [
        path
        for path in folder.iterdir()
        if path.is_file()
        and path.suffix.lower() in IMAGE_SUFFIXES
        and not path.name.startswith(".")
    ]
    return sorted(images, key=lambda path: natural_key(path.name))


def manual_source_dir(series_dir: str | Path, episode_no: int) -> Path | None:
    """某话可用的素材目录；没有元数据或目录是空的都返回 ``None``。"""
    record = load_source(series_dir, episode_no)
    if record is None:
        return None
    folder = source_dir(series_dir, episode_no)
    if not _source_images(folder):
        return None
    return folder


# --------------------------------------------------------------------------
# 候选收集（本地目录 / ZIP）
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class _Candidate:
    """一张待导入的图片：显示名 + 自然序键 + 惰性读取器。"""

    name: str
    key: tuple[object, ...]
    read: Callable[[], bytes]


def _is_image_file(path: Path) -> bool:
    return (
        path.is_file()
        and path.suffix.lower() in IMAGE_SUFFIXES
        and not path.name.startswith(".")
        and path.name not in _IGNORED_PARTS
    )


def _natural_key_by_relative(folder: Path):
    return lambda path: natural_key(path.relative_to(folder).as_posix())


def _iter_dir_candidates(folder: Path, *, recursive: bool = False) -> list[_Candidate]:
    """目录里的图片候选；``recursive`` 时按相对路径排（多子目录合并用）。"""
    if not folder.is_dir():
        return []
    key_of = _natural_key_by_relative(folder) if recursive else (lambda path: natural_key(path.name))
    files = folder.rglob("*") if recursive else folder.iterdir()
    ordered = sorted((path for path in files if _is_image_file(path)), key=key_of)
    return [
        _Candidate(
            name=path.name,
            key=key_of(path),
            read=(lambda path=path: path.read_bytes()),
        )
        for path in ordered
    ]


def _extract_zip_images(archive_path: Path, destination: Path) -> list[str]:
    """把 ZIP 里的图片条目解到 ``destination``（保留目录层级），返回被忽略的条目。

    路径条目先做安全校验（拒绝绝对路径 / 盘符 / ``..`` / 空片段），再按忽略
    规则与非图片后缀过滤；总大小同时做「声明值早拒 + 实际流式字节熔断」，
    压缩炸弹在写盘中途也会被打断。
    ``__MACOSX`` / 隐藏目录一律跳过。
    """
    ignored: list[str] = []
    # 运行时读取模块常量，测试可 monkeypatch 到较小值验证流式熔断。
    max_import_bytes = MAX_IMPORT_BYTES
    with zipfile.ZipFile(archive_path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            raise EpisodeSourceError(
                f"ZIP 条目过多（{len(infos)} > {MAX_ZIP_MEMBERS}），请只打包本话图片"
            )
        dest_root = destination.resolve()
        declared = 0
        actual_total_bytes = 0
        for info in infos:
            # 路径安全校验必须在忽略规则 / 后缀过滤 / 目录跳过之前：任何可疑路径
            # 条目（含目录条目）都直接拒绝整个压缩包，确保 Zip Slip 无法绕过。
            normalized = info.filename.replace("\\", "/")
            # Patch v4.85 P2-3：符号链接条目一律拒绝整个压缩包。
            if stat.S_ISLNK(info.external_attr >> 16):
                raise EpisodeSourceError(f"ZIP 内含符号链接条目：{info.filename!r}")
            # Patch v4.85 P2-3：命令行 `zip -r ep.zip .` 会产生规范前导 "./"，
            # 只剥离这一种前缀（目录条目 "." / "./" 视为根目录跳过）；剥离后仍
            # 执行完整的绝对路径 / 盘符 / 空片段 / "." / ".." 安全校验。
            if normalized in {".", "./"}:
                continue
            while normalized.startswith("./"):
                normalized = normalized[2:]
            parts = normalized.split("/")
            if info.is_dir() and parts and parts[-1] == "":
                # 合法的目录条目以 "/" 收尾，去掉这个尾部空片段后再校验。
                parts = parts[:-1]
            if (
                not normalized
                or normalized.startswith("/")
                or (info.is_dir() and normalized == "/")
                or _WINDOWS_DRIVE_RE.match(normalized)
                or any(part in {"", ".", ".."} for part in parts)
            ):
                raise EpisodeSourceError(f"ZIP 内含非法路径条目：{info.filename!r}")
            if info.is_dir():
                continue
            if any(part in _IGNORED_PARTS or part.startswith(".") for part in parts):
                ignored.append(info.filename)
                continue
            # 只解图片后缀的条目：与「扫目录」同一口径，避免把 README 之类
            # 解出来再当成图片去校验，最后报一堆莫名其妙的不合格。
            if PurePosixPath(normalized).suffix.lower() not in IMAGE_SUFFIXES:
                ignored.append(info.filename)
                continue
            declared += max(0, info.file_size)
            if declared > max_import_bytes:
                raise EpisodeSourceError(
                    f"ZIP 解压后超过 {max_import_bytes // (1024 * 1024)}MB 上限"
                )
            target = (destination / Path(*parts)).resolve()
            if not target.is_relative_to(dest_root):
                raise EpisodeSourceError(f"ZIP 内含非法路径条目：{info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            # 不轻信 ZIP 头里声明的 file_size：CPython 的 ZipExtFile 会按
            # zipinfo.file_size 截断输出，伪造的小声明值会让压缩炸弹流被截断、
            # 最终只剩 CRC 报错。读取时用副本把该上限放宽到总上限 + 两块余量
            # （保证在上限被突破前 _left 不会归零触发 CRC 检查），由下面的
            # actual_total_bytes 真实逐块计数兜底熔断。
            read_info = copy.copy(info)
            read_info.file_size = max_import_bytes + 2 * _ZIP_READ_CHUNK
            try:
                with archive.open(read_info) as src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(_ZIP_READ_CHUNK)
                        if not chunk:
                            break
                        actual_total_bytes += len(chunk)
                        if actual_total_bytes > max_import_bytes:
                            raise EpisodeSourceError(
                                f"ZIP 解压后超过 {max_import_bytes // (1024 * 1024)}MB 上限"
                            )
                        dst.write(chunk)
            except BaseException:
                try:
                    target.unlink(missing_ok=True)
                except OSError:  # pragma: no cover - 清理半成品失败不掩盖原异常
                    pass
                raise
    return ignored


def _candidates_from_folder(folder: Path) -> tuple[list[_Candidate], list[str]]:
    """目录 → 候选。图片在下一层（解压常见结构）时自动下钻，多子目录则合并。"""
    candidates = _iter_dir_candidates(folder)
    if candidates:
        return candidates, []
    subdirs = [path for path in sorted(folder.iterdir()) if path.is_dir()]
    with_images = [path for path in subdirs if _iter_dir_candidates(path)]
    if len(with_images) == 1:
        return _iter_dir_candidates(with_images[0]), []
    if len(with_images) > 1:
        merged = _iter_dir_candidates(folder, recursive=True)
        return merged, [f"素材分散在 {len(with_images)} 个子目录，已按文件名合并排序"]
    return [], []


@contextmanager
def _candidate_source(source: Path) -> Iterator[tuple[list[_Candidate], list[str], str]]:
    """导入源 → ``(候选, 提示, 来源说明)``；ZIP 会临时解压到系统临时目录。"""
    if source.is_dir():
        candidates, warnings = _candidates_from_folder(source)
        yield candidates, warnings, str(source)
        return
    if source.is_file() and zipfile.is_zipfile(source):
        with tempfile.TemporaryDirectory(prefix="w2v-episode-source-") as tmp:
            ignored = _extract_zip_images(source, Path(tmp))
            candidates, warnings = _candidates_from_folder(Path(tmp))
            if ignored:
                warnings = [f"ZIP 内已忽略 {len(ignored)} 个非图片条目", *warnings]
            yield candidates, warnings, source.name
        return
    if not source.exists():
        raise EpisodeSourceError(f"路径不存在：{source}")
    raise EpisodeSourceError(f"只支持本地目录或 ZIP 文件：{source}")


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------
def _link_or_copy(src: Path, dst: Path) -> None:
    """把 ``src`` 落到 ``dst``：优先硬链接（同盘零额外占用），失败再复制。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _measure(data: bytes) -> tuple[int, int]:
    """读取图片宽高（拿不到就返回 ``(0, 0)``，绝不因此中断导入）。"""
    try:
        with Image.open(io.BytesIO(data)) as image:
            return int(image.width), int(image.height)
    except Exception:  # noqa: BLE001 - 尺寸只用于预览展示
        return 0, 0


def materialize_raw_dir(source: Path, raw_dir: str | Path) -> tuple[list[Path], list[Path]]:
    """把素材目录里的图片搬进 ``01_raw/``（硬链接），返回 ``(新增, 已存在)``。

    顺带清掉 ``01_raw/`` 里不属于本次素材的旧切片 —— 覆盖导入张数变少时，
    多出来的旧图不能被下游误当成漫画页。
    """
    target_dir = Path(raw_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    images = _source_images(source)
    saved: list[Path] = []
    skipped: list[Path] = []
    keep: set[str] = set()
    for image in images:
        destination = target_dir / image.name
        keep.add(destination.name)
        if destination.is_file() and destination.stat().st_size == image.stat().st_size:
            skipped.append(destination)
            continue
        _link_or_copy(image, destination)
        saved.append(destination)
    for path in list(target_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES and path.name not in keep:
            try:
                path.unlink()
            except OSError:  # pragma: no cover - 权限异常不阻断导入
                pass
    return saved, skipped


def _raw_dir(series_dir: Path, episode_no: int) -> Path:
    from stages.s1_crawler import raw_dir_for  # 延迟导入：s1 反过来依赖本模块

    return raw_dir_for(series_dir, episode_no)


def materialize_raw(series_dir: str | Path, episode_no: int) -> tuple[list[Path], list[Path]]:
    """按已留存的人工素材重建某话的 ``01_raw/``（Stage 1 重跑用）。"""
    folder = manual_source_dir(series_dir, episode_no)
    if folder is None:
        return [], []
    return materialize_raw_dir(folder, _raw_dir(Path(series_dir), int(episode_no)))


def _reset_downstream(series_dir: Path, episode_no: int, raw_dir: Path) -> None:
    """导入成功后清掉 S2 及下游旧产物，并把 S1 标记为已完成。

    素材换了，旧的分镜 / 剧本 / 成片就都过期了：留着只会让人分不清
    「这次重做的」和「上次的」。人工编排的镜头组也一起清，因为它们是按旧图切的。
    """
    manager = ManifestManager(series_dir)
    try:
        manager.reset_from_stage(
            episode_no,
            "s2_segmenter",
            include_human_storyboard=True,
        )
    except Exception:  # noqa: BLE001 - 清理失败不该让「素材已导入」变成失败
        pass
    try:
        manager.mark_done(episode_no, "s1_crawler", artifact=str(raw_dir))
    except Exception:  # noqa: BLE001 - 同上
        pass


def import_episode_source(
    series_dir: str | Path,
    episode_no: int,
    source_path: str | Path,
    *,
    episode_id: str = "",
    dry_run: bool = False,
    overwrite: bool = False,
    deep_verify: bool = True,
) -> SourceImportResult:
    """把本地目录 / ZIP 收进某话的人工素材层。

    :param dry_run: 只预检（张数、格式、分辨率、失败项），不落任何文件。
    :param overwrite: 已有素材时是否允许替换（整目录替换，不留旧图）。
    :raises EpisodeSourceError: 路径不可用、无有效图片、有图片校验失败、
        或已有素材却没允许覆盖。
    """
    root = Path(series_dir)
    target = source_dir(root, int(episode_no))
    existing = load_source(root, int(episode_no))
    if existing is not None and not overwrite and not dry_run:
        raise EpisodeSourceError(
            f"第 {episode_no} 话已有导入素材（{existing.image_count} 张，"
            f"{existing.imported_at or '时间未知'}）；如需替换请勾选「覆盖」"
        )

    source = Path(source_path).expanduser()
    result = SourceImportResult(episode_no=int(episode_no), dry_run=bool(dry_run))

    with _candidate_source(source) as (candidates, warnings, origin):
        result.warnings.extend(warnings)
        if not candidates:
            raise EpisodeSourceError(f"没有找到可用图片：{source}")

        staging = target.parent / f".{target.name}.tmp"
        if not dry_run:
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)

        formats: set[str] = set()
        written = 0
        total_bytes = 0
        try:
            for candidate in candidates:
                if written >= MAX_IMPORT_IMAGES:
                    raise EpisodeSourceError(
                        f"图片超过 {MAX_IMPORT_IMAGES} 张上限，请确认是不是选错了目录"
                    )
                try:
                    data = candidate.read()
                except OSError as exc:
                    result.failures.append(
                        {"name": candidate.name, "error": f"读取失败：{exc}"}
                    )
                    continue
                if len(data) > MAX_IMAGE_BYTES:
                    result.failures.append(
                        {
                            "name": candidate.name,
                            "error": f"单张超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 上限",
                        }
                    )
                    continue
                try:
                    fmt = validate_image_bytes(data, deep_verify=deep_verify)
                except ImageValidationError as exc:
                    result.failures.append({"name": candidate.name, "error": str(exc)})
                    continue
                total_bytes += len(data)
                if total_bytes > MAX_IMPORT_BYTES:
                    raise EpisodeSourceError(
                        f"素材总大小超过 {MAX_IMPORT_BYTES // (1024 * 1024)}MB 上限"
                    )
                written += 1
                formats.add(fmt)
                if len(result.sample_names) < 5:
                    result.sample_names.append(candidate.name)
                if written == 1:
                    result.sample_width, result.sample_height = _measure(data)
                if not dry_run:
                    (staging / image_filename(written, fmt)).write_bytes(data)

            if result.failures:
                raise EpisodeSourceError(
                    f"有 {len(result.failures)} 张图片不可用（例如 "
                    f"{result.failures[0]['name']}：{result.failures[0]['error']}），"
                    "已全部取消，未改动任何文件"
                )
            if written == 0:
                raise EpisodeSourceError(f"没有找到可用图片：{source}")

            result.image_count = written
            result.total_bytes = total_bytes
            result.formats = sorted(formats)
            if dry_run:
                return result

            record = EpisodeSourceRecord(
                episode_no=int(episode_no),
                episode_id=episode_id or f"ep_{int(episode_no):03d}",
                source_type=SOURCE_TYPE_MANUAL,
                origin=origin,
                imported_at=utc_now(),
                image_count=written,
                total_bytes=total_bytes,
                formats=result.formats,
            )
            (staging / SOURCE_META_NAME).write_text(
                json.dumps(record.model_dump(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            # 整目录替换：清掉历史备份，再「旧目录 → .bak → 新目录 → 删 backup」。
            for leftover in target.parent.glob(f".{target.name}.bak*"):
                shutil.rmtree(leftover, ignore_errors=True)
            backup: Path | None = None
            if target.exists():
                backup = target.parent / f".{target.name}.bak"
                shutil.rmtree(backup, ignore_errors=True)
                target.rename(backup)
            try:
                staging.rename(target)
            except OSError:
                if backup is not None:
                    backup.rename(target)
                raise
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
                result.overwritten = True

            raw_dir = _raw_dir(root, int(episode_no))
            saved, skipped = materialize_raw_dir(target, raw_dir)
            if not saved and not skipped:  # pragma: no cover - 与 written>0 矛盾，防御
                raise EpisodeSourceError("素材已保存，但同步到 01_raw 失败")
            _reset_downstream(root, int(episode_no), raw_dir)
            result.record = record
            result.raw_dir = str(raw_dir)
            return result
        finally:
            if not dry_run:
                shutil.rmtree(staging, ignore_errors=True)
                # 失败时把空出来的 sources/ 也收掉，别在作品目录里留空壳。
                try:
                    if target.parent.is_dir() and not any(target.parent.iterdir()):
                        target.parent.rmdir()
                except OSError:  # pragma: no cover - 并发/权限异常不影响结果
                    pass


def delete_source(
    series_dir: str | Path,
    episode_no: int,
    *,
    purge_raw: bool = True,
) -> bool:
    """删除某话的人工素材；``purge_raw`` 为真时连同 ``01_raw/`` 里的切片一起清。

    删除后该话回到「完全按站点目录判断」的状态（原本锁定的仍旧锁定）。
    """
    root = Path(series_dir)
    target = source_dir(root, int(episode_no))
    if not target.is_dir():
        return False
    shutil.rmtree(target, ignore_errors=True)
    # 素材层空了就把空目录也收掉，别在作品目录里留空壳（与导入失败时同一口径）。
    try:
        if target.parent.is_dir() and not any(target.parent.iterdir()):
            target.parent.rmdir()
    except OSError:  # pragma: no cover - 并发/权限异常不影响结果
        pass
    if purge_raw:
        raw = _raw_dir(root, int(episode_no))
        if raw.is_dir():
            for path in list(raw.iterdir()):
                if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
                    try:
                        path.unlink()
                    except OSError:  # pragma: no cover - 权限异常不阻断删除
                        pass
    manager = ManifestManager(root)
    try:
        manager.reset_from_stage(
            int(episode_no),
            "s1_crawler",
            include_human_storyboard=True,
        )
    except Exception:  # noqa: BLE001 - 清状态失败不影响「素材已删」
        pass
    return True
