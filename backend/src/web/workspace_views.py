"""工作区视图拼装与磁盘状态转换（PATCH v4.59 第二轮整理，从 ``web/server.py`` 拆出）。

``WorkspaceView`` 是「磁盘上有什么」到「前端看到的 JSON」之间的那一层：
它负责扫描 ``workspace/`` 下的作品目录、把 manifest / 渲染元数据 / 记忆草稿
翻译成列表项与详情项。它与 HTTP 路由无关，因此单独成文件，``server.py``
通过 ``from web.workspace_views import WorkspaceView`` 门面重导出。

``_probe_video_geometry`` 只服务于本模块（``render_meta.json`` 缺失时的 ffprobe 兜底）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from core import panel_edit
from core.branding_render import load_episode_render_options
from core.config import (
    AppConfig,
    SeriesTTSConfig,
    load_series_config,
    merge_series_tts,
)
from core.manifest import (
    ARCHIVE_INTERMEDIATE_DIRS,
    SEG_CACHE_DIR_NAME,
    ManifestManager,
    dir_size,
    infer_stage_artifacts,
    infer_stage_status,
)
from core.memory_draft import resolve_episode_memory_status
from core.publish_copy import load_publish_copy
from core.schemas import (
    CharacterProfile,
    NarrationScript,
    ScriptBeat,
    SeriesCatalog,
    StageStatus,
    StoryBibleV2,
    load_model,
)
from stages import episode_source, s0_catalog, s5_tts, s6_timeline, s7_renderer
from web.job_runner import STAGE_DEFS, EpisodeState, JobRunner
from web.schemas import _VisionPayload

def _probe_video_geometry(path: Path) -> dict[str, Any]:
    """探测成片的分辨率与帧率（Patch v4.52）。

    ``render_meta.json`` 缺失的历史成片需要现场兜底；ffprobe 不可用或
    文件不是合法视频时返回空字典（调用方按 0 处理）。
    """
    if not path.is_file() or shutil.which("ffprobe") is None:
        return {}
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,r_frame_rate",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if completed.returncode != 0:
            return {}
        streams = (json.loads(completed.stdout or "{}") or {}).get("streams") or []
        if not streams:
            return {}
        stream = streams[0]
        rate = str(stream.get("r_frame_rate") or "")
        fps = 0.0
        if "/" in rate:
            num, _, den = rate.partition("/")
            try:
                fps = float(num) / float(den or 1)
            except ValueError:
                fps = 0.0
        return {
            "width": int(stream.get("width") or 0),
            "height": int(stream.get("height") or 0),
            "fps": round(fps, 3),
        }
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _panel_mtime_ns(panels_dir: Path, name: str) -> int:
    """面板图片的修改时间戳（纳秒），用作 ``image_url`` 的缓存击穿参数。

    Patch v4.70：原图被裁剪 / 还原 / 拆分后文件名不变，只靠 URL 无法让
    浏览器与 ``02_panels/.thumbs`` 的旧缓存失效。文件不存在时退回 0
    （此时图片本就加载不出来，URL 里带 0 不会更糟）。
    """
    try:
        return int((panels_dir / name).stat().st_mtime_ns)
    except OSError:
        return 0


class WorkspaceView:
    """把工作区磁盘状态拼装成前端 ``SeriesItem`` 结构。"""

    def __init__(self, config: AppConfig, runner: JobRunner | None = None) -> None:
        self.config = config
        self.runner = runner
        self.registry = s0_catalog.CatalogRegistry(config.workspace_root())

    # ---- 作品级 ----
    def series_ids(self) -> list[str]:
        return [item.series_id for item in self.registry.load_index()]

    def catalog(self, series_id: str) -> SeriesCatalog | None:
        return self.registry.load_catalog(series_id)

    def series_item(self, series_id: str) -> dict[str, Any]:
        catalog = self.catalog(series_id)
        if catalog is None:
            raise HTTPException(status_code=404, detail=f"作品未登记：{series_id}")
        series_dir = self.registry.series_dir(series_id)
        series_config = load_series_config(series_dir)
        return {
            "series_id": catalog.series_id,
            "series_title": catalog.series_title,
            "list_url": catalog.list_url,
            "narration_voice_override": series_config.voice,
            "story_bible": self.story_bible(series_id),
            "episodes": [
                self.episode_item(series_id, episode.episode_no) for episode in catalog.episodes
            ],
        }

    # ---- 记忆体 ----
    def story_bible(self, series_id: str) -> dict[str, Any]:
        series_dir = self.registry.series_dir(series_id)
        path = series_dir / "story_bible.json"
        bible: StoryBibleV2 | None = None
        if path.is_file():
            try:
                bible = load_model(StoryBibleV2, path)
            except Exception:  # noqa: BLE001 - 记忆体损坏时退回空结构
                bible = None
        if bible is None:
            bible = StoryBibleV2(series_id=series_id, series_title="")
        return {
            "series_id": bible.series_id,
            "narration_style": bible.narration_style,
            "characters": [item.model_dump() for item in bible.characters],
            "plot_threads": [item.model_dump() for item in bible.plot_threads],
            "arc_summaries": [item.model_dump() for item in bible.arc_summaries],
            "recent_digests": [item.model_dump() for item in bible.episodes_index],
            "snapshots_ep_nos": list(bible.snapshots_ep_nos),
        }

    # ---- 单话 ----
    def episode_dir(self, series_id: str, episode_no: int) -> Path:
        return self.registry.series_dir(series_id) / "episodes" / f"ep_{episode_no:03d}"

    def episode_viewer_url(self, series_id: str, episode_no: int, episode: Any = None) -> str:
        """话次的「原漫链接」（Patch v4.13）。

        主来源是作品目录里的 ``catalog.json``（``episodes[].viewer_url``）；
        缺失时按顺序回退：

        1. ``episodes_catalog.json``（历史命名，部分作品目录里仍有）；
        2. 话次目录里落盘的 ``episode.json`` 的 ``source_url``（``EpisodeMeta``）。

        三处都没有就返回空串——前端据此隐藏「查看原漫」入口，而不是给出坏链接。
        """
        url = str(getattr(episode, "viewer_url", "") or "").strip()
        if url:
            return url
        series_dir = self.registry.series_dir(series_id)
        for filename in ("catalog.json", "episodes_catalog.json"):
            path = series_dir / filename
            if not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            for item in payload.get("episodes") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    item_no = int(item.get("episode_no") or 0)
                except (TypeError, ValueError):
                    continue
                if item_no != episode_no:
                    continue
                url = str(item.get("viewer_url") or "").strip()
                if url:
                    return url
        meta_path = self.episode_dir(series_id, episode_no) / "episode.json"
        if meta_path.is_file():
            try:
                payload = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict):
                url = str(payload.get("source_url") or "").strip()
                if url:
                    return url
        return ""

    def episode_item(self, series_id: str, episode_no: int) -> dict[str, Any]:
        catalog = self.catalog(series_id)
        episode = next(
            (item for item in (catalog.episodes if catalog else []) if item.episode_no == episode_no),
            None,
        )
        episode_id = f"{series_id}_ep_{episode_no:03d}"
        state = self.runner.state(episode_id) if self.runner else None
        episode_dir = self.episode_dir(series_id, episode_no)

        stages = self.stage_progress(series_id, episode_no, state)
        panels = self.panels(series_id, episode_no)
        beats = self.beats(series_id, episode_no)
        status = self.episode_status(stages, state)
        manager = ManifestManager(
            self.registry.series_dir(series_id), series_id=series_id
        )
        manifest = manager.load(episode_no)
        archived = bool(manifest.archived)
        # Patch v4.11：归档后过程目录已清空，infer 会把 S1~S6 判成 pending；
        # 只要成片还在，话次状态就保持 done，试看/导出入口不退化成 idle。
        if archived and self._episode_video_path(series_id, episode_no, episode_dir):
            status = "done"
        disk_bytes, reclaimable_bytes = self.episode_disk_metrics(
            series_id, episode_no
        )
        current_stage = state.current_stage if state and state.current_stage else ""
        if not current_stage:
            for item in stages:
                if item["status"] == "running":
                    current_stage = item["id"]
                    break
                if item["status"] == "done":
                    current_stage = item["id"]
        logs = list(state.logs) if state else []
        # Patch v4.67：发布文案读档容错（缺档 / 坏档 = None，不抛异常）。
        publish_copy = load_publish_copy(episode_dir)
        # Patch v4.75：人工素材层。有素材的话次即视为「可操作」——
        # catalog.json 里站点快照的 is_locked 仍然保留原样，这里只是叠加。
        source = episode_source.load_source(
            self.registry.series_dir(series_id), episode_no
        )

        return {
            "episode_no": episode_no,
            "episode_id": episode_id,
            "title": episode.title if episode else f"第 {episode_no} 话",
            "publish_date": episode.publish_date if episode else "",
            "viewer_url": self.episode_viewer_url(series_id, episode_no, episode),
            "is_locked": False if source is not None else (bool(episode.is_locked) if episode else False),
            "source_type": source.source_type if source is not None else "",
            "source_origin": source.origin if source is not None else "",
            "source_imported_at": source.imported_at if source is not None else "",
            "source_image_count": source.image_count if source is not None else 0,
            "selected": False,
            "current_stage": current_stage or "s0_catalog",
            "status": status,
            "archived": archived,
            "disk_bytes": disk_bytes,
            "reclaimable_bytes": 0 if archived else reclaimable_bytes,
            "video_duration_ms": self.video_duration_ms(
                series_id, episode_no, episode_dir
            ),
            "stages": stages,
            "panels": panels,
            # Patch v4.70：审图台据此决定要不要显示「撤销上次拆分」。
            "has_split_backup": panel_edit.has_split_backup(
                episode_dir / panel_edit.PANELS_DIRNAME
            ),
            "beats": beats,
            "render_options": load_episode_render_options(episode_dir).model_dump(),
            # Patch v4.52：正式高清 / 审片草稿的出片状态（前端据此显示徽章与按钮）。
            "render_status": self.episode_render_status(
                series_id, episode_no, episode_dir
            ),
            # Patch v4.57：单话记忆确认状态 + 体检摘要 + 闸门阻断话次。
            "memory_status": self.episode_memory_status(series_id, episode_no),
            "memory_audit_summary": self.episode_memory_audit_summary(
                series_id, episode_no
            ),
            "blocked_by_episode_no": (
                getattr(state, "blocked_by_episode_no", None) if state else None
            ),
            # Patch v4.67：单话「AI 发布文案」（发布标题 / 介绍文案 / 发布标签）。
            # 缺档或坏档一律 None —— 绝不阻断话次列表与详情读取。
            "publish_copy": (
                publish_copy.model_dump() if publish_copy is not None else None
            ),
            "logs": logs,
        }

    def episode_memory_status(self, series_id: str, episode_no: int) -> str:
        """读取单话记忆确认状态（none/pending/confirmed），坏档兜底 none。"""
        try:
            status, _ = resolve_episode_memory_status(
                self.registry.series_dir(series_id), episode_no
            )
            return status
        except Exception:  # noqa: BLE001 - 列表接口不因草稿异常而整体失败
            return "none"

    def episode_memory_audit_summary(
        self, series_id: str, episode_no: int
    ) -> dict[str, Any] | None:
        """轻量读取 memory_audit.json 的通过/告警计数，不存在返回 None。"""
        from core.memory_audit import MemoryAuditReport

        audit_path = (
            self.episode_dir(series_id, episode_no)
            / "04_script"
            / "memory_audit.json"
        )
        if not audit_path.is_file():
            return None
        try:
            report = load_model(MemoryAuditReport, audit_path)
        except Exception:  # noqa: BLE001 - 坏体检文件不拖垮话次列表
            return None
        return {
            "passed": bool(report.passed),
            "error_count": int(report.error_count),
            "warning_count": int(report.warning_count),
        }

    def stage_progress(
        self, series_id: str, episode_no: int, state: EpisodeState | None
    ) -> list[dict[str, Any]]:
        """合并磁盘 manifest 与内存运行态，产出前端 ``StageProgress[]``。

        **三方合并**：manifest（执行记录）→ 内存运行态（本次会话）→ 磁盘产物（事实）。
        磁盘产物是最后一道兜底：早期由 CLI 直接产出的章节根本没有 manifest，
        若只看前两者，界面对着真实存在的成片显示「待执行」。
        """
        manager = ManifestManager(
            self.registry.series_dir(series_id), series_id=series_id
        )
        manifest = manager.load(episode_no)
        episode_dir = self.episode_dir(series_id, episode_no)
        inferred = infer_stage_status(episode_dir)
        inferred_artifacts = infer_stage_artifacts(episode_dir)
        # Patch v4.87：归档话次的**阶段级**状态与话次级对齐。
        # v4.11 已把「归档 + 成片还在」的话次状态兜成 done，却只修话次级：
        # 阶段级仍按「manifest 记录 → 磁盘产物」推断，而归档清理会清空过程目录，
        # 于是早年从 S2 起步（manifest 无 S1 记录）的话次被显示成 7/8，
        # 与「已归档 + 有成片 + 话次 done」自相矛盾。这里做对称修正：
        # 归档且成片还在时，仍为 pending 的阶段视为已完成。
        # failed / running 等真实状态一律不动，内存运行态仍可覆盖（见下方 state 块）。
        archived_with_video = bool(manifest.archived) and bool(
            self._episode_video_path(series_id, episode_no, episode_dir)
        )
        result: list[dict[str, Any]] = []
        for definition in STAGE_DEFS:
            stage_id = str(definition["id"])
            status = "pending"
            duration: float | None = None
            summary = ""
            entry = manifest.stages.get(stage_id)
            if entry is not None:
                status = str(entry.status.value)
                if entry.artifact:
                    summary = Path(entry.artifact).name
                if entry.error:
                    summary = entry.error
            elif stage_id in inferred:
                # manifest 没记录 → 看磁盘上有没有产物（CLI 产出的章节走这条路）
                if inferred[stage_id] is StageStatus.DONE:
                    status = "done"
                    summary = inferred_artifacts.get(stage_id, "")
            if not summary:
                # 磁盘产物摘要兜底：manifest 只记了状态没记产物时，
                # 「事实」（磁盘上真有什么）比「记录」更可信。
                summary = inferred_artifacts.get(stage_id, "")
            if stage_id == "s0_catalog" and status == "pending":
                # S0 是作品级阶段（目录索引），判定看作品目录而不是话次目录。
                catalog_path = self.registry.series_dir(series_id) / "catalog.json"
                if catalog_path.is_file():
                    status = "done"
                    summary = "catalog.json"
            if archived_with_video and status == "pending":
                # 过程产物已被归档清理清空，不能因为「目录空了」就断言这步没做。
                status = "done"
            if state is not None:
                runtime = state.stages.get(stage_id)
                if runtime is not None:
                    status = str(runtime.get("status") or status)
                    if runtime.get("duration_sec") is not None:
                        duration = float(runtime["duration_sec"])
                    if runtime.get("summary"):
                        # Patch v4.52：S7 的出片画质摘要（审片草稿 / 正式高清）。
                        summary = str(runtime["summary"])
                    elif status == "done" and not summary:
                        summary = f"{definition['label']}已完成"
            item: dict[str, Any] = {
                "id": stage_id,
                "code": definition["code"],
                "label": definition["label"],
                "phase": definition["phase"],
                "status": status,
            }
            if duration is not None:
                item["durationSec"] = duration
            if summary:
                item["summary"] = summary
            result.append(item)
        return result

    def episode_status(
        self, stages: list[dict[str, Any]], state: EpisodeState | None
    ) -> str:
        if state is not None and state.status in {"queued", "running", "failed", "done"}:
            return state.status
        statuses = [item["status"] for item in stages]
        if "failed" in statuses:
            return "failed"
        if "running" in statuses:
            return "running"
        if statuses and all(status == "done" for status in statuses[1:]):
            return "done"
        return "idle"

    def _episode_video_path(
        self, series_id: str, episode_no: int, episode_dir: Path | None = None
    ) -> Path | None:
        """定位本话规范成片：优先 ``07_out`` 下非空 mp4，其次 exports 导出。"""
        base = episode_dir or self.episode_dir(series_id, episode_no)
        out_dir = base / "07_out"
        candidates = (
            sorted(
                p
                for p in out_dir.glob("*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if out_dir.is_dir()
            else []
        )
        if candidates:
            return candidates[0]
        exports_dir = self.registry.series_dir(series_id) / "exports"
        if exports_dir.is_dir():
            exports = sorted(
                p
                for p in exports_dir.glob(f"EP{episode_no:03d}_*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if exports:
                return exports[0]
        return None

    def episode_render_status(
        self, series_id: str, episode_no: int, episode_dir: Path | None = None
    ) -> dict[str, Any]:
        """返回本话的出片画质状态（Patch v4.52）。

        正式高清（``07_out/{ep}.mp4`` 或 ``exports/EP{no}_*.mp4``）与
        审片草稿（``07_out/_draft/{ep}_draft.mp4``）分开统计，
        前端据此决定显示「正式成片」还是「审片草稿」徽章与按钮。
        """
        base = episode_dir or self.episode_dir(series_id, episode_no)
        out_dir = base / "07_out"
        meta_path = out_dir / "render_meta.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}

        final_path = out_dir / f"ep_{episode_no:03d}.mp4"
        if not final_path.is_file():
            final_path = out_dir / f"{base.name}.mp4"
        # 兼容非标准命名的历史成片：07_out 下任意非空 mp4（_draft 在子目录，不会被匹配）。
        if not final_path.is_file() and out_dir.is_dir():
            candidates = sorted(
                p for p in out_dir.glob("*.mp4") if p.is_file() and p.stat().st_size > 0
            )
            if candidates:
                final_path = candidates[0]
        exports_dir = self.registry.series_dir(series_id) / "exports"
        export_candidates = (
            sorted(
                p
                for p in exports_dir.glob(f"EP{episode_no:03d}_*.mp4")
                if p.is_file() and p.stat().st_size > 0
            )
            if exports_dir.is_dir()
            else []
        )
        final_ready = (final_path.is_file() and final_path.stat().st_size > 0) or bool(
            export_candidates
        )

        draft_path = out_dir / "_draft" / f"{final_path.stem}_draft.mp4"
        if not draft_path.is_file():
            draft_dir = out_dir / "_draft"
            draft_candidates = (
                sorted(
                    p
                    for p in draft_dir.glob("*.mp4")
                    if p.is_file() and p.stat().st_size > 0
                )
                if draft_dir.is_dir()
                else []
            )
            draft_path = draft_candidates[0] if draft_candidates else draft_path
        draft_ready = draft_path.is_file() and draft_path.stat().st_size > 0

        latest_quality = str(meta.get("latest_quality") or "")
        if latest_quality not in ("draft", "final"):
            if draft_ready and final_ready:
                latest_quality = "final"
            elif draft_ready:
                latest_quality = "draft"
            elif final_ready:
                latest_quality = "final"

        def _info(payload: Any, path: Path) -> dict[str, Any] | None:
            info = dict(payload) if isinstance(payload, dict) else {}
            info.setdefault("width", 0)
            info.setdefault("height", 0)
            info.setdefault("fps", 0)
            info.setdefault("size_bytes", path.stat().st_size if path.is_file() else 0)
            info.setdefault("rendered_at", "")
            if not info.get("width") or not info.get("height"):
                # 历史成片没有 render_meta.json：现场探测一次分辨率与帧率。
                geometry = _probe_video_geometry(path)
                info["width"] = int(geometry.get("width") or 0)
                info["height"] = int(geometry.get("height") or 0)
                info["fps"] = int(geometry.get("fps") or 0)
            info["path"] = str(path)
            return info

        return {
            "draft_ready": draft_ready,
            "final_ready": final_ready,
            "latest_quality": latest_quality,
            "draft_info": _info(meta.get("draft"), draft_path) if draft_ready else None,
            "final_info": _info(meta.get("final"), final_path) if final_ready else None,
        }

    def episode_disk_metrics(
        self, series_id: str, episode_no: int
    ) -> tuple[int, int]:
        """返回（当前占用字节、可回收字节）。

        可回收口径与 ``ManifestManager.archive_episode_keep_video`` 的删除
        范围严格一致：过程目录（含 ``03b_scenes``）、``07_out/_work``、
        ``07_out/_seg_cache``、本话 bible 快照；成片与 ``manifest.json``
        不算可回收。

        Patch v4.51 收尾：``07_out/_seg_cache``（Stage 7 分段级增量缓存）
        位于单话目录、无法跨话复用，归档时与 ``_work`` 一并删除，因此
        **计入可回收字节**，与前后端口径一致。

        Patch v4.52：``07_out/_draft``（审片草稿）同样在归档时一并删除，
        因此也计入可回收字节。
        """
        episode_dir = self.episode_dir(series_id, episode_no)
        disk_bytes = dir_size(episode_dir)
        reclaimable = 0
        for dirname in ARCHIVE_INTERMEDIATE_DIRS:
            reclaimable += dir_size(episode_dir / dirname)
        reclaimable += dir_size(episode_dir / "07_out" / "_work")
        reclaimable += dir_size(episode_dir / "07_out" / SEG_CACHE_DIR_NAME)
        reclaimable += dir_size(episode_dir / "07_out" / "_draft")
        snapshot = (
            self.registry.series_dir(series_id)
            / "bible_snapshots"
            / f"ep_{episode_no:03d}.json"
        )
        if snapshot.is_file():
            try:
                reclaimable += snapshot.stat().st_size
            except OSError:  # pragma: no cover - 竞态删除不应阻断列表加载
                pass
        return disk_bytes, reclaimable

    def video_duration_ms(
        self, series_id: str, episode_no: int, episode_dir: Path
    ) -> int:
        """成片时长（毫秒），三级兜底。

        1. ``06_plan/timeline.json`` 的 ``total_duration_ms``（正常链路）；
        2. 归档后 timeline 已清，读 manifest 的 ``archived_duration_ms``；
        3. 都没有时直接 ffprobe 成片真实时长。
        """
        timeline_path = episode_dir / "06_plan" / "timeline.json"
        if timeline_path.is_file():
            try:
                data = json.loads(timeline_path.read_text(encoding="utf-8"))
                duration = int(data.get("total_duration_ms") or 0)
                if duration > 0:
                    return duration
            except Exception:  # noqa: BLE001 - 时间轴损坏时走下级兜底
                pass
        manager = ManifestManager(
            self.registry.series_dir(series_id), series_id=series_id
        )
        manifest = manager.load(episode_no)
        if int(manifest.archived_duration_ms or 0) > 0:
            return int(manifest.archived_duration_ms)
        video_path = self._episode_video_path(series_id, episode_no, episode_dir)
        if video_path is not None:
            try:
                return s7_renderer.probe_duration_ms(
                    video_path, ffmpeg_bin=self.config.render.ffmpeg_bin
                )
            except Exception:  # noqa: BLE001 - 探测失败按 0 处理，不阻断列表加载
                return 0
        return 0

    # ---- 面板 ----
    def panels(self, series_id: str, episode_no: int) -> list[dict[str, Any]]:
        return self._panels_bundle(series_id, episode_no)[0]

    def _panels_bundle(
        self, series_id: str, episode_no: int
    ) -> tuple[list[dict[str, Any]], list[Any]]:
        """一次扫描同时产出「面板摘要列表」与「Stage 3 面板对象列表」。

        Patch v4.76：镜头编排响应既要 ``panels()`` 的尺寸/音效/时空等字段，
        又要 ``_vision_panels()`` 的完整对象。旧实现分别调两次，
        ``03_vision/vision.json`` 被 JSON 解析两次——一次编排页加载就多花
        几十毫秒。这里合并成一次，``panels()`` 保持原签名不变。
        """
        episode_dir = self.episode_dir(series_id, episode_no)
        panels_dir = episode_dir / "02_panels"
        metas = s6_timeline.scan_panels(panels_dir)
        vision_panels = self._vision_panels(episode_dir)
        if not metas:
            return [], vision_panels
        used: set[int] = set()
        result: list[dict[str, Any]] = []
        for index, meta in enumerate(metas):
            stem = Path(meta.image_path).stem
            vision = self._match_vision(vision_panels, stem, index, used)
            if vision is not None:
                used.add(index)
            focus = list(vision.focus_region) if vision and vision.focus_region else [0.0, 0.0, 1.0, 1.0]
            result.append(
                {
                    "panel_id": stem,
                    "image_url": (
                        f"/workspace/{series_id}/episodes/ep_{episode_no:03d}"
                        f"/02_panels/{Path(meta.image_path).name}"
                        # Patch v4.70：带上文件修改时间戳，裁剪/拆分/还原后
                        # 浏览器与 .thumbs 缓存都会失效重取（panelThumbUrl 只替换
                        # w 参数，不认识的 v 参数会原样保留）。
                        f"?v={_panel_mtime_ns(panels_dir, Path(meta.image_path).name)}"
                    ),
                    # Patch v4.70：供审图台显示「恢复原图」与「是否已跑识图」。
                    "has_original_backup": panel_edit.has_original_backup(
                        panels_dir, stem
                    ),
                    "has_vision": vision is not None,
                    "width": meta.width,
                    "height": meta.height,
                    "source_slice_range": list(meta.source_slice_range),
                    "is_tall_panel": bool(meta.is_tall_panel),
                    "is_transition_blank": bool(vision.is_transition_blank) if vision else False,
                    "scene_summary": vision.scene_summary if vision else "",
                    "dialogues": (
                        [item.model_dump() for item in vision.dialogues] if vision else []
                    ),
                    "sfx_list": list(vision.sfx_list) if vision else [],
                    "focus_region": focus,
                    # Patch v4.76：非剧情页类型与纯字卡标记——逐格检视器要据此
                    # 提示「这一格为什么会被跳过」（版权页/过渡空页/纯字卡）。
                    "non_story_type": (
                        str(getattr(vision, "non_story_type", "none") or "none")
                        if vision
                        else "none"
                    ),
                    "is_pure_text_card": (
                        bool(getattr(vision, "is_pure_text_card", False))
                        if vision
                        else False
                    ),
                    # Patch v4.58：时空类型 + Stage 3 后置核查告警下发给前端。
                    "timeline_type": (
                        str(getattr(vision, "timeline_type", "present") or "present")
                        if vision
                        else "present"
                    ),
                    "vision_warnings": (
                        list(getattr(vision, "vision_warnings", ()) or ()) if vision else []
                    ),
                }
            )
        return result, vision_panels

    def _vision_panels(self, episode_dir: Path) -> list[Any]:
        path = episode_dir / "03_vision" / "vision.json"
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 视觉结果损坏时按无面板处理
            return []
        panels = data.get("panels") or []
        return [_VisionPayload.model_validate(item) for item in panels]

    @staticmethod
    def _match_vision(
        vision_panels: list[Any], stem: str, index: int, used: set[int]
    ) -> Any | None:
        """按 ID / 尾部数字 / 顺序三种方式关联 Stage 3 的面板信息。"""
        for item in vision_panels:
            if item.panel_id == stem:
                return item
        digits = "".join(ch for ch in stem if ch.isdigit())
        if digits:
            for item in vision_panels:
                item_digits = "".join(ch for ch in item.panel_id if ch.isdigit())
                if item_digits and item_digits == digits:
                    return item
        if index not in used and index < len(vision_panels):
            return vision_panels[index]
        return None

    # ---- 解说稿 ----
    def beats(self, series_id: str, episode_no: int) -> list[dict[str, Any]]:
        episode_dir = self.episode_dir(series_id, episode_no)
        script_path = episode_dir / "04_script" / "script.json"
        if not script_path.is_file():
            return []
        try:
            script = load_model(NarrationScript, script_path)
        except Exception:  # noqa: BLE001 - 剧本损坏时按无解说处理
            return []
        durations = self._audio_durations(episode_dir)
        assignment_ctx = self._voice_assignment_context(series_id)
        result: list[dict[str, Any]] = []
        for beat in script.beats:
            item: dict[str, Any] = {
                "beat_id": beat.beat_id,
                "narration_text": beat.narration_text,
                "tts_text": beat.tts_text or "",
                "emotion_instruction": beat.emotion_instruction,
                "target_panel_ids": list(beat.target_panel_ids),
                "motion": getattr(beat.motion, "value", beat.motion),
                "pause_after_ms": beat.pause_after_ms,
                "audio_duration_ms": durations.get(beat.beat_id, 0),
                "speaker_role": beat.speaker_role,
                "speaker_gender": str(getattr(beat, "speaker_gender", "") or ""),
                # Patch v4.2：逐句指定音色（空串 = 跟随角色解析）。
                "voice_override": str(getattr(beat, "voice_override", "") or ""),
                # Patch v4.4：单句语速微调（None = 跟随角色默认语速）。
                "speed_override": getattr(beat, "speed_override", None),
                "sfx_cue": beat.sfx_cue,
                "focus_hint": beat.focus_hint,
                # Patch v4.13：这条解说归属的镜头组（幕）；空 = 尚未归属。
                "scene_id": getattr(beat, "scene_id", None),
                # Patch v4.47c+d：表现力字段必须随 beats() 完整回传，
                # 否则前端保存/轮询刷新后情绪/声场/力度/音高/锁定会静默回退。
                "emotion": getattr(beat, "emotion", None),
                "emotion_source": getattr(beat, "emotion_source", "auto"),
                "tts_sound_effect": getattr(beat, "tts_sound_effect", None),
                "tts_intensity": getattr(beat, "tts_intensity", None),
                "tts_pitch": getattr(beat, "tts_pitch", None),
                "manual_locks": list(getattr(beat, "manual_locks", None) or []),
                "sfx_position": getattr(beat, "sfx_position", "auto"),
                "sfx_suggestions": [
                    s.model_dump(mode="json")
                    for s in (getattr(beat, "sfx_suggestions", None) or [])
                ],
            }
            if assignment_ctx is not None:
                item["resolved_voice"] = self._resolved_voice(beat, assignment_ctx)
            result.append(item)
        return result

    def _voice_assignment_context(
        self, series_id: str
    ) -> tuple[SeriesTTSConfig, list[CharacterProfile], dict[str, str]] | None:
        """解析「这条 beat 用哪个音色」所需的上下文。

        与 Stage 5 保持同一份输入：作品级配音模板（合并全局）+ StoryBible 角色表
        + 旧槽位音色表。这样审核台显示的「本句配音」就是 Stage 5 真正会用的音色。
        """
        try:
            series_dir = self.registry.series_dir(series_id)
        except Exception:  # noqa: BLE001 - 作品目录缺失时按「无法解析」处理
            return None
        try:
            series_config = load_series_config(series_dir)
        except Exception:  # noqa: BLE001 - 作品级配置损坏时退回全局模板
            series_config = None
        merged = merge_series_tts(self.config.tts, series_config.tts)
        characters = s5_tts.load_bible_characters(series_dir)
        return merged, characters, dict(self.config.tts.voice_cast)

    def _resolved_voice(
        self,
        beat: ScriptBeat,
        assignment_ctx: tuple[SeriesTTSConfig, list[CharacterProfile], dict[str, str]],
    ) -> dict[str, Any]:
        """算出这条 beat 的「音色 + 语速 + 来源」，供审核台显示与核对。"""
        series_tts, characters, voice_cast = assignment_ctx
        assignment = s5_tts.resolve_beat_voice_assignment(
            beat,
            series_tts=series_tts,
            characters=characters,
            default_voice=self.config.tts.default_voice,
            voice_cast=voice_cast,
        )
        # Patch v4.4：角色默认语速始终一并下发（未微调时与 speed 相等；微调后
        # speed 是本句生效语速，role_speed 仍是按角色解析出的默认语速）。
        base = s5_tts.resolve_beat_voice_assignment_without_override(
            beat,
            series_tts=series_tts,
            characters=characters,
            default_voice=self.config.tts.default_voice,
            voice_cast=voice_cast,
        )
        payload: dict[str, Any] = {
            "voice": assignment.spec.voice,
            "speed": assignment.spec.speed,
            "role_speed": base.spec.speed,
            "source": assignment.source,
            "label": assignment.label,
            "role": assignment.role,
            "gender": assignment.gender,
        }
        if assignment.source == "voice_override":
            # 逐句指定音色时，同时给出「清空指定后按角色会用哪个音色」。
            payload["role_voice"] = {
                "voice": base.spec.voice,
                "speed": base.spec.speed,
                "source": base.source,
                "label": base.label,
                "role": base.role,
                "gender": base.gender,
            }
        return payload

    @staticmethod
    def _audio_durations(episode_dir: Path) -> dict[str, int]:
        manifest_path = episode_dir / "05_audio" / "audio_manifest.json"
        if not manifest_path.is_file():
            return {}
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 清单损坏时按无时长处理
            return {}
        items = data if isinstance(data, list) else (data.get("audios") or [])
        durations: dict[str, int] = {}
        for item in items:
            beat_id = str(item.get("beat_id") or "")
            if beat_id:
                durations[beat_id] = int(item.get("duration_ms") or 0)
        return durations

    # ---- 反查 ----
    def find_episode(self, episode_id: str) -> tuple[str, int] | None:
        """由 ``episode_id`` 反查 ``(series_id, episode_no)``。"""
        for series_id in self.series_ids():
            catalog = self.catalog(series_id)
            if catalog is None:
                continue
            for episode in catalog.episodes:
                if episode.episode_id == episode_id:
                    return series_id, episode.episode_no
            prefix = f"{series_id}_ep_"
            if episode_id.startswith(prefix):
                try:
                    return series_id, int(episode_id[len(prefix) :])
                except ValueError:
                    continue
        return None
