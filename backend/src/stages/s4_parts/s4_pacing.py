"""Stage 4 叙事节奏：自动留白规则与节奏护栏。

从 :mod:`stages.s4_scriptwriter` 原样切出，实现由门面模块重导出。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from core.schemas import StoryboardScene
from core.style_profiles import StyleProfileSpec



# ---------------------------------------------------------------------------
# Patch v4.6：叙事节奏自动留白（句间停顿 / 转折留白，纯函数 + 确定性规则）
# ---------------------------------------------------------------------------
#: 引号引导句的停顿上限（<= 该值视为引导词，规则 0 保护，绝不拉长）。
PACE_LEAD_IN_MAX_MS = 80

#: 规则 A：跨幕结尾留白（Patch v4.8 加宽：1150ms，给下一幕 BGM 留出淡入铺底）。
PACE_SCENE_END_MS = 1150

#: 规则 B：转折 / 悬念揭示 / 高潮留白（Patch v4.8 加宽：950ms）。
PACE_TURN_MS = 950

#: 规则 C：长连说换气口留白。
PACE_BREATH_MS = 480

#: 规则 D：跨分镜切换底线留白（Patch v4.9：400ms）。
#: 画面切到新分镜图时给一句缓冲，但刻意低于 ``PACE_EXISTING_LONG_MS``（420）
#: 与 ``PACE_LONG_PAUSE_MS``（450），因此不会把这次切换误判成换气口 / 长停顿。
PACE_PANEL_SWITCH_MS = 400

#: 连续语音累计达到该时长即考虑插换气口。
PACE_STREAK_TRIGGER_MS = 11000

#: 两次长停顿之间至少隔开的 beat 数，避免连续重停顿打断节奏。
PACE_MIN_BEAT_GAP = 3

#: 原始停顿达到该值即视为既有换气口，重置连续语音累计（规则 C 口径）。
PACE_EXISTING_LONG_MS = 420

#: 「长停顿」间隔判定阈值（原本或本轮产生的 pause >= 该值，规则 B 口径）。
PACE_LONG_PAUSE_MS = 450

#: 停顿合法区间（与 ``ScriptBeat.pause_after_ms`` 的 pydantic 约束一致）。
PACE_PAUSE_MIN_MS = 0

PACE_PAUSE_MAX_MS = 2000


#: 高置信度转折 / 揭示关键词（命中即候选 950ms 留白）。
PACE_TURN_KEYWORDS: tuple[str, ...] = (
    "其实", "竟然", "居然", "然而", "没想到", "却发现", "真相", "秘密",
    "另一面", "原来", "直到这时", "可就在这时", "谁也没想到", "不仅如此",
    "更可怕的是", "突然", "骤然", "猛地", "开始播放",
)

#: 可触发转折留白的音效标签。
PACE_TURN_SFX: frozenset[str] = frozenset(
    {"heart_thump", "gasp", "crash", "door_slam", "slap", "punch",
     "sword_clash", "glass_shatter", "boom_hit", "thunder"}
)

#: 悬念 / 震惊尾句标点组合。
PACE_SUSPENSE_ENDINGS: tuple[str, ...] = ("……", "…？", "？！", "...？")

#: 允许插换气口的自然句末标点。
PACE_BREATH_ENDINGS: tuple[str, ...] = ("。", "！", "？", "”", "……")

#: 旁白说话人标识（中英文写法都算旁白）。
#: 只有旁白说的句子才可能是「引导句」——角色台词一律不走规则 0 保护。
PACE_NARRATOR_ROLES: frozenset[str] = frozenset({"narrator", "旁白", "解说"})

#: 句末 / 闭合引号：文本以此收尾说明这句话已经说完，不能再当引导句。
PACE_SENTENCE_ENDINGS: tuple[str, ...] = ("。", "！", "？", "……", "”", "’", '"', "'")

#: 规则 E：同一张分镜图内连说时的最小保底留白（Patch v4.10）。
#: 低于该值的停顿会让两句话硬贴在一起，听感上像「没停顿」。
PACE_SAME_PANEL_MIN_MS = 150



@dataclass(slots=True)
class PacingReport:
    """自动节奏留白的执行明细（供接口回显与 Stage 4 日志）。"""

    updated_count: int = 0
    scene_end_count: int = 0
    turn_count: int = 0
    breath_count: int = 0
    #: Patch v4.9：规则 D（跨分镜切换底线留白）命中次数。
    panel_switch_count: int = 0
    changed_beat_ids: list[str] = field(default_factory=list)



def _beat_text(beat: dict[str, Any]) -> str:
    return str(beat.get("narration_text") or "")



def _beat_speaker(beat: dict[str, Any]) -> str:
    return str(beat.get("speaker_role") or "narrator")



def _is_narrator(beat: dict[str, Any]) -> bool:
    """该 beat 是否由旁白说出（兼容「旁白」「解说」等中文写法）。"""
    return _beat_speaker(beat).strip().lower() in PACE_NARRATOR_ROLES



def _is_lead_in(beat: dict[str, Any], next_beat: dict[str, Any] | None) -> bool:
    """规则 0：引号引导句保护——这类短停顿绝不允许被任何规则拉长。

    Patch v4.10 收紧判定口径，避免保护过头把该有的留白一起吞掉：

    1. **只有旁白说的句子才可能是引导句**。角色台词（「“手术一切顺利。”」）
       永远不吃规则 0 的保护，会正常进入规则 A/B/C/D。
    2. **旁白引导词**（以「：」或「:」结尾）直接判定为引导句。
    3. **无冒号的短引导**（如「他接过话头」）需要同时满足四个条件：
       当前 beat 是旁白、停顿 <= ``PACE_LEAD_IN_MAX_MS``、当前文本**没有**
       以句末标点 / 闭合引号收尾、下一条是角色台词或含「“」。
       已经用句号收尾的普通句子（哪怕停顿只有 0ms）不再被保护。
    """
    if next_beat is None:
        return False
    if not _is_narrator(beat):
        return False
    text = _beat_text(beat).strip()
    current_pause = int(beat.get("pause_after_ms") or 0)
    # 旁白引导词（「XX 说道：」）且后面还跟着一条 beat。
    if text.endswith(("：", ":")):
        return True
    # 已经收尾的句子不是引导句（句号 / 感叹号 / 问号 / 省略号 / 闭合引号）。
    if text.endswith(PACE_SENTENCE_ENDINGS):
        return False
    # 显式短停顿（<=80ms）且下一条是角色台词：念完引导词立刻接角色声音。
    next_speaker = _beat_speaker(next_beat)
    next_text = _beat_text(next_beat)
    if current_pause <= PACE_LEAD_IN_MAX_MS and (
        next_speaker != "narrator" or "“" in next_text
    ):
        return True
    return False



def _is_suspense_ending(text: str) -> bool:
    """悬念 / 震惊尾句：特殊尾标点，或去标点后 <=16 字的短反问 / 惊呼。"""
    stripped = text.strip()
    if stripped.endswith(PACE_SUSPENSE_ENDINGS):
        return True
    if stripped.endswith(("？", "！")):
        core = re.sub(r"[^\w\u4e00-\u9fff]", "", stripped)
        if len(core) <= 16:
            return True
    return False



def _scene_panel_index(
    scenes: Sequence[StoryboardScene] | None,
) -> dict[str, int]:
    """启用幕（``enabled=True`` 且 ``panel_ids`` 非空）序号 → 面板映射。

    幕序号按 ``scenes`` 中的出现顺序从 1 递增，只统计启用幕，用于判定
    每条 beat 归属的启用幕与跨幕边界。
    """
    panel_to_scene: dict[str, int] = {}
    if not scenes:
        return panel_to_scene
    ordinal = 0
    for scene in scenes:
        if not getattr(scene, "enabled", True) or not scene.panel_ids:
            continue
        ordinal += 1
        for panel_id in scene.panel_ids:
            panel_to_scene.setdefault(str(panel_id), ordinal)
    return panel_to_scene



def _scene_ordinal_index(
    scenes: Sequence[StoryboardScene] | None,
) -> dict[str, int]:
    """启用幕的 ``scene_id`` → 幕序号（映射不到的不收）。

    幕序号与 ``_scene_panel_index`` 保持一致：只统计启用且 ``panel_ids`` 非空的幕，
    按 ``scenes`` 中的出现顺序从 1 递增。Patch v4.13 起幕与分句画面解耦，
    beat 可以直接带 ``scene_id``，跨幕边界优先按它判定。
    """
    ordinals: dict[str, int] = {}
    if not scenes:
        return ordinals
    ordinal = 0
    for scene in scenes:
        if not getattr(scene, "enabled", True) or not scene.panel_ids:
            continue
        ordinal += 1
        scene_id = str(getattr(scene, "scene_id", "") or "").strip()
        if scene_id:
            ordinals.setdefault(scene_id, ordinal)
    return ordinals



def _beat_scene_ordinal(
    beat: dict[str, Any],
    panel_to_scene: dict[str, int],
    scene_ordinals: dict[str, int] | None = None,
) -> int | None:
    """取该 beat 归属的启用幕序号（映射不到返 None）。

    Patch v4.13：幕与分句画面已解耦，beat 上的 ``scene_id`` 是权威归属；
    只有 ``scene_id`` 为空或未命中启用幕时，才回退按 ``target_panel_ids`` 反查。
    """
    scene_id = str(beat.get("scene_id") or "").strip()
    if scene_id and scene_ordinals:
        ordinal = scene_ordinals.get(scene_id)
        if ordinal is not None:
            return ordinal
    for panel_id in beat.get("target_panel_ids") or []:
        ordinal = panel_to_scene.get(str(panel_id))
        if ordinal is not None:
            return ordinal
    return None



def _beat_last_panel_id(beat: dict[str, Any]) -> str | None:
    """该 beat 最后一个非空分镜 id（画面停留到的分镜图）。"""
    for panel_id in reversed(list(beat.get("target_panel_ids") or [])):
        text = str(panel_id or "").strip()
        if text:
            return text
    return None



def _beat_first_panel_id(beat: dict[str, Any]) -> str | None:
    """该 beat 第一个非空分镜 id（画面切入的分镜图）。"""
    for panel_id in beat.get("target_panel_ids") or []:
        text = str(panel_id or "").strip()
        if text:
            return text
    return None



def _beat_panel_count(beat: dict[str, Any]) -> int:
    """该 beat 绑定的分镜数量（蒙太奇 Beat 会 > 1）。"""
    return len(
        [
            panel_id
            for panel_id in (beat.get("target_panel_ids") or [])
            if str(panel_id or "").strip()
        ]
    )



def apply_narrative_pacing(
    beats: Sequence[dict[str, Any]],
    *,
    scenes: Sequence[StoryboardScene] | None = None,
    audio_durations_ms: Mapping[str, int] | None = None,
    min_long_gap_beats: int = PACE_MIN_BEAT_GAP,
    streak_trigger_ms: int = PACE_STREAK_TRIGGER_MS,
    panel_switch_ms: int = PACE_PANEL_SWITCH_MS,
    style_profile: StyleProfileSpec | None = None,
) -> tuple[list[dict[str, Any]], PacingReport]:
    """对解说句的 ``pause_after_ms`` 做叙事节奏留白（纯函数，不改入参）。

    规则优先级：规则 0（引号引导句保护）> 规则 A（跨幕结尾 1150ms）>
    规则 B（转折 / 悬念 / 高潮 950ms）> 规则 C（长连说换气 480ms）>
    规则 D（跨分镜切换底线 400ms，Patch v4.9）>
    规则 E（同图最小保底留白 150ms，Patch v4.10）。
    每条 beat 最多命中一个规则；只抬高、不压低停顿，结果统一夹逼到
    ``[0, 2000]``。返回 ``(新 beat 列表, PacingReport)``，入参原对象与
    ``narration_text`` / ``tts_text`` / ``speaker_role`` /
    ``target_panel_ids`` / ``beat_id`` 顺序均不被修改。

    规则 D 命中时**不**重置连说累计（``streak_ms``）也不更新长停顿间隔基准
    （``last_long_idx``），因此它不会连带影响后续规则 B / C 的触发。

    **Patch v4.44**：``style_profile`` 传入时用风格规格的 ``pacing`` 维度覆盖
    规则 A/B/C/D/E 的留白数值（未传或 ``drama_suspense`` 基线时与 4.43 完全
    一致 —— 基线数值与原常量逐项相等）。
    """
    from stages.s4_parts.s4_motion import _extract_beat_sfx_keys

    paced = [dict(beat) for beat in beats]
    report = PacingReport()
    if not paced:
        return paced, report

    #: Patch v4.44：风格化的留白数值（未给风格 → 沿用 4.43 常量）。
    pacing_spec = style_profile.pacing if style_profile is not None else None
    scene_end_ms = (
        int(pacing_spec.scene_end_ms) if pacing_spec else PACE_SCENE_END_MS
    )
    turn_ms = int(pacing_spec.turn_ms) if pacing_spec else PACE_TURN_MS
    breath_ms = int(pacing_spec.breath_ms) if pacing_spec else PACE_BREATH_MS
    same_panel_min_ms = (
        int(pacing_spec.same_panel_min_ms)
        if pacing_spec
        else PACE_SAME_PANEL_MIN_MS
    )
    effective_panel_switch_ms = (
        int(pacing_spec.panel_switch_ms) if pacing_spec else int(panel_switch_ms)
    )
    #: Patch v4.44：语速偏置（1.0 = 不动；只有偏离 1.0 才改写 speed_override）。
    speed_bias = (
        float(pacing_spec.default_speed_bias)
        if pacing_spec
        else 1.0
    )

    durations = dict(audio_durations_ms or {})
    panel_to_scene = _scene_panel_index(scenes)
    scene_ordinals_by_id = _scene_ordinal_index(scenes)
    # 启用幕数量：优先按 scene_id 索引统计（与 _scene_panel_index 的编号一致），
    # 没有 scenes 时才退回按面板反推的幕序号集合。
    active_scene_count = (
        len(scene_ordinals_by_id)
        if scene_ordinals_by_id
        else len(set(panel_to_scene.values()))
    )
    scene_ordinals = [
        _beat_scene_ordinal(beat, panel_to_scene, scene_ordinals_by_id)
        for beat in paced
    ]
    original_pauses = [int(beat.get("pause_after_ms") or 0) for beat in paced]

    streak_ms = 0
    last_long_idx: int | None = None
    total = len(paced)

    for i, beat in enumerate(paced):
        text = _beat_text(beat)
        stripped = text.strip()
        original = original_pauses[i]
        next_beat = paced[i + 1] if i + 1 < total else None
        is_lead = _is_lead_in(beat, next_beat)

        # 当前句语音时长：优先真实 TTS 时长，否则按去空白字幕字数估算。
        beat_id = str(beat.get("beat_id") or "")
        real_duration = int(durations.get(beat_id) or 0)
        if real_duration > 0:
            duration_ms = real_duration
        else:
            char_count = len(re.sub(r"\s+", "", text))
            duration_ms = max(900, char_count * 210)

        # 既有停顿本身就是换气 / 长停顿：>=420 重置连说累计；>=450 记录
        # 长停顿位置（规则 B/C 的最小间隔都以它为基准）。
        if original >= PACE_EXISTING_LONG_MS:
            streak_ms = 0
        if original >= PACE_LONG_PAUSE_MS:
            last_long_idx = i
        streak_ms += duration_ms

        # 规则 0：引导句只累加连说时长，绝不拉长，也不重置换气状态。
        if is_lead:
            continue

        gap_ok = (
            last_long_idx is None or (i - last_long_idx) >= min_long_gap_beats
        )
        new_pause = original
        rule_hit: str | None = None

        # ---- 规则 A：跨幕结尾留白 1150ms ----
        crosses_scene = False
        if i + 1 < total:
            current_scene = scene_ordinals[i]
            next_scene = scene_ordinals[i + 1]
            if (
                current_scene is not None
                and next_scene is not None
                and current_scene != next_scene
            ):
                crosses_scene = True
        elif active_scene_count >= 2:
            # 全话最后一条且存在 >=2 个启用幕：收尾留白。
            crosses_scene = True
        if crosses_scene:
            raised = max(original, scene_end_ms)
            if raised > original:
                new_pause = raised
                rule_hit = "scene_end"

        # ---- 规则 B：转折 / 悬念揭示 / 高潮留白 950ms ----
        if rule_hit is None and gap_ok:
            # Patch v4.43：转折留白也认句内 ``[sfx:key]`` 标签
            # （方案 B 下 ``sfx_cue`` 大多为空，只看它会让规则彻底失效）。
            sfx_keys = _extract_beat_sfx_keys(beat)
            keyword_hit = any(
                keyword in text for keyword in PACE_TURN_KEYWORDS
            )
            if (
                keyword_hit
                or _is_suspense_ending(text)
                or any(key in PACE_TURN_SFX for key in sfx_keys)
            ):
                raised = max(original, turn_ms)
                if raised > original:
                    new_pause = raised
                    rule_hit = "turn"

        # ---- 规则 C：长连说换气口 480ms ----
        if (
            rule_hit is None
            and gap_ok
            and i + 1 < total
            and streak_ms >= streak_trigger_ms
            and stripped.endswith(PACE_BREATH_ENDINGS)
        ):
            # 距下一幕边界至少隔开 2 句：边界（新幕第一句的下标）最早 i+3。
            next_boundary: int | None = None
            for j in range(i + 1, total):
                left = scene_ordinals[j - 1]
                right = scene_ordinals[j]
                if (
                    left is not None
                    and right is not None
                    and left != right
                ):
                    next_boundary = j
                    break
            boundary_ok = (
                next_boundary is None or (next_boundary - i) >= 3
            )
            if boundary_ok:
                raised = max(original, breath_ms)
                if raised > original:
                    new_pause = raised
                    rule_hit = "breath"

        # ---- 规则 D：跨分镜切换底线留白 400ms（Patch v4.9）----
        # 画面从当前 beat 的最后一张分镜图切到下一条 beat 的第一张分镜图时，
        # 给一句缓冲；刻意低于 420/450，不参与换气口与长停顿的判定。
        if rule_hit is None and effective_panel_switch_ms > 0 and i + 1 < total:
            current_panel = _beat_last_panel_id(beat)
            next_panel = _beat_first_panel_id(next_beat) if next_beat else None
            if (
                current_panel is not None
                and next_panel is not None
                and current_panel != next_panel
            ):
                raised = max(original, effective_panel_switch_ms)
                if raised > original:
                    new_pause = raised
                    rule_hit = "panel_switch"

        # ---- 规则 E：同图最小保底留白 150ms（Patch v4.10）----
        # 同一张分镜图内连说时也留一点呼吸，避免两句话硬贴在一起、听感上
        # 像「完全没停顿」。规则 A/B/C/D 都命中不了时才生效，只抬高不压低。
        if rule_hit is None and original < same_panel_min_ms:
            raised = max(original, same_panel_min_ms)
            if raised > original:
                new_pause = raised
                rule_hit = "same_panel_min"

        if rule_hit is not None:
            beat["pause_after_ms"] = max(
                PACE_PAUSE_MIN_MS, min(PACE_PAUSE_MAX_MS, new_pause)
            )
            report.changed_beat_ids.append(beat_id)
            if rule_hit == "scene_end":
                report.scene_end_count += 1
                streak_ms = 0
                last_long_idx = i
            elif rule_hit == "turn":
                report.turn_count += 1
                streak_ms = 0
                last_long_idx = i
            elif rule_hit == "breath":
                report.breath_count += 1
                streak_ms = 0
                last_long_idx = i
            elif rule_hit == "panel_switch":
                # 规则 D：只抬高停顿，不重置连说累计与长停顿间隔基准，
                # 避免 400ms 切分镜被误当成换气口从而抑制后续规则 B / C。
                report.panel_switch_count += 1
            else:
                # 规则 E：同图保底留白——同样只抬高停顿，不重置连说累计与
                # 长停顿间隔基准，避免 150ms 保底被误当成换气口。
                pass

    # 统一夹逼（含未被规则触达的 beat，防御非法历史值），不改任何其它字段。
    for beat in paced:
        beat["pause_after_ms"] = max(
            PACE_PAUSE_MIN_MS,
            min(PACE_PAUSE_MAX_MS, int(beat.get("pause_after_ms") or 0)),
        )
    # Patch v4.44：风格语速偏置（默认 1.0 = 完全不动，避免回归）。
    if abs(speed_bias - 1.0) > 1e-9:
        for beat in paced:
            raw_speed = beat.get("speed_override")
            if raw_speed is None:
                continue
            try:
                current = float(raw_speed)
            except (TypeError, ValueError):
                continue
            beat["speed_override"] = round(current * speed_bias, 4)
    report.updated_count = len(report.changed_beat_ids)
    return paced, report
