"""Stage 4 记忆同步：新角色确定性补录、外貌抽取与 4B 后置记忆归纳。

从 :mod:`stages.s4_scriptwriter` 原样切出，实现由门面模块重导出。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from core.character_unify import (
    _GENERIC_ROLE_NAMES,
    CharacterNameCanonicalizer,
    are_homophone_name_variants,
    is_generic_alias_candidate,
)
from core.normalize import (
    MIN_DIALOGUE_CHARS,
    coerce_str,
    is_psychological_lead,
    normalize_dialogue_quotes,
    quote_char_count,
)
from core.memory import Stage4Context
from core.schemas import (
    CharacterProfile,
    NarrationScript,
    PanelVisionInfo,
    StoryBibleV2,
    VisionWindowOutput,
    load_model,
)
from providers.llm_base import ChatMessage, LLMClient, parse_json_response
from stages.s3_vision import is_text_only_card



#: Patch v3.2 Patch 12：中文双引号对白（含引号内文本）。
_QUOTED_SPEECH_RE = re.compile(r"“([^”]+)”")


#: 角色槽位 → 性别（``speaker_role`` 填的是槽位名而不是人名时用）。
_GENDER_BY_ROLE_SLOT: dict[str, str] = {
    "male_lead": "male",
    "male_supporting": "male",
    "male_antagonist": "male",
    "male_mature": "male",
    "male": "male",
    "female_lead": "female",
    "female_supporting": "female",
    "female_antagonist": "female",
    "female_mature": "female",
    "female": "female",
}


#: Patch v4.45：开放世界实体识别产出的**匿名占位**说话人标记。
#:
#: Stage 3b 被要求「身份未确认时写匿名占位，不得套用已有角色名」，
#: 这些占位会原样流进 ``speaker_role``。它们绝不能当成角色本名去命中
#: 主角专属音色，必须按性别路由到通用声线槽位。
_ANONYMOUS_SPEAKER_MARKERS: tuple[str, ...] = (
    "未登记",
    "未注册",
    "未识别",
    "未确认",
    "神秘角色",
    "未知角色",
    "匿名角色",
    "unknown_role",
    "anonymous",
)


#: 匿名占位 → 通用声线槽位（按性别）。
_ANONYMOUS_ROLE_SLOTS: dict[str, str] = {
    "male": "male_supporting",
    "female": "female_supporting",
}



def is_anonymous_speaker_role(role: Any) -> bool:
    """``speaker_role`` 是不是「身份未确认」的匿名占位（Patch v4.45）。"""
    text = coerce_str(role).strip()
    if not text:
        return False
    lowered = text.lower()
    if any(marker in text for marker in _ANONYMOUS_SPEAKER_MARKERS):
        return True
    if any(marker in lowered for marker in _ANONYMOUS_SPEAKER_MARKERS):
        return True
    # 「未登记男性 / 未登记女性 / 神秘男性」这类占位必须命中；但真正的角色名
    # （「路人甲」被登记成角色时不算）交给角色表判断。
    return False



def _anonymous_role_gender(role: str) -> str:
    """从匿名占位字面里读出性别（读不出返回 ``""``）。"""
    text = coerce_str(role)
    if "女" in text:
        return "female"
    if "男" in text:
        return "male"
    return ""



def route_anonymous_speaker_beats(
    beats: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """匿名说话人安全路由（Patch v4.45）。

    开放世界实体识别要求「未知角色用匿名占位」，但匿名占位如果原样留在
    ``speaker_role`` 里，Stage 5 会把它当「一个没配音色的角色」处理，最后
    退回旁白；更糟的是被强行套用某个主角名时，会直接借用主角专属音色。

    这里把匿名占位**确定性**地收敛到性别化通用声线槽位：

    * 字面带「男」→ ``male_supporting``；
    * 字面带「女」→ ``female_supporting``；
    * 字面看不出性别但 ``speaker_gender`` 有值 → 按该性别走对应槽位；
    * 仍然判不出 → 退回 ``narrator``（旁白声线），绝不借用主角音色。
    """
    result: list[dict[str, Any]] = []
    for raw in beats:
        if not isinstance(raw, dict):
            continue
        beat = dict(raw)
        role = coerce_str(beat.get("speaker_role")).strip()
        if is_anonymous_speaker_role(role):
            gender = _anonymous_role_gender(role)
            declared = coerce_str(beat.get("speaker_gender")).lower()
            if not gender and declared in ("male", "female"):
                gender = declared
            slot = _ANONYMOUS_ROLE_SLOTS.get(gender)
            if slot:
                beat["speaker_role"] = slot
                beat["speaker_gender"] = gender
            else:
                beat["speaker_role"] = "narrator"
                beat["speaker_gender"] = "unknown"
        result.append(beat)
    return result



# ---------------------------------------------------------------------------
# Patch v4.48：跨话记忆库的「本话新角色」确定性补录
# ---------------------------------------------------------------------------
#: 泛称路人的字面特征（这些**不是**角色本名，绝不能建档进记忆库）。
_GENERIC_SPEAKER_NAME_MARKERS: tuple[str, ...] = (
    "路人",
    "侍从",
    "众人",
    "围观",
    "神秘",
    "黑衣男",
    "黑衣女",
    "黑衣人",
    "无名",
)



def _is_generic_speaker_name(name: str) -> bool:
    """这个名字是不是泛称 / 槽位 / 匿名占位（不是角色本名）。

    Patch v4.56：在 v4.48 既有标记基础上，统一收口到
    :func:`core.character_unify.is_generic_alias_candidate`，拦截裸职业头衔
    （私家侦探/外门弟子/骑士）与修饰泛称（年轻警察/神秘委托人），防止龙套
    自动建档；带姓氏专属称呼（金秘书/林长老）仍按 v4.48 契约放行。
    """
    text = coerce_str(name).strip()
    if not text:
        return True
    if text in _GENERIC_ROLE_NAMES or text.lower() in _GENERIC_ROLE_NAMES:
        return True
    if text == "讲解者":
        return True
    if is_anonymous_speaker_role(text):
        return True
    if any(marker in text for marker in _GENERIC_SPEAKER_NAME_MARKERS):
        return True
    return is_generic_alias_candidate(text)



def _beat_field(beat: Any, key: str) -> str:
    """兼容 ``dict`` 与对象两种分句形态地读字段。"""
    if isinstance(beat, dict):
        return coerce_str(beat.get(key)).strip()
    return coerce_str(getattr(beat, key, "")).strip()



def _speaker_gender_for_role(beats: Sequence[Any], role: str) -> str:
    """从同 ``speaker_role`` 的分句里推断性别（取第一个非 unknown 值）。"""
    for beat in beats:
        if _beat_field(beat, "speaker_role") != role:
            continue
        gender = _beat_field(beat, "speaker_gender").lower()
        if gender in ("male", "female"):
            return gender
    return "unknown"



def _character_profile_names(profile: Any) -> list[str]:
    """档案里出现过的所有写法（本名 + 别名）。"""
    names: list[str] = []
    name = coerce_str(getattr(profile, "name", "")).strip()
    if name:
        names.append(name)
    for alias in getattr(profile, "aliases", ()) or ():
        alias_text = coerce_str(alias).strip()
        if alias_text:
            names.append(alias_text)
    return names



#: Patch v4.49：外貌 / 服饰关键词（确定性抽取角色外貌特征用）。
#:
#: 只收「一眼可辨、能当档案用」的硬特征：发色 / 发型 / 瞳色 / 面部标记 /
#: 饰品 / 服装 / 体型 / 年龄段。抽象气质词（"帅"、"温柔"）不收 ——
#: 那种东西写进档案只会变成没法核对的话。
_VISUAL_TRAIT_KEYWORDS = re.compile(
    r"(?:黑发|白发|金发|红发|蓝发|紫发|银发|灰发|棕发|绿发|长发|短发|卷发|马尾|丸子头|刘海|平头|"
    r"头发|发色|红瞳|蓝瞳|金瞳|黑瞳|异色瞳|眼镜|墨镜|眼罩|独眼|疤痕|伤疤|胡须|胡茬|雀斑|"
    r"耳环|耳钉|项链|发卡|发簪|面具|口罩|帽子|斗笠|王冠|头盔|"
    r"黑衣|白衣|红衣|蓝衣|绿衣|紫衣|黄衣|灰衣|西装|校服|制服|长袍|道袍|长衫|旗袍|汉服|"
    r"风衣|大衣|外套|夹克|卫衣|衬衫|毛衣|连衣裙|长裙|短裙|盔甲|铠甲|披风|斗篷|"
    r"佩剑|长剑|短刀|长枪|法杖|高大|魁梧|瘦削|娇小|少年|少女|老者|壮汉)"
)


#: 颜色 / 材质前缀（"银色""浅灰""黑色"），跟在特征词左边时要一起留下，
#: 这样抽出来的才是 ``浅灰长发`` / ``黑色西装`` 这种能直接进档案的短语。
_TRAIT_COLOR_PREFIX = re.compile(r"^(?:[浅深])?[银白黑红蓝绿紫金灰棕黄米墨]色?$")



def _vision_panel_rows(
    vision: VisionWindowOutput | Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """把识图产物统一成「panel_id / scene_summary / 对白列表」的普通字典。

    ``vision`` 可能是 ``VisionWindowOutput``、普通 dict 或 ``None``；
    对白字段名在不同版本里出现过 ``speaker_guess`` 与 ``speaker`` 两种，都认。
    """
    if vision is None:
        return []
    if isinstance(vision, Mapping):
        raw_panels = vision.get("panels") or []
    else:
        raw_panels = getattr(vision, "panels", None) or []
    rows: list[dict[str, Any]] = []
    for panel in raw_panels:
        if isinstance(panel, Mapping):
            panel_id = coerce_str(panel.get("panel_id")).strip()
            summary = coerce_str(panel.get("scene_summary"))
            raw_dialogues = panel.get("dialogues") or []
        else:
            panel_id = coerce_str(getattr(panel, "panel_id", "")).strip()
            summary = coerce_str(getattr(panel, "scene_summary", ""))
            raw_dialogues = getattr(panel, "dialogues", None) or []
        dialogues: list[tuple[str, str]] = []
        for item in raw_dialogues:
            if isinstance(item, Mapping):
                speaker = coerce_str(
                    item.get("speaker_guess") or item.get("speaker")
                ).strip()
                text = coerce_str(item.get("text"))
            else:
                speaker = coerce_str(
                    getattr(item, "speaker_guess", "") or getattr(item, "speaker", "")
                ).strip()
                text = coerce_str(getattr(item, "text", ""))
            dialogues.append((speaker, text))
        rows.append(
            {"panel_id": panel_id, "scene_summary": summary, "dialogues": dialogues}
        )
    return rows



def _trait_phrases(clause: str) -> list[str]:
    """从一个短句里切出「外貌短语」（关键词 + 颜色前缀）。

    识图摘要写的是整句叙述（"浅灰长发少女恩彗身穿红色上衣侧卧在白色枕头上"），
    直接塞进档案没法核对。这里只保留「颜色 + 特征词」的部分：
    ``浅灰长发`` / ``黑色西装`` / ``棕色外套``；抽象叙述一律丢掉。
    """
    phrases: list[str] = []
    for match in _VISUAL_TRAIT_KEYWORDS.finditer(clause):
        start, end = match.span()
        left = clause[max(0, start - 2) : start]
        # 颜色 / 材质前缀（"银色""浅灰""黑色"）跟着特征词一起留下。
        if left and _TRAIT_COLOR_PREFIX.match(left):
            start = max(0, start - len(left))
        phrase = clause[start:end].strip()
        if phrase and phrase not in phrases:
            phrases.append(phrase)
    return phrases



def extract_character_visual_traits(
    name: str,
    beats: Sequence[Any],
    *,
    vision: VisionWindowOutput | Mapping[str, Any] | None = None,
    max_chars: int = 80,
) -> str:
    """从本话识图摘要里确定性抽取角色的外貌 / 服饰短语（Patch v4.49）。

    外貌特征本来就写在识图摘要里，只是没人把它抄进角色档案。这里用关键词
    做**保守抽取**——零额外 LLM 成本，宁缺毋滥，绝不编造：

    1. 收集该角色作为 ``speaker_role`` 命中的分镜；
    2. 关联识图分镜：命中上述分镜、或对白说话人就是该角色、或摘要里直接提到该角色；
    3. 按标点切句，只保留命中外貌关键词的短句；
    4. 同格有多个具名角色时，只保留明确点到该角色的短句（防串人）；
    5. 去重拼接，超长按整句边界截断。

    纯函数：不写盘、不改入参。
    """
    role_name = coerce_str(name).strip()
    if not role_name:
        return ""
    rows = _vision_panel_rows(vision)
    if not rows:
        return ""

    target_panel_ids: set[str] = set()
    for beat in beats:
        if _beat_field(beat, "speaker_role") != role_name:
            continue
        if isinstance(beat, dict):
            raw_ids = beat.get("target_panel_ids")
        else:
            raw_ids = getattr(beat, "target_panel_ids", None)
        for panel_id in raw_ids or ():
            text = coerce_str(panel_id).strip()
            if text:
                target_panel_ids.add(text)

    picked: list[tuple[dict[str, Any], set[str]]] = []
    for row in rows:
        speakers = {
            speaker
            for speaker, _ in row["dialogues"]
            if speaker and not _is_generic_speaker_name(speaker)
        }
        if (
            row["panel_id"] in target_panel_ids
            or role_name in speakers
            or role_name in row["scene_summary"]
        ):
            picked.append((row, speakers))
    if not picked:
        return ""

    # 本话出现过的其它具名角色：短句里提到他们，说明那句外貌多半说的是他们。
    other_names: set[str] = set()
    for beat in beats:
        speaker = coerce_str(_beat_field(beat, "speaker_role")).strip()
        if not speaker or speaker == role_name or _is_generic_speaker_name(speaker):
            continue
        other_names.add(speaker)

    clauses: list[str] = []
    for row, speakers in picked:
        for raw in re.split(r"[。．.!?！？；;，,、\n]", row["scene_summary"]):
            clause = raw.strip(" ：:，,。")
            if len(clause) < 2:
                continue
            if not _VISUAL_TRAIT_KEYWORDS.search(clause):
                continue
            if any(other in clause for other in other_names):
                # 这句还提到别的具名角色 → 外貌大概率是他们的，跳过（防串人）。
                continue
            if role_name not in clause:
                # 本格没有点名该角色：只有当本格唯一的具名说话人就是他时才认，
                # 否则那句外貌描述很可能说的是同框的另一个人。
                if len(speakers) != 1 or role_name not in speakers:
                    continue
            clauses.append(clause)

    # 短句里往往还带着叙述（"……的背影""……侧卧在白色枕头上"），
    # 这里只取命中关键词的**短语**（含颜色前缀），档案里才读得懂。
    phrases: list[str] = []
    for clause in clauses:
        for phrase in _trait_phrases(clause):
            if any(phrase in kept for kept in phrases):
                # 已经被更完整的短语覆盖（"卫衣" ⊂ "红色卫衣"）。
                continue
            phrases = [kept for kept in phrases if kept not in phrase]
            phrases.append(phrase)
    if not phrases:
        return ""

    if len("，".join(phrases)) <= max_chars:
        return "，".join(phrases)
    acc = ""
    for phrase in phrases:
        candidate = f"{acc}，{phrase}" if acc else phrase
        if len(candidate) > max_chars:
            break
        acc = candidate
    return acc



def collect_missing_characters_from_script(
    beats: Sequence[Any],
    *,
    characters_present: Sequence[str] = (),
    existing_characters: Sequence[CharacterProfile] = (),
    character_updates: Sequence[CharacterProfile] = (),
    canonicalizer: CharacterNameCanonicalizer | None = None,
    episode_no: int = 0,
    vision: VisionWindowOutput | Mapping[str, Any] | None = None,
) -> list[CharacterProfile]:
    """扫描本话剧本，找出**漏记的新具名角色**（Patch v4.48）。

    Stage 4A 的概览（``character_updates``）在 4B 写剧本**之前**执行，
    4B 才冒出来的新说话人永远进不了记忆库 —— 于是第 2 话起新角色会漏进
    ``story_bible.json`` 与按话快照。这里按剧本实况做一次**确定性兜底**：

    * 扫描范围 = 各分句的 ``speaker_role`` + ``episode_digest.characters_present``；
    * 严格过滤泛称 / 槽位 / 匿名占位（路人、侍从、神秘黑衣男…）；
    * 与已有角色档案（含别名与同音变体）比对，命中的不重复建档；
    * 剩下的确认是本话新角色，自动合成一条 ``CharacterProfile``。

    纯函数：不写盘、不改入参。
    """
    raw_names: list[str] = []
    for beat in beats:
        raw_names.append(_beat_field(beat, "speaker_role"))
    for name in characters_present:
        raw_names.append(coerce_str(name))

    resolved: list[str] = []
    for raw in raw_names:
        name = coerce_str(raw).strip()
        if not name or _is_generic_speaker_name(name):
            continue
        if canonicalizer is not None:
            try:
                normalized = coerce_str(canonicalizer.canonicalize_role(name)).strip()
            except Exception:  # pragma: no cover - 归一器异常不该拖垮 S4
                normalized = ""
            if normalized and not _is_generic_speaker_name(normalized):
                name = normalized
        if not name or _is_generic_speaker_name(name):
            continue
        if name in resolved:
            continue
        resolved.append(name)

    known_profiles = [*existing_characters, *character_updates]

    def _already_known(name: str) -> bool:
        for profile in known_profiles:
            for known in _character_profile_names(profile):
                if known == name:
                    return True
                if are_homophone_name_variants(name, known):
                    return True
        return False

    missing: list[CharacterProfile] = []
    for name in resolved:
        if _already_known(name):
            continue
        missing.append(
            CharacterProfile(
                name=name,
                aliases=[],
                # Patch v4.49：外貌特征从本话识图摘要里确定性抽取（零 LLM 成本）。
                visual_traits=extract_character_visual_traits(name, beats, vision=vision),
                current_status="",
                gender=_speaker_gender_for_role(beats, name),
                first_seen_ep=episode_no,
                last_seen_ep=episode_no,
            )
        )
    return missing



def load_existing_character_profiles(series_dir: str | Path | None) -> list[CharacterProfile]:
    """读取作品档案里已有的角色（供新角色补录比对）。"""
    if not series_dir:
        return []
    path = Path(series_dir) / "story_bible.json"
    if not path.is_file():
        return []
    try:
        bible = load_model(StoryBibleV2, path)
    except Exception:  # pragma: no cover - 坏档案不该拖垮 S4
        return []
    return list(bible.characters)



# ---------------------------------------------------------------------------
# Patch v4.56：4B 后置记忆归纳（定稿优先的记忆收口）
# ---------------------------------------------------------------------------
def _canonicalize_role_name(
    name: str, canonicalizer: CharacterNameCanonicalizer | None
) -> str:
    """归一单个角色名；归一器缺失或异常时原样返回（不拖垮 S4）。"""
    text = coerce_str(name).strip()
    if not text or canonicalizer is None:
        return text
    try:
        normalized = coerce_str(canonicalizer.canonicalize_role(text)).strip()
    except Exception:  # pragma: no cover - 归一器异常按原名处理
        normalized = ""
    return normalized or text



def _format_final_beats_brief(beats: Sequence[Any]) -> str:
    """把定稿分句渲染成 ``[b1 | 角色(gender) | 面板] 解说`` 的归纳输入。"""
    lines: list[str] = []
    for beat in beats:
        beat_id = _beat_field(beat, "beat_id") or "?"
        role = _beat_field(beat, "speaker_role") or "narrator"
        gender = _beat_field(beat, "speaker_gender").lower() or "unknown"
        if isinstance(beat, dict):
            panels = beat.get("target_panel_ids") or []
            narration = coerce_str(beat.get("narration_text") or beat.get("tts_text"))
        else:
            panels = getattr(beat, "target_panel_ids", None) or []
            narration = coerce_str(getattr(beat, "narration_text", ""))
        panel_text = ",".join(
            panel for panel in (coerce_str(item).strip() for item in panels) if panel
        )
        lines.append(f"[{beat_id} | {role}({gender}) | {panel_text}] {narration}")
    return "\n".join(lines)



def _format_vision_brief(vision: VisionWindowOutput | None) -> str:
    """把识图产物压缩成 ``panel_id [timeline_type] 摘要 + 对白`` 的归纳输入。"""
    if vision is None:
        return "（无视觉信息）"
    lines: list[str] = []
    for panel in vision.panels:
        timeline = str(getattr(panel, "timeline_type", "present") or "present").lower()
        lines.append(f"{panel.panel_id} [{timeline}] {panel.scene_summary or ''}")
        for dialogue in panel.dialogues:
            speaker = dialogue.speaker_guess or "未知"
            lines.append(f"  - {speaker}：{dialogue.text or ''}")
    return "\n".join(lines)



def reconcile_episode_memory_with_script(
    script: NarrationScript,
    *,
    canonicalizer: CharacterNameCanonicalizer | None = None,
    existing_characters: Sequence[CharacterProfile] = (),
    vision: VisionWindowOutput | None = None,
) -> NarrationScript:
    """零 LLM 的定稿记忆收口（Patch v4.56）。

    * 把定稿分句里实际开口的具名角色补齐进 ``characters_present``（去重保序）；
    * 清理 ``character_updates`` 里的泛称/职业头衔脏别名；
    * ``gender=unknown`` 而分句有明确性别时安全回填；
    * 空 ``visual_traits`` 且识图可抽特征时确定性补全（抽词本身只收固有锚点）；
    * 复用 :func:`collect_missing_characters_from_script` 兜底补录漏记新角色（幂等）。

    纯函数：不写盘、不改入参，返回新的 :class:`NarrationScript`。
    """
    fixed = script.model_copy(deep=True)

    # 1) characters_present：先归一既有登记，再补齐定稿具名说话人。
    present: list[str] = []
    for raw in fixed.episode_digest.characters_present:
        name = _canonicalize_role_name(raw, canonicalizer)
        if name and name not in present:
            present.append(name)
    for beat in fixed.beats:
        role = _beat_field(beat, "speaker_role")
        if not role or _is_generic_speaker_name(role):
            continue
        name = _canonicalize_role_name(role, canonicalizer)
        if name and not _is_generic_speaker_name(name) and name not in present:
            present.append(name)
    fixed.episode_digest.characters_present = present

    # 2) 已有角色更新：清脏别名、回填性别、补全空外貌。
    cleaned_updates: list[CharacterProfile] = []
    for profile in fixed.character_updates:
        profile.aliases = [
            coerce_str(alias).strip()
            for alias in profile.aliases
            if not is_generic_alias_candidate(
                coerce_str(alias).strip(), owner_name=profile.name
            )
        ]
        if profile.gender == "unknown":
            inferred = _speaker_gender_for_role(fixed.beats, profile.name)
            if inferred in ("male", "female"):
                profile.gender = inferred
        if not (profile.visual_traits or "").strip():
            traits = extract_character_visual_traits(
                profile.name, fixed.beats, vision=vision
            )
            if traits:
                profile.visual_traits = traits
        cleaned_updates.append(profile)
    fixed.character_updates = cleaned_updates

    # 3) 漏记的新具名角色兜底补录（与 v4.48 同一能力，重复调用幂等）。
    missing = collect_missing_characters_from_script(
        fixed.beats,
        characters_present=fixed.episode_digest.characters_present,
        existing_characters=existing_characters,
        character_updates=fixed.character_updates,
        canonicalizer=canonicalizer,
        episode_no=fixed.episode_digest.episode_no,
        vision=vision,
    )
    if missing:
        fixed.character_updates = [*fixed.character_updates, *missing]
    return fixed



def _coerce_induced_memory(
    data: Any, overview: dict[str, Any]
) -> dict[str, Any] | None:
    """校验后置归纳返回的 JSON 结构，逐字段回退到早期概览；整体不合法返回 None。"""
    if not isinstance(data, dict):
        return None
    digest = data.get("episode_digest")
    updates = data.get("character_updates")
    if not isinstance(digest, dict) and not isinstance(updates, list):
        return None

    merged: dict[str, Any] = dict(overview)
    hook_title = data.get("hook_title")
    if isinstance(hook_title, str) and hook_title.strip():
        merged["hook_title"] = hook_title

    if isinstance(digest, dict):
        base_digest = (
            overview.get("episode_digest")
            if isinstance(overview.get("episode_digest"), dict)
            else {}
        )
        merged_digest = dict(base_digest)
        for key in ("one_line_hook", "summary"):
            value = digest.get(key)
            if isinstance(value, str) and value.strip():
                merged_digest[key] = value
        keywords = digest.get("keywords")
        if isinstance(keywords, list) and keywords:
            merged_digest["keywords"] = [
                text for text in (coerce_str(item).strip() for item in keywords) if text
            ]
        characters_present = digest.get("characters_present")
        if isinstance(characters_present, list):
            merged_digest["characters_present"] = [
                text
                for text in (coerce_str(item).strip() for item in characters_present)
                if text
            ]
        if "episode_no" in base_digest:
            merged_digest["episode_no"] = base_digest["episode_no"]
        merged["episode_digest"] = merged_digest

    if isinstance(updates, list):
        merged["character_updates"] = [item for item in updates if isinstance(item, dict)]
    threads = data.get("new_plot_threads")
    if isinstance(threads, list):
        merged["new_plot_threads"] = [item for item in threads if isinstance(item, dict)]
    resolved = data.get("resolved_thread_ids")
    if isinstance(resolved, list):
        merged["resolved_thread_ids"] = [
            text for text in (coerce_str(item).strip() for item in resolved) if text
        ]
    return merged



async def synthesize_episode_memory_from_script(
    client: LLMClient | None,
    *,
    model: str,
    context: Stage4Context,
    beats: Sequence[dict[str, Any]],
    vision: VisionWindowOutput | None,
    episode_id: str,
    series_title: str,
    overview: dict[str, Any],
    story_text: str = "",
) -> dict[str, Any]:
    """基于 4B 定稿重新归纳记忆五字段（Patch v4.56）。

    定稿（``beats``/``vision``）是事实主依据，早期概览 ``overview`` 仅作参考与
    回退值。client/model 缺失、调用失败或返回结构不合法时，**安全回退**早期概览，
    绝不中断 Stage 4。
    """
    from stages import s4_scriptwriter as _s4

    logger = _s4.logger
    run_with_model_fallback = _s4.run_with_model_fallback
    render_prompt = _s4.render_prompt
    load_prompt_template = _s4.load_prompt_template
    INDUCE_PROMPT_FILENAME = _s4.INDUCE_PROMPT_FILENAME
    OVERVIEW_MAX_TOKENS = _s4.OVERVIEW_MAX_TOKENS
    _NO_THINKING_KWARGS = _s4._NO_THINKING_KWARGS

    if client is None or not str(model or "").strip():
        return overview
    prompt = render_prompt(
        load_prompt_template(INDUCE_PROMPT_FILENAME),
        {
            "SERIES_TITLE": series_title or "未知作品",
            "EPISODE_NO": str(context.episode_no),
            "EPISODE_ID": episode_id,
            "MEMORY": context.prompt_block(),
            "STORY_TEXT": story_text or "（无 4A 故事稿）",
            "FINAL_BEATS": _format_final_beats_brief(beats),
            "VISION_BRIEF": _format_vision_brief(vision),
            "INITIAL_OVERVIEW": json.dumps(overview, ensure_ascii=False, indent=2),
        },
    )
    try:
        response = await run_with_model_fallback(
            model,
            lambda chosen: client.chat(
                [ChatMessage(role="user", content=prompt)],
                model=chosen,
                temperature=0.3,
                max_tokens=OVERVIEW_MAX_TOKENS,
                **_NO_THINKING_KWARGS,
            ),
            label="Stage 4 后置记忆归纳",
        )
        data = parse_json_response(
            response.content, finish_reason=response.finish_reason
        )
    except Exception as exc:  # noqa: BLE001 - 归纳失败无感回退，不中断出稿
        logger.warning("后置记忆归纳调用失败，回退早期概览：%s", exc)
        return overview
    induced = _coerce_induced_memory(data, overview)
    if induced is None:
        logger.warning(
            "后置记忆归纳返回结构不合法，回退早期概览：%s", str(data)[:200]
        )
        return overview
    return induced



#: 说话引导动词（用于从引号外文本推断说话人）。
_SPEECH_VERBS: tuple[str, ...] = (
    "说",
    "道",
    "开口",
    "低声",
    "轻声",
    "冷声",
    "沉声",
    "怒声",
    "大喊",
    "喊",
    "问",
    "答",
    "念",
    "哼",
    "笑",
    "叹",
    "呼",
    "嘀咕",
    "嘟囔",
    "呢喃",
    "声音",
    "嗓子",
    "嗓音",
    "骂",
    "吼",
    "吼叫",
    "喊叫",
    "嚷",
    "斥",
    "怒斥",
    "反问",
    "请求",
    "惊呼",
    "答应",
    "呛",
    "嘶",
)


#: Patch v4.0 Patch 18：引号内容「是不是真开口」的判定依据。
#:
#: ``lead_before`` 以这些引导标点结尾，说明引号里的话是**有人当场说出来的**。
_QUOTE_LEAD_PUNCT: tuple[str, ...] = ("：", ":", "——", "，")


#: 引号内容自成一句的句末标点（独立语调）。
_SENTENCE_END_PUNCT: tuple[str, ...] = ("。", "！", "？", "…")


#: 「完整主谓句式」的粗判正则：主语代词 + 不超过 6 个字 + 谓词。
_COMPLETE_SENTENCE_RE = re.compile(
    r"(我|你|他|她|它|咱|大家|我们|你们|他们|她们)"
    r"[^，。！？、…]{0,6}"
    r"(会|要|能|不敢|不能|不会|没有|是|有|想|去|来|走|说|道|问|答|快|别|滚|"
    r"帮|给|爱|恨|死|活|打|杀|救|怕|哭|笑|叫|喊|醒|回|放|拿|抓|拉|推|开|关|"
    r"站|坐|躺|睡|敢|让|把|为|在|等)"
)


#: 不能当人名的开头（避免把「她轻声说」里的「她轻」当成角色名）。
_NON_NAME_PREFIXES: frozenset[str] = frozenset(
    {"他", "她", "它", "我", "你", "咱", "众", "有人", "两人", "三人"}
)


#: 代词/泛指首字：以这些字开头的引导句说的是「某个人」，不是角色名
#: （「他只留下一句冰冷判决：」里没有名字，不能硬猜）。
_PRONOUN_LEADING_CHARS: frozenset[str] = frozenset("他她它我你咱众人")


#: 视为「旁白」的 ``speaker_role`` 取值。
_NARRATOR_ROLES: frozenset[str] = frozenset({"narrator", "旁白", "解说"})



def exclude_pure_text_cards(
    panels: Sequence[PanelVisionInfo],
) -> list[PanelVisionInfo]:
    """剔除纯字卡（``is_pure_text_card=True``）；整批都是纯字卡时兜底保留。

    Patch v3.2 Patch 12：纯字卡是「白底黑字 PPT」，一旦被选进候选池就会被
    念成 PPT 朗读。整批都是纯字卡时保留原样（否则这一章无处可挑）。

    Patch v4.20：模型常常不标 ``is_pure_text_card``，所以再按内容判一次
    （章节标题条 / 字幕条等「画面上只有字」的格子）——它们被选中后会在
    成片里多出一帧用户没配过的画面。
    """
    kept = [
        panel
        for panel in panels
        if not getattr(panel, "is_pure_text_card", False)
        and not is_text_only_card(panel)
    ]
    return kept or list(panels)



def _character_gender_index(
    characters: Sequence[CharacterProfile] | None,
) -> dict[str, str]:
    """角色姓名 / 别名 → 性别。"""
    index: dict[str, str] = {}
    for character in characters or ():
        name = coerce_str(getattr(character, "name", ""))
        gender = coerce_str(getattr(character, "gender", "unknown")) or "unknown"
        if name:
            index.setdefault(name, gender)
        for alias in getattr(character, "aliases", None) or ():
            alias_text = coerce_str(alias)
            if alias_text:
                index.setdefault(alias_text, gender)
    return index



def _infer_speaker(
    lead_in: str, gender_index: dict[str, str]
) -> tuple[str, str]:
    """从引号外引导词推断说话人姓名与性别。

    1) 已登记角色优先（``StoryBibleV2.characters`` 里的姓名 / 别名）；
    2) 兜底启发式：引号外文本开头的 2 字 + 其后出现说话动词
       （"道振平静说道：" → "道振"）。
    """
    if not lead_in:
        return "", "unknown"
    hits = [
        (lead_in.find(name), name, gender)
        for name, gender in gender_index.items()
        if name and name in lead_in
    ]
    if hits:
        hits.sort(key=lambda item: (item[0], -len(item[1])))
        _, name, gender = hits[0]
        return name, gender
    head = lead_in.strip()
    for size in (2, 3):
        if len(head) <= size:
            break
        candidate = head[:size]
        if candidate in _NON_NAME_PREFIXES:
            continue
        if candidate[0] in _PRONOUN_LEADING_CHARS:
            # 「他只留下一句冰冷判决：」「她顺从地转身离开：」——引号外只是代词
            # 引导，硬猜人名会造出「他只」「她顺」这种假角色。
            continue
        if not re.fullmatch(r"[\u4e00-\u9fff]+", candidate):
            continue
        if any(verb in head[size:] for verb in _SPEECH_VERBS):
            return candidate, "unknown"
    return "", "unknown"



def _resolve_speaker_gender(
    speaker_role: str,
    gender_index: dict[str, str],
    fallback: str = "unknown",
) -> str:
    """按姓名 → 角色槽位 → 兜底的顺序解析说话人性别。"""
    if speaker_role:
        gender = gender_index.get(speaker_role)
        if gender:
            return gender
        slot = _GENDER_BY_ROLE_SLOT.get(speaker_role.strip().lower())
        if slot:
            return slot
    return fallback if fallback in ("male", "female", "unknown") else "unknown"



def _pick_speaker_role(
    beat: dict[str, Any], lead_in: str, gender_index: dict[str, str]
) -> str:
    """确定对白子 Beat 的说话人：原 beat 的说话人优先，其次从引导词推断。"""
    role = coerce_str(beat.get("speaker_role"))
    if role and role.strip().lower() not in _NARRATOR_ROLES:
        return role
    name, _gender = _infer_speaker(lead_in, gender_index)
    return name or role or "narrator"



def _is_spoken_quote_segment(
    inner: str,
    lead_before: str,
    tail_after: str,
    *,
    full_lead_in_len: int,
) -> bool:
    """这段引号是不是「角色真的开口说出来的话」。

    Patch v4.0 Patch 18：叙述句里作名词 / 代称的引号短语不是台词。
    ``继母恶毒地让他们带着这个“孤儿”立刻离开。`` 里的 ``“孤儿”`` 只是
    一个词，硬拆会把一句话劈成「继母恶毒地让他们带着这个 / 孤儿 /
    立刻离开。」三条支离破碎的 Beat。

    只认下面几种「确实有人在说」的充分条件（任一成立即认为是台词）：

    1. 整条 Beat 基本就是纯引号台词（引号外没有实质旁白）；
    2. 引号前是引导词：以引导标点收尾，且前文出现说话动词
       （``道振平静说道：``）或心理活动动词（``他心想：``）；
    3. 引号内容自成一句完整的话：以句末语调标点收尾，或者净字数
       达到 :data:`MIN_DIALOGUE_CHARS` 且内部含完整主谓句式。

    都不成立时按「句中嵌入引用词」处理：并回引导文本，双引号保留给字幕。
    """
    text = coerce_str(inner).strip()
    if not text:
        return False
    # ① 整条几乎就是纯引号台词。
    if full_lead_in_len < 2:
        return True
    # ② 引号前有引导词（说话动词 / 心理动词 + 引导标点）。
    lead = coerce_str(lead_before).rstrip()
    for punct in _QUOTE_LEAD_PUNCT:
        if not lead.endswith(punct):
            continue
        head = lead[: -len(punct)]
        if any(verb in head for verb in _SPEECH_VERBS) or is_psychological_lead(head):
            return True
        break
    # ③ 引号内容自成一句完整的话。
    if text.endswith(_SENTENCE_END_PUNCT):
        return True
    tail = coerce_str(tail_after).strip()
    tail_continues = bool(tail) and tail[0] not in _SENTENCE_END_PUNCT
    if (
        quote_char_count(text) >= MIN_DIALOGUE_CHARS
        and _COMPLETE_SENTENCE_RE.search(text)
        and not tail_continues
    ):
        return True
    return False


#: Patch v4.65：旁白引导句里「把紧随其后的台词内容提前总结掉」的言说动词词根。
#:
#: 这些动词**不是在说「怎么说话」，而是在说「说了什么」**：``道歉道`` 等于
#: 先告诉观众这句话是道歉，观众再听到台词时就没有任何悬念；``反驳他`` 更是
#: 直接给出了立场。清单按「跨题材通用」收集，覆盖都市 / 古风 / 玄幻 / 悬疑 /
#: 校园 / 喜剧各题材的常见总结型言说动词，**不含任何单部作品或角色的特判**。
#:
#: 刻意不收进这份清单的（它们写的是表演，不是内容，一律原样保留）：
#: ``说`` / ``道`` / ``开口`` / ``问`` / ``答`` / ``喊`` / ``骂`` / ``笑`` / ``叹``
#: 这类中性开口词，以及 ``平静说道`` / ``低声说`` / ``冷笑一声`` / ``咬牙开口``
#: 这类「怎么说的」的神态语气描写。
#: Patch v4.68：v4.65 词表漏掉的**高频交际意图动词**。
#:
#: v4.65 只收到「道歉 / 反驳 / 威胁」这类成语式总结词，模型改写成
#: ``角色A请求对方先离开`` / ``角色B催促道：`` 就绕过了兜底。这里补齐
#: 各题材通用（言情 / 悬疑 / 动作 / 校园 / 古风 / 玄幻）的交际意图动词，
#: 同样**不含任何单部作品或角色的特判**。
#:
#: 刻意不收：``说`` / ``道`` / ``问`` / ``答`` / ``喊`` / ``叫`` / ``喊``
#: 这类中性开口词，以及 ``低声问`` / ``沉声答`` 这类「怎么说的」语气描写。
_SPOILER_PARAPHRASE_EXTRA_VERBS: tuple[str, ...] = (
    # 请求 / 吩咐
    "请求",
    "要求",
    "催促",
    "叮嘱",
    "嘱咐",
    "拜托",
    "挽留",
    # 劝告 / 指责
    "劝说",
    "劝告",
    "指责",
    "责备",
    "责怪",
    "斥责",
    "训斥",
    "怒斥",
    # 提醒 / 求援
    "提醒",
    "求救",
    "求助",
    # 情感表白 / 告别 / 承诺
    "表白",
    "告白",
    "告别",
    "道别",
    "夸奖",
    "称赞",
    "发誓",
    "起誓",
    "保证",
    # 探询 / 态度表达
    "询问",
    "打听",
    "反问",
    "抗议",
    "提议",
    "建议",
    "嘲笑",
    "感叹",
    # Patch v4.82：转述型动词——「把台词内容讲出来」的那一类。
    # v4.68 的词表只收了「请求 / 催促 / 指责」这类**交际意图**动词，
    # 没收「告诉 / 提到 / 说起」这类**转述**动词，于是
    # 「他告诉父亲警察没有找到尸体。」+「“我什么也没找到。”」
    # 这种「先把台词内容说一遍」的写法从词表与代码两侧同时漏网。
    "告诉",
    "提到",
    "说起",
    "透露",
    "转述",
    "表示",
    "承认",
    "复述",
    "重复",
)


#: Patch v4.82：**转述型**动词子集——「把台词内容讲出来」的那一类
#: （告诉 / 提到 / 说起 / 透露 / 转述 / 表示 / 承认 / 复述 / 重复）。
#:
#: 同格硬规则（旁白与该格台词共用同一格画面）只对这一类放宽判定：
#: 它们后面跟 >= 3 字宾语时，就是「先把台词内容说了一遍」。
_SPOILER_TRANSCRIBE_VERBS: tuple[str, ...] = (
    "告诉",
    "提到",
    "说起",
    "透露",
    "转述",
    "表示",
    "承认",
    "复述",
    "重复",
)

_SPOILER_LEAD_VERBS: tuple[str, ...] = (
    # 情绪 / 态度总结
    "道歉",
    "认错",
    "道谢",
    "致谢",
    "赔礼",
    "赔罪",
    "安慰",
    "劝慰",
    "安抚",
    "宽慰",
    "求饶",
    "恳求",
    "哀求",
    "央求",
    "祈求",
    "乞求",
    "抱怨",
    "埋怨",
    "吐槽",
    # 立场 / 结论总结
    "反驳",
    "回怼",
    "拒绝",
    "婉拒",
    "回绝",
    "推辞",
    "谢绝",
    "答应",
    "应允",
    "同意",
    "允诺",
    "许诺",
    "承诺",
    "承认",
    "坦白",
    "招认",
    "供认",
    "辩解",
    "申辩",
    "解释",
    "说明",
    "澄清",
    "交代",
    # 施加 / 判断总结
    "劝阻",
    "威胁",
    "恐吓",
    "警告",
    "警示",
    "告诫",
    "质问",
    "追问",
    "审问",
    "盘问",
    "逼问",
    "命令",
    "下令",
    "吩咐",
    "指示",
    "嘲讽",
    "讽刺",
    "讥讽",
    "挖苦",
    "奚落",
    "揭穿",
    "揭露",
    "戳穿",
    "拆穿",
    "挑衅",
    "挑拨",
    "试探",
    "激将",
    # 信息传递 / 总结陈词
    "汇报",
    "禀报",
    "禀告",
    "上报",
    "通报",
    "总结",
    "宣布",
    "宣告",
    "宣称",
)

#: Patch v4.68：把漏词的交际意图动词并进主词表——v4.65 的冒号兜底同样要覆盖
#: ``角色A催促道：`` / ``少年挽留道：`` 这类写法，否则新旧两条链路各认一半。
_SPOILER_LEAD_VERBS = _SPOILER_LEAD_VERBS + _SPOILER_PARAPHRASE_EXTRA_VERBS


#: 总结动词后允许出现的「言说后缀」。
#:
#: ``道歉`` 后面可以是 ``道`` / ``说`` / ``开口`` / ``回应``，也可以什么都不接
#: 直接冒号（``男子反驳他：``）；因此这里全部可选，由正则回溯自行挑选。
_SPOILER_LEAD_SPEECH_SUFFIXES: tuple[str, ...] = (
    "开口说道",
    "开口道",
    "开口",
    "回应道",
    "回应",
    "说道",
    "答道",
    "说",
    "道",
)


#: 介词对象短语里的「对象」代词。
#:
#: 代词做宾语时**一定是介词的对象**，不可能是一个名词内部的一个字，
#: 因此可以无条件整段吞掉；而称谓名词做宾语有歧义（``对手`` 的 ``对`` 不是
#: 介词），必须另加前置条件，见 :func:`_trim_preposition_object`。
_SPOILER_LEAD_PRONOUNS: tuple[str, ...] = (
    "他们",
    "她们",
    "它们",
    "对方",
    "众人",
    "大家",
    "所有人",
    "那人",
    "此人",
    "他",
    "她",
    "它",
)


#: 介词对象短语的介词（``向她认错`` / ``对众人解释`` / ``朝对方警告``）。
_SPOILER_LEAD_PREPOSITIONS = "向对朝冲跟与和"


def _build_spoiler_lead_re() -> re.Pattern[str]:
    """构造「总结动词 + 可选宾语 + 可选言说后缀 + 顿号式冒号」的句尾正则。

    * ``verb``：:data:`_SPOILER_LEAD_VERBS` 里的总结动词，按长度降序以保证最长匹配；
    * ``pron2``：动词后的宾语（``反驳他`` 的 ``他``），同样按长度降序；
    * ``speech``：可选的言说后缀（``道`` / ``说`` / ``开口`` …），全部可选，
      所以 ``男子反驳他：`` 这种不带后缀的写法也能命中。

    介词对象短语（``向她`` / ``对众人``）**不放进正则**，因为「介词」这两个字
    本身可能是名词的一部分（``对手`` / ``同学`` / ``同事``），纯正则无法区分。
    这里先剥掉，交给 :func:`_trim_preposition_object` 按「对象是不是代词」
    二次判定。组与组之间允许一个 ``了``（``答应了他：``）。
    """
    verbs = "|".join(sorted(_SPOILER_LEAD_VERBS, key=len, reverse=True))
    pronouns = "|".join(sorted(_SPOILER_LEAD_PRONOUNS, key=len, reverse=True))
    suffixes = "|".join(sorted(_SPOILER_LEAD_SPEECH_SUFFIXES, key=len, reverse=True))
    pattern = (
        r"^(?P<body>.*?)"
        rf"(?P<verb>{verbs})"
        r"了?"
        rf"(?P<pron2>{pronouns})?"
        rf"(?P<speech>{suffixes})?"
        r"[：:]$"
    )
    return re.compile(pattern)


#: 句末标点：介词对象短语依附于前面的动作描写时，body 会以这些标点收尾。
_LEAD_CLAUSE_BREAKS: tuple[str, ...] = ("，", "。", "！", "？", "、", "；", "…", ",", "!", "?", ";")


def _trim_preposition_object(body: str) -> str:
    """把依附在总结动词前的「介词 + 对象」整段收敛掉。

    只删动词会留下 ``向她道：`` 这种残缺句，所以介词短语必须一起吞。但
    「介词」字本身可能只是名词的一部分（``对手`` 的 ``对``），因此分情况：

    * **宾语是代词**（``向她`` / ``对众人`` / ``朝对方``）：代词不可能出现在名词
      内部，无条件吞掉。``少年低头向她认错`` → ``少年低头``。
    * **宾语是称谓名词**（``向母亲`` / ``对掌柜``）：有歧义，只有当介词之前
      已经存在一句完整描写并以标点收尾时才认定它是介词短语。
      ``他转身，对母亲解释`` → ``他转身，``；``女孩向母亲`` 的 ``女孩`` 没有
      标点收尾，按名词成分保留，收敛成 ``女孩向母亲说道：``（语法仍然通顺）。

    :param body: 正则里位于总结动词之前的残句。
    :return: 剥掉介词短语之后的残句。
    """
    # ① 介词 + 代词：代词不可能出现在名词内部，无条件整段吞掉。
    pronouns = sorted(_SPOILER_LEAD_PRONOUNS, key=len, reverse=True)
    for pronoun in pronouns:
        for prep in _SPOILER_LEAD_PREPOSITIONS:
            suffix = f"{prep}{pronoun}"
            if body.endswith(suffix):
                return body[: -len(suffix)]
    # ② 介词 + 称谓名词：有歧义（``对手`` 的 ``对`` 不是介词），
    #    只有介词之前已是一句完整描写、并以标点收尾时才认定它是介词短语。
    for prep in _SPOILER_LEAD_PREPOSITIONS:
        pos = body.rfind(prep)
        if pos < 0:
            continue
        prefix = body[:pos]
        if not prefix or prefix[-1] not in _LEAD_CLAUSE_BREAKS:
            continue
        if len(body) - pos - 1 > 4:
            continue
        return prefix
    return body


#: 「总结动词 + 宾语 + 言说后缀 + 中文冒号」的句尾匹配器。
_SPOILER_LEAD_RE = _build_spoiler_lead_re()


#: 引导句末尾若已经自带这些开口收尾，替换时不再追加 ``说道``（避免叠词）。
_LEAD_TAIL_OPENINGS: tuple[str, ...] = (
    "说道",
    "说着",
    "说",
    "道",
    "开口",
    "回应",
    "喊道",
    "喊",
    "叫道",
    "叫",
    "问道",
    "问",
    "答道",
    "答",
)


#: 中性开口词：清洗掉总结动词之后补上的通用收尾。
_SPOILER_LEAD_NEUTRAL_TAIL = "说道"

#: 引导句没有任何主语（整句只剩「介词 + 对象 + 总结动词」）时的兜底收尾。
#:
#: ``对众人解释道：`` 整体吞掉介词短语后若直接补 ``说道``，会剩一个光秃秃的
#: ``说道：`` 开口，念出来像没说完的话；补 ``开口道`` 才是能独立成句的中性引导。
_SPOILER_LEAD_BARE_TAIL = "开口道"


def _strip_spoiler_lead(narration_text: str) -> str:
    """把一句剧透型旁白引导收敛成中性引导；不命中时原样返回。

    ``少女攥紧衣角，低声解释道：`` → ``少女攥紧衣角，低声说道：``
    ``男子反驳他：``           → ``男子说道：``
    ``少年低头向她认错道：``     → ``少年低头说道：``
    ``对众人解释道：``          → ``开口道：``

    「介词 + 对象」整体收敛掉，是**语法安全**的要求：只删动词会剩下
    ``向她道：`` 这种残缺句，把介词短语也一起吞掉才是通顺的中文。
    前面的主语与身体动作 / 神态描写（``少女攥紧衣角，低声``）一律保留。
    """
    match = _SPOILER_LEAD_RE.match(narration_text)
    if not match:
        return narration_text
    body = _trim_preposition_object(match.group("body") or "")
    if not body.strip():
        # 整句只有「介词 + 对象 + 总结动词」或「总结动词」本身，没有主语，
        # 退到能独立成句的中性引导，不留「说道：」这种半截话。
        return f"{_SPOILER_LEAD_BARE_TAIL}："
    tail = ""
    if not any(body.endswith(opening) for opening in _LEAD_TAIL_OPENINGS):
        # 上一个字是逗号 / 句号这类标点时补主语更自然：``他转身，`` → ``他转身，说道：``
        tail = _SPOILER_LEAD_NEUTRAL_TAIL
    return f"{body}{tail}："


def _beat_panel_set(beat: Any) -> set[str]:
    """这条 Beat 绑定的分镜集合（dict 与对象两种形态都支持）。"""
    if isinstance(beat, dict):
        raw = beat.get("target_panel_ids") or []
    else:
        raw = getattr(beat, "target_panel_ids", None) or []
    if isinstance(raw, str):
        raw = [raw]
    return {coerce_str(item).strip() for item in raw if coerce_str(item).strip()}


def _is_lead_beat(beat: Any) -> bool:
    """这条 Beat 是不是「旁白引导句」（旁白 + 以「：」收尾）。"""
    role = _beat_field(beat, "speaker_role").strip().lower()
    if role and role not in _NARRATOR_ROLES:
        return False
    text = _beat_field(beat, "narration_text").strip()
    return bool(text) and text.endswith(("：", ":"))


def _next_dialogue_index(beats: Sequence[Any], index: int) -> int:
    """往后找紧邻的角色台词 Beat 的下标；找不到返回 ``-1``。

    Patch v4.82：中间允许夹**一条旁白引导句**——「旁白总结句 → 引导句 → 台词」
    这种三连结构里，总结句的下一条不是台词，v4.65 / v4.68 的触发条件会双双落空，
    于是「旁白提前把角色要说的话总结」原样留在成片里。跨过引导句看，漏网就补上了。
    """
    for offset in (1, 2):
        position = index + offset
        if position >= len(beats):
            return -1
        if _is_character_dialogue_beat(beats[position]):
            return position
        if offset == 1 and not _is_lead_beat(beats[position]):
            return -1
    return -1


def _is_character_dialogue_beat(beat: Any) -> bool:
    """这条 Beat 是不是「角色当场开口说的台词」。

    拆分链路（Patch v3.2 Patch 12）之后，台词 Beat 满足两条：``speaker_role``
    不是旁白，且正文里带中文双引号。两条都要，缺一条就按「不是角色台词」处理，
    宁可漏清洗也不误伤纯叙述句。
    """
    role = _beat_field(beat, "speaker_role").strip().lower()
    if not role or role in _NARRATOR_ROLES:
        return False
    return _QUOTED_SPEECH_RE.search(_beat_field(beat, "narration_text")) is not None


def sanitize_spoiler_dialogue_leads(
    beats: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """清掉「旁白引导句提前总结 / 剧透紧随其后台词」的写法。

    Patch v4.65：Stage 4 的通用提示词已经禁止这类写法，但模型仍会写出
    ``角色A道歉道：`` 紧接 ``“对不起！”`` 这种「先下结论再念台词」的引导句。
    提示词是软约束，这里是**确定性兜底**：命中就收敛成中性开口词，让台词
    自己交代立场。

    触发条件（四条全部满足才动，缺一不可）：

    1. 本 Beat 的 ``speaker_role`` 属于旁白（:data:`_NARRATOR_ROLES`）；
    2. ``narration_text`` 以中文冒号 ``：``（或半角 ``:``）收尾；
    3. 句尾命中 :data:`_SPOILER_LEAD_VERBS` 里的总结型言说动词
       （可带介词对象短语、宾语、言说后缀），这是高置信特征；
    4. **紧接着的下一条 Beat 是角色台词**（:func:`_is_character_dialogue_beat`）。

    只改 ``narration_text``。**不动** ``speaker_role`` / ``speaker_gender`` /
    ``pause_after_ms`` / ``tts_text``——说话人归属由对话拆分与说话人继承链路
    决定，清洗发生在它之后、顺位校验之前，不能反过来影响它。Patch v4.50 规定
    Stage 4 保持 ``tts_text=None``，这里也不派生送音文本。

    不处理的情况（原样返回，一个字都不改）：

    * 不带冒号收尾的叙述句（``他拒绝了对方的提议。``——没有对白气泡的纯叙事）；
    * 后面不紧跟角色台词的引导句（下一句是旁白 / 已经是最后一条）；
    * 中性开口词与神态语气描写（``平静说道：`` / ``低声说：`` / ``冷笑一声：``
      / ``怒骂：`` / ``咬牙开口：``）——它们说的是「怎么说的」，不是「说了什么」；
    * 长尾句式 ``角色A向对方解释了事情的来龙去脉：“……”``：宾语是自由描写，
      正则无法在不误伤的前提下覆盖，交给提示词层禁止（见
      ``prompts/story_draft.md`` 铁律一点九）。

    :param beats: 已完成「拆分 → 去重 → 话轮状态机 → 说话人继承」的 Beat 序列。
    :return: 新列表（Beat 为浅拷贝），顺序与 ``beat_id`` 不变。
    """
    if not beats:
        return []
    result: list[dict[str, Any]] = []
    for index, raw in enumerate(beats):
        if not isinstance(raw, dict):
            continue
        beat = dict(raw)
        narration = coerce_str(beat.get("narration_text"))
        role = coerce_str(beat.get("speaker_role")).strip().lower()
        if (
            narration
            and role in _NARRATOR_ROLES
            and narration.rstrip().endswith(("：", ":"))
            and _SPOILER_LEAD_RE.match(narration.strip())
            and index + 1 < len(beats)
            and _is_character_dialogue_beat(beats[index + 1])
        ):
            cleaned = _strip_spoiler_lead(narration.strip())
            if cleaned != narration:
                beat["narration_text"] = cleaned
        result.append(beat)
    return result


#: Patch v4.68：句末标点里属于「陈述式先行转述」的收尾（。！？ 都可能是句号陈述句）。
_SPOILER_PARAPHRASE_SENTENCE_ENDS: tuple[str, ...] = ("。", "！", "？", "!", "?")

#: Patch v4.68：小句分隔符（用于定位「句尾最后一个小句」）。
_SPOILER_PARAPHRASE_CLAUSE_ENDS = _LEAD_CLAUSE_BREAKS

#: Patch v4.68：做代词宾语判定的指代听话人的词（长词优先）。
_SPOILER_PARAPHRASE_PRONOUN_OBJECTS: tuple[str, ...] = (
    "所有人",
    "他们",
    "她们",
    "对方",
    "众人",
    "大家",
    "他",
    "她",
)

#: Patch v4.68：「否定 / 未果 / 未发生」语义标记——命中就绝对放行，绝不裁剪。
#:
#: 它们修饰剧透动词时说明这句话讲的是「没说出来 / 没发生」，不是把台词
#: 内容提前总结掉，裁剪只会把正常叙事改坏。
_SPOILER_PARAPHRASE_NEGATIONS: tuple[str, ...] = (
    "没有",
    "没能",
    "未能",
    "没",
    "未",
    "不敢",
    "不想",
    "不愿",
    "懒得",
    "却没",
    "并没",
    "并不",
    "不曾",
    "未曾",
)

#: Patch v4.68：整句级别的「未果」标记——出现在小句里就直接放行整句。
_SPOILER_PARAPHRASE_CLAUSE_NEGATIONS: tuple[str, ...] = (
    "话到嘴边",
    "咽了回去",
    "没说出口",
    "欲言又止",
    "没人相信",
    "没人愿意",
    "无人相信",
    "本想",
)

#: Patch v4.68：中性开口词——小句里有它、且没有总结动词，就认定为「只说表演」。
_SPOILER_PARAPHRASE_NEUTRAL_MARKERS: tuple[str, ...] = (
    "开口说道",
    "说",
    "道",
    "开口",
    "回应",
    "喊",
    "叫",
    "问",
    "答",
    "讲",
)

#: Patch v4.68：裁剪后悬空在「副词 / 语气修饰词」上的句尾——补中性开口词收口。
_SPOILER_PARAPHRASE_DANGLING_TAILS: tuple[str, ...] = (
    "小声",
    "低声",
    "大声",
    "高声",
    "轻声",
    "柔声",
    "沉声",
    "冷声",
    "颤声",
    "哑声",
    "厉声",
    "哽咽",
    "哭着",
    "笑着",
    "冷冷",
    "淡淡",
    "缓缓",
    "慢慢",
    "轻轻",
    "认真",
    "平静",
    "沉默",
    "咬着牙",
    "咬着唇",
    "深吸一口气",
)

#: Patch v4.68：做「实词重合」判定时要剔除的代词 / 虚词。
#:
#: 这些词几乎出现在任何一句话里（``对方`` / ``自己`` / ``知道``），拿它们当
#: 「与下一句台词内容相同」的证据会把正常叙事全部误判成剧透。
_SPOILER_PARAPHRASE_STOP_TOKENS: tuple[str, ...] = (
    "所有人",
    "对方",
    "众人",
    "大家",
    "自己",
    "这里",
    "那里",
    "什么",
    "怎么",
    "一下",
    "知道",
    "他们",
    "她们",
    "我们",
    "你们",
    "他",
    "她",
    "它",
    "我",
    "你",
    "的",
    "了",
    "着",
    "过",
    "是",
    "在",
    "就",
    "都",
    "也",
    "又",
    "还",
    "很",
    "不",
    "没",
    "把",
    "被",
    "让",
    "给",
    "和",
    "与",
    "跟",
    "对",
    "向",
    "朝",
    "冲",
    "这",
    "那",
    "个",
    "些",
)


def _split_last_clause(text: str) -> tuple[str, str]:
    """把一句话拆成「前缀（含分隔符） + 最后一个小句」。"""
    cut = -1
    for index in range(len(text) - 1, -1, -1):
        if text[index] in _SPOILER_PARAPHRASE_CLAUSE_ENDS:
            cut = index
            break
    if cut < 0:
        return "", text
    return text[: cut + 1], text[cut + 1 :]


def _spoiler_verb_positions(clause: str) -> list[tuple[int, str]]:
    """列出小句里每个总结动词出现的位置（按位置升序、同位置长词优先）。"""
    hits: list[tuple[int, str]] = []
    for verb in _SPOILER_LEAD_VERBS:
        start = 0
        while True:
            pos = clause.find(verb, start)
            if pos < 0:
                break
            hits.append((pos, verb))
            start = pos + 1
    hits.sort(key=lambda item: (item[0], -len(item[1])))
    return hits


def _content_ngrams(text: str, max_len: int = 6) -> set[str]:
    """取一段文本的 2~6 字「实词 n 元组」（先剔除代词与虚词）。"""
    cleaned = text
    for token in sorted(
        _SPOILER_PARAPHRASE_STOP_TOKENS, key=len, reverse=True
    ):
        cleaned = cleaned.replace(token, "\n")
    separators = "".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS + ("：", ":", "”", "“"))
    grams: set[str] = set()
    for segment in cleaned.split("\n"):
        segment = segment.strip(separators)
        if len(segment) < 2:
            continue
        for size in range(2, min(max_len, len(segment)) + 1):
            for start in range(0, len(segment) - size + 1):
                grams.add(segment[start : start + size])
    return grams


def _shares_content_with_line(rest: str, next_text: str) -> bool:
    """条件 A：剧透尾巴与下一条台词存在 >= 2 字的实词重合。"""
    if not rest or not next_text:
        return False
    return bool(_content_ngrams(rest) & _content_ngrams(next_text))


def _spoiler_rest_is_high_confidence(
    rest: str, next_text: str, verb: str = "", *, relaxed: bool = False
) -> bool:
    """判断「总结动词之后那段尾巴」是不是高置信的台词内容转述。

    只认两类，宁可漏也不误伤：

    * 条件 B：总结动词直接带代词宾语 + 2 字以上谓语 / 祈使从句
      （``请求对方先离开`` / ``警告他别靠近``），或直接带 ``说/道/称/表示/自己``
      + 从句（``道歉说自己不是故意的``）；
    * 条件 A：尾巴与下一条台词有 >= 2 字的实词重合（``先离开`` / ``原谅``）。

    ``他拒绝了对方的提议。`` 这类「动词 + 了 + 代词 + 的 + 名词」会被两条条件
    同时挡下：代词后面紧跟 ``的`` 不算从句，名词短语又与下一句无重合。
    """
    rest = rest.strip("".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS + ("：", ":", " ”", "“")))
    rest = rest.strip()
    if not rest:
        return False
    # Patch v4.82：同格硬规则的放宽分支——旁白与该格台词共用同一格画面时，
    # 「转述型动词 + >=3 字宾语」即判定为提前转述（不同格仍走下面两条高置信）。
    if relaxed and verb in _SPOILER_TRANSCRIBE_VERBS:
        # 「自己的失败」这类「代词 + 的 + 名词」是状态描述，不是台词转述，放过。
        if any(
            rest.startswith(pronoun + "的")
            for pronoun in _SPOILER_PARAPHRASE_PRONOUN_OBJECTS + ("自己",)
        ):
            return False
        return len(rest) >= 3
    # 条件 B①：代词宾语 + 谓语 / 从句。代词后紧跟「的 + 名词」是无剧透的名词短语，放过。
    for pronoun in _SPOILER_PARAPHRASE_PRONOUN_OBJECTS:
        if rest.startswith(pronoun):
            tail = rest[len(pronoun) :]
            if len(tail) >= 2 and not tail.startswith("的"):
                return True
            if len(tail) < 2:
                # ``少年挽留她`` / ``角色A安抚她``：词表里的动词全是「说了什么」的
                # 总结词（挽留 / 安抚 / 警告 …），不存在对应的物理动作；宾语说完
                # 就收尾，说明这句话已经把台词的诉求讲完了。带从句的另按下面判。
                return True
    # 条件 B②：总结动词直接带「说 / 道 / 称 / 表示 / 自己 + 从句」。
    for cue in ("说", "道", "称", "表示", "自己"):
        if rest.startswith(cue):
            tail = rest[len(cue) :]
            if len(tail) >= 2 and not tail.startswith(("的", "了")):
                return True
    # 条件 A：与下一句台词有实词重合。
    return _shares_content_with_line(rest, next_text)


def _spoiler_tail_start(clause: str, next_text: str, *, relaxed: bool = False) -> int:
    """返回小句里「剧透尾巴」的起始下标；没有高置信命中返回 ``-1``。"""
    if any(marker in clause for marker in _SPOILER_PARAPHRASE_CLAUSE_NEGATIONS):
        return -1
    for pos, verb in _spoiler_verb_positions(clause):
        if pos and clause[pos - 1] in "的地得":
            # ``他拒绝了对方的提议`` / ``她的解释`` / ``这个决定``——动词在这里
            # 作名词用（被定语修饰），不是「把台词内容总结一遍」，必须放过。
            continue
        window = clause[max(0, pos - 4) : pos]
        if any(negation in window for negation in _SPOILER_PARAPHRASE_NEGATIONS):
            continue
        rest = clause[pos + len(verb) :]
        saw_aspect = rest.startswith(("了", "过"))
        if saw_aspect:
            rest = rest[1:]
        if not rest.strip() and not saw_aspect:
            # ``角色A安抚她，低声说：``——总结动词（连同宾语）直接收尾，没有从句，
            # 但「安抚/警告/挽留」这类词本身就在预告台词的性质，仍属剧透引导。
            # 带 ``了`` / ``过`` 的（``他终于承认了。``）更像完成态叙事，放过。
            return pos
        if _spoiler_rest_is_high_confidence(rest, next_text, verb, relaxed=relaxed):
            return pos
    return -1


def _is_neutral_lead_clause(clause: str) -> bool:
    """小句是不是「只写表演」的中性引导（``低声说`` / ``开口道``）。"""
    body = clause.strip().rstrip("：:")
    if not body:
        return False
    if _spoiler_verb_positions(body):
        return False
    return any(marker in body for marker in _SPOILER_PARAPHRASE_NEUTRAL_MARKERS)


#: 真正的谓语标记：出现任意一个就说明这个小句在讲「做了什么」，
#: 不能把它当纯主语再补 ``开口道``。刻意**不含代词**——``她`` / ``他`` 只是主语。
_SUBJECT_ONLY_PREDICATE_MARKERS: tuple[str, ...] = (
    "着",
    "了",
    "过",
    "把",
    "被",
    "让",
    "给",
    "在",
    "是",
    "说",
    "看",
    "想",
    "要",
    "会",
    "能",
    "来",
    "去",
    "走",
    "站",
    "坐",
    "躺",
    "低",
    "抬",
    "转",
    "回",
    "拿",
    "放",
    "抓",
    "拉",
    "推",
    "开",
    "关",
    "笑",
    "哭",
    "叹",
)


def _is_subject_only(body: str) -> bool:
    """这段前缀是不是「只有主语、没有谓语」（``角色A`` / ``她`` / ``少年``）。"""
    if not body or any(body.endswith(t) for t in _SPOILER_PARAPHRASE_DANGLING_TAILS):
        return False
    return not any(marker in body for marker in _SUBJECT_ONLY_PREDICATE_MARKERS)


def _classify_lead_prefix(prefix: str) -> str:
    """裁剪后剩下的前缀属于哪一类：``empty`` / ``subject`` / ``dangling`` / ``actions``。"""
    body = prefix.strip().rstrip("".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS))
    if not body:
        return "empty"
    if any(body.endswith(tail) for tail in _SPOILER_PARAPHRASE_DANGLING_TAILS):
        return "dangling"
    if body.endswith("地"):
        return "dangling"
    if len(body) <= 5 and _is_subject_only(body):
        # 整句只剩一个短主语（``角色A`` / ``她`` / ``道振``）：
        # 后面直接接开口词会只剩半截话，必须补 ``开口道`` 才念得通。
        return "subject"
    return "actions"


def _close_spoiler_paraphrase_prefix(prefix: str, ending: str) -> str:
    """把裁剪后的前缀收口成一句能独立念的中文。"""
    body = _trim_preposition_object(
        prefix.strip().rstrip("".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS))
    ).strip()
    kind = _classify_lead_prefix(body)
    if kind == "empty":
        return f"{_SPOILER_LEAD_BARE_TAIL}："
    if kind == "subject":
        return f"{body}{_SPOILER_LEAD_BARE_TAIL}："
    if kind == "dangling":
        return f"{body}{_SPOILER_LEAD_NEUTRAL_TAIL}："
    return f"{body}{ending or '。'}"


def _strip_spoiler_paraphrase(
    narration_text: str, next_text: str, *, same_panel: bool = False
) -> str:
    """把「先行转述台词的旁白」收敛成「只写画面」；不命中时原样返回。

    Patch v4.68 的两类绕过 v4.65 的写法：

    * **句号陈述句**：``角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。``
      → ``角色A已经窜到墙边抱着脑袋，背对着所有人。``
    * **冒号前嵌套剧透子句**：``角色A请求对方先离开，低声说：``
      → ``角色A低声说：``
    """
    text = narration_text.strip()
    if not text:
        return narration_text
    # ① 冒号收尾：小句本身是中性引导，剧透藏在它前面的那个小句里。
    if text.endswith(("：", ":")):
        body = text.rstrip("：:").rstrip()
        head, last_clause = _split_last_clause(body)
        if not _is_neutral_lead_clause(last_clause):
            return narration_text
        head_core = head
        separator = ""
        while head_core and head_core[-1] in _SPOILER_PARAPHRASE_CLAUSE_ENDS:
            separator = head_core[-1] + separator
            head_core = head_core[:-1]
        if not head_core:
            return narration_text
        _head_pre, head_last = _split_last_clause(head_core)
        # 剧透子句不一定紧贴着开口词（``少年挽留她，声音发抖，低声说：``），
        # 但也不许无限往前找：最多回看两小句，且每一句都要过高置信判定。
        pos = _spoiler_tail_start(head_last, next_text, relaxed=same_panel)
        clause_start = len(head_core) - len(head_last)
        scan_prefix = head_core[:clause_start]
        for _ in range(3):
            if pos >= 0 or not scan_prefix:
                break
            _outer, prev_clause = _split_last_clause(
                scan_prefix.rstrip("".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS))
            )
            if not prev_clause:
                break
            prev_pos = _spoiler_tail_start(prev_clause, next_text, relaxed=same_panel)
            if prev_pos >= 0:
                pos = len(scan_prefix.rstrip("".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS))) - len(
                    prev_clause
                ) + prev_pos
                clause_start = 0
                break
            scan_prefix = _outer
        if pos < 0:
            return narration_text
        kept_head = head_core[:clause_start] + head_core[clause_start:][:pos]
        # 动词前的介词短语是它的状语（``女孩红着脸向他表白`` 的 ``向他``），
        # 只删动词会剩下「女孩红着脸向他」这种半截话，必须一起吞。
        raw_prefix = _trim_preposition_object(
            kept_head.strip().rstrip("".join(_SPOILER_PARAPHRASE_CLAUSE_ENDS))
        ).strip()
        neutral_clause = last_clause.strip()
        kind = _classify_lead_prefix(raw_prefix)
        if kind == "empty" or (kind == "dangling" and separator):
            # 前面整句都在转述台词，或只剩一个没说完的状语：让中性开口词自己成句。
            return f"{neutral_clause}："
        if kind == "subject":
            # ``角色A`` 这种短主语直接接到开口词前，不再补逗号/「开口道」。
            return f"{raw_prefix}{neutral_clause}："
        if raw_prefix.endswith(_SPOILER_PARAPHRASE_CLAUSE_ENDS):
            return f"{raw_prefix}{neutral_clause}："
        joiner = separator or "，"
        return f"{raw_prefix}{joiner}{neutral_clause}："
    # ② 句号 / 感叹号收尾：剧透藏在最后一个陈述小句里。
    if text[-1] not in _SPOILER_PARAPHRASE_SENTENCE_ENDS:
        return narration_text
    ending = text[-1]
    body = text[:-1]
    head, last_clause = _split_last_clause(body)
    pos = _spoiler_tail_start(last_clause, next_text, relaxed=same_panel)
    if pos < 0:
        return narration_text
    prefix = _close_spoiler_paraphrase_prefix(head + last_clause[:pos], ending)
    return prefix


def sanitize_spoiler_dialogue_paraphrases(
    beats: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """清掉「旁白先把台词内容转述一遍、下一句才念原话」的剧透写法。

    Patch v4.68：v4.65 只拦「总结动词 + 冒号」的引导句，模型改用下面两种写法
    就绕过了兜底——

    * ``角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。`` 紧接
      ``“你可以……先离开这里吗……”``（句号陈述句 + 动作带出对白意图）；
    * ``角色A请求对方先离开，低声说：`` 紧接 ``“能先离开吗？”``
      （剧透子句 + 逗号 + 中性引导）。

    这条链路与 :func:`sanitize_spoiler_dialogue_leads` 互补：v4.65 管「冒号收尾
    的总结动词」，v4.68 管「句尾的转述从句」与「冒号前的嵌套剧透」。

    触发条件（全部满足才动）：

    1. 本 Beat 的 ``speaker_role`` 属于旁白（:data:`_NARRATOR_ROLES`）；
    2. **紧邻的下一条 Beat 是角色台词**（:func:`_is_character_dialogue_beat`）；
    3. 句尾小句命中高置信剧透尾巴（见 :func:`_spoiler_rest_is_high_confidence`）。

    绝对放行（原样返回，一个字都不改）：

    * 否定 / 未果 / 未发生的句子（``他本想解释，却话到嘴边没说出口。``）；
    * ``动词 + 了/过 + 代词 + 的 + 名词短语`` 这类无剧透从句且与下一句无实词重合
      （``他拒绝了对方的提议。`` / ``少年沉默了很久，终于承认了自己的失败。``）；
    * 纯物理动作句、后面不跟台词的句子、以及 v4.65 全部纯叙事基线例句；
    * 角色自己说的话（``speaker_role`` 非旁白）。

    只改 ``narration_text``。**不动** ``speaker_role`` / ``speaker_gender`` /
    ``target_panel_ids`` / ``motion`` / ``pause_after_ms`` / ``tts_text``，
    Beat 数量与顺序也不变。

    :param beats: 已完成「拆分 → 去重 → 话轮状态机 → 说话人继承」的 Beat 序列。
    :return: 新列表（Beat 为浅拷贝），顺序与 ``beat_id`` 不变。
    """
    if not beats:
        return []
    result: list[dict[str, Any]] = []
    for index, raw in enumerate(beats):
        if not isinstance(raw, dict):
            continue
        beat = dict(raw)
        narration = coerce_str(beat.get("narration_text")).strip()
        role = coerce_str(beat.get("speaker_role")).strip().lower()
        if narration and role in _NARRATOR_ROLES:
            dialogue_index = _next_dialogue_index(beats, index)
            if dialogue_index >= 0:
                next_text = _beat_field(beats[dialogue_index], "narration_text")
                # Patch v4.82：同格硬规则落到代码——旁白与该格台词**共用同一格画面**时，
                # 旁白绝不允许转述这格气泡里的台词语义，只准交代画面动作与眼神。
                # 同格时对「转述型动词」放宽判定（转述动词 + >=3 字宾语即算命中），
                # 不同格仍走原来的高置信两条，误伤面不扩大。
                same_panel = bool(
                    _beat_panel_set(beat) & _beat_panel_set(beats[dialogue_index])
                )
                cleaned = _strip_spoiler_paraphrase(
                    narration, next_text, same_panel=same_panel
                )
                if cleaned and cleaned != narration:
                    beat["narration_text"] = cleaned
        result.append(beat)
    return result


#: 文言过渡 / 省略词：出现在句首或句尾即认为是电报式缩写，属高置信特征。
_TELEGRAPH_CLASSICAL_CUES: tuple[str, ...] = (
    "片刻后",
    "良久",
    "旋即",
    "言罢",
    "须臾",
    "俄顷",
    "见状遂行",
    "遂行",
    "俄而",
)

#: 口语标记：出现任意一个就说明这句有主谓 / 口语结构，立即放过。
#:
#: 表里每个字都必须是「名词块里几乎不会出现」的虚词或常用动词，
#: 否则会把 ``她没说话。`` ``他愣住了。`` 这类正常短句误判成电报。
_TELEGRAPH_VERBAL_MARKERS: tuple[str, ...] = (
    "了",
    "着",
    "过",
    "的",
    "地",
    "得",
    "是",
    "在",
    "把",
    "被",
    "让",
    "给",
    "就",
    "都",
    "很",
    "又",
    "还",
    "也",
    "不",
    "没",
    "忽然",
    "突然",
    "一下",
    "这",
    "那",
    "他",
    "她",
    "它",
    "我",
    "你",
    "谁",
    "来",
    "去",
    "走",
    "说",
    "看",
    "想",
    "要",
    "会",
    "能",
)

#: 句末标点：比对地点标签前先剥掉。
_TELEGRAPH_SENTENCE_ENDS = "。！？；，…、"

#: 无主语的「只问一句：」式引导。**只在旁白引导句上**兜底收敛。
_TELEGRAPH_FRAGMENT_LEAD_RE = re.compile(
    r"^(只问一句|只问两句|只说一句|只答一句|只回一句|仅答二字)[：:]$"
)

#: 这类电子引导收敛后补的开口词（表里没有的用语统一退到兜底）。
_TELEGRAPH_LEAD_OPENINGS: dict[str, str] = {
    "只问一句": "开口问道",
    "只问两句": "开口问道",
    "只说一句": "开口说道",
    "只答一句": "开口答道",
    "只回一句": "开口回道",
    "仅答二字": "开口答道",
}

#: 表里没有的电报引导，统一补这个能独立成句的中性开头。
_TELEGRAPH_LEAD_FALLBACK = "开口道"

#: 纯中文地点标签的字数范围（``scene_split.md`` 定义 ``location`` 为 4~12 字，
#: 这里放宽下限到 2，兼容「天台」「病房」这类短标签）。
_LOCATION_LABEL_MIN_CHARS = 2
_LOCATION_LABEL_MAX_CHARS = 12

#: 「时间前缀 + 地点标签」里允许的时间前缀最大字数。
_TELEGRAPH_LOCATION_PREFIX_MAX_CHARS = 4

#: 纯中文判定：地点标签必须是整串汉字。
_HAN_TEXT_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def _is_telegraphic_fragment(
    narration_text: str, locations: Iterable[str] = ()
) -> bool:
    """这句旁白是不是「照抄地点标签 / 文言电报」的碎片。

    Patch v4.66：提示词层已禁止，这里是**不修改任何 Beat** 的体检判定，
    只用于告警日志。判定刻意收紧，宁可放过也不误伤：

    1. **文言过渡词**：整句就是 ``片刻后。`` ``良久。`` 这类（高置信）；
    2. **照抄分幕地点标签**：整句 = 若干个时间前缀字 + 某个真实
       ``location``（``黄昏巷弄。`` / ``深夜医院。``），且前缀里没有任何
       口语标记。地点列表由调用方从当前分幕表传入，**不写死任何作品地名**。

    正常的短情绪句 ``门忽然开了。`` / ``他愣住了。`` / ``她没说话。``
    要么含口语标记、要么不是地点标签，一律不命中。
    """
    text = narration_text.strip()
    if not text:
        return False
    body = text.rstrip(_TELEGRAPH_SENTENCE_ENDS)
    if not body:
        return False

    # 1) 文言过渡词：整句（剥标点后）就是这个词本身。
    if body in _TELEGRAPH_CLASSICAL_CUES:
        return True

    # 2) 照抄地点标签。要求点列表里有真实地点，绝不凭空猜地名。
    if any(marker in body for marker in _TELEGRAPH_VERBAL_MARKERS):
        return False
    for raw_location in locations:
        label = raw_location.strip()
        if not label or not _HAN_TEXT_RE.match(label):
            continue
        if not (_LOCATION_LABEL_MIN_CHARS <= len(label) <= _LOCATION_LABEL_MAX_CHARS):
            continue
        if body == label:
            return True
        if not body.endswith(label):
            continue
        prefix = body[: -len(label)]
        if len(prefix) <= _TELEGRAPH_LOCATION_PREFIX_MAX_CHARS:
            return True
    return False


def flag_telegraphic_fragments(
    beats: Sequence[dict[str, Any]],
    *,
    locations: Iterable[str] = (),
) -> list[tuple[int, str]]:
    """挑出「口语电报碎片」用于告警，**不修改任何 Beat**。

    Patch v4.66：提示词层的口语化铁律是概率性约束，模型偶尔仍会写
    ``黄昏巷弄。`` 这种照抄地点标签的碎片。这里只做**不阻断主流程**的
    体检，返回 ``(index, narration_text)``，由调用方决定怎么记日志——
    不在这里收敛，因为地名 / 时间的正确口语化写法必须由模型重写，
    确定性替换只会产出机械句式。

    :param beats: 已完成拆分与清洗的 Beat 序列。
    :param locations: 当前分幕的 ``location`` 列表（判定「照抄标签」用）。
    :return: 命中碎片的下标与原文（按顺序）。
    """
    labels = [str(item) for item in locations if str(item or "").strip()]
    hits: list[tuple[int, str]] = []
    for index, raw in enumerate(beats):
        if not isinstance(raw, dict):
            continue
        narration = coerce_str(raw.get("narration_text"))
        if narration and _is_telegraphic_fragment(narration, labels):
            hits.append((index, narration))
    return hits


def sanitize_telegraphic_leads(
    beats: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把「只问一句：」「仅答二字：」这类无主语电报引导收敛成口语开头。

    Patch v4.66：这类写法有两个毛病——**没有主语**（不知道是谁在问），
    而且**提前数出台词的内容量**（「只问一句」等于剧透"下一句很短"）。
    提示词层已经禁止，这里是确定性兜底。触发条件比
    :func:`sanitize_spoiler_dialogue_leads` **更严**，只在能 100% 确定
    「这是一句引导、且后面紧跟角色台词」时才动：

    1. 本 Beat 的 ``speaker_role`` 属于旁白；
    2. ``narration_text`` **整句**就是黑名单里的电报引导（整句匹配，非子串）；
    3. 紧接着的下一条 Beat 是角色引号台词。

    只改 ``narration_text``，其余字段原样带过。返回新列表（Beat 浅拷贝）。
    """
    if not beats:
        return []
    result: list[dict[str, Any]] = []
    for index, raw in enumerate(beats):
        if not isinstance(raw, dict):
            continue
        beat = dict(raw)
        narration = coerce_str(beat.get("narration_text")).strip()
        role = coerce_str(beat.get("speaker_role")).strip().lower()
        match = _TELEGRAPH_FRAGMENT_LEAD_RE.match(narration)
        if (
            match
            and role in _NARRATOR_ROLES
            and index + 1 < len(beats)
            and _is_character_dialogue_beat(beats[index + 1])
        ):
            opening = _TELEGRAPH_LEAD_OPENINGS.get(match.group(1), _TELEGRAPH_LEAD_FALLBACK)
            beat["narration_text"] = f"{opening}："
        result.append(beat)
    return result


def split_mixed_quote_beats(
    beats: Sequence[dict[str, Any]],
    *,
    characters: Sequence[CharacterProfile] | None = None,
    default_pause_after_ms: int = 160,
) -> list[dict[str, Any]]:
    """确定性拆分「引号外旁白 + 引号内对白」混写的 Beat。

    Patch v3.2 Patch 12：模型经常把 ``道振说：“……”`` 写成同一条 Beat，
    结果要么「角色自己念引导词」，要么「旁白把台词念完」。这里在落盘前
    100% 拆成两条连续 Beat：

    * 引号外旁白 → ``speaker_role="narrator"``、``pause_after_ms=60``
      （念完引导词立刻接角色声音）；
    * 引号内对白 → 字幕保留 ``“…”``、送音文本剥掉外层引号，
      ``speaker_role`` 填说话人姓名、``speaker_gender`` 自动补全。

    整条本来就是纯引号对白时不做拆分，只归属角色并剥掉引号。
    所有子 Beat 共享同一组 ``target_panel_ids``（画面稳住不跳），
    并按新顺序重新编号 ``b1, b2, …``。

    Patch v4.0 Patch 18：不是所有引号都是台词。叙述句里作名词 / 代称的
    引号短语（``继母恶毒地让他们带着这个“孤儿”立刻离开。`` 里的 ``“孤儿”``）
    会并回引导文本，保留双引号给字幕，不再把一句话劈成三条支离破碎的
    Beat；判定规则见 :func:`_is_spoken_quote_segment`。
    """
    gender_index = _character_gender_index(characters)
    result: list[dict[str, Any]] = []
    for raw in beats:
        if not isinstance(raw, dict):
            continue
        beat = dict(raw)
        narration = normalize_dialogue_quotes(coerce_str(beat.get("narration_text")))
        beat["narration_text"] = narration
        matches = list(_QUOTED_SPEECH_RE.finditer(narration))
        if not matches:
            # 没有引号的普通 Beat：只补齐说话人性别（角色表里有名字就按表补）。
            beat["speaker_gender"] = _resolve_speaker_gender(
                coerce_str(beat.get("speaker_role")),
                gender_index,
                coerce_str(beat.get("speaker_gender")),
            )
            result.append(beat)
            continue

        # 按引号边界切段：(kind, text, lead_before)
        # lead_before = 该引号段之前紧邻的引号外文本（没有则为 ""），
        # 用来判断这段台词是不是有独立的引导词（「继母指着…骂：」）。
        lead_parts: list[str] = []
        cursor = 0
        for match in matches:
            lead_parts.append(narration[cursor : match.start()])
            cursor = match.end()
        lead_parts.append(narration[cursor:])
        lead_in = "".join(lead_parts)
        # Patch v4.50：Stage 4 一律不预填 tts_text。
        # 送音文本只由 Stage 4B「AI 一键校正」或审核台人工编辑写入；
        # S5 会在送音阶段兜底剥除对白引号，因此这里不需要再派生送音文本。
        try:
            pause = int(beat.get("pause_after_ms"))
        except (TypeError, ValueError):
            pause = default_pause_after_ms

        # Patch v4.0 Patch 18：逐段判断引号是不是「角色真的开口说的话」。
        # 叙述句里作名词 / 代称的引号短语（「这个“孤儿”」）不是台词，
        # 直接并回引导文本，不再单开子 Beat。
        spoken_flags = [
            _is_spoken_quote_segment(
                match.group(1),
                lead_parts[index],
                lead_parts[index + 1],
                full_lead_in_len=len(lead_in.strip()),
            )
            for index, match in enumerate(matches)
        ]

        if len(lead_in.strip()) < 2:
            # 纯引号对白：整体归属对应角色，只剥外层引号 + 补角色信息。
            inner = "".join(match.group(1) for match in matches).strip()
            speaker_role = _pick_speaker_role(beat, lead_in, gender_index)
            beat["speaker_role"] = speaker_role
            beat["speaker_gender"] = _resolve_speaker_gender(
                speaker_role, gender_index, coerce_str(beat.get("speaker_gender"))
            )
            if inner:
                # Patch v4.50：拆分出的纯引号对白不预填送音文本。
                beat["tts_text"] = None
            result.append(beat)
            continue

        segments: list[tuple[str, str, str]] = []
        pending_lead = ""
        for index, match in enumerate(matches):
            pending_lead += lead_parts[index]
            if spoken_flags[index]:
                segments.append(("lead", pending_lead, ""))
                segments.append(("quote", match.group(1), pending_lead))
                pending_lead = ""
                continue
            # 句中嵌入的引用词：并回引导文本，双引号保留给字幕。
            pending_lead += match.group(0)
        pending_lead += lead_parts[len(matches)]
        if pending_lead:
            segments.append(("lead", pending_lead, ""))

        speaker_role = _pick_speaker_role(beat, lead_in, gender_index)
        prev_quote_role = ""
        for kind, text, lead_before in segments:
            if kind == "lead":
                lead_text = text.strip()
                if not lead_text:
                    continue
                child = dict(beat)
                child["narration_text"] = lead_text
                # Patch v4.50：引导句同样不预填送音文本。
                child["tts_text"] = None
                child["speaker_role"] = "narrator"
                child["speaker_gender"] = "unknown"
                child["pause_after_ms"] = 60
                result.append(child)
                continue
            inner = text.strip()
            if not inner:
                continue
            if lead_before.strip():
                # 这段台词有独立引导词（「继母指着…骂：」）→ 按引导词认人。
                role = _pick_speaker_role(beat, lead_before, gender_index)
            else:
                # 紧跟在另一段引号后面（「…！”“立刻带着…！”」）→ 同一人接着说。
                role = prev_quote_role or speaker_role
            # Patch v3.4 Patch 17：心理独白保留旁白。
            #
            # 引号前导文本命中心理活动关键词（「他心想：…」「他心里盘算…」）时，
            # 引号里的是心里话而不是角色开口，保持旁白声线朗读，不切角色音色。
            thought_lead = lead_before if lead_before.strip() else lead_in
            if is_psychological_lead(thought_lead):
                role = "narrator"
            elif (
                not lead_before.strip()
                and quote_char_count(inner) < MIN_DIALOGUE_CHARS
            ):
                # 短促拟声（「嗯？」「……！」）没有说话人：没有引导词时留在旁白声线，
                # 也不继承上一段引号的角色。有明确引导词的短句（「道振说：“别怕。”」）
                # 仍归该角色——Patch v3.2 的旧契约不变。
                role = "narrator"
            if role != "narrator":
                # 只有认出了具体角色才记住他（心理独白不参与「同一人接着说」推断）。
                prev_quote_role = role
            child = dict(beat)
            child["narration_text"] = f"“{inner}”"
            # Patch v4.50：对白子句不预填送音文本（引号由 S5 兜底剥除）。
            child["tts_text"] = None
            child["speaker_role"] = role
            if role == "narrator":
                child["speaker_gender"] = "unknown"
            else:
                child["speaker_gender"] = _resolve_speaker_gender(
                    role, gender_index, coerce_str(beat.get("speaker_gender"))
                )
            child["pause_after_ms"] = pause
            result.append(child)

    for index, beat in enumerate(result, start=1):
        beat["beat_id"] = f"b{index}"
    return result
