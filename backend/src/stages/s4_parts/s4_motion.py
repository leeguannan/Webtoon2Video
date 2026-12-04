"""Stage 4 画面动效：全自动动效分配、SFX 建议与动作连招蒙太奇压缩。

从 :mod:`stages.s4_scriptwriter` 原样切出，实现由门面模块重导出。
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from core.normalize import EMOTION_VALUES, INLINE_SFX_TAG_RE, get_effective_sfx_keys
from core.schemas import (
    CameraMotion,
    PanelMeta,
    ScriptBeat,
    StoryboardScene,
    VisionWindowOutput,
)
from core.style_profiles import DEFAULT_STYLE_PROFILE_ID, StyleProfileSpec, get_style_profile
from providers.llm_base import ChatMessage, LLMClient

from stages.s4_parts.s4_pacing import (
    _beat_first_panel_id,
    _beat_panel_count,
    _beat_scene_ordinal,
    _beat_text,
    _scene_ordinal_index,
    _scene_panel_index,
)



# ---------------------------------------------------------------------------
# Patch v4.28：全自动分配画面动效
# ---------------------------------------------------------------------------

#: 超长竖格判定阈值（高 / 宽）。
#:
#: Patch v4.31 起竖格**不再自动分配竖扫**（``pan_down`` / ``pan_up`` 已从自动
#: 链路彻底取消），但仍要区分「竖格」与「宽格」——超长竖格宽高比很小，
#: 不排除的话会被误判成横幅而拿到横向扫镜。
MOTION_TALL_RATIO: float = 1.5

#: 横向宽格判定阈值（宽 / 高）——Patch v4.31 收紧到 1.35，
#: 只有真正的横幅才配横扫，避免普通偏方图被扫得看不清。
MOTION_WIDE_RATIO: float = 1.35

#: 冲击类音效关键词（``sfx_cue`` 命中即视为高燃瞬间）。
MOTION_IMPACT_SFX: frozenset[str] = frozenset(
    {
        "impact",
        "punch",
        "explosion",
        "slash",
        "crash",
        "boom",
        "smash",
        "thud",
        "strike",
        "撞击",
        "重击",
        "爆炸",
        "斩",
        "轰",
        "砰",
    }
)

#: 视作「物理冲击」的标准音效标签（``core.normalize.SFX_CUE_KEYS`` 里的物理动作音）。
MOTION_IMPACT_SFX_CUES: frozenset[str] = frozenset(
    {"crash", "heart_thump", "door_slam", "whoosh", "footstep",
     "slap", "punch", "sword_clash", "glass_shatter", "boom_hit", "thunder"}
)

#: 触发震动镜头的情绪（愤怒 / 震惊）。
MOTION_IMPACT_EMOTIONS: frozenset[str] = frozenset({"angry", "shocked"})

#: 倾向推近（``zoom_in``）的情绪。
MOTION_PUSH_EMOTIONS: frozenset[str] = frozenset({"tense", "whisper", "sad"})

#: 情绪关键词 → 情绪标签。``ScriptBeat`` 没有 ``emotion`` 字段，
#: 模型只给自由文本 ``emotion_instruction``，只能靠关键词兜底识别。
MOTION_EMOTION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "angry",
        ("angry", "furious", "rage", "愤怒", "震怒", "暴怒", "怒火", "发怒", "怒吼"),
    ),
    (
        "shocked",
        ("shocked", "shock", "震惊", "惊愕", "吃惊", "惊讶", "愕然"),
    ),
    ("tense", ("tense", "紧张", "紧绷", "压抑", "不安")),
    ("whisper", ("whisper", "低声", "耳语", "轻声", "呢喃", "压低声音")),
    ("sad", ("sad", "悲伤", "难过", "低落", "失落", "哽咽", "心酸")),
    ("happy", ("happy", "开心", "愉快", "轻松", "爽快")),
    ("calm", ("calm", "平静", "冷静", "淡然")),
)

#: 冲击镜头要求短句（去标点后的字数上限）。
MOTION_IMPACT_SHORT_MAX: int = 14

#: 连续震动上限——Patch v4.31 收紧到 1：**禁止连震**，震完必须泄力。
MOTION_MAX_SHAKE_STREAK: int = 1

#: 连续动态拍数上限——Patch v4.31：连续动态最多 3 拍，第 4 拍必须插静止呼吸。
MOTION_MAX_DYNAMIC_STREAK: int = 3

#: 短引导句的净字数上限（Patch v4.31）。
MOTION_GUIDE_SHORT_MAX: int = 10

#: 短引导句的停顿上限（毫秒，Patch v4.31）——引导句常配很短的停顿。
MOTION_GUIDE_PAUSE_MAX: int = 80

#: 情绪平稳的标签（Patch v4.31）——这类句子优先给静止，让画面喘口气。
MOTION_CALM_EMOTIONS: frozenset[str] = frozenset({"calm", "happy"})

#: 分镜尺寸缺失时的兜底尺寸（普通竖格 3:4——刻意避开长竖格 / 宽格阈值，
#: 保证「拿不到尺寸」时按普通竖格处理，不会误判成超长格）。
MOTION_FALLBACK_SIZE: tuple[int, int] = (900, 1200)



@dataclass(slots=True)
class MotionAssignReport:
    """自动分配画面动效的执行明细（供接口回显与 Stage 4 日志）。"""

    #: 被改动的 beat 数。
    updated_count: int = 0
    #: 竖扫（``pan_down`` / ``pan_up``）处数。
    #:
    #: Patch v4.31 起自动分配**不再产出竖扫**，该计数恒为 0；
    #: 字段保留是为了兼容旧接口回显与旧前端类型。
    tall_pan_count: int = 0
    #: 横扫（``pan_left`` / ``pan_right``）处数。
    wide_pan_count: int = 0
    #: 震动（``shake``）处数。
    shake_count: int = 0
    #: 推拉（``zoom_in`` / ``zoom_out``）处数。
    push_pull_count: int = 0
    #: 静止（``static``）处数。
    static_count: int = 0
    changed_beat_ids: list[str] = field(default_factory=list)



def _index_panel_metas(
    panel_metas: Sequence[PanelMeta] | Mapping[str, PanelMeta] | None,
) -> dict[str, PanelMeta]:
    """把分镜尺寸清单统一成 ``panel_id → PanelMeta`` 索引。"""
    if not panel_metas:
        return {}
    index: dict[str, PanelMeta] = {}
    if isinstance(panel_metas, Mapping):
        for key, meta in panel_metas.items():
            if meta is None:
                continue
            panel_id = str(key or getattr(meta, "panel_id", "") or "").strip()
            if panel_id:
                index[panel_id] = meta
        return index
    for meta in panel_metas:
        if meta is None:
            continue
        panel_id = str(getattr(meta, "panel_id", "") or "").strip()
        if panel_id:
            index[panel_id] = meta
    return index



def _panel_geometry(meta: PanelMeta | None) -> tuple[int, int, bool]:
    """返回 ``(宽, 高, 是否超长竖格)``；尺寸缺失时按普通竖格兜底。"""
    width = int(getattr(meta, "width", 0) or 0)
    height = int(getattr(meta, "height", 0) or 0)
    if width <= 0 or height <= 0:
        aspect = float(getattr(meta, "aspect_ratio", 0) or 0)
        if aspect > 0:
            height = MOTION_FALLBACK_SIZE[1]
            width = max(1, int(round(aspect * height)))
        else:
            width, height = MOTION_FALLBACK_SIZE
    tall = bool(getattr(meta, "is_tall_panel", False)) or (
        height / width >= MOTION_TALL_RATIO
    )
    return width, height, tall



def _beat_emotion(beat: Mapping[str, Any]) -> str:
    """取 beat 的情绪标签。

    ``ScriptBeat`` 没有独立的 ``emotion`` 字段，模型只给自由文本
    ``emotion_instruction``；这里先看 ``emotion``（外部直喂的 beat 可能带），
    再按关键词兜底识别。
    """
    raw = str(beat.get("emotion") or "").strip().lower()
    if raw in EMOTION_VALUES:
        return raw
    # Patch v4.43：情绪兜底也认句内 ``[sfx:key]`` 标签里的音效键。
    text = (
        f"{beat.get('emotion_instruction') or ''} {_beat_sfx_keys_text(beat)}"
    ).lower()
    for label, keywords in MOTION_EMOTION_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return label
    return ""



def _beat_core_text(beat: Mapping[str, Any]) -> str:
    """取 beat 的「净文本」——去掉标点与空白，只留文字（用于字数判断）。"""
    return re.sub(r"[^\w\u4e00-\u9fff]", "", _beat_text(beat))



def _extract_beat_sfx_keys(beat: Mapping[str, Any]) -> list[str]:
    """取出这一句里出现的**全部音效键**（内联标签 + 旧整句级 ``sfx_cue``）。

    Patch v4.43（方案 B）：音效改由 ``tts_text`` 里的 ``[sfx:key]`` 标签表达，
    旧的整句级 ``sfx_cue`` 只作为兼容保留。自动动效 / 自动节奏这两套规则
    原来只看 ``sfx_cue``，纯 ``[sfx:key]`` 模式下会**完全失效**——
    高燃句不再震、转折句不再留白。这里统一从两个来源取键，让两条老规则
    在新方案下继续生效。
    """
    keys: list[str] = []
    tts_text = str(beat.get("tts_text") or "")
    if tts_text:
        for match in INLINE_SFX_TAG_RE.finditer(tts_text):
            key = match.group(1).strip().lower()
            if key and key not in keys:
                keys.append(key)
    cue = str(beat.get("sfx_cue") or "").strip().lower()
    if cue and cue != "none" and cue not in keys:
        keys.append(cue)
    return keys



def _beat_sfx_keys_text(beat: Mapping[str, Any]) -> str:
    """把这一句的音效键拼成一段文本（供情绪关键词兜底识别）。"""
    return " ".join(_extract_beat_sfx_keys(beat))



#: Patch v4.43：上下文规则推荐的「关键词 → 音效键」对照表。
#:
#: 只收**解说台词里真的会出现**的动作 / 声音词；画面里才有的声音
#: （Stage 3 的 ``sfx_list``）走同一张表匹配。
SFX_CONTEXT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("slap", ("耳光", "巴掌", "掌掴", "掌摑", "打了一巴掌")),
    ("punch", ("一拳", "重拳", "拳头", "拳击", "猛击", "重击")),
    ("door_slam", ("摔门", "撞上门", "砰地关上门", "摔上门")),
    ("door_open", ("推开门", "推門", "推门", "门开了", "門開了")),
    ("sword_clash", ("刀剑", "刀劍", "剑锋", "劍鋒", "兵器相撞", "刀剑交击")),
    ("glass_shatter", ("玻璃碎", "碎裂", "玻璃破", "花瓶碎")),
    ("crash", ("撞击", "撞上", "砸向", "崩塌", "轰然倒塌")),
    ("boom_hit", ("轰击", "轟擊", "轰然", "爆炸", "轰鸣", "轟鳴")),
    ("thunder", ("雷声", "雷聲", "雷鸣", "雷鳴", "打雷", "霹雳", "霹靂")),
    ("footstep", ("脚步声", "腳步聲", "跑过来", "跑過來", "走近")),
    ("heart_thump", ("心跳", "心脏狂跳", "心臟狂跳", "心头一紧", "心頭一緊")),
    ("gasp", ("倒吸", "倒吸一口气", "倒吸一口凉气")),
    ("whoosh", ("破空", "风声", "呼嘯", "呼啸而过")),
    ("phone_ringing", ("电话铃", "電話鈴", "来电", "來電", "手机响了")),
    ("phone_vibrating", ("手机震", "手機震", "震动起来")),
    ("phone_msg", ("短信", "信息提示", "消息提示")),
    ("applause", ("掌声", "掌聲", "鼓掌", "喝彩")),
    ("clock_tick", ("滴答", "嘀嗒", "钟表", "鐘錶", "秒针")),
    ("page_turn", ("翻页", "翻頁", "翻书", "翻動書頁")),
    ("camera_shutter", ("快门", "快門", "咔嚓")),
    ("car_horn", ("鸣笛", "鳴笛", "喇叭声", "汽车喇叭")),
    ("cloth_rustle", ("衣料", "布料", "窸窣")),
)



def _sfx_key_from_keywords(text: str) -> str:
    """按关键词从一段文本里猜一个音效键（猜不到返回空串）。"""
    if not text:
        return ""
    for key, keywords in SFX_CONTEXT_HINTS:
        if any(word in text for word in keywords):
            return key
    return ""



def enrich_sfx_suggestions(
    beats: Sequence[dict[str, Any]],
    vision_panels: Sequence[Any] | None = None,
    *,
    scenes: Sequence[StoryboardScene] | None = None,
) -> list[dict[str, Any]]:
    """按上下文规则补全每句的**音效建议**（Patch v4.43，方案 B 的规则侧）。

    模型给的建议只是「第一手判断」，它可能漏掉一些明显该配音效的句子
    （比如台词里写了「一巴掌扇过去」但模型没给音效）。这里用三条确定性规则
    补全：

    1. **台词关键词**：解说词里出现动作 / 声音词（``一巴掌`` / ``摔门`` /
       ``雷声`` …）→ 推荐对应音效；
    2. **画面拟声词**：Stage 3 识图给出的该分镜 ``sfx_list`` 里命中关键词
       → 推荐对应音效；
    3. **切幕语境**：新一幕的第一句 → 推荐一个转场音效（``whoosh``）。

    规则：

    * 只从**当前生效曲库**（内置 24 条 + 用户自定义 − 停用）里挑音效；
    * 句里已有的内联标签 / 旧 ``sfx_cue`` 不再重复推荐；
    * 按 key 去重，每句最多 3 条（与 ``core.normalize`` 的规则一致）；
    * 规则补出来的建议 ``source="context_rule"``，模型自己给的保持 ``llm``。
    """
    valid_keys = set(get_effective_sfx_keys())

    panel_sfx_text: dict[str, str] = {}
    for panel in vision_panels or []:
        panel_id = str(getattr(panel, "panel_id", "") or "").strip()
        if not panel_id:
            continue
        items = [
            str(item)
            for item in (getattr(panel, "sfx_list", None) or [])
            if str(item).strip()
        ]
        if items:
            panel_sfx_text[panel_id] = " ".join(items)

    scene_ordinals = _scene_ordinal_index(scenes)
    panel_to_scene = _scene_panel_index(scenes)

    enriched: list[dict[str, Any]] = []
    seen_scenes: set[int] = set()
    for beat in beats:
        current = dict(beat)
        suggestions = [
            dict(item)
            for item in (current.get("sfx_suggestions") or [])
            if isinstance(item, Mapping)
        ]

        existing_keys = {str(item.get("key") or "") for item in suggestions}
        existing_keys.update(_extract_beat_sfx_keys(current))

        def _add(key: str, reason: str, anchor_text: str = "") -> None:
            if not key or key in existing_keys or key not in valid_keys:
                return
            if len(suggestions) >= 3:
                return
            existing_keys.add(key)
            suggestions.append(
                {
                    "key": key,
                    "reason": reason,
                    "source": "context_rule",
                    "anchor_text": anchor_text,
                }
            )

        # 规则 1：台词关键词。
        text = _beat_text(current)
        inline_hit = _sfx_key_from_keywords(text)
        if inline_hit:
            _add(inline_hit, "台词里有明显的动作 / 声音描述")

        # 规则 2：画面拟声词（Stage 3 的 sfx_list）。
        if len(suggestions) < 3:
            for panel_id in current.get("target_panel_ids") or []:
                panel_key = _sfx_key_from_keywords(
                    panel_sfx_text.get(str(panel_id), "")
                )
                if panel_key:
                    _add(panel_key, "这一格画面里有对应的声音")
                    break

        # 规则 3：切幕语境（新幕首句配一个转场音效）。
        ordinal = _beat_scene_ordinal(beat, panel_to_scene, scene_ordinals)
        if ordinal is not None and ordinal not in seen_scenes:
            seen_scenes.add(ordinal)
            if len(suggestions) < 3:
                _add("whoosh", "新一幕开始，用一个转场音效起势")

        current["sfx_suggestions"] = suggestions
        enriched.append(current)
    return enriched



def _beat_is_impact(beat: Mapping[str, Any]) -> bool:
    """规则 C 判定：音效命中冲击动作词，或愤怒 / 震惊情绪且句子够短。"""
    for sfx in _extract_beat_sfx_keys(beat):
        if sfx in MOTION_IMPACT_SFX_CUES:
            return True
        if any(word in sfx for word in MOTION_IMPACT_SFX):
            return True
    if _beat_emotion(beat) in MOTION_IMPACT_EMOTIONS:
        return len(_beat_core_text(beat)) <= MOTION_IMPACT_SHORT_MAX
    return False



def _beat_is_guide_short(beat: Mapping[str, Any]) -> bool:
    """规则 D 判定：短引导句（很短、停顿很短或以冒号收尾）→ 天然静帧。"""
    text = _beat_text(beat).strip()
    if len(_beat_core_text(beat)) > MOTION_GUIDE_SHORT_MAX:
        return False
    try:
        pause = int(beat.get("pause_after_ms") or 0)
    except (TypeError, ValueError):
        pause = 0
    if pause <= MOTION_GUIDE_PAUSE_MAX:
        return True
    return text.endswith(":") or text.endswith("：")



#: Patch v4.47：自动分配**允许产出**的运镜（不含竖扫 pan_up / pan_down）。
MOTION_AUTO_ALLOWED: frozenset[str] = frozenset(
    {
        CameraMotion.STATIC.value,
        CameraMotion.ZOOM_IN.value,
        CameraMotion.ZOOM_OUT.value,
        CameraMotion.PAN_LEFT.value,
        CameraMotion.PAN_RIGHT.value,
        CameraMotion.SHAKE.value,
    }
)



def _motion_preference_allowed(
    candidate: str,
    *,
    same_panel: bool,
    prev_motion: str | None,
    motion_streak: int,
    shake_streak: int,
    max_shake_streak: int,
    max_dynamic_streak: int,
) -> bool:
    """判断「外部指定的运镜」是否满足同图防跳变 / 禁连震 / 动态上限三铁律。

    Patch v4.47：AI 校正模型给出的运镜意图必须过一遍这道安全闸门，
    违规的运镜会被丢弃、退回状态机自身的判定。
    """
    if candidate not in MOTION_AUTO_ALLOWED:
        # 禁竖扫：pan_up / pan_down 一律不接受。
        return False
    static_value = CameraMotion.STATIC.value
    if candidate == static_value:
        return True
    if same_panel and prev_motion and prev_motion != static_value:
        # 同图连拍第 2 拍必须静。
        return False
    if candidate == CameraMotion.SHAKE.value:
        if prev_motion == CameraMotion.SHAKE.value or shake_streak >= max_shake_streak:
            # 禁连震。
            return False
    if motion_streak >= max_dynamic_streak:
        # 动态连拍上限。
        return False
    return True



def apply_auto_motions(
    beats: Sequence[dict[str, Any]],
    *,
    panel_metas: Sequence[PanelMeta] | Mapping[str, PanelMeta] | None = None,
    scenes: Sequence[StoryboardScene] | None = None,
    style_profile: StyleProfileSpec | None = None,
    preferred_motions: Mapping[str, str] | None = None,
    locked_motion_ids: Collection[str] | None = None,
) -> tuple[list[dict[str, Any]], MotionAssignReport]:
    """按分镜几何 + 情绪自动分配画面运镜（纯函数，不改入参）。

    **Patch v4.31：重构为「同画防跳变 + 呼吸节奏」状态机。**

    三条铁律：

    1. **取消竖扫**：自动分配**不再产出** ``pan_down`` / ``pan_up``。
       超长竖格改用推拉 / 静止处理（底层枚举、归一化与 Stage 7 渲染仍保留，
       兼容老工程与老剧本）。老剧本里的竖扫在重新自动分配时会被一并替换掉。
    2. **同画防跳变**：同一张分镜连拍时「第 1 拍动、第 2 拍静」交替，
       彻底消除同图连动造成的回弹跳帧；同图第 3 拍可在静过之后补一次轻动。
    3. **张弛有度**：连续动态最多 :data:`MOTION_MAX_DYNAMIC_STREAK` 拍，
       第 4 拍必须插静止呼吸；**不得连震**（:data:`MOTION_MAX_SHAKE_STREAK` = 1）。

    规则（自上而下判定）：

    * **规则 A｜同画面连拍**：上一拍刚动过 → 本拍**强制静止**（除非命中高燃
      冲击且允许震动）；同图第 3 拍（上一拍已静）可补一次不同向轻动。
    * **规则 B｜冲击高燃**：``sfx_cue`` 命中冲击动作词，或愤怒 / 震惊情绪且
      句子短（<= 14 字）→ ``shake``；刚震完的下一拍优先静止或 ``zoom_out`` 泄力。
    * **规则 C｜横向宽格**（宽/高 >= 1.35）：给 ``pan_right`` / ``pan_left``，
      连续宽格交替左右横扫；同格第 2 句按规则 A 必静。
    * **规则 D｜天然静帧与呼吸上限**：短引导句（净字数 <= 10 且停顿很短或
      冒号结尾）优先静止；情绪平稳且非新幕开篇也优先静止；连续动态达上限时
      强制插一拍静止。
    * **规则 E｜常规与新幕首拍**：新幕首拍优先 ``zoom_out``（刚拉远过则
      ``zoom_in``）；推进情绪给 ``zoom_in``；连续 2 拍同推拉时第 3 拍换向；
      连续多拍全静且切入新图时补一次推拉，避免死屏。

    只改 ``motion`` 字段，``narration_text`` / ``tts_text`` / ``pause_after_ms`` /
    ``voice_override`` 等字段原样保留。

    **Patch v4.47：外部运镜意图（AI 校正模型）也要过这道状态机。**

    * ``preferred_motions``：``beat_id -> 运镜`` 的外部意图（如 AI 校正器的
      运镜张力建议）。意图只在**不违反三铁律**时生效：禁竖扫、同图连拍第 2 拍
      静、禁连震、动态连拍上限；违规则退回状态机自身的判定。
    * ``locked_motion_ids``：人工锁定的 beat —— 保留原值不动，但该值仍参与
      相邻状态的推导（下一拍的同图 / 连震判定看得到它）。
    """
    metas = _index_panel_metas(panel_metas)
    panel_to_scene = _scene_panel_index(scenes)
    scene_ordinals = _scene_ordinal_index(scenes)

    #: Patch v4.44：风格化的运镜数值（未给风格 → 沿用 4.43 常量）。
    motion_spec = style_profile.motion if style_profile is not None else None
    wide_pan_ratio = (
        float(motion_spec.wide_pan_ratio) if motion_spec else MOTION_WIDE_RATIO
    )
    max_shake_streak = (
        int(motion_spec.max_shake_streak)
        if motion_spec
        else MOTION_MAX_SHAKE_STREAK
    )
    max_dynamic_streak = (
        int(motion_spec.max_dynamic_streak)
        if motion_spec
        else MOTION_MAX_DYNAMIC_STREAK
    )
    #: Patch v4.44：动作模式下一条 Beat 绑了多张分镜（蒙太奇）时不再叠加强烈
    #: 震动 —— 多图连切本身就够晃了，再叠 shake 会让人眩晕。
    #: ``0`` = 不限制（基线行为，保证零回归）。
    montage_beat_limit = (
        3
        if style_profile is not None and style_profile.montage.allow_action_combo
        else 0
    )

    assigned: list[dict[str, Any]] = [dict(beat) for beat in beats]
    report = MotionAssignReport()

    prev_panel_id: str | None = None
    prev_motion: str | None = None
    prev_prev_motion: str | None = None
    prev_scene_ordinal: int | None = None
    #: 同一张分镜的连续拍数。
    same_panel_run = 0
    #: 连续非静止拍数（遇静止清零）——呼吸节奏的计数器。
    motion_streak = 0
    #: 连续静止拍数——避免死屏的计数器。
    static_streak = 0
    #: 连续震动拍数（Patch v4.31 上限为 1，即禁止连震）。
    shake_streak = 0
    #: 宽格左右横扫的交替计数。
    wide_flip = 0

    static_value = CameraMotion.STATIC.value
    zoom_in_value = CameraMotion.ZOOM_IN.value
    zoom_out_value = CameraMotion.ZOOM_OUT.value
    shake_value = CameraMotion.SHAKE.value
    push_values = (zoom_in_value, zoom_out_value)

    for beat in assigned:
        panel_id = _beat_first_panel_id(beat) or ""
        meta = metas.get(panel_id)
        width, height, is_tall = _panel_geometry(meta)
        is_wide = (not is_tall) and width / height >= wide_pan_ratio
        impact = _beat_is_impact(beat)
        emotion = _beat_emotion(beat)
        scene_ordinal = _beat_scene_ordinal(beat, panel_to_scene, scene_ordinals)
        is_scene_open = (
            scene_ordinal is not None and scene_ordinal != prev_scene_ordinal
        )
        same_panel = bool(panel_id) and panel_id == prev_panel_id
        same_panel_run = same_panel_run + 1 if same_panel else 1
        first_beat_of_panel = not same_panel

        motion = ""
        if same_panel and prev_motion and prev_motion != static_value:
            # 规则 A：同一画面刚动过 → 强制静止（高燃冲击例外）。
            if (
                impact
                and prev_motion != shake_value
                and shake_streak < max_shake_streak
                and not (montage_beat_limit and _beat_panel_count(beat) >= montage_beat_limit)
            ):
                motion = shake_value
            else:
                motion = static_value
        elif (
            impact
            and prev_motion != shake_value
            and shake_streak < max_shake_streak
            and not (montage_beat_limit and _beat_panel_count(beat) >= montage_beat_limit)
        ):
            # 规则 B：高燃冲击 → 震动（禁止连震）。
            motion = shake_value
        elif same_panel and same_panel_run >= 3 and prev_motion == static_value:
            # 规则 A（续）：同图第 3 拍且上一拍已静 → 补一次不同向轻动。
            motion = (
                zoom_out_value
                if prev_prev_motion != zoom_out_value
                else zoom_in_value
            )
        elif prev_motion == shake_value:
            # 规则 B（续）：刚震完 → 泄力（静止或拉远）。
            motion = static_value if same_panel else zoom_out_value
        elif is_wide and first_beat_of_panel:
            # 规则 C：横向宽格 → 左右交替横扫。
            motion = (
                CameraMotion.PAN_RIGHT.value
                if wide_flip % 2 == 0
                else CameraMotion.PAN_LEFT.value
            )
            wide_flip += 1
        elif not impact and (
            _beat_is_guide_short(beat)
            or (emotion in MOTION_CALM_EMOTIONS and not is_scene_open)
        ):
            # 规则 D：天然静帧（短引导句 / 情绪平稳且非新幕开篇）。
            motion = static_value
        elif motion_streak >= max_dynamic_streak and not impact and not is_wide:
            # 规则 D（续）：连续动态达上限 → 插一拍静止呼吸。
            motion = static_value
        elif static_streak >= 3 and first_beat_of_panel:
            # 规则 E：连续多拍全静且切入新图 → 补一次推拉，避免死屏。
            motion = zoom_out_value
        elif is_scene_open:
            # 规则 E（续）：新幕首拍优先拉远定场（刚拉远过则改推近）。
            motion = zoom_out_value if prev_motion != zoom_out_value else zoom_in_value
        elif emotion in MOTION_PUSH_EMOTIONS:
            # 规则 E（续）：推进情绪 → 推近。
            motion = zoom_in_value
        else:
            motion = zoom_in_value

        # Patch v4.47：外部运镜意图 / 人工锁定运镜都要过状态机的安全闸门。
        beat_id = str(beat.get("beat_id") or "")
        if beat_id and locked_motion_ids and beat_id in locked_motion_ids:
            kept = str(beat.get("motion") or "")
            if kept:
                # 人工锁定：保留原值，并参与相邻状态推导。
                motion = kept
        elif preferred_motions:
            preferred = preferred_motions.get(beat_id)
            if preferred and _motion_preference_allowed(
                preferred,
                same_panel=same_panel,
                prev_motion=prev_motion,
                motion_streak=motion_streak,
                shake_streak=shake_streak,
                max_shake_streak=max_shake_streak,
                max_dynamic_streak=max_dynamic_streak,
            ):
                motion = preferred

        # 规则 E（续）：连续 2 拍同推拉 → 第 3 拍换向，避免一路推到底。
        # Patch v4.47：人工锁定的运镜不参与换向改写。
        if (
            not (beat_id and locked_motion_ids and beat_id in locked_motion_ids)
            and motion in push_values
            and prev_motion in push_values
            and prev_motion == prev_prev_motion
        ):
            motion = zoom_out_value if prev_motion == zoom_in_value else zoom_in_value

        old_motion = str(beat.get("motion") or "")
        if old_motion != motion:
            beat["motion"] = motion
            report.updated_count += 1
            report.changed_beat_ids.append(str(beat.get("beat_id") or ""))
            if motion in (CameraMotion.PAN_LEFT.value, CameraMotion.PAN_RIGHT.value):
                report.wide_pan_count += 1
            elif motion == CameraMotion.SHAKE.value:
                report.shake_count += 1
            elif motion in (CameraMotion.ZOOM_IN.value, CameraMotion.ZOOM_OUT.value):
                report.push_pull_count += 1
            elif motion == CameraMotion.STATIC.value:
                report.static_count += 1

        shake_streak = shake_streak + 1 if motion == shake_value else 0
        motion_streak = 0 if motion == static_value else motion_streak + 1
        static_streak = static_streak + 1 if motion == static_value else 0
        prev_prev_motion = prev_motion
        prev_motion = motion
        prev_panel_id = panel_id
        if scene_ordinal is not None:
            prev_scene_ordinal = scene_ordinal

    return assigned, report



def load_episode_panel_metas(episode_dir: str | Path) -> list[PanelMeta]:
    """读取某话的分镜尺寸清单。

    依次尝试 ``02_panels/panels_meta.json`` → ``02_panels/panels.json``
    → 直接扫描 ``02_panels/*.png`` 的图片尺寸（Stage 2 的事实来源是
    ``panels.json``，这里按优先级兜底，保证自动分配动效在各种历史产物上都能跑）。
    """
    root = Path(episode_dir)
    panels_dir = root / "02_panels"
    for name in ("panels_meta.json", "panels.json"):
        path = panels_dir / name
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 历史产物格式异常时继续兜底
            continue
        items = payload.get("panels") if isinstance(payload, dict) else payload
        metas: list[PanelMeta] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            try:
                metas.append(PanelMeta.model_validate(item))
            except Exception:  # noqa: BLE001 - 单条脏数据不影响其余面板
                continue
        if metas:
            return metas
    # 兜底：直接扫描面板图片尺寸（本地导入避免与 s6 形成模块级循环）。
    from stages.s6_timeline import scan_panels

    return scan_panels(panels_dir)



#: Patch v4.44：蒙太奇总括句的字数区间（动作版要求短促）。
MONTAGE_TEXT_MIN_CHARS = 8

MONTAGE_TEXT_MAX_CHARS = 18



def _montage_fallback_text(chunk: list[ScriptBeat]) -> str:
    """无 LLM 时的确定性总括句（取首句、裁到 18 字以内）。"""
    texts = [str(beat.narration_text or "").strip() for beat in chunk]
    texts = [item for item in texts if item]
    if not texts:
        return "连续交手。"
    base = texts[0].rstrip("。！？!?，,、；; ")
    if len(base) > MONTAGE_TEXT_MAX_CHARS:
        base = base[:MONTAGE_TEXT_MAX_CHARS].rstrip("，,、；; ") + "…"
    if len(base) < MONTAGE_TEXT_MIN_CHARS:
        base = f"{base}，接连出手"
    return base + "。"



async def compress_scene_montage(
    beats: list[ScriptBeat],
    *,
    scene_id: str,
    vision: VisionWindowOutput | None = None,
    style_profile: StyleProfileSpec | None = None,
    client: LLMClient | None = None,
    model: str = "",
) -> tuple[list[ScriptBeat], dict[str, Any]]:
    """把一个幕内连续的动作 Beat 压成一条多镜蒙太奇 Beat（Patch v4.44）。

    * 只处理 ``scene_id`` 指定的**那一幕**的 Beat，**绝不跨幕**；
    * 连续动作 Beat 段长度达到 ``montage.combo_min_panels`` 才合并，
      超过 ``montage.combo_max_panels`` 按上限切段；
    * 合并后保留**全部涉及分镜**（``target_panel_ids`` 按序去重），
      画面是「一组镜头快切」，解说却只占一句；
    * 优先让 LLM 把整段改写成 8~18 字短促总括句，LLM 不可用 / 出错时
      退回确定性规则（取首句裁短）。

    返回 ``(新 beats, 报告)``；报告里带 ``changed`` / ``merged_count`` /
    ``removed_beat_ids`` / ``runs`` / ``reason``。
    """
    from stages import s4_scriptwriter as _s4

    logger = _s4.logger
    run_with_model_fallback = _s4.run_with_model_fallback
    _NO_THINKING_KWARGS = _s4._NO_THINKING_KWARGS

    profile = (
        style_profile
        if style_profile is not None
        else get_style_profile(DEFAULT_STYLE_PROFILE_ID)
    )
    montage = profile.montage
    report: dict[str, Any] = {
        "scene_id": scene_id,
        "changed": False,
        "merged_count": 0,
        "removed_beat_ids": [],
        "runs": [],
        "reason": "",
    }
    if not montage.allow_action_combo:
        report["reason"] = "当前风格未启用连招蒙太奇（montage.allow_action_combo=false）"
        return list(beats), report

    from stages.s3_vision import ACTION_BEAT_KEYWORDS

    action_panels: set[str] = set()
    if vision is not None:
        for panel in vision.panels:
            if getattr(panel, "is_action_beat", False):
                action_panels.add(str(panel.panel_id))

    def _beat_is_action(beat: ScriptBeat) -> bool:
        panels = [str(item) for item in (beat.target_panel_ids or [])]
        if action_panels and any(item in action_panels for item in panels):
            return True
        text = f"{beat.narration_text} {beat.tts_text or ''}"
        return any(word in text for word in ACTION_BEAT_KEYWORDS)

    scene_indices = [
        index
        for index, beat in enumerate(beats)
        if str(beat.scene_id or "") == str(scene_id)
    ]
    if not scene_indices:
        report["reason"] = "该幕没有可压缩的解说句"
        return list(beats), report

    runs: list[list[int]] = []
    current: list[int] = []
    for index in scene_indices:
        if _beat_is_action(beats[index]):
            current.append(index)
        else:
            if current:
                runs.append(current)
            current = []
    if current:
        runs.append(current)

    max_panels = max(1, int(montage.combo_max_panels))
    min_panels = max(1, int(montage.combo_min_panels))
    usable: list[list[int]] = []
    for run in runs:
        for start in range(0, len(run), max_panels):
            chunk = run[start : start + max_panels]
            if len(chunk) >= min_panels:
                usable.append(chunk)
    if not usable:
        report["reason"] = f"该幕没有连续 {min_panels} 拍以上的动作句"
        return list(beats), report

    chunk_by_first = {chunk[0]: chunk for chunk in usable}
    # 被合并掉的段内后续 Beat：整条替换，绝不在输出里重复出现。
    skipped_indices: set[int] = set()
    for chunk in usable:
        skipped_indices.update(chunk[1:])
    merged_beats: list[ScriptBeat] = []
    removed: list[str] = []
    run_reports: list[dict[str, Any]] = []
    for index, beat in enumerate(beats):
        if index in skipped_indices:
            continue
        chunk = chunk_by_first.get(index)
        if chunk is None:
            merged_beats.append(beat)
            continue
        chunk_beats = [beats[position] for position in chunk]
        panels: list[str] = []
        for item in chunk_beats:
            for panel_id in item.target_panel_ids or []:
                text = str(panel_id)
                if text not in panels:
                    panels.append(text)
        merged = beat.model_copy(deep=True)
        merged.target_panel_ids = panels
        merged.narration_text = _montage_fallback_text(chunk_beats)
        # Patch v4.50：连招蒙太奇合并后同样不预填送音文本。
        merged.tts_text = None
        # 多镜快切时强烈抖动会让人眩晕：降级成轻推。
        if str(merged.motion) == "shake":
            merged.motion = "zoom_in"
        merged.pause_after_ms = 0
        text = merged.narration_text
        if client is not None and model:
            try:
                response = await run_with_model_fallback(
                    model,
                    lambda candidate: client.chat(
                        [
                            ChatMessage(
                                role="user",
                                content=(
                                    "把下面这几句连续动作解说压缩成**一句**短促总括，"
                                    f"{MONTAGE_TEXT_MIN_CHARS}~{MONTAGE_TEXT_MAX_CHARS} 个字，"
                                    "只保留动作本身，不要评价、不要加旁白、"
                                    "不要出现「他们」「两人」等指代词，结尾用句号。\n"
                                    "只输出这句话本身，不要引号、不要解释。\n\n"
                                    + "\n".join(
                                        f"- {item.narration_text}" for item in chunk_beats
                                    )
                                ),
                            )
                        ],
                        model=candidate,
                        temperature=0.3,
                        max_tokens=64,
                        **_NO_THINKING_KWARGS,
                    ),
                    label="连招蒙太奇改写",
                )
                candidate = (response.content or "").strip().strip("「」\"'")
                candidate = candidate.splitlines()[0].strip() if candidate else ""
                if MONTAGE_TEXT_MIN_CHARS <= len(candidate) <= MONTAGE_TEXT_MAX_CHARS:
                    text = candidate
                elif 0 < len(candidate) <= MONTAGE_TEXT_MAX_CHARS + 6:
                    text = candidate
            except Exception as exc:  # noqa: BLE001 - LLM 失败一律退回确定性规则
                logger.warning("[stage4] 连招蒙太奇改写失败，用确定性总括：%s", exc)
        merged.narration_text = text
        # Patch v4.50：改写后的连招文本只进字幕，送音文本留空。
        merged.tts_text = None
        merged_beats.append(merged)
        removed.extend(beats[position].beat_id for position in chunk[1:])
        run_reports.append(
            {
                "beat_ids": [beats[position].beat_id for position in chunk],
                "panel_ids": panels,
                "text": text,
            }
        )

    report["changed"] = True
    report["merged_count"] = len(usable)
    report["removed_beat_ids"] = removed
    report["runs"] = run_reports
    report["reason"] = f"合并 {len(usable)} 段连续动作解说"
    return merged_beats, report
