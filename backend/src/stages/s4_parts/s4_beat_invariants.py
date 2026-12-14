"""Patch v4.82：剧本 Beat 的结构不变量。

## 要保证什么

一条 Beat 应当对应**一个画面单元 + 一句话**。本模块用三条不变量守住它：

* **INV-1 画面增量**：一条 Beat 至少要带来一个前一拍未覆盖的画面。
  （合法例外：同一格里角色连说几句台词——那是漫画的常态。）
* **INV-2 叙述必须承载画面增量**：只承载引导词的旁白 Beat（「X 说道：」）
  **不得作为独立 Beat 存在**——它要么并入前一条叙述，要么并入紧随其后的台词。
  不并的后果是「硬切分」（一句话被切成两半）与「一格多句」（同一格被两条旁白占用）。
* **INV-3 旁白不得转述其后台词**：由 ``s4_memory_sync`` 的两条剧透清理链负责
  （本模块不重复实现），这里只负责让「旁白 → 台词」的结构重新成立，
  好让那两条清理链重新看得见彼此。

## 设计口径：判据只用结构特征

本模块的识别与归并**不使用任何内容语义**——没有人名、没有句子模板、没有题材特征、
也没有「哪一部作品 / 哪一话」这种上下文。判据只有四类结构特征：

1. **角色类型**（``speaker_role``）；
2. **正文形态**（以「：」收尾、正文内无句号）；
3. **画面关系**（``target_panel_ids`` 的集合关系）；
4. **长度阈值**（只在归并**之后**做上限检查，不参与识别）。

主语去重也走**角色档案表**（角色名 + 别名），而不是正则匹配句子——
这样「他说」这类指代不会被误伤，换任何题材同一套规则同样成立。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "MERGED_MAX_CHARS",
    "PANEL_REUSE_WARN",
    "check_beat_invariants",
    "merge_lead_into_previous_narration",
]

#: 归并后正文的长度上限（字）。超过就不归并——宁可留一次断句，也不造超长解说句。
MERGED_MAX_CHARS = 60

#: 同一格被多少条 Beat 引用算异常（只告警，不自动改）。同格连续台词不计。
PANEL_REUSE_WARN = 4

#: 旁白角色（``speaker_role`` 取这些值时算旁白）。
_NARRATOR_ROLES = {"", "narrator", "旁白", "解说", "narrator_male", "narrator_female"}

#: 中文双引号（角色原话的标记）。
_QUOTE_CHARS = ("“", "”")

#: 句末标点（拼接前从上一句尾部去掉）。
#: 含「：」——上一条若以冒号收尾，说明它本身是条引导句，合并时那个冒号要一起去掉，
#: 否则会出现「他缓缓开口：，他顿了顿：」这种双冒号。
_TAIL_PUNCT = "。！？；;…：:"

def _text(beat: Mapping[str, Any]) -> str:
    return str(beat.get("narration_text") or "").strip()


def _role(beat: Mapping[str, Any]) -> str:
    return str(beat.get("speaker_role") or "").strip().lower()


def _is_narrator(beat: Mapping[str, Any]) -> bool:
    return _role(beat) in _NARRATOR_ROLES


def _is_character_dialogue(beat: Mapping[str, Any]) -> bool:
    """是不是「角色当场开口说的台词」。

    与 :func:`stages.s4_parts.s4_memory_sync._is_character_dialogue_beat` 同口径：
    说话人不是旁白，且正文带中文双引号。两条都要，缺一条就当「不是台词」。
    """
    if not beat:
        return False
    if _is_narrator(beat):
        return False
    text = _text(beat)
    return any(char in text for char in _QUOTE_CHARS)


def _panels(beat: Mapping[str, Any]) -> list[str]:
    raw = beat.get("target_panel_ids") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(item) for item in raw if str(item or "").strip()]


def _panel_set(beat: Mapping[str, Any]) -> set[str]:
    return set(_panels(beat))


def _known_names(characters: Iterable[Any] | None) -> list[str]:
    """作品角色名 + 别名（长的在前，便于最长匹配）。"""
    names: set[str] = set()
    for profile in characters or ():
        name = str(getattr(profile, "name", "") or "").strip()
        if name:
            names.add(name)
        for alias in getattr(profile, "aliases", None) or ():
            alias = str(alias or "").strip()
            if alias:
                names.add(alias)
    return sorted(names, key=len, reverse=True)


def _mentions(text: str, names: Sequence[str]) -> bool:
    """正文里是否提到过这个人（按角色名 + 别名匹配）。"""
    return any(name and name in text for name in names)


def _mentions_same_character(
    prev_text: str, subject: str, characters: Iterable[Any] | None
) -> bool:
    """上一句是否已经提到「本句主语」所属的**同一个角色**。

    不能拿全作品角色名判定：否则「道振冷冷地看着对面」+「徐元笑着说道：」
    会因为上一句出现了另一个角色名「道振」而把本句主语「徐元」误删。
    只匹配 subject 所属 profile 的 name + aliases；找不到档案时退回 ``subject in prev_text``。
    """
    if not subject:
        return False
    for profile in characters or ():
        name = str(getattr(profile, "name", "") or "").strip()
        aliases = {
            str(alias or "").strip()
            for alias in (getattr(profile, "aliases", None) or ())
            if str(alias or "").strip()
        }
        if subject != name and subject not in aliases:
            continue
        same_character_names = sorted(
            {item for item in (name, *aliases) if item}, key=len, reverse=True
        )
        return _mentions(prev_text, same_character_names)
    return subject in prev_text


def _split_lead_subject(text: str, names: Sequence[str]) -> tuple[str, str]:
    """把引导句拆成「主语」与「剩余部分」。

    ``"金发少年对着听筒说道："`` → ``("金发少年", "对着听筒说道：")``；
    开头不是已知角色名（``"不远处，一个扎马尾的女生……"``）→ ``("", 原文)``。

    只认「以已知角色名开头」这一种形态：靠角色档案表判断，不做模糊匹配，
    免得把普通名词当成角色名。
    """
    body = text.rstrip()
    if body.endswith("："):
        body = body[:-1]
    for name in names:
        if body.startswith(name):
            return name, body[len(name) :] + "："
    return "", text


def _looks_like_lead(beat: Mapping[str, Any]) -> bool:
    """这条旁白是不是「引导句」形态。

    结构判据（不含内容语义）：正文以「：」收尾、正文内**没有句号**——
    即它是「一句……说：」，而不是多句拼接。
    """
    text = _text(beat)
    if not text or not text.endswith("："):
        return False
    return not any(mark in text for mark in ("。", "！", "？", "；"))


def _is_contentful_lead(beat: Mapping[str, Any]) -> bool:
    """这条引导句**自带画面描写**（内部有逗号），而不是纯开口引导。

    ``"金发少年继续用轻松的语调回应道："`` → 纯引导（正常的一问一答）；
    ``"白昌宇侧过头，眉头拧起来，开口问道："`` → 带了画面描写，
    按新铁律这句描写应该和前一句旁白写在同一条里。

    用「内部有没有逗号」当信号，而不是字数——它是纯结构特征。
    """
    text = _text(beat)
    if not _looks_like_lead(beat):
        return False
    body = text[:-1] if text.endswith("：") else text
    return any(mark in body for mark in ("，", ",", "、"))


def merge_lead_into_previous_narration(
    beats: Sequence[Mapping[str, Any]],
    *,
    characters: Iterable[Any] | None = None,
    max_chars: int = MERGED_MAX_CHARS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把「只有引导词」的旁白 Beat 并回前一条旁白（INV-2）。

    归并判据（四条全中才合并）：

    1. 前一条是旁白；
    2. 本条是旁白，且正文是「只有引导词」形态（以「：」收尾、正文内无句号）；
    3. 本条的**下一条是角色台词**（它确实是引出对白用的）；
    4. 两条属于**同一幕**（``scene_id`` 相同；都为空视为同幕）；
    5. 归并后正文不超过 ``max_chars``（默认 60）。

    归并动作：

    * 正文 = 上一条正文（去尾标点）+ 「，」+ 本条正文；若本条的主语
      （按角色档案表判断）所属的**同一角色**已经出现在上一条正文里，则省掉本条的主语；
    * 画面 = 两条的面板**并集**（同格时并集 = 原有画面，画面零变化）；
    * 上一条没有 ``sfx_cue`` 而本条有 → 保留本条的 ``sfx_cue``；
    * 上一条的 ``emotion`` 为空/``neutral`` 而本条有非空非 ``neutral`` 的
      ``emotion`` → 保留本条的 ``emotion``；
    * ``tts_text`` 置 ``None``（S4 不预填送音文本，合并后必须重出）；
    * ``pause_after_ms`` 取上一条的。

    返回 ``(新列表, 体检条目)``；体检条目记录「像引导句但没归并」的情况
    （长度超限 / 下一条不是台词 / 前面没有旁白），供写稿层与人工处理。

    不改写入参；原列表里的 dict 不会被就地修改。
    """
    items = [dict(beat) for beat in beats]
    names = _known_names(characters)
    issues: list[dict[str, Any]] = []
    merged: list[dict[str, Any]] = []
    index = 0
    while index < len(items):
        current = items[index]
        nxt = items[index + 1] if index + 1 < len(items) else None
        after = items[index + 2] if index + 2 < len(items) else None
        if (
            nxt is not None
            and after is not None
            and _is_narrator(current)
            and _is_narrator(nxt)
            and _looks_like_lead(nxt)
            and _is_character_dialogue(after)
            and str(current.get("scene_id") or "") == str(nxt.get("scene_id") or "")
        ):
            lead_text = _text(nxt)
            subject, tail = _split_lead_subject(lead_text, names)
            prev_text = _text(current)
            if subject and _mentions_same_character(prev_text, subject, characters):
                # 同一角色已经在上一句出现过 → 只留方式词，避免「…金发少年，金发少年说道：」
                merged_tail = tail
            else:
                merged_tail = lead_text
            joined = prev_text.rstrip(_TAIL_PUNCT + "，, ") + "，" + merged_tail
            if len(joined) <= max_chars:
                combined = dict(current)
                combined["narration_text"] = joined
                combined["tts_text"] = None
                if not str(current.get("sfx_cue") or "").strip() and str(
                    nxt.get("sfx_cue") or ""
                ).strip():
                    combined["sfx_cue"] = nxt.get("sfx_cue")
                current_emotion = str(current.get("emotion") or "").strip().lower()
                nxt_emotion = str(nxt.get("emotion") or "").strip()
                if (
                    current_emotion in {"", "neutral"}
                    and nxt_emotion
                    and nxt_emotion.lower() != "neutral"
                ):
                    combined["emotion"] = nxt_emotion
                panels = list(_panels(current))
                for panel_id in _panels(nxt):
                    if panel_id not in panels:
                        panels.append(panel_id)
                combined["target_panel_ids"] = panels
                merged.append(combined)
                index += 2
                continue
            issues.append(
                {
                    "kind": "lead_too_long",
                    "beat_id": str(current.get("beat_id") or ""),
                    "merged_chars": len(joined),
                    "max_chars": int(max_chars),
                }
            )
        elif (
            nxt is not None
            and _is_narrator(nxt)
            and _is_contentful_lead(nxt)
            and _is_character_dialogue(after)
        ):
            # 引导句自带画面描写，但它前面没有旁白可并（上一条是台词）——
            # 属于写稿层把画面描写写进了引导句，代码无处可并，只能报出来。
            issues.append(
                {
                    "kind": "contentful_lead_without_narrator",
                    "beat_id": str(nxt.get("beat_id") or ""),
                }
            )
        merged.append(current)
        index += 1
    for order, beat in enumerate(merged, start=1):
        beat["beat_id"] = f"b{order}"
    return merged, issues


def check_beat_invariants(
    beats: Sequence[Mapping[str, Any]],
    *,
    panel_reuse_warn: int = PANEL_REUSE_WARN,
) -> list[dict[str, Any]]:
    """体检（只报不改）：画面增量与一格多句。

    * ``narrator_panel_reuse``：一条**旁白**与前一条共用同一组画面，
      且它不是「只有引导词」形态——按 INV-1 它不成立；
    * ``panel_reuse_overflow``：同一格被引用超过 ``panel_reuse_warn`` 条。

    同格连续**台词**是合法例外（漫画里一人一句在同一格里连着念很常见），不计。
    """
    issues: list[dict[str, Any]] = []
    previous_panels: set[str] = set()
    for position, beat in enumerate(beats, start=1):
        panels = _panel_set(beat)
        if (
            position > 1
            and _is_narrator(beat)
            and panels
            and panels <= previous_panels
            and not _looks_like_lead(beat)
        ):
            issues.append(
                {
                    "kind": "narrator_panel_reuse",
                    "beat_id": str(beat.get("beat_id") or ""),
                    "panels": sorted(panels),
                }
            )
        previous_panels = panels

    counter: dict[str, int] = {}
    for beat in beats:
        for panel_id in _panels(beat):
            counter[panel_id] = counter.get(panel_id, 0) + 1
    for panel_id, count in sorted(counter.items()):
        if count > int(panel_reuse_warn):
            issues.append(
                {
                    "kind": "panel_reuse_overflow",
                    "panel_id": panel_id,
                    "count": count,
                    "limit": int(panel_reuse_warn),
                }
            )
    return issues
