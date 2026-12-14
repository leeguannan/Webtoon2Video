"""单话记忆草稿（Memory Draft）的单一真实来源（Patch v4.57）。

Stage 4 出稿后、人工确认前，提取出的记忆字段先落在
``episodes/ep_K/04_script/memory_draft.json``（``status="pending"``），
**不污染**全局 ``story_bible.json`` 与 ``bible_snapshots/ep_K.json``；
人工在审核台确认后才正式入库，从源头堵住「单话刚错写、下一话就读走」
的跨话记忆滚雪球。

本模块只依赖 :mod:`core.schemas` 与标准库，``core`` 层不反向依赖
``stages`` / ``web``；manifest 的归档状态直接读 JSON 判定，避免循环 import。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from core.manifest import utc_now
from core.schemas import (
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    PlotThread,
    load_model,
    save_model,
)

#: 单话记忆草稿的固定文件名（与 script.json / memory_audit.json 同目录）。
MEMORY_DRAFT_FILENAME = "memory_draft.json"

#: 记忆确认状态：none=本话尚无剧本；pending=草稿待人工确认；confirmed=已入库。
MemoryConfirmStatus = Literal["none", "pending", "confirmed"]

#: 草稿 ``confirmed_by`` 的合法取值。
MemoryConfirmedBy = Literal["", "human", "auto", "legacy"]

#: 哈希参与计算的 beat 字段（只取影响记忆归纳的关键内容）。
_HASH_BEAT_FIELDS = ("beat_id", "speaker_role", "speaker_gender", "narration_text")


class EpisodeMemoryDraft(BaseModel):
    """单话记忆草稿：从定稿剧本提取、等待人工确认入库的记忆五字段。"""

    episode_id: str
    episode_no: int
    #: pending=待确认（默认）；confirmed=已正式写入 story_bible 与快照。
    status: Literal["pending", "confirmed"] = "pending"
    hook_title: str = ""
    episode_digest: EpisodeDigest
    character_updates: list[CharacterProfile] = Field(default_factory=list)
    new_plot_threads: list[PlotThread] = Field(default_factory=list)
    resolved_thread_ids: list[str] = Field(default_factory=list)
    #: 基线来源标记，如 ``snapshot:ep_010`` / ``live:filtered``。
    base_source: str = ""
    #: ``script.json`` 关键内容的 sha256 短哈希，用于提示「确认后剧本又改过」。
    script_hash: str = ""
    updated_at: str = ""
    confirmed_at: str = ""
    confirmed_by: MemoryConfirmedBy = ""


def compute_script_memory_hash(script: NarrationScript) -> str:
    """基于剧本关键内容计算稳定的 sha256 短哈希（前 16 位）。

    参与哈希的只有影响记忆归纳的内容：每个 beat 的
    ``beat_id / speaker_role / speaker_gender / narration_text``，
    以及五个记忆字段；``tts_text`` 等配音侧产物不参与，避免无关改动触发误报。
    """
    payload = {
        "episode_id": script.episode_id,
        "beats": [
            {field: getattr(beat, field, "") for field in _HASH_BEAT_FIELDS}
            for beat in script.beats
        ],
        "hook_title": script.hook_title,
        "episode_digest": script.episode_digest.model_dump(),
        "character_updates": [item.model_dump() for item in script.character_updates],
        "new_plot_threads": [item.model_dump() for item in script.new_plot_threads],
        "resolved_thread_ids": list(script.resolved_thread_ids),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def compute_script_content_hash(script: NarrationScript) -> str:
    """剧本**内容指纹**（Patch v4.81 / v4.84）：beat id + 正文 + 目标分镜 + 出片字段。

    与 :func:`compute_script_memory_hash` 的分工：那个算的是「记忆归纳相关」的
    指纹（用于判断记忆草稿是否过期），这个算的是**出片相关**的指纹——Stage 6
    把它写进 ``timeline.json``，Stage 7 出片前拿它跟现盘剧本比对，防止
    「用上一版剧本的时间轴去渲新剧本」导致音画错位。

    参与哈希的字段必须**逐帧影响成片**：``beat_id``（决定顺序与落点）、
    ``narration_text``（字幕文本）、``tts_text``（送音文本，内嵌 ``[sfx:key]``
    与停顿标签）、``speaker_role``（音色路由）、``pause_after_ms``（停顿）、
    ``motion``（运镜）、``sfx_cue``（整句音效锚点）与 ``target_panel_ids``（画面）。
    Patch v4.84：人工在审核台只改了音效 / 停顿 / 动效 / 说话人时，旧版本指纹
    不变会放行上一版时间轴，新版本把这些字段一并纳入。
    """
    payload = [
        [
            str(getattr(beat, "beat_id", "") or ""),
            str(getattr(beat, "narration_text", "") or ""),
            str(getattr(beat, "tts_text", "") or ""),
            str(getattr(beat, "speaker_role", "") or ""),
            int(getattr(beat, "pause_after_ms", 0) or 0),
            str(
                getattr(
                    getattr(beat, "motion", None),
                    "value",
                    getattr(beat, "motion", ""),
                )
                or ""
            ),
            str(getattr(beat, "sfx_cue", "") or ""),
            [str(item) for item in (getattr(beat, "target_panel_ids", None) or [])],
        ]
        for beat in script.beats
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def draft_path_for(series_dir: Path, episode_no: int) -> Path:
    """返回第 ``episode_no`` 话记忆草稿的标准磁盘路径。"""
    return (
        series_dir
        / "episodes"
        / f"ep_{episode_no:03d}"
        / "04_script"
        / MEMORY_DRAFT_FILENAME
    )


_THREAD_ID_RE = re.compile(r"^t(\d+)$")


def allocate_thread_ids(
    threads: list[PlotThread], *, reserved: frozenset[str] | set[str] = frozenset()
) -> list[PlotThread]:
    """给人工新增的伏笔补上 ``tN`` 形式的 ``thread_id``（Patch v4.80）。

    背景：记忆确认卡原本只能改伏笔标题 / 描述，人工想删掉 AI 判错的伏笔或补一条
    自己的，没有入口。放开增删后，前端新增的行没有 ``thread_id``——这个字段是
    :meth:`StoryBibleManager._merge_threads` 的身份键，**留空或随便编号都会出事**：
    留空写不进库，撞上既有 ``tN`` 则会被当成「更新那条已有伏笔」，把别人的标题
    描述改掉。所以统一在后端分配「库里没有用过的下一个 ``tN``」。

    ``reserved`` 传基线记忆体里已有的 id（不只是开放伏笔，被解决的历史伏笔也占号）。
    标题为空的行视为半填的空行，直接丢弃；其余原样保留人工给过的 id。
    """
    kept = [item for item in threads if str(item.title or "").strip()]
    used = {str(tid).strip() for tid in reserved if str(tid or "").strip()}
    used.update(str(item.thread_id).strip() for item in kept if str(item.thread_id or "").strip())
    next_index = 1
    for tid in used:
        matched = _THREAD_ID_RE.match(tid)
        if matched:
            next_index = max(next_index, int(matched.group(1)) + 1)
    for item in kept:
        if str(item.thread_id or "").strip():
            continue
        while f"t{next_index}" in used:
            next_index += 1
        item.thread_id = f"t{next_index}"
        used.add(item.thread_id)
        next_index += 1
    return kept


def build_draft_from_script(
    script: NarrationScript,
    *,
    status: Literal["pending", "confirmed"] = "pending",
    base_source: str = "",
    confirmed_by: MemoryConfirmedBy = "",
    confirmed_at: str = "",
) -> EpisodeMemoryDraft:
    """从定稿 :class:`NarrationScript` 构建一版记忆草稿（不落盘）。"""
    return EpisodeMemoryDraft(
        episode_id=script.episode_id,
        episode_no=script.episode_digest.episode_no,
        status=status,
        hook_title=script.hook_title,
        episode_digest=script.episode_digest.model_copy(deep=True),
        character_updates=[
            item.model_copy(deep=True) for item in script.character_updates
        ],
        new_plot_threads=[
            item.model_copy(deep=True) for item in script.new_plot_threads
        ],
        resolved_thread_ids=list(script.resolved_thread_ids),
        base_source=base_source,
        script_hash=compute_script_memory_hash(script),
        updated_at=utc_now(),
        confirmed_at=confirmed_at,
        confirmed_by=confirmed_by,
    )


def load_memory_draft(
    series_dir: Path, episode_no: int
) -> EpisodeMemoryDraft | None:
    """读取记忆草稿；文件不存在或损坏时返回 ``None``（损坏不阻断流程）。"""
    path = draft_path_for(series_dir, episode_no)
    if not path.is_file():
        return None
    try:
        return load_model(EpisodeMemoryDraft, path)
    except Exception:  # noqa: BLE001 - 坏草稿按「无草稿」兜底，交由上层重建
        return None


def save_memory_draft(
    series_dir: Path, draft: EpisodeMemoryDraft
) -> Path:
    """落盘记忆草稿并刷新 ``updated_at``，返回写入路径。"""
    path = draft_path_for(series_dir, draft.episode_no)
    draft.updated_at = utc_now()
    save_model(draft, path)
    return path


def apply_draft_to_script(
    script: NarrationScript, draft: EpisodeMemoryDraft
) -> NarrationScript:
    """把草稿的五个记忆字段安全合回剧本（保留原 ``beats`` 不动）。

    强制校正 ``episode_digest.episode_no == draft.episode_no``，防止手工编辑
    草稿时话次错位；返回新对象，不改写入参。
    """
    merged = script.model_copy(deep=True)
    merged.hook_title = draft.hook_title
    digest = draft.episode_digest.model_copy(deep=True)
    digest.episode_no = draft.episode_no
    merged.episode_digest = digest
    merged.character_updates = [
        item.model_copy(deep=True) for item in draft.character_updates
    ]
    merged.new_plot_threads = [
        item.model_copy(deep=True) for item in draft.new_plot_threads
    ]
    merged.resolved_thread_ids = list(draft.resolved_thread_ids)
    return merged


def _manifest_archived(series_dir: Path, episode_no: int) -> bool:
    """直接读 manifest.json 判定该话是否已归档（不 import ManifestManager）。"""
    manifest_path = (
        series_dir / "episodes" / f"ep_{episode_no:03d}" / "manifest.json"
    )
    if not manifest_path.is_file():
        return False
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(payload.get("archived"))


def resolve_episode_memory_status(
    series_dir: Path, episode_no: int
) -> tuple[MemoryConfirmStatus, EpisodeMemoryDraft | None]:
    """判定一话的记忆确认状态（历史兼容四级判定）。

    1. ``memory_draft.json`` 存在 → 以草稿 ``status`` 为准；
    2. 否则已有 ``bible_snapshots/ep_K.json`` 或 manifest ``archived=True``
       → 视为历史已确认（``confirmed``，草稿返回 ``None``）；
    3. 否则已有 ``04_script/script.json``（旧版出稿但未入库）→ ``pending``；
    4. 连剧本都没有 → ``none``。
    """
    draft = load_memory_draft(series_dir, episode_no)
    if draft is not None:
        return draft.status, draft

    snapshot_path = (
        series_dir / "bible_snapshots" / f"ep_{episode_no:03d}.json"
    )
    if snapshot_path.is_file() or _manifest_archived(series_dir, episode_no):
        return "confirmed", None

    script_path = (
        series_dir
        / "episodes"
        / f"ep_{episode_no:03d}"
        / "04_script"
        / "script.json"
    )
    if script_path.is_file():
        return "pending", None
    return "none", None
