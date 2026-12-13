"""Web 控制台的后台任务调度器与事件总线（规范第 5 节）。

调度模型对齐规范第 0 节铁律三与第 1.1 节并发法则：

* **跨作品并行**：不同 ``series_id`` 的任务互不阻塞；
* **部内 Stage 4 串行**：同一部漫画的 Stage 4 按 ``episode_no`` 升序排队，
  排队期间持部级互斥锁，保证 ``story_bible.json`` 写入无竞态，
  重跑第 K 话时强制回退读取 ``bible_snapshots/ep_{K-1}.json``（防剧透）；
* **其余阶段同部内并发**：Stage 1~3 与 Stage 5~7 在同一部内可并发执行。

事件总线为 ``GET /api/episodes/{ep_id}/events``（SSE）提供实时日志与阶段状态推送。
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from core.config import (
    AppConfig,
    load_series_config,
    merge_pronunciation_overrides,
    merge_series_tts,
    merge_voice_cast,
    resolve_calibrator_model,
)
from core.manifest import STAGE_DIR_NAMES, ManifestManager
from core.memory import StoryBibleManager
from core.memory_draft import resolve_episode_memory_status
from core.publish_copy import (
    PublishCopyError,
    build_episode_script_context,
    build_series_context,
    generate_publish_copy,
    load_publish_copy,
    save_publish_copy,
)
from core.schemas import NarrationScript, VisionWindowOutput, load_model, save_model
from core.style_profiles import resolve_series_style_profile
from stages import (
    episode_source,
    s0_catalog,
    s1_crawler,
    s2_segmenter,
    s3_vision,
    s3b_scenes,
    s4_scriptwriter,
    s4b_calibrator,
    s5_tts,
    s6_timeline,
    s7_renderer,
)

#: 阶段元数据（与前端 ``createInitialStages`` 的 code/label/phase 对齐）。
STAGE_DEFS: tuple[dict[str, Any], ...] = (
    {"id": "s0_catalog", "code": "S0", "label": "目录索引", "phase": 1},
    {"id": "s1_crawler", "code": "S1", "label": "本地下载", "phase": 1},
    {"id": "s2_segmenter", "code": "S2", "label": "智能切图", "phase": 1},
    {"id": "s3_vision", "code": "S3", "label": "百炼识图", "phase": 1},
    {"id": "s4_scriptwriter", "code": "S4", "label": "解说撰稿", "phase": 1},
    {"id": "s5_tts", "code": "S5", "label": "配音", "phase": 2},
    {"id": "s6_timeline", "code": "S6", "label": "时间轴字幕", "phase": 2},
    {"id": "s7_renderer", "code": "S7", "label": "FFmpeg合成", "phase": 2},
)

STAGE_IDS: tuple[str, ...] = tuple(str(item["id"]) for item in STAGE_DEFS)

#: 只跑到 Stage 4 的「第一步」模式终点。
PHASE1_LAST_STAGE = "s4_scriptwriter"

#: 全流程模式的终点。
FULL_LAST_STAGE = "s7_renderer"

#: 「切幕预备」模式的终点：只跑到 Stage 3（视觉抽取）并顺带做语义切幕，
#: 之后停下等人工确认镜头编排，再单独跑一次 S4。
#:
#: Patch v4.36：解决「调完镜头编排必须重跑 S4 → S4 跑两遍」的痛点。
STORYBOARD_PREP_LAST_STAGE = "s3_vision"

#: Stage 4 排队等待上限（秒），避免话次永远等不到前序而挂死。
STAGE4_QUEUE_TIMEOUT_S = 6 * 3600.0


class JobError(RuntimeError):
    """后台任务执行失败。"""


class MemoryGateError(JobError):
    """Patch v4.57：跨话推进闸门拦截——上一话记忆尚待人工确认。

    由 :meth:`JobRunner.check_memory_gate` 抛出，HTTP 层转 409 Conflict，
    携带阻断话次信息供前端一键跳转确认卡。
    """

    def __init__(
        self,
        message: str,
        *,
        blocking_episode_no: int,
        blocking_episode_id: str,
        blocking_status: str,
    ) -> None:
        super().__init__(message)
        self.blocking_episode_no = blocking_episode_no
        self.blocking_episode_id = blocking_episode_id
        self.blocking_status = blocking_status


@dataclass
class EpisodeState:
    """一话的执行状态（供前端轮询与 SSE 推送）。"""

    episode_id: str
    series_id: str
    episode_no: int
    job_id: str = ""
    status: str = "idle"  # idle | queued | running | done | failed
    current_stage: str = ""
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    #: Patch v4.57：被记忆闸门拦截时，记录阻断话次（否则为 None）。
    blocked_by_episode_no: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "series_id": self.series_id,
            "episode_no": self.episode_no,
            "job_id": self.job_id,
            "status": self.status,
            "current_stage": self.current_stage,
            "stages": self.stages,
            "logs": list(self.logs),
            "error": self.error,
            "blocked_by_episode_no": self.blocked_by_episode_no,
        }


class EventBus:
    """按话次分发事件的发布/订阅总线。"""

    def __init__(self, *, history_limit: int = 200) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._history_limit = history_limit

    def publish(self, episode_id: str, event: dict[str, Any]) -> None:
        """广播事件，并留一份历史供新订阅者补发。"""
        payload = dict(event)
        payload.setdefault("timestamp", time.time())
        payload.setdefault("episode_id", episode_id)
        history = self._history.setdefault(episode_id, [])
        history.append(payload)
        if len(history) > self._history_limit:
            del history[: len(history) - self._history_limit]
        for queue in list(self._subscribers.get(episode_id, ())):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:  # pragma: no cover - 队列满时丢弃最旧事件
                try:
                    queue.get_nowait()
                    queue.put_nowait(payload)
                except Exception:  # noqa: BLE001 - 极端情况下忽略
                    pass

    def history(self, episode_id: str) -> list[dict[str, Any]]:
        return list(self._history.get(episode_id, ()))

    def subscribe(self, episode_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(episode_id, set()).add(queue)
        return queue

    def unsubscribe(self, episode_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subscribers = self._subscribers.get(episode_id)
        if subscribers is not None:
            subscribers.discard(queue)
            if not subscribers:
                self._subscribers.pop(episode_id, None)

    async def stream(self, episode_id: str) -> AsyncIterator[dict[str, Any]]:
        """订阅一路事件流（先补发历史，再持续推送）。"""
        queue = self.subscribe(episode_id)
        try:
            for event in self.history(episode_id):
                yield event
            while True:
                event = await queue.get()
                yield event
        finally:
            self.unsubscribe(episode_id, queue)


class _SeriesGate:
    """部级 Stage 4 排队闸门：按 ``episode_no`` 升序、互斥执行。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._condition = asyncio.Condition()
        self._pending: set[int] = set()
        self._finished: set[int] = set()

    def enqueue(self, episode_no: int) -> None:
        self._pending.add(episode_no)

    async def run(self, episode_no: int, factory: Callable[[], Any]) -> Any:
        """按升序等待轮到本话，再独占执行 Stage 4。"""
        self.enqueue(episode_no)
        # 让出一次控制权：同一批并发提交的话次能全部完成登记，
        # 否则先到的话次会以为自己是队首而抢先执行，破坏「按 episode_no 升序」。
        await asyncio.sleep(0)
        deadline = time.monotonic() + STAGE4_QUEUE_TIMEOUT_S
        async with self._condition:
            while True:
                head = min(self._pending) if self._pending else episode_no
                if head == episode_no:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise JobError("等待 Stage 4 排队超时")
                await asyncio.wait_for(self._condition.wait(), timeout=remaining)
        try:
            async with self._lock:
                return await factory()
        finally:
            async with self._condition:
                self._pending.discard(episode_no)
                self._finished.add(episode_no)
                self._condition.notify_all()


class JobRunner:
    """后台流水线调度器。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        client_factory: Callable[[], Any] | None = None,
        tts_factory: Callable[[], Any] | None = None,
        bus: EventBus | None = None,
    ) -> None:
        self.config = config
        self.client_factory = client_factory
        self.tts_factory = tts_factory
        self.bus = bus if bus is not None else EventBus()
        self.states: dict[str, EpisodeState] = {}
        self._gates: dict[str, _SeriesGate] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    @property
    def registry(self) -> s0_catalog.CatalogRegistry:
        return s0_catalog.CatalogRegistry(self.config.workspace_root())

    def series_dir(self, series_id: str) -> Path:
        return self.registry.series_dir(series_id)

    def episode_id(self, series_id: str, episode_no: int) -> str:
        return f"{series_id}_ep_{episode_no:03d}"

    def gate(self, series_id: str) -> _SeriesGate:
        gate = self._gates.get(series_id)
        if gate is None:
            gate = _SeriesGate()
            self._gates[series_id] = gate
        return gate

    def state(self, episode_id: str) -> EpisodeState | None:
        return self.states.get(episode_id)

    def state_of(self, series_id: str, episode_no: int) -> EpisodeState:
        episode_id = self.episode_id(series_id, episode_no)
        state = self.states.get(episode_id)
        if state is None:
            state = EpisodeState(
                episode_id=episode_id, series_id=series_id, episode_no=episode_no
            )
            self.states[episode_id] = state
        return state

    # ------------------------------------------------------------------
    # 按步向后级联清理（Patch v4.1 Patch 21）
    # ------------------------------------------------------------------
    def reset_episode_from_stage(
        self,
        series_id: str,
        episode_no: int,
        from_stage: str,
        *,
        include_human_storyboard: bool = False,
    ) -> dict[str, Any]:
        """清空该话 ``from_stage`` 及下游的产物与完成标记，状态回到「待执行」。

        **为什么需要**：重跑到一半或改完某一步后，下游旧产物和旧绿色完成状态
        混在一起，分不清哪些重做了、哪些还是昨天的旧片。手动清理与
        「从此步重跑」共用同一条清理路径，行为完全一致。
        """
        state = self.state_of(series_id, episode_no)
        if state.status in {"queued", "running"}:
            raise JobError("该话正在后台执行任务，请等待完成后再清理")
        manager = ManifestManager(self.series_dir(series_id), series_id=series_id)
        summary = manager.reset_from_stage(
            episode_no,
            from_stage,
            include_human_storyboard=include_human_storyboard,
        )
        affected = set(summary.get("cleared_stages") or ())
        for stage in list(state.stages):
            if stage in affected:
                state.stages.pop(stage, None)
        if state.current_stage in affected:
            state.current_stage = ""
        state.status = "idle"
        state.error = ""
        self._log(
            state,
            f"[清理重置] 已清空 {from_stage} 及下游 {len(affected)} 个阶段产物，状态恢复待执行",
        )
        self._publish_state(state)
        return summary

    # ------------------------------------------------------------------
    # Patch v4.57：跨话记忆推进闸门
    # ------------------------------------------------------------------
    def check_memory_gate(
        self,
        *,
        series_id: str,
        episode_no: int,
        start_index: int,
        end_index: int,
    ) -> None:
        """S3/S4 启动前检查上一话记忆是否已确认，未确认则抛 :class:`MemoryGateError`。

        判定规则：

        * 开关 ``require_memory_confirmation`` 关闭、第 1 话、请求范围与
          S3/S4 无交集（纯 S1/S2 或 S5+）一律放行；
        * 上一话不在作品目录（孤立单话调试）放行；
        * 上一话 ``pending``（含旧版只出稿未入库）→ 拦截（情况 A）；
        * 上一话仍在 queued/running 且未确认 → 拦截（情况 B，防同批次抢跑）；
        * 上一话 ``none`` 且未在队列运行 → 放行，避免误伤存量单测与单话调试。
        """
        if not bool(getattr(self.config, "require_memory_confirmation", True)):
            return
        if episode_no <= 1:
            return
        s3_index = STAGE_IDS.index("s3_vision")
        s4_index = STAGE_IDS.index("s4_scriptwriter")
        # 区间 [start_index, end_index] 与 {s3, s4} 无交集 → 不依赖记忆，放行。
        if start_index > s4_index or end_index < s3_index:
            return

        catalog = self.registry.load_catalog(series_id)
        if catalog is None:
            return  # 作品未登记交由后续既有校验报错，闸门不越权
        prev_no = episode_no - 1
        if not any(item.episode_no == prev_no for item in catalog.episodes):
            return

        series_dir = self.series_dir(series_id)
        prev_status, _ = resolve_episode_memory_status(series_dir, prev_no)
        prev_episode_id = self.episode_id(series_id, prev_no)

        if prev_status == "pending":
            raise MemoryGateError(
                f"第 {prev_no} 话记忆尚待人工确认，请先在审核台确认第 {prev_no} 话记忆后再推进第 {episode_no} 话",
                blocking_episode_no=prev_no,
                blocking_episode_id=prev_episode_id,
                blocking_status=prev_status,
            )

        prev_state = self.states.get(prev_episode_id)
        if (
            prev_state is not None
            and prev_state.status in {"queued", "running"}
            and prev_status != "confirmed"
        ):
            raise MemoryGateError(
                f"第 {prev_no} 话正在生成并等待记忆确认，已暂停推进第 {episode_no} 话"
                f"（请先确认第 {prev_no} 话后再继续）",
                blocking_episode_no=prev_no,
                blocking_episode_id=prev_episode_id,
                blocking_status=prev_status,
            )

    # ------------------------------------------------------------------
    # 提交任务
    # ------------------------------------------------------------------
    async def submit_episode(
        self,
        series_id: str,
        episode_no: int,
        *,
        from_stage: str = "s1_crawler",
        mode: str = "phase1_only",
        quality: str = "final",
        to_stage: str | None = None,
    ) -> dict[str, Any]:
        """提交一话的重跑任务（后台执行）。

        Patch v4.53：可选 ``to_stage`` —— 跑到这一阶段就停（单步重跑）。
        传了 ``to_stage`` 时终点以它为准，``mode`` 不再影响范围。
        """
        if from_stage not in STAGE_IDS:
            raise JobError(f"未知阶段：{from_stage}")
        if to_stage is not None:
            if to_stage not in STAGE_IDS:
                raise JobError(f"未知终点阶段：{to_stage}")
            if STAGE_IDS.index(from_stage) > STAGE_IDS.index(to_stage):
                raise JobError(
                    f"终点阶段不能早于起点阶段：{from_stage} → {to_stage}"
                )
        # Patch v4.57 拦截点 1（入口前置）：覆盖 S3/S4 的请求先过记忆闸门，
        # 未确认直接抛 MemoryGateError（HTTP 层转 409），不创建后台任务。
        gate_start = STAGE_IDS.index(from_stage)
        if to_stage is not None:
            gate_end = STAGE_IDS.index(to_stage)
        elif mode == "storyboard_prep":
            gate_end = STAGE_IDS.index(STORYBOARD_PREP_LAST_STAGE)
        elif mode == "phase1_only":
            gate_end = STAGE_IDS.index(PHASE1_LAST_STAGE)
        else:
            gate_end = STAGE_IDS.index(FULL_LAST_STAGE)
        self.check_memory_gate(
            series_id=series_id,
            episode_no=episode_no,
            start_index=gate_start,
            end_index=gate_end,
        )
        state = self.state_of(series_id, episode_no)
        state.job_id = uuid.uuid4().hex[:12]
        state.status = "queued"
        state.current_stage = ""
        state.error = ""
        state.finished_at = 0.0
        state.stages = {}
        state.blocked_by_episode_no = None
        quality_label = "审片草稿" if quality == "draft" else "正式高清"
        range_label = (
            f"{from_stage} → {to_stage}" if to_stage else f"{from_stage} 起，模式 {mode}"
        )
        self._log(
            state, f"[调度器] 已入队：{range_label}，出片画质 {quality_label}"
        )
        self._publish_state(state)

        task = asyncio.create_task(
            self._run_episode(
                series_id,
                episode_no,
                from_stage=from_stage,
                mode=mode,
                quality=quality,
                to_stage=to_stage,
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {
            "job_id": state.job_id,
            "episode_id": state.episode_id,
            "series_id": series_id,
            "episode_no": episode_no,
            "status": state.status,
        }

    async def submit_batch(
        self,
        items: list[dict[str, Any]],
        *,
        mode: str = "phase1_only",
        quality: str = "final",
    ) -> list[dict[str, Any]]:
        """按作品分组下发批量任务（跨作品并发，同作品内部保持入队顺序）。"""
        grouped: dict[str, list[int]] = {}
        modes: dict[str, str] = {}
        from_stages: dict[str, str] = {}
        for item in items:
            series_id = str(item["series_id"])
            episode_no = int(item["episode_no"])
            grouped.setdefault(series_id, []).append(episode_no)
            modes[series_id] = str(item.get("mode") or mode)
            from_stages[series_id] = str(item.get("from_stage") or "s1_crawler")

        submitted: list[dict[str, Any]] = []
        for series_id, episode_nos in grouped.items():
            for episode_no in sorted(episode_nos):
                submitted.append(
                    await self.submit_episode(
                        series_id,
                        episode_no,
                        from_stage=from_stages[series_id],
                        mode=modes[series_id],
                        quality=quality,
                    )
                )
        return submitted

    async def wait_all(self) -> None:
        """等待所有后台任务结束（测试用）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    async def _run_episode(
        self,
        series_id: str,
        episode_no: int,
        *,
        from_stage: str,
        mode: str,
        quality: str = "final",
        to_stage: str | None = None,
    ) -> None:
        state = self.state_of(series_id, episode_no)
        state.status = "running"
        state.started_at = time.time()
        self._publish_state(state)

        start_index = STAGE_IDS.index(from_stage)
        if to_stage is not None:
            # Patch v4.53：显式终点 —— 只跑到这一阶段就停（单步 / 区间重跑）。
            end_index = STAGE_IDS.index(to_stage)
            if start_index > end_index:
                raise JobError(
                    f"终点阶段不能早于起点阶段：{from_stage} → {to_stage}"
                )
            self._log(state, f"[调度器] 本轮只跑到 {to_stage}（单步 / 区间重跑）")
        else:
            if mode == "storyboard_prep":
                # Patch v4.36：切幕预备模式——跑到 S3 就停，顺带做语义切幕，
                # 等人工确认镜头编排后再单独跑一次 S4。
                last_stage = STORYBOARD_PREP_LAST_STAGE
            elif mode == "phase1_only":
                last_stage = PHASE1_LAST_STAGE
            else:
                last_stage = FULL_LAST_STAGE
            end_index = STAGE_IDS.index(last_stage)
            if start_index > end_index:
                if mode == "storyboard_prep":
                    # 切幕预备模式下用户手动点了「S4 从此步重跑」或「S5 从此步重跑」：
                    # 自动提升到对应模式的终点，绝不因为模式窄而只跑一个阶段。
                    if from_stage == "s4_scriptwriter":
                        end_index = STAGE_IDS.index(PHASE1_LAST_STAGE)
                        self._log(
                            state,
                            "[调度器] S4 超出「切幕预备」范围，自动提升为「出稿止步」模式（S1~S4）",
                        )
                    else:
                        end_index = STAGE_IDS.index(FULL_LAST_STAGE)
                        self._log(
                            state,
                            f"[调度器] {from_stage} 超出「切幕预备」范围，自动提升为全流程模式（S1~S7）",
                        )
                else:
                    # 「仅第一步」模式下请求 Stage 5~7：自动提升为全流程并留下记录。
                    self._log(
                        state,
                        f"[调度器] {from_stage} 超出「仅第一步」范围，自动提升为全流程模式",
                    )
                    end_index = STAGE_IDS.index(FULL_LAST_STAGE)

        catalog = self.registry.load_catalog(series_id)
        if catalog is None:
            raise JobError(f"作品未登记：{series_id}")
        episode = next(
            (item for item in catalog.episodes if item.episode_no == episode_no), None
        )
        if episode is None:
            raise JobError(f"目录中没有第 {episode_no} 话：{series_id}")

        series_dir = self.series_dir(series_id)
        manager = StoryBibleManager(
            series_dir, series_id=series_id, series_title=catalog.series_title
        )
        series_config = load_series_config(series_dir)
        vision_model = series_config.model_overrides.get("vision", self.config.models.vision)
        script_model = series_config.model_overrides.get("script", self.config.models.script)
        # 与 cli.py 同口径：4A 故事反写走 story_model（默认 qwen3.8-max），
        # 作品级覆盖缺省时回落到全局配置，再缺省回落到 script_model。
        story_model = (
            series_config.model_overrides.get("story", self.config.models.story_model)
            or script_model
        )

        llm_client: Any = None
        tts_client: Any = None
        try:
            # Patch v4.1 Patch 21：真正开跑前先清空 from_stage 及下游的旧产物，
            # 免得「昨天的旧成片 + 旧绿色完成标记」和本次重跑混在一起。
            # ManifestManager 只认 S1 ~ S7；从 S0 点「从此步重跑」时先收敛到 s1_crawler，
            # 否则 reset_from_stage 抛 ValueError 被下面的 except 吞掉，下游旧产物不会被清。
            reset_stage = "s1_crawler" if from_stage == "s0_catalog" else from_stage
            try:
                ManifestManager(series_dir, series_id=series_id).reset_from_stage(
                    episode.episode_no,
                    reset_stage,
                    include_human_storyboard=False,
                    # Patch v4.16：后台重跑保留 Stage 5 音频合成缓存，
                    # 没改的句子直接复用缓存音频，不必重新调 TTS。
                    preserve_tts_cache=True,
                    # Patch v4.52：后台重跑保留 Stage 7 分段缓存，
                    # 没变的分段直接复用，不必重新编码。
                    preserve_seg_cache=True,
                )
                self._log(state, f"[清理重置] 已清空 {reset_stage} 及下游的旧产物")
            except Exception as exc:  # noqa: BLE001 - 清理失败不应阻断重跑
                self._log(state, f"[清理重置] 跳过（{exc}）")
            llm_client = (self.client_factory or (lambda: _default_llm(self.config)))()
            if end_index >= STAGE_IDS.index("s5_tts"):
                tts_client = self.make_tts_client()
            for index in range(start_index, end_index + 1):
                stage = STAGE_IDS[index]
                if stage == "s0_catalog":
                    continue
                if stage in ("s3_vision", "s4_scriptwriter"):
                    # Patch v4.57 拦截点 2（阶段执行前动态拦截）：
                    # 批量提交 [1, 2] 时 ep_2 可先跑完 S1/S2，到 S3 前精准停下。
                    self.check_memory_gate(
                        series_id=series_id,
                        episode_no=episode_no,
                        start_index=index,
                        end_index=end_index,
                    )
                await self._run_stage(
                    state,
                    stage=stage,
                    series_id=series_id,
                    series_dir=series_dir,
                    episode=episode,
                    manager=manager,
                    llm_client=llm_client,
                    tts_client=tts_client,
                    vision_model=vision_model,
                    script_model=script_model,
                    story_model=story_model,
                    series_title=catalog.series_title,
                    quality=quality,
                )
                if stage == "s3_vision" and mode == "storyboard_prep":
                    # Patch v4.36：S3 跑完立刻做语义切幕（Stage 3b），
                    # 不跑 S4、不写 StoryBible、不做视觉复核。
                    await self._stage_prepare_storyboard(
                        state,
                        series_dir,
                        episode,
                        llm_client,
                        story_model,
                    )
            state.status = "done"
            self._log(state, "[完成] 本轮流水线执行完毕")
        except MemoryGateError as exc:
            # Patch v4.57：闸门拦截单独记账，前端凭 blocked_by_episode_no 跳转确认卡。
            state.status = "failed"
            state.error = str(exc)
            state.blocked_by_episode_no = exc.blocking_episode_no
            self._log(state, f"[闸门拦截] {exc}")
        except Exception as exc:  # noqa: BLE001 - 后台任务需要把异常转成状态
            state.status = "failed"
            state.error = str(exc)
            self._log(state, f"[失败] {exc}")
        finally:
            state.finished_at = time.time()
            for client in (llm_client, tts_client):
                close = getattr(client, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except Exception:  # noqa: BLE001 - 关闭失败不影响结果
                        pass
            self._publish_state(state)

    async def _run_stage(
        self,
        state: EpisodeState,
        *,
        stage: str,
        series_id: str,
        series_dir: Path,
        episode: Any,
        manager: StoryBibleManager,
        llm_client: Any,
        tts_client: Any,
        vision_model: str,
        script_model: str,
        story_model: str,
        series_title: str,
        quality: str = "final",
    ) -> None:
        state.current_stage = stage
        state.stages[stage] = {"status": "running", "started_at": time.time()}
        self._publish_state(state)
        self._log(state, f"[执行中] 正在运行 {stage} ...")
        started = time.time()
        manifest = ManifestManager(series_dir, series_id=series_id)
        # 阶段开始即落盘：进程重启后仍能看到「跑到哪了」，而不是一片待执行。
        try:
            manifest.mark_running(episode.episode_no, stage)
        except Exception:  # noqa: BLE001 - manifest 落盘失败不应阻断流水线
            pass

        try:
            if stage == "s1_crawler":
                await self._stage_download(state, series_dir, episode)
            elif stage == "s2_segmenter":
                # Patch v4.44：作品级风格预设（默认 drama_suspense → 与 4.43 等价）。
                style_profile = resolve_series_style_profile(
                    load_series_config(series_dir)
                )
                await asyncio.to_thread(
                    s2_segmenter.segment_episode,
                    s1_crawler.raw_dir_for(series_dir, episode.episode_no),
                    s2_segmenter.panels_dir_for(series_dir, episode.episode_no),
                    episode_id=episode.episode_id,
                    style_profile=style_profile,
                )
            elif stage == "s3_vision":
                characters = manager.build_character_reference(episode.episode_no)
                await s3_vision.run_stage3(
                    series_dir,
                    episode.episode_no,
                    llm_client,
                    model=vision_model,
                    characters=characters,
                    series_title=series_title,
                    concurrency=self.config.concurrency.stage,
                    on_panel_error="skip",
                    # Patch v4.60：本地 ONNX 面部焦点精修（默认关；模型缺失静默跳过）。
                    enable_local_face_focus=bool(
                        getattr(self.config.render, "enable_local_face_focus", False)
                    ),
                    local_face_model_path=str(
                        getattr(self.config.render, "local_face_model_path", "") or ""
                    ),
                    local_text_detector_model_path=str(
                        getattr(self.config.render, "local_text_detector_model_path", "") or ""
                    ),
                    local_vision_cache_dir=str(
                        getattr(self.config.render, "local_vision_cache_dir", "") or ""
                    ),
                )
            elif stage == "s4_scriptwriter":
                await self._stage_script(
                    state,
                    series_dir,
                    episode,
                    manager,
                    llm_client,
                    script_model,
                    story_model,
                    series_title,
                    vision_model,
                )
            elif stage == "s5_tts":
                await self._stage_tts(state, series_dir, episode, tts_client)
            elif stage == "s6_timeline":
                # Patch v4.53：前置产物明确校验 —— 没有音频清单就别硬跑时间轴，
                # 直接告诉用户缺的是哪一步，避免在 S6 里报一堆看不懂的错。
                self._require_stage_artifact(
                    series_dir,
                    episode.episode_no,
                    "s5_tts",
                    "Stage 5 尚未完成（缺少音频清单），请先执行 S5 或直接点击 S7 出片",
                )
                await asyncio.to_thread(
                    s6_timeline.run_stage6,
                    series_dir,
                    episode.episode_no,
                    episode_id=episode.episode_id,
                    width=self.config.video.width,
                    height=self.config.video.height,
                    fps=self.config.video.fps,
                    # Patch v4.60：幕间转场 + 动态逐字字幕（默认关，行为与旧版一致）。
                    enable_scene_transitions=bool(
                        getattr(self.config.render, "enable_scene_transitions", False)
                    ),
                    scene_transition_default=str(
                        getattr(self.config.render, "scene_transition_default", "fadeblack")
                    ),
                    scene_transition_duration_ms=int(
                        getattr(self.config.render, "scene_transition_duration_ms", 250)
                    ),
                    scene_transition_memory=str(
                        getattr(self.config.render, "scene_transition_memory", "fadewhite")
                    ),
                    enable_dynamic_subtitles=bool(
                        getattr(self.config.render, "enable_dynamic_subtitles", False)
                    ),
                )
            elif stage == "s7_renderer":
                # Patch v4.53：同理 —— 没有时间轴就别硬跑合成。
                self._require_stage_artifact(
                    series_dir,
                    episode.episode_no,
                    "s6_timeline",
                    "Stage 6 尚未完成（缺少时间轴计划），请先执行 S6 或直接点击 S7 出片",
                )
                # Patch v4.52：出片画质（final = 正式高清；draft = 540×960 审片草稿）。
                await asyncio.to_thread(
                    s7_renderer.render_episode,
                    series_dir,
                    episode.episode_no,
                    episode_id=episode.episode_id,
                    ffmpeg_bin=self.config.render.ffmpeg_bin,
                    config=self.config,
                    title=series_title,
                    quality="draft" if quality == "draft" else "final",
                )
            else:  # pragma: no cover - STAGE_IDS 已穷举
                raise JobError(f"未知阶段：{stage}")
        except Exception as exc:  # noqa: BLE001 - 阶段失败必须落到状态里
            # 关键：把该阶段标成 failed。否则它会永远停在 running，
            # 界面既没有耗时（显示「待执行」）也看不出失败原因。
            state.stages[stage] = {
                "status": "failed",
                "error": str(exc),
                "failed_at": time.time(),
            }
            try:
                manifest.mark_failed(episode.episode_no, stage, error=str(exc))
            except Exception:  # noqa: BLE001
                pass
            self._publish_state(state)
            raise

        elapsed = round(time.time() - started, 3)
        stage_state: dict[str, Any] = {
            "status": "done",
            "duration_sec": elapsed,
            "finished_at": time.time(),
        }
        if stage == "s7_renderer":
            # Patch v4.52：出片画质摘要（审片草稿 / 正式高清）。
            stage_state["summary"] = (
                "审片草稿 540×960·15fps"
                if quality == "draft"
                else "正式高清 1080×1920·30fps"
            )
        state.stages[stage] = stage_state
        try:
            manifest.mark_done(
                episode.episode_no, stage, artifact=self._stage_artifact(stage, series_dir, episode)
            )
        except Exception:  # noqa: BLE001
            pass
        self._log(state, f"[完成] {stage} 耗时 {elapsed}s")
        self._publish_state(state)

    @staticmethod
    def _stage_artifact(stage: str, series_dir: Path, episode: Any) -> str:
        """给出该阶段的关键产物路径（写进 manifest 供界面展示）。"""
        episode_no = int(episode.episode_no)
        episode_dir = series_dir / "episodes" / f"ep_{episode_no:03d}"
        if stage == "s1_crawler":
            return str(s1_crawler.raw_dir_for(series_dir, episode_no))
        if stage == "s2_segmenter":
            return str(s2_segmenter.panels_dir_for(series_dir, episode_no))
        if stage == "s7_renderer":
            return str(episode_dir / STAGE_DIR_NAMES[stage] / f"{episode.episode_id}.mp4")
        name = {
            "s3_vision": "vision.json",
            "s4_scriptwriter": "script.json",
            "s5_tts": "audio_manifest.json",
            "s6_timeline": "timeline.json",
        }.get(stage, "")
        return str(episode_dir / STAGE_DIR_NAMES[stage] / name) if name else ""

    @staticmethod
    def _require_stage_artifact(
        series_dir: Path,
        episode_no: int,
        stage: str,
        message: str,
    ) -> None:
        """前置产物校验（Patch v4.53）。

        **为什么要有**：S5/S6 单步重跑、S7 直接出片这些入口允许用户跳过前面的
        阶段。没有前置产物时，下游阶段会在很深的地方报一堆看不懂的错
        （比如 S6 找不到音频句、S7 找不到时间轴）。
        这里在开跑前就把「缺哪一步、该点哪个按钮」讲清楚。

        :param stage: 前置阶段 id（``s5_tts`` / ``s6_timeline``）。
        :param message: 缺产物时抛给用户的提示。
        :raises JobError: 前置产物不存在时。
        """
        rules = {
            "s5_tts": ("05_audio", "audio_manifest.json"),
            "s6_timeline": ("06_plan", "timeline.json"),
        }
        if stage not in rules:
            return
        dir_name, filename = rules[stage]
        episode_dir = series_dir / "episodes" / f"ep_{int(episode_no):03d}"
        path = episode_dir / dir_name / filename
        if not path.is_file():
            raise JobError(message)

    # ------------------------------------------------------------------
    # 各阶段的具体实现
    # ------------------------------------------------------------------
    async def _stage_download(self, state: EpisodeState, series_dir: Path, episode: Any) -> None:
        from core.http_client import build_client

        raw_dir = s1_crawler.raw_dir_for(series_dir, episode.episode_no)
        # Patch v4.75：人工素材层优先。素材是用户提供的本地图，站点锁不锁与它无关，
        # 因此这里既不判 is_locked 也不起网络请求，只把 sources/ 里的图重建回 01_raw/。
        imported = episode_source.manual_source_dir(series_dir, episode.episode_no)
        if imported is not None:
            result = await s1_crawler.crawl_episode(
                None,  # type: ignore[arg-type] - 本地重建分支不使用 client
                episode,
                raw_dir,
                concurrency=self.config.concurrency.stage,
                imported_source_dir=imported,
            )
            if result.failures:
                raise JobError(f"人工素材重建失败：{result.failures[0]}")
            self._log(
                state,
                f"[Stage 1] 使用人工导入素材（{len(result.saved) + len(result.skipped)} 张，"
                f"来源 {imported}）",
            )
            return
        async with build_client() as client:
            result = await s1_crawler.crawl_episode(
                client,
                episode,
                raw_dir,
                concurrency=self.config.concurrency.stage,
            )
        if result.failures:
            raise JobError(
                f"Stage 1 有 {len(result.failures)} 张图片下载失败：{result.failures[0]}"
            )
        self._log(state, f"[Stage 1] 新增 {len(result.saved)} 张，跳过 {len(result.skipped)} 张")

    async def _stage_prepare_storyboard(
        self,
        state: EpisodeState,
        series_dir: Path,
        episode: Any,
        llm_client: Any,
        story_model: str,
    ) -> None:
        """Stage 3b：语义切幕预备（Patch v4.36 ``storyboard_prep`` 模式）。

        只做「切幕」，落盘 ``04_script/storyboard.json``（``auto_strategy="semantic"``）：

        * **不跑 S4**（用户确认镜头编排后再单独跑一次，S4 只跑一遍）；
        * 不做视觉复核（``enrich_storyboard_with_vision``），避免在人工确认前
          把复核结论写进编排；
        * 不拿部级互斥锁、不写 ``StoryBible``（这是「准备」，不是正式撰稿）。
        """
        episode_dir = series_dir / "episodes" / f"ep_{episode.episode_no:03d}"
        vision_path = episode_dir / "03_vision" / "vision.json"
        if not vision_path.is_file():
            self._log(state, "[Stage 3b] 缺少 03_vision/vision.json，跳过切幕预备")
            return
        try:
            vision = load_model(VisionWindowOutput, vision_path)
        except Exception as exc:  # noqa: BLE001 - 读视觉结果失败不应阻断流水线
            self._log(state, f"[Stage 3b] 读取视觉结果失败，跳过切幕预备：{exc}")
            return
        storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
        try:
            storyboard = await s3b_scenes.resolve_or_build_storyboard(
                llm_client,
                episode_id=episode.episode_id,
                vision=vision,
                storyboard_path=storyboard_path,
                model=story_model,
                reset=False,
            )
        except Exception as exc:  # noqa: BLE001 - 切幕失败不阻断流水线
            self._log(state, f"[Stage 3b] 语义切幕失败：{exc}")
            return
        self._log(
            state,
            f"[Stage 3b] 已完成语义切幕（共 {len(storyboard.scenes)} 幕），"
            "等待人工确认镜头编排后再执行 S4",
        )

    async def _stage_script(
        self,
        state: EpisodeState,
        series_dir: Path,
        episode: Any,
        manager: StoryBibleManager,
        llm_client: Any,
        script_model: str,
        story_model: str,
        series_title: str,
        vision_model: str = "",
    ) -> None:
        """Stage 4：必须按话升序 + 部级互斥锁执行（防剧透与写入竞态）。"""
        arc_compressor = s4_scriptwriter.build_arc_compressor(
            llm_client, model=script_model
        )
        # Patch v4.0 Patch 19：按镜头组编排（storyboard.json）逐幕撰稿；
        # 人工编排（source="human"）原样保留，不会被自动重建覆盖。
        episode_dir = series_dir / "episodes" / f"ep_{episode.episode_no:03d}"
        storyboard_path = s3b_scenes.storyboard_path_for(episode_dir)
        panels_dir = s2_segmenter.panels_dir_for(series_dir, episode.episode_no)

        # Patch v4.57：开启记忆确认门禁时，S4 只暂存 memory_draft.json（pending），
        # 不直接写 story_bible / 快照；关闭时 commit_memory=True 保持全自动旧行为。
        require_confirm = bool(
            getattr(self.config, "require_memory_confirmation", True)
        )

        async def _run() -> None:
            await s4_scriptwriter.run_stage4(
                series_dir,
                episode.episode_no,
                llm_client,
                model=script_model,
                story_model=story_model,
                episode_id=episode.episode_id,
                series_title=series_title,
                manager=manager,
                arc_compressor=arc_compressor,
                storyboard_path=storyboard_path,
                panels_dir=panels_dir,
                vision_client=llm_client,
                vision_model=vision_model,
                # Patch v4.51 收尾：章节并发上限走全局配置（可在配置页调整）。
                chapter_concurrency=_resolve_chapter_concurrency(self),
                commit_memory=not require_confirm,
            )
            if require_confirm:
                self._log(
                    state,
                    "[Stage 4] 本话记忆已暂存为待确认草稿，请在审核台确认入库后再推进下一话",
                )
            # Patch v4.47：S4 之后自动跑一轮 AI 校正。
            # 校正失败**只告警**，绝不把 S4 任务带崩（保留 S4 原始剧本）。
            # 这里额外兜一层：连"调用校正"这一步出错也不能影响 S4 产出。
            try:
                await self._auto_calibrate(state, series_dir, episode, llm_client)
            except Exception as exc:  # noqa: BLE001 - 校正异常不阻塞 S4
                print(
                    f"[job_runner] 告警：AI 自动校正未能完成（{type(exc).__name__}: {exc}），"
                    "保留 S4 原始剧本",
                    file=sys.stderr,
                )
            # Patch v4.67：S4 出稿后顺手生成一次「AI 发布文案」（标题 / 简介 / 标签）。
            # 生成失败**只告警**，绝不把 S4 任务带崩；人工编辑过的稿子不会被覆盖。
            try:
                await _auto_generate_publish_copy(
                    config=self.config,
                    series_dir=series_dir,
                    episode=episode,
                    llm_client=llm_client,
                    series_title=series_title,
                )
            except Exception as exc:  # noqa: BLE001 - 发布文案异常不阻塞 S4
                print(
                    f"[job_runner] 告警：AI 发布文案未能自动生成"
                    f"（{type(exc).__name__}: {exc}）",
                    file=sys.stderr,
                )

        await self.gate(state.series_id).run(episode.episode_no, _run)

    async def _auto_calibrate(
        self,
        state: EpisodeState,
        series_dir: Path,
        episode: Any,
        llm_client: Any,
    ) -> None:
        """S4 之后的自动 AI 校正（Patch v4.47）。

        * 开关：``auto_calibrate_after_s4``（Patch v4.47c 起默认关，
          人工先改分镜与台词，再在审校台手动触发校正）；
        * 模型：配置的「AI 校正模型」，缺省沿用脚本模型；
        * **任何异常都只打告警**，S4 的原始剧本原样保留。
        """
        try:
            if not bool(getattr(self.config, "auto_calibrate_after_s4", False)):
                return
            if llm_client is None:
                return
            model = resolve_calibrator_model(self.config)
            if not model:
                return
            episode_dir = series_dir / "episodes" / f"ep_{episode.episode_no:03d}"
            script_dir = episode_dir / "04_script"
            script_path = script_dir / "script.json"
            if not script_path.is_file():
                return
            script = load_model(NarrationScript, script_path)
            series_config = load_series_config(series_dir)
            profile = resolve_series_style_profile(series_config)
            scenes: list[Any] = []
            try:
                storyboard = s3b_scenes.load_storyboard(
                    s3b_scenes.storyboard_path_for(episode_dir)
                )
                if storyboard is not None:
                    scenes = list(storyboard.scenes)
            except Exception as exc:  # noqa: BLE001 - 缺编排不影响校正
                print(
                    f"[job_runner] 告警：读镜头编排失败，AI 校正不带幕信息：{exc}",
                    file=sys.stderr,
                )
            panel_metas: list[Any] = []
            try:
                panel_metas = s4_scriptwriter.load_episode_panel_metas(episode_dir)
            except Exception as exc:  # noqa: BLE001 - 缺分镜尺寸不影响校正
                print(
                    f"[job_runner] 告警：读分镜尺寸失败，AI 校正不带宽格信息：{exc}",
                    file=sys.stderr,
                )
            beats, report = await s4b_calibrator.calibrate_episode_script(
                llm_client,
                model=model,
                beats=[beat.model_dump() for beat in script.beats],
                scenes=scenes,
                panel_metas=panel_metas,
                style_profile=profile,
            )
            if not report.updated_beats:
                self._log(state, "[Stage 4B+] AI 校正完成：未改动任何分句")
                return
            updated = NarrationScript.model_validate(
                {**script.model_dump(), "beats": [dict(b) for b in beats]}
            )
            save_model(updated, script_path)
            (script_dir / "script_readable.md").write_text(
                s4_scriptwriter.render_readable_script(updated), encoding="utf-8"
            )
            self._log(
                state,
                f"[Stage 4B+] AI 校正完成：{len(report.updated_beats)} 句被调整"
                f"（音效 +{report.sfx_inserted}）",
            )
        except Exception as exc:  # noqa: BLE001 - 校正失败绝不影响 S4
            print(
                f"[job_runner] 告警：AI 校正失败，保留 S4 原始剧本：{exc}",
                file=sys.stderr,
            )
            self._log(state, f"[Stage 4B+] AI 校正失败（已保留原剧本）：{exc}")

    async def _stage_tts(
        self, state: EpisodeState, series_dir: Path, episode: Any, tts_client: Any
    ) -> None:
        series_config = load_series_config(series_dir)
        overrides = merge_pronunciation_overrides(
            dict(self.config.pronunciation_overrides),
            dict(series_config.pronunciation_overrides),
        )
        # Patch v3.1 Patch 11 A2/A3：作品级角色音色覆盖全局。
        voice_cast = merge_voice_cast(
            self.config.tts.voice_cast, series_config.voice_cast
        )
        # Patch v3.2 Patch 13 B1/B2：作品级配音模板（讲解者 / 通用男女声 / 角色专属）
        # + 角色性别表（未指定角色时按性别兜底）。
        series_tts = merge_series_tts(self.config.tts, series_config.tts)
        characters = s5_tts.load_bible_characters(series_dir)
        script_path = (
            series_dir
            / "episodes"
            / f"ep_{episode.episode_no:03d}"
            / "04_script"
            / "script.json"
        )
        script = load_model(NarrationScript, script_path) if script_path.is_file() else None
        # Patch v4.16：统计音频缓存复用情况（复用 X 条 / 新合成 Y 条）。
        stats_out: dict[str, int] = {}
        await s5_tts.run_stage5(
            series_dir,
            episode.episode_no,
            tts_client,
            script=script,
            overrides=overrides,
            default_voice=self.config.tts.default_voice,
            voice_cast=voice_cast,
            series_tts=series_tts,
            characters=characters,
            concurrency=self.config.concurrency.stage,
            # Patch v4.3：限流导致的失败 beat 串行补齐，避免成片缺句。
            retry_rounds=self.config.tts.retry_failed_rounds,
            placeholder_on_failure=self.config.tts.silence_placeholder_on_failure,
            ffmpeg_bin=self.config.render.ffmpeg_bin,
            tts_model=self.config.models.tts,
            use_cache=True,
            stats_out=stats_out,
        )
        reused = int(stats_out.get("reused") or 0)
        synthesized = int(stats_out.get("synthesized") or 0)
        if reused or synthesized:
            self._log(
                state,
                f"[配音缓存] 复用 {reused} 条缓存音频，新合成 {synthesized} 条",
            )

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def make_tts_client(self) -> Any:
        """构造 TTS 客户端；测试可经 ``tts_factory`` 注入假合成器（Patch v4.12 复用）。"""
        if self.tts_factory is not None:
            return self.tts_factory()
        # Patch v3.4 Patch 16：按 ``config.models.tts`` 路由到 MiniMax / 百炼 / Edge，
        # 并统一过跨模型音色兜底（避免把百炼音色发给 MiniMax 导致 2013）。
        from core.config import create_tts_client

        return create_tts_client(self.config)

    def _log(self, state: EpisodeState, message: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {message}"
        state.logs.append(line)
        if len(state.logs) > 500:
            del state.logs[: len(state.logs) - 500]
        self.bus.publish(
            state.episode_id,
            {"type": "log", "message": line, "stage": state.current_stage},
        )

    def _publish_state(self, state: EpisodeState) -> None:
        self.bus.publish(
            state.episode_id,
            {
                "type": "state",
                "status": state.status,
                "current_stage": state.current_stage,
                "stages": state.stages,
                "error": state.error,
            },
        )


def _resolve_chapter_concurrency(runner: Any) -> int | None:
    """Patch v4.51 收尾：读取全局配置里的 Stage 4B 章节并发上限。

    拿不到配置（测试替身等）时返回 ``None``，由
    :func:`stages.s4_scriptwriter.write_episode_script` 回落到默认并发数，
    行为与旧路径完全一致。
    """
    concurrency = getattr(getattr(runner, "config", None), "concurrency", None)
    value = getattr(concurrency, "s4_chapters", None)
    try:
        return int(value) if value else None
    except (TypeError, ValueError):  # pragma: no cover - 配置异常回落默认
        return None


def _default_llm(config: AppConfig) -> Any:
    from providers.llm_bailian import BailianClient

    return BailianClient(config=config)


async def _auto_generate_publish_copy(
    *,
    config: Any,
    series_dir: Path,
    episode: Any,
    llm_client: Any,
    series_title: str,
) -> None:
    """S4 出稿后 best-effort 生成一次「AI 发布文案」（Patch v4.67）。

    规则：

    * 已有人工编辑稿（``edited_by_user=True``）**绝不覆盖**；
    * 没配文案模型 / 本话还没有 Stage 4 剧本 → 直接跳过（不浪费调用）；
    * 模型输出不合法 → 抛 :class:`PublishCopyError`，由调用方兜底记日志，
      **绝不让发布文案把 Stage 4 任务带崩**。
    """
    episode_dir = series_dir / "episodes" / f"ep_{episode.episode_no:03d}"
    existing = load_publish_copy(episode_dir)
    if existing is not None and existing.edited_by_user:
        return
    models = getattr(config, "models", None)
    model = str(getattr(models, "script", "") or "").strip()
    if not model:
        model = str(getattr(models, "story_model", "") or "").strip()
    if not model:
        return
    try:
        episode_script = build_episode_script_context(episode_dir)
    except PublishCopyError:
        return
    publish_copy = await generate_publish_copy(
        llm_client,
        model=model,
        series_title=series_title,
        episode_no=int(episode.episode_no),
        series_context=build_series_context(series_dir, series_title=series_title),
        episode_script=episode_script,
    )
    save_publish_copy(episode_dir, publish_copy)
