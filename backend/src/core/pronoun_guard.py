"""Patch v4.78：人称代词守卫 ——「旁白 / 标题 / 简介 / 总结必须点名」。

## 为什么要有这个模块

观众是**闭眼听**这条视频的（Stage 5 配音 → Stage 6 字幕 → Stage 7 成片）。
文案里一旦出现裸代词，听的人根本不知道「他」是谁：同一段里两个男人时，
「他说完就走了」等于什么都没说。模型又天然爱写代词，光靠 Prompt 约束不住。

## 处置口径（用户确认）

**能唯一确定就换成名字，确定不了就保留并告警**，绝不猜：

* 先只看**引号外**的文字 —— 引号里是角色原话/台词，改了会破坏原文与配音对应，
  而且「跟他说」「砍他一刀」这类介词宾语在台词里本来就很自然；
* 每句的候选人物 = 句子里已出现的具名角色；没有则用调用方给的候选集
  （本格的 `characters`、本 beat 的说话人、本话 characters_present）；
* **同一小句里已经点过名的人不算候选** —— 「他冲到金部长面前」里的「他」必然
  不是金部长，这是实测中最常见的错替换来源；
* 候选里**性别可知**时按代词性别收窄（`他` → 男，`她` → 女）；
* 收窄后**恰好剩一个人**才替换；剩 0 个或 ≥ 2 个 → 原样保留并记一条告警；
* 调用方可传 ``replaceable`` 把「描写型称呼」（金发短发男子 / 警察）标成**只挡不换**：
  它参与歧义判定（有两个人在场就绝不猜），但永远不会被写进正文；
* `他们 / 她们` 这类复数代词与 `对方 / 此人 / 那人` 这类中性关系词**一律不自动替换**
  （换成单个名字会改变语义，实测「对方」被换错），只告警。

## 不在这个模块里做的事

* 不改写句子结构，不做「他 → 那个男人」这类换词；
* 不碰 `tts_text`（Stage 4 不写该字段，配音阶段另有链路）；
* 不负责调用模型重写 —— 那是人工审核台的事。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

#: 中文双引号 / 直角引号包裹的片段（角色原话、标题引用）——一律不动。
_QUOTED_RE = re.compile(r"“[^”]*”|「[^」]*」|『[^』]*』|\"[^\"]*\"")

#: 单数代词的性别倾向：`None` 表示中性关系词（只告警，见 `_NEUTRAL_PRONOUNS`）。
_SINGULAR_PRONOUNS: dict[str, str | None] = {
    "他": "male",
    "她": "female",
    "对方": None,
    "此人": None,
    "那人": None,
    "这个人": None,
    "那个人": None,
    "那个男人": "male",
    "那个女人": "female",
}

#: 复数代词：换成单个名字会改变语义，只告警不替换。
_PLURAL_PRONOUNS = ("他们", "她们", "这群人", "那些人")

#: 中性指代（对方 / 此人 / 那人 …）：本身是关系词，观众听得懂；而且「对方」指的是
#: 视角对面的那一方，硬套名字实测会出错（「吴盿彻…已经被对方销毁」被改成「朴正浩销毁」）。
#: 一律只告警、不替换。
_NEUTRAL_PRONOUNS = tuple(
    token for token, gender in _SINGULAR_PRONOUNS.items() if gender is None
)

#: 只告警绝不替换的代词。
_WARN_ONLY_PRONOUNS = frozenset((*_PLURAL_PRONOUNS, *_NEUTRAL_PRONOUNS))

#: 「其他 / 他人 / 他处 / 他乡 / 他日 / 他方」里的「他」不是人称代词——
#: 只在单字「他」上做这层排除，`他们` 不受影响。
_OTHER_AFTER = frozenset({"人", "处", "乡", "日", "方"})

#: 固定非代词复合词（含「他」字但不是人称代词）。对单字「他」按「词内「他」与
#: 匹配位置对齐」判定：只有词组里那个「他」正好落在当前匹配位置上才排除，
#: 不能简单 `word in chunk`（否则同一句里别处的「吉他」会误伤句首的「他」）。
_NON_PRONOUN_TA_WORDS = (
    "其他",
    "他人",
    "他处",
    "他乡",
    "他日",
    "他方",
    "他国",
    "他山",
    "他杀",
    "吉他",
    "利他",
    "排他",
    "无他",
    "维他命",
)

#: 小句边界：代词只与**本小句内**出现的名字互斥（同句不同分句仍可能是同一个人）。
_CLAUSE_DELIM_RE = re.compile(r"[，、；;。．.!！?？：:…\n]")

#: 代词匹配（长词优先，避免「他们」被当成「他」+「们」）。
_PRONOUN_RE = re.compile(
    "|".join(
        re.escape(token)
        for token in sorted(
            (*_PLURAL_PRONOUNS, *_SINGULAR_PRONOUNS), key=len, reverse=True
        )
    )
)


@dataclass
class PronounReport:
    """一次文本清理的结果：改了几处、还有哪些没解决。"""

    field: str
    replaced: list[tuple[str, str]] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.replaced)


def split_quoted(text: str) -> list[tuple[bool, str]]:
    """把文本切成 ``[(是否引号内, 片段), …]``，顺序与原文一致。"""
    if not text:
        return []
    pieces: list[tuple[bool, str]] = []
    cursor = 0
    for match in _QUOTED_RE.finditer(text):
        if match.start() > cursor:
            pieces.append((False, text[cursor : match.start()]))
        pieces.append((True, match.group(0)))
        cursor = match.end()
    if cursor < len(text):
        pieces.append((False, text[cursor:]))
    return pieces


def iter_unquoted(text: str) -> list[str]:
    """只返回引号外的片段（用于检测与替换）。"""
    return [piece for quoted, piece in split_quoted(text) if not quoted]


def _is_pronoun_at(chunk: str, start: int, end: int, token: str) -> bool:
    if token != "他":
        return True
    if chunk[max(0, start - 1) : start] == "其":
        return False
    for word in _NON_PRONOUN_TA_WORDS:
        offset = word.find("他")
        if offset < 0:
            continue
        word_start = start - offset
        if word_start >= 0 and chunk[word_start : word_start + len(word)] == word:
            return False
    return chunk[end : end + 1] not in _OTHER_AFTER


def find_bare_pronouns(text: str) -> list[str]:
    """列出引号外出现的裸代词（按出现顺序，允许重复）。"""
    found: list[str] = []
    for chunk in iter_unquoted(text):
        for match in _PRONOUN_RE.finditer(chunk):
            token = match.group(0)
            if _is_pronoun_at(chunk, match.start(), match.end(), token):
                found.append(token)
    return found


def _gender_of(name: str, genders: Mapping[str, str] | None) -> str | None:
    if not genders:
        return None
    value = (genders.get(name) or "").strip().lower()
    return value if value in {"male", "female"} else None


def _demonym_candidates(
    text: str,
    candidates: Sequence[str],
    genders: Mapping[str, str] | None,
) -> list[str]:
    """本句的候选人物：完整保留调用方给的集合（去重保序）。

    不能因为句子里出现了某个名字就把其余在场角色踢出候选池：
    「道振冲进来，随后一脚踹向他」里句内已出现「道振」，若只留道振当候选，
    第二个小句的「他」会被误替换成同句刚倒下的那个人。保留完整候选池后，
    同性别在场角色仍构成歧义 → 只告警、不替换。
    """
    cleaned = [str(item).strip() for item in candidates if str(item).strip()]
    # 去重保序
    uniq: list[str] = []
    for name in cleaned:
        if name not in uniq:
            uniq.append(name)
    return uniq


def _clause_span(chunk: str, index: int) -> tuple[int, int]:
    """``index`` 所在小句的 ``(起, 止)``——按标点切，不含标点本身。"""
    start = 0
    for match in _CLAUSE_DELIM_RE.finditer(chunk):
        if match.start() >= index:
            return start, match.start()
        start = match.end()
    return start, len(chunk)


def _resolve(
    token: str,
    pool: Sequence[str],
    genders: Mapping[str, str] | None,
    replaceable: Callable[[str], bool] | None = None,
) -> str | None:
    """把单个代词解析成名字；解析不出来返回 ``None``。"""

    def writable(name: str) -> bool:
        # 描写型称呼（金发短发男子 / 警察）只挡不换：它算在场的人，但不写进正文。
        return replaceable is None or replaceable(name)

    if token in _WARN_ONLY_PRONOUNS:
        return None
    want = _SINGULAR_PRONOUNS.get(token)
    matched = [name for name in pool if _gender_of(name, genders) == want]
    if len(matched) == 1:
        return matched[0] if writable(matched[0]) else None
    if matched:
        return None
    # 候选全都没登记性别：只在一个候选时才替换（"他"当泛指用的情况）。
    if len(pool) == 1 and all(_gender_of(name, genders) is None for name in pool):
        return pool[0] if writable(pool[0]) else None
    return None


def sanitize_text(
    text: str,
    *,
    candidates: Sequence[str],
    genders: Mapping[str, str] | None = None,
    field_name: str = "",
    replaceable: Callable[[str], bool] | None = None,
) -> tuple[str, PronounReport]:
    """把引号外的可唯一解析代词换成人名，返回 ``(新文本, 报告)``。"""
    report = PronounReport(field=field_name or "text")
    if not text:
        return text, report
    pool = _demonym_candidates(text, candidates, genders)
    out: list[str] = []
    for quoted, chunk in split_quoted(text):
        if quoted or not chunk:
            out.append(chunk)
            continue
        buffer: list[str] = []
        cursor = 0
        for match in _PRONOUN_RE.finditer(chunk):
            token = match.group(0)
            # 「其他 / 他人」里的「他」不是人称代词，原样留下。
            if not _is_pronoun_at(chunk, match.start(), match.end(), token):
                continue
            # 同小句里已经点名的人不可能是这个代词（「他冲到金部长面前」）。
            start, end = _clause_span(chunk, match.start())
            clause = chunk[start:end]
            local_pool = [name for name in pool if name not in clause]
            resolved = _resolve(token, local_pool, genders, replaceable)
            if resolved is None:
                if token not in report.unresolved:
                    report.unresolved.append(token)
                continue
            buffer.append(chunk[cursor : match.start()])
            buffer.append(resolved)
            report.replaced.append((token, resolved))
            cursor = match.end()
        buffer.append(chunk[cursor:])
        out.append("".join(buffer))
    return "".join(out), report
