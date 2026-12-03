"""单话记忆落库前的确定性体检（Patch v4.56）。

本模块**零 LLM、零网络、纯函数**，在 Stage 4 定稿写入 StoryBible 前后均可调用，
用于拦截四类「跨话角色串台」问题：

1. ``gender_conflict``（error）：角色更新与基线性别互斥、同一话同具名说话人
   出现矛盾性别、性别与外貌显式异性词冲突；
2. ``generic_alias_pollution``（warning）：职业头衔/泛称/乔装词混进 aliases；
3. ``visual_trait_drift``（warning）：乔装描述污染固有外貌、发色/瞳色锚点漂移；
4. ``speaker_digest_alignment``（warning）：具名说话人漏登记 / 幽灵角色；
5. ``digest_coverage_and_timeline_check``（warning）：高频说话人摘要漏提、
   闪回格缺少回忆锚点。

体检只报告不修改；``auto_fixed`` 预留给上层 reconcile 标记已自动纠正的条目。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from pydantic import BaseModel, Field

from core.character_unify import DISGUISE_MARKERS, is_generic_alias_candidate
from core.schemas import NarrationScript, StoryBibleV2, VisionWindowOutput

#: 性别与外貌显式异性词冲突表。
_GENDER_VISUAL_CONFLICTS: dict[str, tuple[str, ...]] = {
    "male": ("少女", "女子", "长发女", "女主", "女孩"),
    "female": ("男子", "少年", "男主", "男孩", "胡须"),
}

#: 固有色锚点：新外貌换了另一种发色/瞳色即视为漂移。
_HAIR_COLORS: tuple[str, ...] = (
    "黑发", "棕发", "银发", "白发", "金发", "红发", "紫发", "蓝发",
)
_EYE_COLORS: tuple[str, ...] = (
    "橙眼", "蓝眼", "绿眼", "紫眼", "灰眼", "金眼", "红眼", "异瞳",
)

#: 闪回摘要锚点词：summary 出现任一个即视为已交代回忆线。
_FLASHBACK_ANCHORS: tuple[str, ...] = (
    "回忆", "闪回", "过去", "当年", "年幼", "少年", "幼年", "年轻时",
)


class MemoryAuditIssue(BaseModel):
    """单条体检发现。"""

    code: str
    severity: str  # Literal 在调用侧约束，这里保留宽松字符串便于序列化。
    message: str
    target: str = ""
    suggestion: str = ""
    auto_fixed: bool = False


class MemoryAuditReport(BaseModel):
    """单话记忆体检报告（落盘 ``04_script/memory_audit.json``）。"""

    episode_no: int
    passed: bool
    error_count: int = 0
    warning_count: int = 0
    issues: list[MemoryAuditIssue] = Field(default_factory=list)


def _gender_conflicts(existing: str, incoming: str) -> bool:
    return (
        existing in ("male", "female")
        and incoming in ("male", "female")
        and existing != incoming
    )


def _is_named_speaker(role: str) -> bool:
    """具名说话人：非空、非通用槽位、非泛称/职业头衔。"""
    text = (role or "").strip()
    if not text:
        return False
    return not is_generic_alias_candidate(text)


def _base_character(base_bible: StoryBibleV2 | None, name: str) -> Any:
    if base_bible is None or not name:
        return None
    for character in base_bible.characters:
        if character.name == name or name in character.aliases:
            return character
    return None


def _vision_text_pool(vision: VisionWindowOutput | None) -> str:
    if vision is None:
        return ""
    parts: list[str] = []
    for panel in vision.panels:
        parts.append(panel.scene_summary or "")
        for dialogue in panel.dialogues:
            parts.append(dialogue.speaker_guess or "")
            parts.append(dialogue.text or "")
    return "\n".join(parts)


def audit_episode_memory(
    script: NarrationScript,
    *,
    base_bible: StoryBibleV2 | None = None,
    vision: VisionWindowOutput | None = None,
) -> MemoryAuditReport:
    """对定稿剧本与本话记忆更新做 5 项确定性体检（纯函数、零 LLM）。"""
    issues: list[MemoryAuditIssue] = []
    digest = script.episode_digest
    episode_no = digest.episode_no

    # ---- 检查 1：gender_conflict（error） --------------------------------
    # 1a. character_updates 与基线同/别名角色性别互斥。
    for update in script.character_updates:
        base_character = _base_character(base_bible, update.name)
        if base_character is not None and _gender_conflicts(
            base_character.gender, update.gender
        ):
            issues.append(
                MemoryAuditIssue(
                    code="gender_conflict",
                    severity="error",
                    target=update.name,
                    message=(
                        f"角色「{update.name}」本话性别 {update.gender} 与记忆基线 "
                        f"{base_character.gender} 互斥，拒绝跨性别合并。"
                    ),
                    suggestion="核对 speaker_gender 与角色建档性别，未知时填 unknown。",
                )
            )
        # 1c. 性别与外貌显式异性词冲突。
        for word in _GENDER_VISUAL_CONFLICTS.get(update.gender, ()):
            if word in (update.visual_traits or ""):
                issues.append(
                    MemoryAuditIssue(
                        code="gender_conflict",
                        severity="error",
                        target=update.name,
                        message=(
                            f"角色「{update.name}」性别为 {update.gender}，"
                            f"但 visual_traits 含异性词「{word}」。"
                        ),
                        suggestion="修正性别或移除矛盾外貌描述。",
                    )
                )
        # 1c-补. 与基线固有色锚点冲突也在这里收敛为 error 级性别/身份串档信号？
        # 不——色锚漂移归检查 3（warning），此处只管性别。

    # 1b. 同一话同一具名 speaker_role 出现矛盾 speaker_gender。
    role_genders: dict[str, set[str]] = {}
    for beat in script.beats:
        role = (beat.speaker_role or "").strip()
        if not _is_named_speaker(role):
            continue
        gender = (beat.speaker_gender or "unknown").lower()
        if gender in ("male", "female"):
            role_genders.setdefault(role, set()).add(gender)
    for role, genders in role_genders.items():
        if len(genders) > 1:
            issues.append(
                MemoryAuditIssue(
                    code="gender_conflict",
                    severity="error",
                    target=role,
                    message=(
                        f"具名说话人「{role}」在本话分句中同时出现 "
                        f"{'/'.join(sorted(genders))} 两种性别。"
                    ),
                    suggestion="统一该角色全部 beat 的 speaker_gender。",
                )
            )

    # ---- 检查 2：generic_alias_pollution（warning） ----------------------
    for update in script.character_updates:
        for alias in update.aliases:
            if is_generic_alias_candidate(alias, owner_name=update.name):
                issues.append(
                    MemoryAuditIssue(
                        code="generic_alias_pollution",
                        severity="warning",
                        target=update.name,
                        message=(
                            f"角色「{update.name}」的别名「{alias}」是职业头衔/泛称/"
                            "临时伪装，不得收进 aliases。"
                        ),
                        suggestion="只保留专有别名/小名/绰号，泛称写入 current_status。",
                    )
                )

    # ---- 检查 3：visual_trait_drift（warning） ---------------------------
    for update in script.character_updates:
        traits = update.visual_traits or ""
        if any(marker in traits for marker in DISGUISE_MARKERS):
            issues.append(
                MemoryAuditIssue(
                    code="visual_trait_drift",
                    severity="warning",
                    target=update.name,
                    message=(
                        f"角色「{update.name}」的 visual_traits 含伪装/乔装描述"
                        f"「{traits}」，临时态不得覆盖固有外貌。"
                    ),
                    suggestion="把伪装/乔装写进 current_status，visual_traits 只留固有锚点。",
                )
            )
        base_character = _base_character(base_bible, update.name)
        if base_character is not None and base_character.visual_traits and traits:
            base_traits = base_character.visual_traits
            for palette in (_HAIR_COLORS, _EYE_COLORS):
                base_hits = [word for word in palette if word in base_traits]
                new_hits = [word for word in palette if word in traits]
                if base_hits and new_hits and not set(new_hits) >= set(base_hits):
                    issues.append(
                        MemoryAuditIssue(
                            code="visual_trait_drift",
                            severity="warning",
                            target=update.name,
                            message=(
                                f"角色「{update.name}」固有色锚点 {base_hits} "
                                f"漂移为 {new_hits}，疑似跨角色外貌串档。"
                            ),
                            suggestion="保留基线固有色，新增特征应以增量方式追加。",
                        )
                    )
                    break

    # ---- 检查 4：speaker_digest_alignment（warning） ---------------------
    named_roles = [
        (beat.speaker_role or "").strip()
        for beat in script.beats
        if _is_named_speaker((beat.speaker_role or "").strip())
    ]
    present = set(digest.characters_present)
    for role in dict.fromkeys(named_roles):  # 保序去重
        if role not in present:
            issues.append(
                MemoryAuditIssue(
                    code="speaker_digest_alignment",
                    severity="warning",
                    target=role,
                    message=(
                        f"具名说话人「{role}」出现在分句中，但未登记进 "
                        "episode_digest.characters_present。"
                    ),
                    suggestion="把该角色补进 characters_present（泛称龙套除外）。",
                )
            )

    # 反向幽灵：登记了却在剧本、摘要、vision 全文里都找不到。
    beat_text_pool = "\n".join(
        [*(beat.speaker_role or "" for beat in script.beats),
         *(beat.narration_text or "" for beat in script.beats)]
    )
    digest_text = f"{digest.summary}\n{digest.one_line_hook}"
    vision_pool = _vision_text_pool(vision)
    for name in digest.characters_present:
        character = _base_character(base_bible, name)
        aliases = list(character.aliases) if character is not None else []
        needles = [name, *aliases]
        appeared = any(
            needle and (needle in beat_text_pool or needle in digest_text or needle in vision_pool)
            for needle in needles
        )
        if not appeared:
            issues.append(
                MemoryAuditIssue(
                    code="speaker_digest_alignment",
                    severity="warning",
                    target=name,
                    message=(
                        f"角色「{name}」登记在 characters_present，但本话分句、摘要与"
                        "视觉信息中均未出现，疑似幽灵角色。"
                    ),
                    suggestion="确认是否真的出场；未出场应从 characters_present 移除。",
                )
            )

    # ---- 检查 5：digest_coverage_and_timeline_check（warning） ------------
    role_counts = Counter(named_roles)
    summary = digest.summary or ""
    for role, count in role_counts.items():
        if count >= 2 and role not in summary:
            issues.append(
                MemoryAuditIssue(
                    code="digest_coverage_and_timeline_check",
                    severity="warning",
                    target=role,
                    message=(
                        f"具名说话人「{role}」本话开口 {count} 句，"
                        "但 episode_digest.summary 只字未提。"
                    ),
                    suggestion="在摘要中补一句该角色的关键行动或台词。",
                )
            )
    if vision is not None and any(
        getattr(panel, "timeline_type", "present") == "flashback"
        for panel in vision.panels
    ):
        if not any(anchor in summary for anchor in _FLASHBACK_ANCHORS):
            issues.append(
                MemoryAuditIssue(
                    code="digest_coverage_and_timeline_check",
                    severity="warning",
                    target="episode_digest.summary",
                    message="vision 含闪回/回忆格，但摘要没有任何回忆线锚点词。",
                    suggestion="在摘要点明「回忆中/多年前」并区分角色的年轻时代。",
                )
            )

    error_count = sum(1 for item in issues if item.severity == "error")
    warning_count = sum(1 for item in issues if item.severity == "warning")
    return MemoryAuditReport(
        episode_no=episode_no,
        passed=error_count == 0,
        error_count=error_count,
        warning_count=warning_count,
        issues=issues,
    )
