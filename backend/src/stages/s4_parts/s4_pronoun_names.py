"""Patch v4.78：Stage 4 定稿后的「人称点名」收口。

`core/pronoun_guard` 只负责判断与替换；这里负责**去哪儿找候选人物**：

* 旁白句（`beat.narration_text`）：先看本 beat 挂的分镜里有哪些人
  （`characters` 人工标记 + 对白说话人），再看本 beat 的 `speaker_role`；
  句子里已经点过名的角色优先——这是最可靠的消歧依据。
* 标题 / 简介 / 总结（`hook_title`、`episode_digest.summary`、`one_line_hook`）：
  用本话 `characters_present` 加上剧本里实际开口的角色。

候选分两层（Patch v4.78 实测收窄）：

* **可替换**：登记过角色的真名（`character_updates` / 角色档案里有性别就是证据）；
* **只挡不换**：`characters` 里的描写型称呼（金发短发男子 / 警察）。它算在场的人，
  会让「白昌宇 + 金发短发男子」的同性场景变成歧义并告警，但**永远不会**被写进
  正文——初版拿它去替换「按住他」，产出了「按住警察」这种更糟的句子。

一处改不动就留一条告警，绝不猜：写进 `04_script/pronoun_report.json`，
S4 结束时在日志里打印条数。人工在审核台按告警逐句改即可。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from core.pronoun_guard import PronounReport, sanitize_text
from stages.s4_parts.s4_memory_sync import (
    _is_generic_speaker_name,
    is_anonymous_speaker_role,
)

#: 这些「说话人」不是角色，不能拿来当消歧候选。
_GENERIC_SPEAKERS = frozenset(
    {"", "narrator", "旁白", "未知角色", "未知", "未知男性", "未知女性", "众人"}
)


def _name_of(item: Any) -> str:
    """取名字：dict / pydantic 模型取 ``name``，纯字符串直接用。"""
    if isinstance(item, Mapping):
        return str(item.get("name") or "").strip()
    name = getattr(item, "name", None)
    if name:
        return str(name).strip()
    return str(item or "").strip()


def _gender_of(item: Any) -> str:
    if isinstance(item, Mapping):
        raw = item.get("gender")
    else:
        raw = getattr(item, "gender", "")
    value = str(raw or "").strip().lower()
    return value if value in {"male", "female"} else ""


def build_gender_map(profiles: Iterable[Any]) -> dict[str, str]:
    """``名字 → male/female``；重复名字以先出现的为准。"""
    genders: dict[str, str] = {}
    for item in profiles or ():
        name = _name_of(item)
        gender = _gender_of(item)
        if name and gender and name not in genders:
            genders[name] = gender
    return genders


def _is_real_name(name: str) -> bool:
    """只有「真名」才配当消歧候选：泛称（警察 / 众人 / 那名男子）一律不算。"""
    text = str(name or "").strip()
    if not text or text in _GENERIC_SPEAKERS:
        return False
    if _is_generic_speaker_name(text) or is_anonymous_speaker_role(text):
        return False
    return True


def _is_occupant(name: str) -> bool:
    """在场但不该被写进正文的「人」：描写型称呼 / 泛称都算。

    它们和真名一样参与「是不是有两个人在场」的歧义判定，只是永远不被替换出来。
    空值与 `narrator` / `旁白` / `未知角色` 这类纯占位不算在场的人。
    """
    text = str(name or "").strip()
    return bool(text) and text not in _GENERIC_SPEAKERS


def _panel_people(vision: Any) -> dict[str, list[str]]:
    """``panel_id → 本格**人工标记**的出镜人物``（真名与描写型称呼都收）。

    Patch v4.78 收窄：这里**只认人工标记的 `characters`**。识图模型给的
    ``speaker_guess`` 是猜测，实测大量是「警察」「未知短发制服男子」这类泛称，
    拿它去替换「按住他」会得到「按住警察」这种更糟的句子。
    """
    people: dict[str, list[str]] = {}
    for panel in getattr(vision, "panels", None) or ():
        panel_id = str(getattr(panel, "panel_id", "") or "")
        if not panel_id:
            continue
        names = [
            str(name).strip()
            for name in (getattr(panel, "characters", ()) or ())
            if _is_occupant(str(name))
        ]
        people[panel_id] = list(dict.fromkeys(names))
    return people


def _beat_candidates(
    beat: Any, people: Mapping[str, list[str]], known: Sequence[str]
) -> list[str]:
    candidates: list[str] = []
    for panel_id in getattr(beat, "target_panel_ids", ()) or ():
        for name in people.get(str(panel_id), ()):
            if name not in candidates:
                candidates.append(name)
    role = str(getattr(beat, "speaker_role", "") or "").strip()
    if _is_occupant(role) and role not in candidates:
        candidates.append(role)
    # 说话人可能是「李泰琳(内心独白)」这类带后缀的写法，回落到已知角色名匹配。
    if role and role not in _GENERIC_SPEAKERS:
        for name in known:
            if name and name in role and name not in candidates:
                candidates.append(name)
    return candidates


def _issue(field: str, before: str, after: str, report: PronounReport) -> dict[str, Any]:
    return {
        "field": field,
        "before": before,
        "after": after,
        "replaced": [{"pronoun": token, "name": name} for token, name in report.replaced],
        "unresolved": list(report.unresolved),
    }


def sanitize_script_pronouns(
    script: Any,
    *,
    vision: Any = None,
    profiles: Iterable[Any] = (),
) -> list[dict[str, Any]]:
    """就地清理旁白 / 标题 / 简介里的裸代词，返回告警明细（空列表 = 全清了）。"""
    people = _panel_people(vision)
    genders: dict[str, str] = build_gender_map(profiles)
    # 剧本里出现过的角色也要能参与消歧（character_updates 里有性别）。
    genders.update(
        {
            name: gender
            for name, gender in build_gender_map(
                getattr(script, "character_updates", ()) or ()
            ).items()
            if name not in genders
        }
    )
    # 只有登记过角色的名字才进候选池（性别表本身就是"档案里有这个人"的证据）。
    known = [name for name in genders if _is_real_name(name)]

    issues: list[dict[str, Any]] = []
    for beat in getattr(script, "beats", ()) or ():
        text = str(getattr(beat, "narration_text", "") or "")
        if not text:
            continue
        # 句子里已经点名的角色一律先进候选池。
        sentence_names = [name for name in known if name in text]
        candidates = list(dict.fromkeys([*sentence_names, *_beat_candidates(beat, people, known)]))
        new_text, report = sanitize_text(
            text,
            candidates=candidates,
            genders=genders,
            field_name=f"beat:{getattr(beat, 'beat_id', '')}",
            replaceable=_is_real_name,
        )
        if not report.changed and not report.unresolved:
            continue
        if report.changed:
            beat.narration_text = new_text
        issues.append(
            _issue(f"beat:{getattr(beat, 'beat_id', '')}", text, new_text, report)
        )

    digest = getattr(script, "episode_digest", None)
    present: list[str] = []
    for name in getattr(digest, "characters_present", ()) or ():
        text = str(name).strip()
        # 描写型称呼也进池：它们只挡不换（见 `replaceable=_is_real_name`）。
        if _is_occupant(text) and text not in present:
            present.append(text)
    for beat in getattr(script, "beats", ()) or ():
        role = str(getattr(beat, "speaker_role", "") or "").strip()
        if _is_occupant(role) and role not in present:
            present.append(role)
    headline_candidates = list(dict.fromkeys([*present, *known]))

    for attr in ("hook_title",):
        text = str(getattr(script, attr, "") or "")
        if not text:
            continue
        new_text, report = sanitize_text(
            text,
            candidates=headline_candidates,
            genders=genders,
            field_name=attr,
            replaceable=_is_real_name,
        )
        if report.changed:
            setattr(script, attr, new_text)
        if report.changed or report.unresolved:
            issues.append(_issue(attr, text, new_text, report))

    if digest is not None:
        for attr in ("summary", "one_line_hook"):
            text = str(getattr(digest, attr, "") or "")
            if not text:
                continue
            new_text, report = sanitize_text(
                text,
                candidates=headline_candidates,
                genders=genders,
                field_name=f"episode_digest.{attr}",
                replaceable=_is_real_name,
            )
            if report.changed:
                setattr(digest, attr, new_text)
            if report.changed or report.unresolved:
                issues.append(
                    _issue(f"episode_digest.{attr}", text, new_text, report)
                )
    return issues
