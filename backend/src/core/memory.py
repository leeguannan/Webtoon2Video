"""StoryBible v2 四层记忆体管理（规范第 4.1 节）。

四层结构：

* **Layer 1 人物实体图谱**（``CharacterProfile``）：为 Stage 3 视觉抽取注入角色参考名单，防脸盲重名。
* **Layer 2 分层摘要**（``ArcSummary`` + 近 N 话详摘）：短记忆看最近几话，长记忆看每 N 话一条不可覆盖的篇章摘要。
* **Layer 3 伏笔追踪器**（``PlotThread``）：只向 Stage 4 注入 ``open`` 状态的未回收悬念，回收后释放上下文。
* **Layer 4 按话只读快照**（``bible_snapshots/ep_{no:03d}.json``）：重跑第 K 话时强制回退到第 K-1 话快照，防剧透倒灌。

Stage 4 上下文组装（Token 预算恒定）：``arc_summaries``（全部历史篇章摘要）
+ ``episodes_index[-3:]``（近 3 话详摘）+ ``open`` 状态伏笔
+ 按当前话视觉关键词召回的至多 2 条远期历史 ``EpisodeDigest``。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from core.character_unify import (
    DISGUISE_MARKERS,
    are_homophone_name_variants,
    is_generic_alias_candidate,
)
from core.schemas import (
    ArcSummary,
    CharacterProfile,
    EpisodeDigest,
    NarrationScript,
    PlotThread,
    StoryBibleV2,
    save_model,
)

logger = logging.getLogger(__name__)

#: 篇章摘要压缩器：接收待压缩原文，返回归档摘要文本。
#: Stage 4 落地时注入百炼 ``qwen-plus`` 调用；未注入时退化为本地确定性压缩（可离线测试）。
ArcSummaryCompressor = Callable[[str], str]

MAX_TRAIT_CHARS = 200
MAX_ARC_CHARS = 300
MAX_DIGEST_CHARS = 240
MAX_THREAD_CHARS = 200

#: Patch v4.56：角色性别 → Prompt 硬标签（与 s3_vision._GENDER_TAG 同口径）。
#: 注入 Stage 3/4 的角色名后强制带性别标签，供模型做跨性别互斥。
GENDER_TAG: dict[str, str] = {
    "male": "男",
    "female": "女",
    "unknown": "性别未知",
}


def gender_tag(gender: str | None) -> str:
    """把任意性别值收敛成 ``男/女/性别未知`` 标签（脏值按未知处理）。"""
    return GENDER_TAG.get(str(gender or "unknown").lower(), "性别未知")


# ----------------------------------------------------------------------
# Patch v4.56：角色合并防污染（性别互斥 / 泛称别名 / 乔装外貌分离）
# ----------------------------------------------------------------------
#: 跨话不变的固有外貌锚点：发色、瞳色、面部特征。新外貌若丢失这些锚点，
#: 视为「乔装/误写覆盖」，保留旧基底而不是接受覆盖。
_ANCHOR_MARKERS: tuple[str, ...] = (
    "黑发", "棕发", "银发", "白发", "金发", "红发", "紫发", "蓝发",
    "卷发", "长发", "短发",
    "橙眼", "蓝眼", "绿眼", "紫眼", "灰眼", "金眼", "红眼", "异瞳",
    "疤", "痣", "胎记", "酒窝",
)

_TRAIT_SPLIT_RE = re.compile(r"[，,/、；;]")


def _gender_conflicts(existing_gender: str, incoming_gender: str) -> bool:
    """两个性别都明确（male/female）且互斥时才叫冲突；unknown 不参与冲突。"""
    return (
        existing_gender in ("male", "female")
        and incoming_gender in ("male", "female")
        and existing_gender != incoming_gender
    )


def _strip_disguise_clauses(text: str) -> str:
    """剔除外貌文本里的临时伪装/乔装分句，返回只含固有特征的部分。"""
    parts = [part.strip() for part in _TRAIT_SPLIT_RE.split(text or "") if part.strip()]
    kept = [
        part
        for part in parts
        if not any(marker in part for marker in DISGUISE_MARKERS)
    ]
    return "，".join(kept)


def _merge_visual_traits(existing_traits: str, incoming: str) -> str:
    """决定角色 ``visual_traits`` 的合并结果（Patch v4.56 乔装分离）。

    * 新值为空 → 保留旧基底；
    * 旧基底为空 → 接受剥离乔装分句后的新值；
    * 新值含乔装词，或剥离后丢失旧基底的任一固有锚点 → 保留旧基底，
      临时服饰/伪装应写进 ``current_status`` 而不是覆盖固有外貌；
    * 旧基底是新值子串（纯增量，如 ``黑发红瞳`` → ``黑发红瞳，左颊有疤``）
      或锚点齐全 → 接受新值。
    """
    old = (existing_traits or "").strip()
    new_raw = (incoming or "").strip()
    if not new_raw:
        return old
    clean_new = _strip_disguise_clauses(new_raw)
    if not old:
        return clean_new
    if not clean_new:
        return old
    if any(marker in new_raw for marker in DISGUISE_MARKERS):
        return clean_new if old in clean_new else old
    anchors = [marker for marker in _ANCHOR_MARKERS if marker in old]
    if anchors and not all(marker in clean_new for marker in anchors):
        return old
    return clean_new


def _clean_aliases(aliases: Sequence[str], *, owner_name: str) -> list[str]:
    """过滤泛称/职业头衔/乔装类脏别名，保序去重（Patch v4.56）。"""
    result: list[str] = []
    for alias in aliases:
        text = (alias or "").strip()
        if not text or text == owner_name:
            continue
        if is_generic_alias_candidate(text, owner_name=owner_name):
            continue
        if text not in result:
            result.append(text)
    return result


def _clip(text: str, limit: int) -> str:
    """按字符上限裁剪文本，保证注入 Prompt 的上下文长度恒定。"""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _thread_before_episode(thread: PlotThread, episode_no: int) -> PlotThread:
    """返回「第 ``episode_no`` 话开跑前」的伏笔状态副本（Patch v4.72）。

    若这条旧伏笔是在本话或更晚话次才勾选回收的，还原为 ``open``：
    重跑本话时它理应还能被再次选中回收，不能被上一轮的解决状态锁死。
    """
    resolved_ep = thread.resolved_ep or 0
    if thread.status == "resolved" and resolved_ep >= episode_no:
        restored = thread.model_copy(deep=True)
        restored.status = "open"
        restored.resolved_ep = None
        return restored
    return thread


@dataclass(frozen=True)
class CharacterReference:
    """注入 Stage 3 视觉 Prompt 的角色参考条目。

    Patch v4.56：新增 ``gender``（带默认值、置于末位，保持既有位置参数兼容），
    :attr:`line` 输出 ``名字[男/女/性别未知]（别名：…）：外貌特征``。
    """

    name: str
    aliases: tuple[str, ...]
    visual_traits: str
    current_status: str
    gender: str = "unknown"

    @property
    def line(self) -> str:
        """单行角色描述（``名字[性别]（别名：A、B）：外貌特征``）。"""
        alias_text = f"（别名：{'、'.join(self.aliases)}）" if self.aliases else ""
        return f"{self.name}[{gender_tag(self.gender)}]{alias_text}：{self.visual_traits}"


class Stage4Context(BaseModel):
    """Stage 4 撰稿用的紧凑记忆上下文（Token 预算恒定）。"""

    episode_no: int
    base_source: str
    characters: list[CharacterProfile] = Field(default_factory=list)
    arc_summaries: list[ArcSummary] = Field(default_factory=list)
    recent_digests: list[EpisodeDigest] = Field(default_factory=list)
    open_threads: list[PlotThread] = Field(default_factory=list)
    recalled_digests: list[EpisodeDigest] = Field(default_factory=list)

    def prompt_block(self) -> str:
        """渲染为可直接拼进撰稿 Prompt 的文本块。"""
        lines: list[str] = [f"【记忆基线】{self.base_source}"]

        if self.characters:
            lines.append("【角色图谱】")
            for character in self.characters:
                alias_text = f"（别名：{'、'.join(character.aliases)}）" if character.aliases else ""
                # Patch v4.56：角色名后强制带 [男]/[女]/[性别未知] 硬标签。
                lines.append(
                    f"- {character.name}[{gender_tag(character.gender)}]{alias_text}："
                    f"{_clip(character.visual_traits, MAX_TRAIT_CHARS)}"
                )

        if self.arc_summaries:
            lines.append("【篇章摘要】")
            for arc in self.arc_summaries:
                lines.append(
                    f"- {arc.arc_name} [{arc.ep_range[0]}-{arc.ep_range[1]}]：{_clip(arc.summary, MAX_ARC_CHARS)}"
                )

        if self.recent_digests:
            lines.append("【近况详摘】")
            for digest in self.recent_digests:
                lines.append(
                    f"- 第{digest.episode_no}话：{_clip(digest.one_line_hook, MAX_DIGEST_CHARS)}"
                    f"｜{_clip(digest.summary, MAX_DIGEST_CHARS)}"
                )

        if self.open_threads:
            lines.append("【未回收伏笔】")
            for thread in self.open_threads:
                lines.append(
                    f"- {thread.thread_id} {thread.title}：{_clip(thread.description, MAX_THREAD_CHARS)}"
                )

        if self.recalled_digests:
            lines.append("【远期召回】")
            for digest in self.recalled_digests:
                lines.append(
                    f"- 第{digest.episode_no}话：{_clip(digest.one_line_hook, MAX_DIGEST_CHARS)}"
                    f"｜{_clip(digest.summary, MAX_DIGEST_CHARS)}"
                )

        return "\n".join(lines)


class StoryBibleManager:
    """单部漫画的 StoryBible v2 记忆体管理。"""

    def __init__(
        self,
        series_dir: str | Path,
        *,
        series_id: str = "",
        series_title: str = "",
        arc_summary_compressor: ArcSummaryCompressor | None = None,
        arc_summary_interval: int = 10,
        recent_digest_window: int = 3,
        recall_limit: int = 2,
        max_summary_chars: int = 600,
    ) -> None:
        self.series_dir = Path(series_dir).expanduser()
        self.series_id = series_id
        self.series_title = series_title
        self.arc_summary_compressor = arc_summary_compressor
        self.arc_summary_interval = arc_summary_interval
        self.recent_digest_window = recent_digest_window
        self.recall_limit = recall_limit
        self.max_summary_chars = max_summary_chars
        self._bible: StoryBibleV2 | None = None

    # ------------------------------------------------------------------
    # 基础读写
    # ------------------------------------------------------------------
    @property
    def story_bible_path(self) -> Path:
        return self.series_dir / "story_bible.json"

    @property
    def snapshot_dir(self) -> Path:
        return self.series_dir / "bible_snapshots"

    @property
    def bible(self) -> StoryBibleV2:
        """当前 live 记忆体（首次访问时从磁盘读取并缓存）。"""
        if self._bible is None:
            self._bible = self._read_bible()
        return self._bible

    def _read_bible(self) -> StoryBibleV2:
        path = self.story_bible_path
        if path.is_file():
            return StoryBibleV2.model_validate_json(path.read_text(encoding="utf-8"))
        return StoryBibleV2(series_id=self.series_id, series_title=self.series_title)

    def reload(self) -> StoryBibleV2:
        """丢弃缓存并重新从磁盘读取 live 记忆体。"""
        self._bible = self._read_bible()
        return self._bible

    def save_bible(self, bible: StoryBibleV2 | None = None) -> Path:
        """写回 live 记忆体（``story_bible.json``）。"""
        target = bible if bible is not None else self.bible
        if not target.series_id:
            target.series_id = self.series_id
        if not target.series_title:
            target.series_title = self.series_title
        save_model(target, self.story_bible_path)
        self._bible = target
        return self.story_bible_path

    # ------------------------------------------------------------------
    # Layer 1：人物实体图谱
    # ------------------------------------------------------------------
    def build_character_reference(self, episode_no: int | None = None) -> list[CharacterReference]:
        """生成 Stage 3 视觉抽取的角色参考名单。

        传入 ``episode_no`` 时按该话的时间旅行基线取角色，避免把未来才登场的角色带进识图。
        """
        bible = self.resolve_base_bible(episode_no)[0] if episode_no is not None else self.bible
        return [
            CharacterReference(
                name=character.name,
                aliases=tuple(character.aliases),
                visual_traits=character.visual_traits,
                current_status=character.current_status,
                # Patch v4.56：性别随角色参考注入 Stage 3 视觉 Prompt。
                gender=character.gender,
            )
            for character in bible.characters
        ]

    # ------------------------------------------------------------------
    # Layer 4：按话只读快照
    # ------------------------------------------------------------------
    def snapshot_path(self, episode_no: int) -> Path:
        return self.snapshot_dir / f"ep_{episode_no:03d}.json"

    def save_snapshot(self, episode_no: int, bible: StoryBibleV2) -> Path:
        """落盘该话的只读快照 ``bible_snapshots/ep_{no:03d}.json``。"""
        snapshot = bible.model_copy(deep=True)
        if episode_no not in snapshot.snapshots_ep_nos:
            snapshot.snapshots_ep_nos.append(episode_no)
            snapshot.snapshots_ep_nos.sort()
        path = self.snapshot_path(episode_no)
        save_model(snapshot, path)
        return path

    def load_snapshot(self, episode_no: int) -> StoryBibleV2 | None:
        """读取某话快照；不存在返回 ``None``。"""
        path = self.snapshot_path(episode_no)
        if not path.is_file():
            return None
        return StoryBibleV2.model_validate_json(path.read_text(encoding="utf-8"))

    def resolve_base_bible(self, episode_no: int) -> tuple[StoryBibleV2, str]:
        """解析第 ``episode_no`` 话的基线记忆体。

        铁律：强制回退读取 ``ep_{K-1}`` 只读快照；快照缺失时退化为「裁剪到该话之前」的 live 记忆体。
        返回 ``(记忆体, 来源标签)``，来源标签形如 ``snapshot:ep_002`` / ``live:filtered``。
        """
        if episode_no > 1:
            snapshot = self.load_snapshot(episode_no - 1)
            if snapshot is not None:
                return snapshot, f"snapshot:ep_{episode_no - 1:03d}"
        return self._filtered_live(episode_no), "live:filtered"

    def _filtered_live(self, episode_no: int) -> StoryBibleV2:
        """把 live 记忆体裁剪到「第 ``episode_no`` 话之前」的状态，防止剧透倒灌。

        Patch v4.72：裁剪伏笔时不仅按 ``introduced_ep`` 过滤，还要把
        「由本话或更晚话次才勾选回收」的旧伏笔还原成 ``open``——否则重跑第 K 话
        时若缺少第 K-1 话快照，第 K 话上一轮勾掉的旧伏笔会一直被当成已解决，
        记忆确认卡的「可勾选回收」列表也会永久少一条。
        """
        live = self.bible.model_copy(deep=True)
        live.episodes_index = [d for d in live.episodes_index if d.episode_no < episode_no]
        live.arc_summaries = [a for a in live.arc_summaries if a.ep_range[1] < episode_no]
        live.plot_threads = [
            _thread_before_episode(thread, episode_no)
            for thread in live.plot_threads
            if thread.introduced_ep < episode_no
        ]
        live.characters = [c for c in live.characters if c.first_seen_ep < episode_no]
        live.snapshots_ep_nos = [n for n in live.snapshots_ep_nos if n < episode_no]
        return live

    # ------------------------------------------------------------------
    # Patch v4.72：按话回滚（清理 S4 时同步撤回本话写入的全局记忆）
    # ------------------------------------------------------------------
    def rollback_episode(self, episode_no: int) -> bool:
        """把第 ``episode_no`` 话写入 live 记忆体的内容整体撤回。

        清理 / 重置 S4 后，``04_script`` 与 ``bible_snapshots/ep_K.json`` 会被删掉，
        但若 ``story_bible.json`` 里还留着这一话的详摘、本话新建角色与伏笔、
        以及「本话勾选回收」的旧伏笔状态，后续话次就会读到一段并不存在的历史。
        本方法按「这就是第 K 话写入的那部分」做最小回滚：

        * ``episodes_index``：移除 ``episode_no`` 的本话详摘；
        * ``snapshots_ep_nos``：移除 ``episode_no``；
        * ``arc_summaries``：移除 ``ep_range[1] == episode_no``（本话收尾的篇章归档）；
        * ``plot_threads``：移除此话新埋的伏笔，并把这话勾选回收的旧伏笔还原为 ``open``；
        * ``characters``：移除此话新登场角色；已有角色若最后一次出镜就是本话，
          优先从上一话快照恢复档案，无快照时至少把 ``last_seen_ep`` 退回本话之前。

        没有 ``story_bible.json`` 时直接返回 ``False``，绝不凭空创建空文件。
        """
        if not self.story_bible_path.is_file():
            return False

        live = self.bible
        changed = False

        kept_digests = [d for d in live.episodes_index if d.episode_no != episode_no]
        if len(kept_digests) != len(live.episodes_index):
            live.episodes_index = kept_digests
            changed = True

        kept_snapshots = [n for n in live.snapshots_ep_nos if n != episode_no]
        if len(kept_snapshots) != len(live.snapshots_ep_nos):
            live.snapshots_ep_nos = kept_snapshots
            changed = True

        kept_arcs = [a for a in live.arc_summaries if a.ep_range[1] != episode_no]
        if len(kept_arcs) != len(live.arc_summaries):
            live.arc_summaries = kept_arcs
            changed = True

        kept_threads: list[PlotThread] = []
        for thread in live.plot_threads:
            if thread.introduced_ep == episode_no:
                changed = True
                continue
            if (
                thread.introduced_ep < episode_no
                and thread.status == "resolved"
                and thread.resolved_ep == episode_no
            ):
                kept_threads.append(_thread_before_episode(thread, episode_no))
                changed = True
                continue
            kept_threads.append(thread)
        live.plot_threads = kept_threads

        previous = self.load_snapshot(episode_no - 1) if episode_no > 1 else None
        previous_chars = {
            character.name: character for character in (previous.characters if previous else [])
        }
        kept_chars: list[CharacterProfile] = []
        for character in live.characters:
            if character.first_seen_ep == episode_no and character.last_seen_ep <= episode_no:
                changed = True
                continue
            if character.last_seen_ep == episode_no:
                restored = character.model_copy(deep=True)
                source = previous_chars.get(character.name)
                if source is not None:
                    restored.aliases = list(source.aliases)
                    restored.visual_traits = source.visual_traits
                    restored.current_status = source.current_status
                    restored.last_seen_ep = source.last_seen_ep
                    restored.gender = source.gender
                elif character.first_seen_ep < episode_no:
                    restored.last_seen_ep = max(character.first_seen_ep, episode_no - 1)
                kept_chars.append(restored)
                changed = True
                continue
            kept_chars.append(character)
        live.characters = kept_chars

        if not changed:
            return False
        self.save_bible(live)
        return True

    # ------------------------------------------------------------------
    # Stage 4 上下文组装
    # ------------------------------------------------------------------
    def build_stage4_context(
        self,
        episode_no: int,
        *,
        vision_keywords: Sequence[str] = (),
    ) -> Stage4Context:
        """组装 Stage 4 撰稿所需的紧凑上下文（Token 预算恒定）。"""
        base, source = self.resolve_base_bible(episode_no)
        window = max(self.recent_digest_window, 0)
        recent = list(base.episodes_index[-window:]) if window else []
        excluded = {digest.episode_no for digest in recent} | {episode_no}
        open_threads = [thread for thread in base.plot_threads if thread.status == "open"]
        recalled = self._recall_digests(base, vision_keywords, exclude=excluded, limit=self.recall_limit)
        return Stage4Context(
            episode_no=episode_no,
            base_source=source,
            characters=list(base.characters),
            arc_summaries=list(base.arc_summaries),
            recent_digests=recent,
            open_threads=open_threads,
            recalled_digests=recalled,
        )

    def _recall_digests(
        self,
        base: StoryBibleV2,
        keywords: Sequence[str],
        *,
        exclude: set[int],
        limit: int,
    ) -> list[EpisodeDigest]:
        """按当前话视觉关键词召回远期历史详摘（至多 ``limit`` 条）。"""
        normalized = [keyword.strip().lower() for keyword in keywords if keyword and keyword.strip()]
        if not normalized or limit <= 0:
            return []
        scored: list[tuple[int, int, EpisodeDigest]] = []
        for digest in base.episodes_index:
            if digest.episode_no in exclude:
                continue
            blob = " ".join(
                [digest.one_line_hook, digest.summary, *digest.keywords, *digest.characters_present]
            ).lower()
            score = sum(1 for keyword in normalized if keyword in blob)
            if score > 0:
                scored.append((score, digest.episode_no, digest))
        scored.sort(key=lambda item: (-item[0], -item[1]))
        return [digest for _score, _ep_no, digest in scored[:limit]]

    # ------------------------------------------------------------------
    # 产出合并与快照落盘
    # ------------------------------------------------------------------
    def apply_episode_result(
        self,
        script: NarrationScript,
        *,
        base: StoryBibleV2 | None = None,
        arc_summary: ArcSummary | None = None,
    ) -> StoryBibleV2:
        """合并第 K 话的撰稿产出，返回「截至第 K 话」的只读快照内容。

        快照由 ``ep_{K-1}`` 基线 + 本话产出推导，**绝不会**把第 K+1 话之后的设定倒灌进来。
        ``arc_summary`` 用于传入「已由百炼压缩好的篇章摘要」，避免本地确定性压缩占位。
        """
        episode_no = script.episode_digest.episode_no
        base_bible = base if base is not None else self.resolve_base_bible(episode_no)[0]

        as_of = base_bible.model_copy(deep=True)
        self._merge_characters(as_of, script.character_updates, episode_no)
        self._merge_threads(as_of, script.new_plot_threads, script.resolved_thread_ids, episode_no)
        self._merge_digest(as_of, script.episode_digest)

        arc = arc_summary if arc_summary is not None else self._build_arc_summary(as_of, episode_no)
        if arc is not None:
            self._append_arc(as_of, arc)

        self.save_snapshot(episode_no, as_of)

        live = self.bible
        self._merge_characters(live, script.character_updates, episode_no)
        self._merge_threads(live, script.new_plot_threads, script.resolved_thread_ids, episode_no)
        self._merge_digest(live, script.episode_digest)
        if arc is not None:
            self._append_arc(live, arc)
        if episode_no not in live.snapshots_ep_nos:
            live.snapshots_ep_nos.append(episode_no)
            live.snapshots_ep_nos.sort()
        self.save_bible(live)
        return as_of

    def _merge_characters(
        self,
        bible: StoryBibleV2,
        updates: Sequence[CharacterProfile],
        episode_no: int,
    ) -> None:
        index = {character.name: character for character in bible.characters}

        def _find(update: CharacterProfile) -> CharacterProfile | None:
            """按名字或别名找同一个人。

            模型可能把角色从描述性称呼改成正式名（“黑发橙眼少年” → “Bam”），
            只按名字匹配会把同一个人拆成两条档案，Layer 1 角色表就会出现重名。

            Patch v4.16：再加一条**同音异写**兜底——模型把「恩彗」写成
            「恩慧」时按名字匹配不上，会把同一个人拆成两条档案；这里用
            :func:`core.character_unify.are_homophone_name_variants` 识别，
            归并行为与原有 aliases 合并完全一致（不改变既有归并语义）。

            Patch v4.56：别名/同音候选若与更新条目**性别互斥**则跳过（男/女
            硬互斥，unknown 不参与），允许另建同性别的新角色，杜绝跨性别串档；
            别名交集只认真专名，共享泛称别名不再构成合并依据。
            """
            existing = index.get(update.name)
            if existing is not None:
                return existing
            new_aliases = {alias for alias in update.aliases if alias}
            for character in bible.characters:
                if _gender_conflicts(character.gender, update.gender):
                    continue
                if update.name and update.name in character.aliases:
                    return character
                if character.name and character.name in new_aliases:
                    return character
                shared = new_aliases & {alias for alias in character.aliases if alias}
                if any(
                    not is_generic_alias_candidate(alias, owner_name=character.name)
                    and not is_generic_alias_candidate(alias, owner_name=update.name)
                    for alias in shared
                ):
                    return character
            # Patch v4.16：同音异写兜底（仅同音簇内的单字差异才算）。
            for character in bible.characters:
                if _gender_conflicts(character.gender, update.gender):
                    continue
                if are_homophone_name_variants(update.name, character.name):
                    return character
                for alias in character.aliases:
                    if are_homophone_name_variants(update.name, alias):
                        return character
            return None

        for update in updates:
            existing = _find(update)
            if existing is None:
                profile = update.model_copy(deep=True)
                # Patch v4.56：新角色建档时同样过滤泛称/职业头衔脏别名，
                # 并剥离伪装/乔装分句，避免临时态污染首张固有外貌档案。
                profile.aliases = _clean_aliases(profile.aliases, owner_name=profile.name)
                profile.visual_traits = _strip_disguise_clauses(profile.visual_traits)
                if profile.first_seen_ep <= 0:
                    profile.first_seen_ep = episode_no
                profile.last_seen_ep = episode_no
                bible.characters.append(profile)
                index[profile.name] = profile
                continue
            conflict = _gender_conflicts(existing.gender, update.gender)
            if conflict:
                # 主名相同却性别互斥：保留档案原性别与固有外貌，仅记录告警，
                # current_status 等动态信息照常更新。
                logger.warning(
                    "角色性别冲突，拒绝覆写 gender/visual_traits：%s existing=%s incoming=%s",
                    existing.name,
                    existing.gender,
                    update.gender,
                )
            elif existing.gender == "unknown" and update.gender in ("male", "female"):
                # 旧档案性别未知而新条目明确 → 安全补全。
                existing.gender = update.gender
            aliases = [*existing.aliases, *update.aliases]
            if update.name and update.name != existing.name:
                aliases.append(update.name)
            existing.aliases = _clean_aliases(aliases, owner_name=existing.name)
            if conflict:
                # 冲突时固有外貌一律不接受覆盖。
                pass
            elif update.visual_traits:
                existing.visual_traits = _merge_visual_traits(
                    existing.visual_traits, update.visual_traits
                )
            if update.current_status:
                existing.current_status = update.current_status
            if update.first_seen_ep > 0:
                existing.first_seen_ep = min(existing.first_seen_ep, update.first_seen_ep)
            existing.last_seen_ep = episode_no

    def _merge_threads(
        self,
        bible: StoryBibleV2,
        new_threads: Sequence[PlotThread],
        resolved_ids: Sequence[str],
        episode_no: int,
    ) -> None:
        index = {thread.thread_id: thread for thread in bible.plot_threads}
        for thread in new_threads:
            existing = index.get(thread.thread_id)
            if existing is None:
                item = thread.model_copy(deep=True)
                if item.introduced_ep <= 0:
                    item.introduced_ep = episode_no
                bible.plot_threads.append(item)
                index[item.thread_id] = item
                continue
            if thread.title:
                existing.title = thread.title
            if thread.description:
                existing.description = thread.description
            if thread.status == "resolved":
                existing.status = "resolved"
                existing.resolved_ep = thread.resolved_ep or episode_no
        for thread_id in resolved_ids:
            thread = index.get(thread_id)
            if thread is None:
                thread = PlotThread(
                    thread_id=thread_id,
                    title=thread_id,
                    description="",
                    introduced_ep=episode_no,
                    status="resolved",
                    resolved_ep=episode_no,
                )
                bible.plot_threads.append(thread)
                index[thread_id] = thread
                continue
            thread.status = "resolved"
            thread.resolved_ep = thread.resolved_ep or episode_no

    def _merge_digest(self, bible: StoryBibleV2, digest: EpisodeDigest) -> None:
        bible.episodes_index = [
            item for item in bible.episodes_index if item.episode_no != digest.episode_no
        ]
        bible.episodes_index.append(digest.model_copy(deep=True))
        bible.episodes_index.sort(key=lambda item: item.episode_no)

    # ------------------------------------------------------------------
    # Layer 2：每 N 话篇章归档
    # ------------------------------------------------------------------
    def maybe_archive_arc(self, episode_no: int) -> ArcSummary | None:
        """每满 N 话（默认 10）归档一条篇章摘要；同区间已归档则不重复写入。"""
        arc = self._build_arc_summary(self.bible, episode_no)
        if arc is None:
            return None
        if any(tuple(item.ep_range) == tuple(arc.ep_range) for item in self.bible.arc_summaries):
            return None
        self._append_arc(self.bible, arc)
        self.save_bible(self.bible)
        return arc

    def build_arc_raw_text(
        self,
        episode_no: int,
        *,
        extra_digest: EpisodeDigest | None = None,
    ) -> str | None:
        """构造待归档的篇章原文（未压缩）。

        非归档话次（未满 N 话）或窗口内没有任何详摘时返回 ``None``。
        ``extra_digest`` 用于把「本话刚产出、尚未写进 live 记忆体」的详摘并入窗口。
        """
        if self.arc_summary_interval <= 0 or episode_no % self.arc_summary_interval != 0:
            return None
        start = episode_no - self.arc_summary_interval + 1
        window = [item for item in self.bible.episodes_index if start <= item.episode_no <= episode_no]
        if extra_digest is not None and extra_digest.episode_no == episode_no:
            window = [item for item in window if item.episode_no != extra_digest.episode_no]
            window.append(extra_digest)
            window.sort(key=lambda item: item.episode_no)
        if not window:
            return None
        return "\n".join(
            f"第{item.episode_no}话：{item.one_line_hook}｜{item.summary}" for item in window
        )

    def _build_arc_summary(self, bible: StoryBibleV2, episode_no: int) -> ArcSummary | None:
        """构造归档摘要对象（不落盘）。"""
        if self.arc_summary_interval <= 0 or episode_no % self.arc_summary_interval != 0:
            return None
        start = episode_no - self.arc_summary_interval + 1
        window = [item for item in bible.episodes_index if start <= item.episode_no <= episode_no]
        if not window:
            return None
        raw = "\n".join(
            f"第{item.episode_no}话：{item.one_line_hook}｜{item.summary}" for item in window
        )
        return ArcSummary(
            arc_name=f"第{start}-{episode_no}话篇章",
            ep_range=(start, episode_no),
            summary=self._compress(raw),
        )

    def _compress(self, raw: str) -> str:
        """压缩待归档原文：优先使用注入的百炼压缩器，否则本地确定性压缩。"""
        if self.arc_summary_compressor is not None:
            return self.arc_summary_compressor(raw)
        collapsed = " ".join(line.strip() for line in raw.splitlines() if line.strip())
        return _clip(collapsed, self.max_summary_chars)

    def _append_arc(self, bible: StoryBibleV2, arc: ArcSummary) -> bool:
        """追加篇章摘要；区间重复时跳过。"""
        if any(tuple(item.ep_range) == tuple(arc.ep_range) for item in bible.arc_summaries):
            return False
        bible.arc_summaries.append(arc)
        return True
