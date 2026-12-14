"""Patch v4.84：单话级编辑互斥锁与后台运行态冲突防护。

背景：镜头编排 / 逐格标注 / 改图 / 素材源导入等 HTTP 写接口原先各自直接读改写
磁盘上的 JSON（``vision.json`` / ``panels.json`` / ``panel_review_marks.json`` /
``panel_narration.json`` / ``storyboard.json``），并发请求会互相覆盖造成丢写或
半个 JSON；更糟的是后台流水线正在跑 S2/S3/S4 时人工改同一话，产物会被就地改写
或清掉。

本模块提供两层保护：

1. :func:`get_episode_lock` / :func:`episode_edit_lock` —— 按 ``episode_id`` 索引的
   ``asyncio.Lock``，让同一话次的 HTTP 写操作串行执行；
2. :func:`ensure_episode_idle_for_edit` —— 后台运行态冲突检查：该话处于
   ``running`` / ``queued`` 时人工写操作直接返回 HTTP 409。注意 ``job_runner``
   在任务完成/失败后会**有意保留** ``current_stage`` 供前端展示（例如
   ``status="done", current_stage="s3_vision"``），因此不能在非运行态下仅凭
   残留的 ``current_stage`` 阻断编辑；只有 status 缺失/为空（未初始化的防御场景）
   且 current_stage 落在 S2/S3/S4 时才拦截。

锁按事件循环隔离（``WeakKeyDictionary[loop, dict[episode_id, Lock]]``），避免
测试里多个 ``TestClient`` 各自新起事件循环时复用同一把已绑定旧循环的锁导致
``is bound to a different event loop``。同一事件循环内仍严格按 ``episode_id`` 复用。
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException

__all__ = [
    "BUSY_EDIT_STAGES",
    "BUSY_EDIT_STATUSES",
    "EDIT_BUSY_DETAIL",
    "ensure_episode_idle_for_edit",
    "episode_edit_lock",
    "get_episode_lock",
]

#: 后台处于这些状态时不允许人工写这一话。
BUSY_EDIT_STATUSES = frozenset({"running", "queued"})

#: 后台正在执行这些阶段时不允许人工写这一话。
BUSY_EDIT_STAGES = frozenset({"s2_segmenter", "s3_vision", "s4_scriptwriter"})

#: 409 冲突提示（前端可直接展示）。
EDIT_BUSY_DETAIL = "当前话次正在后台处理中，请等待阶段完成或取消后再修改"

#: loop → {episode_id: Lock}。用弱引用，事件循环销毁后自动回收，避免测试泄漏。
_LOCKS_BY_LOOP: "weakref.WeakKeyDictionary[Any, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def get_episode_lock(episode_id: str) -> asyncio.Lock:
    """返回该话次在当前事件循环内专用的 ``asyncio.Lock``（同一 loop 内复用）。"""
    key = str(episode_id or "")
    try:
        loop: Any = asyncio.get_running_loop()
    except RuntimeError:
        # 同步上下文调用（不该发生）：返回一把临时锁，不污染全局表。
        return asyncio.Lock()
    locks = _LOCKS_BY_LOOP.get(loop)
    if locks is None:
        locks = {}
        _LOCKS_BY_LOOP[loop] = locks
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


@asynccontextmanager
async def episode_edit_lock(episode_id: str) -> AsyncIterator[None]:
    """``async with episode_edit_lock(episode_id):`` 串行化同一话的写操作。"""
    async with get_episode_lock(episode_id):
        yield


def ensure_episode_idle_for_edit(runner: Any, episode_id: str) -> None:
    """该话后台处于运行/排队时抛 HTTP 409。

    仅当 ``status`` 明确处于 ``running`` / ``queued``，或 ``status`` 缺失/为空
    且 ``current_stage`` 落在 S2/S3/S4 时拒绝。``done`` / ``failed`` / ``idle``
    状态下 ``job_runner`` 会保留最后停留的 ``current_stage`` 供前端展示，不能
    据此阻断人工编辑（Patch v4.85 P0-1）。

    读取 ``runner.state(episode_id)``；runner 或 state 缺失（纯离线单测、从未
    提交过任务）时放行。只读不改状态，也不会为未知话次创建 EpisodeState。
    """
    if runner is None:
        return
    state_of = getattr(runner, "state", None)
    if not callable(state_of):
        return
    try:
        state = state_of(str(episode_id))
    except Exception:  # noqa: BLE001 - 查询状态失败不阻断人工操作
        return
    if state is None:
        return
    status = str(getattr(state, "status", "") or "").strip().lower()
    current_stage = str(getattr(state, "current_stage", "") or "").strip().lower()
    if status in BUSY_EDIT_STATUSES or (
        not status and current_stage in BUSY_EDIT_STAGES
    ):
        raise HTTPException(status_code=409, detail=EDIT_BUSY_DETAIL)
