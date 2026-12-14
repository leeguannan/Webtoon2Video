"""Stage 4：调用百炼 ``qwen-plus`` 结合记忆快照生成解说稿。

规范第 4.1 / 4.2 节要点：

* 强制加载 ``ep_{K-1}`` 只读快照（由 :class:`core.memory.StoryBibleManager` 保证）；
* Prompt 上下文 = 篇章摘要 + 近 3 话详摘 + ``open`` 伏笔 + 至多 2 条远期召回；
* 产出 ``NarrationScript``（JSON）与可读版 ``script_readable.md``；
* 结束后合并 ``character_updates`` / ``new_plot_threads`` / ``resolved_thread_ids``，
  写新快照 ``bible_snapshots/ep_{no:03d}.json``；每满 10 话用百炼压缩归档一条 ``ArcSummary``。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sys
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.character_unify import (
    _GENERIC_ROLE_NAMES,
    CharacterNameCanonicalizer,
    are_homophone_name_variants,
    build_character_canonicalizer,
    is_generic_alias_candidate,
)
from core.config import ConcurrencyConfig, SeriesConfig, load_series_config
from core.normalize import (
    EMOTION_VALUES,
    INLINE_SFX_TAG_RE,
    MAX_SPEED_OVERRIDE,
    MIN_NARRATION_CHARS,
    MIN_DIALOGUE_CHARS,
    MIN_SPEED_OVERRIDE,
    apply_dialogue_speaker_inheritance,
    apply_dialogue_turn_state_machine,
    coerce_float,
    coerce_int,
    coerce_str,
    coerce_str_list,
    deduplicate_adjacent_beats,
    get_effective_sfx_keys,
    to_simplified_chinese,
    is_psychological_lead,
    normalize_dialogue_quotes,
    normalize_script_payload,
    quote_char_count,
)
from core import panel_narration
from core.io_utils import write_json_atomic
from core.manifest import utc_now
from core.memory import Stage4Context, StoryBibleManager, gender_tag
from core.memory_audit import audit_episode_memory
from core.memory_draft import (
    build_draft_from_script,
    save_memory_draft,
)
from core.panel_ids import PanelIdResolver, panel_sort_key
from core.panel_scope import order_beats_by_scene
from core.schemas import (
    ArcSummary,
    CameraMotion,
    CharacterProfile,
    EpisodeStoryDraft,
    EpisodeStoryboard,
    NarrationScript,
    PanelMeta,
    PanelVisionInfo,
    ScriptBeat,
    StoryBibleV2,
    StoryboardScene,
    StoryChapter,
    VisionWindowOutput,
    load_model,
    save_model,
)
from core.style_profiles import (
    DEFAULT_STYLE_PROFILE_ID,
    StyleProfileSpec,
    get_style_profile,
    resolve_series_style_profile,
)
from providers.llm_base import (
    ChatMessage,
    LLMClient,
    LLMError,
    LLMTruncatedError,
    parse_json_response,
)
from stages.s3_vision import is_text_only_card
from utils.tts_tags import (
    MINIMAX_TAG_SPLIT_PATTERN,
    mask_minimax_tts_tags,
    strip_minimax_tts_tags,
)



from stages.s4_parts.s4_pronoun_names import (  # noqa: F401  门面重导出
    sanitize_script_pronouns,
)
from stages.s4_parts.s4_panel_narration import (  # noqa: F401  门面重导出
    generate_marked_narrations,
    inject_marked_narrations,
    uncovered_marked_panels,
)
from stages.s4_parts.s4_beat_invariants import (
    check_beat_invariants,
    merge_lead_into_previous_narration,
)
from stages.s4_parts.s4_memory_sync import (
    _QUOTED_SPEECH_RE,
    _GENDER_BY_ROLE_SLOT,
    _ANONYMOUS_SPEAKER_MARKERS,
    _ANONYMOUS_ROLE_SLOTS,
    is_anonymous_speaker_role,
    _anonymous_role_gender,
    route_anonymous_speaker_beats,
    _GENERIC_SPEAKER_NAME_MARKERS,
    _is_generic_speaker_name,
    _beat_field,
    _speaker_gender_for_role,
    _character_profile_names,
    _VISUAL_TRAIT_KEYWORDS,
    _TRAIT_COLOR_PREFIX,
    _vision_panel_rows,
    _trait_phrases,
    extract_character_visual_traits,
    collect_missing_characters_from_script,
    load_existing_character_profiles,
    _canonicalize_role_name,
    _format_final_beats_brief,
    _format_vision_brief,
    reconcile_episode_memory_with_script,
    _coerce_induced_memory,
    synthesize_episode_memory_from_script,
    _SPEECH_VERBS,
    _QUOTE_LEAD_PUNCT,
    _SENTENCE_END_PUNCT,
    _COMPLETE_SENTENCE_RE,
    _NON_NAME_PREFIXES,
    _PRONOUN_LEADING_CHARS,
    _NARRATOR_ROLES,
    exclude_pure_text_cards,
    _character_gender_index,
    _infer_speaker,
    _resolve_speaker_gender,
    _pick_speaker_role,
    _is_spoken_quote_segment,
    split_mixed_quote_beats,
    sanitize_spoiler_dialogue_leads,
    sanitize_spoiler_dialogue_paraphrases,
    sanitize_telegraphic_leads,
    flag_telegraphic_fragments,
)  # noqa: F401

from stages.s4_parts.s4_pacing import (
    PACE_LEAD_IN_MAX_MS,
    PACE_SCENE_END_MS,
    PACE_TURN_MS,
    PACE_BREATH_MS,
    PACE_PANEL_SWITCH_MS,
    PACE_STREAK_TRIGGER_MS,
    PACE_MIN_BEAT_GAP,
    PACE_EXISTING_LONG_MS,
    PACE_LONG_PAUSE_MS,
    PACE_PAUSE_MIN_MS,
    PACE_PAUSE_MAX_MS,
    PACE_TURN_KEYWORDS,
    PACE_TURN_SFX,
    PACE_SUSPENSE_ENDINGS,
    PACE_BREATH_ENDINGS,
    PACE_NARRATOR_ROLES,
    PACE_SENTENCE_ENDINGS,
    PACE_SAME_PANEL_MIN_MS,
    PacingReport,
    _beat_text,
    _beat_speaker,
    _is_narrator,
    _is_lead_in,
    _is_suspense_ending,
    _scene_panel_index,
    _scene_ordinal_index,
    _beat_scene_ordinal,
    _beat_last_panel_id,
    _beat_first_panel_id,
    _beat_panel_count,
    apply_narrative_pacing,
)  # noqa: F401

from stages.s4_parts.s4_motion import (
    MOTION_TALL_RATIO,
    MOTION_WIDE_RATIO,
    MOTION_IMPACT_SFX,
    MOTION_IMPACT_SFX_CUES,
    MOTION_IMPACT_EMOTIONS,
    MOTION_PUSH_EMOTIONS,
    MOTION_EMOTION_KEYWORDS,
    MOTION_IMPACT_SHORT_MAX,
    MOTION_MAX_SHAKE_STREAK,
    MOTION_MAX_DYNAMIC_STREAK,
    MOTION_GUIDE_SHORT_MAX,
    MOTION_GUIDE_PAUSE_MAX,
    MOTION_CALM_EMOTIONS,
    MOTION_FALLBACK_SIZE,
    MotionAssignReport,
    _index_panel_metas,
    _panel_geometry,
    _beat_emotion,
    _beat_core_text,
    _extract_beat_sfx_keys,
    _beat_sfx_keys_text,
    SFX_CONTEXT_HINTS,
    _sfx_key_from_keywords,
    enrich_sfx_suggestions,
    _beat_is_impact,
    _beat_is_guide_short,
    MOTION_AUTO_ALLOWED,
    _motion_preference_allowed,
    apply_auto_motions,
    load_episode_panel_metas,
    MONTAGE_TEXT_MIN_CHARS,
    MONTAGE_TEXT_MAX_CHARS,
    _montage_fallback_text,
    compress_scene_montage,
)  # noqa: F401

from stages.s4_parts.s4_storyboard_scope import (
    _ERROR_PANEL_ID_RE,
    _strip_punctuation,
    _quote_core,
    validate_storyboard_coverage,
    _storyboard_constraints_block,
    _scene_directives_block,
    _scene_count_feedback,
    _important_panel_ids,
    _resolve_storyboard_context,
    _converge_panel_pool,
    _build_story_context_panels,
    OFF_CAMERA_NOTE_HEADER,
    _TEXT_CARD_CONTENT_MARKERS,
    _OFF_CAMERA_TEXT_MAX_CHARS,
    _PLATFORM_NOISE_TYPES,
    _text_card_text_content,
    collect_off_camera_text_notes,
    _off_camera_notes_block,
    _chapter_panel_span,
    _pair_chapters_with_scenes,
    _merge_unpaired_chapters,
    _scene_window,
    _assign_scene_id,
    _clamp_beat_speed_overrides,
    _splice_scene_beats,
    _merge_scene_beats,
    _order_beats_by_scene,
    _renumber_beats,
    _ordered_panel_ids,
    _beat_target_panel_ids,
    _canonicalize_beat_panel_ids,
    validate_beat_alignment,
    _map_alignment_errors_to_plans,
    _repair_isolated_lookahead_beats,
    _clamp_regressive_beats,
    # Patch v4.72：精准缺失检出 / 按幕体量预算 / 长幕子分段。
    find_missing_locked_quotes,
    allocate_scene_beat_budgets,
    locate_quote_panels,
    split_scene_for_4b,
    # Patch v4.73：多轮补写后仍缺失台词的确定性兜底补齐。
    inject_missing_locked_quotes,
    _scene_hit_beats,
)  # noqa: F401

#: 门面重导出清单：统一引用一次，保证 ruff 视其为已使用且 `from ... import *`
#: 的可见集合与原单体模块保持一致（下划线名字不进 ``*``，只保留在模块属性上）。
_FACADE_EXPORTS = (
    _QUOTED_SPEECH_RE,
    _GENDER_BY_ROLE_SLOT,
    _ANONYMOUS_SPEAKER_MARKERS,
    _ANONYMOUS_ROLE_SLOTS,
    is_anonymous_speaker_role,
    _anonymous_role_gender,
    route_anonymous_speaker_beats,
    _GENERIC_SPEAKER_NAME_MARKERS,
    _is_generic_speaker_name,
    _beat_field,
    _speaker_gender_for_role,
    _character_profile_names,
    _VISUAL_TRAIT_KEYWORDS,
    _TRAIT_COLOR_PREFIX,
    _vision_panel_rows,
    _trait_phrases,
    extract_character_visual_traits,
    collect_missing_characters_from_script,
    load_existing_character_profiles,
    _canonicalize_role_name,
    _format_final_beats_brief,
    _format_vision_brief,
    reconcile_episode_memory_with_script,
    _coerce_induced_memory,
    synthesize_episode_memory_from_script,
    _SPEECH_VERBS,
    _QUOTE_LEAD_PUNCT,
    _SENTENCE_END_PUNCT,
    _COMPLETE_SENTENCE_RE,
    _NON_NAME_PREFIXES,
    _PRONOUN_LEADING_CHARS,
    _NARRATOR_ROLES,
    exclude_pure_text_cards,
    _character_gender_index,
    _infer_speaker,
    _resolve_speaker_gender,
    _pick_speaker_role,
    _is_spoken_quote_segment,
    split_mixed_quote_beats,
    sanitize_spoiler_dialogue_leads,
    sanitize_spoiler_dialogue_paraphrases,
    sanitize_telegraphic_leads,
    flag_telegraphic_fragments,
    PACE_LEAD_IN_MAX_MS,
    PACE_SCENE_END_MS,
    PACE_TURN_MS,
    PACE_BREATH_MS,
    PACE_PANEL_SWITCH_MS,
    PACE_STREAK_TRIGGER_MS,
    PACE_MIN_BEAT_GAP,
    PACE_EXISTING_LONG_MS,
    PACE_LONG_PAUSE_MS,
    PACE_PAUSE_MIN_MS,
    PACE_PAUSE_MAX_MS,
    PACE_TURN_KEYWORDS,
    PACE_TURN_SFX,
    PACE_SUSPENSE_ENDINGS,
    PACE_BREATH_ENDINGS,
    PACE_NARRATOR_ROLES,
    PACE_SENTENCE_ENDINGS,
    PACE_SAME_PANEL_MIN_MS,
    PacingReport,
    _beat_text,
    _beat_speaker,
    _is_narrator,
    _is_lead_in,
    _is_suspense_ending,
    _scene_panel_index,
    _scene_ordinal_index,
    _beat_scene_ordinal,
    _beat_last_panel_id,
    _beat_first_panel_id,
    _beat_panel_count,
    apply_narrative_pacing,
    MOTION_TALL_RATIO,
    MOTION_WIDE_RATIO,
    MOTION_IMPACT_SFX,
    MOTION_IMPACT_SFX_CUES,
    MOTION_IMPACT_EMOTIONS,
    MOTION_PUSH_EMOTIONS,
    MOTION_EMOTION_KEYWORDS,
    MOTION_IMPACT_SHORT_MAX,
    MOTION_MAX_SHAKE_STREAK,
    MOTION_MAX_DYNAMIC_STREAK,
    MOTION_GUIDE_SHORT_MAX,
    MOTION_GUIDE_PAUSE_MAX,
    MOTION_CALM_EMOTIONS,
    MOTION_FALLBACK_SIZE,
    MotionAssignReport,
    _index_panel_metas,
    _panel_geometry,
    _beat_emotion,
    _beat_core_text,
    _extract_beat_sfx_keys,
    _beat_sfx_keys_text,
    SFX_CONTEXT_HINTS,
    _sfx_key_from_keywords,
    enrich_sfx_suggestions,
    _beat_is_impact,
    _beat_is_guide_short,
    MOTION_AUTO_ALLOWED,
    _motion_preference_allowed,
    apply_auto_motions,
    load_episode_panel_metas,
    MONTAGE_TEXT_MIN_CHARS,
    MONTAGE_TEXT_MAX_CHARS,
    _montage_fallback_text,
    compress_scene_montage,
    _ERROR_PANEL_ID_RE,
    _strip_punctuation,
    _quote_core,
    validate_storyboard_coverage,
    _storyboard_constraints_block,
    _scene_directives_block,
    _scene_count_feedback,
    _important_panel_ids,
    _resolve_storyboard_context,
    _converge_panel_pool,
    _build_story_context_panels,
    OFF_CAMERA_NOTE_HEADER,
    _TEXT_CARD_CONTENT_MARKERS,
    _OFF_CAMERA_TEXT_MAX_CHARS,
    _PLATFORM_NOISE_TYPES,
    _text_card_text_content,
    collect_off_camera_text_notes,
    _off_camera_notes_block,
    _chapter_panel_span,
    _pair_chapters_with_scenes,
    _merge_unpaired_chapters,
    _scene_window,
    _assign_scene_id,
    _clamp_beat_speed_overrides,
    _splice_scene_beats,
    _merge_scene_beats,
    _order_beats_by_scene,
    _renumber_beats,
    _ordered_panel_ids,
    _beat_target_panel_ids,
    _canonicalize_beat_panel_ids,
    validate_beat_alignment,
    _map_alignment_errors_to_plans,
    _repair_isolated_lookahead_beats,
    _clamp_regressive_beats,
    find_missing_locked_quotes,
    allocate_scene_beat_budgets,
    locate_quote_panels,
    split_scene_for_4b,
    # Patch v4.73：多轮补写后仍缺失台词的确定性兜底补齐。
    inject_missing_locked_quotes,
    json,
    Collection,
    Mapping,
    dataclass,
    field,
    _GENERIC_ROLE_NAMES,
    are_homophone_name_variants,
    is_generic_alias_candidate,
    EMOTION_VALUES,
    INLINE_SFX_TAG_RE,
    MAX_SPEED_OVERRIDE,
    MIN_DIALOGUE_CHARS,
    MIN_SPEED_OVERRIDE,
    coerce_float,
    coerce_int,
    get_effective_sfx_keys,
    is_psychological_lead,
    normalize_dialogue_quotes,
    quote_char_count,
    panel_sort_key,
    order_beats_by_scene,
    CameraMotion,
    CharacterProfile,
    ScriptBeat,
    StoryBibleV2,
    is_text_only_card,
)

logger = logging.getLogger(__name__)

SCRIPT_DIR_NAME = "04_script"
OVERVIEW_PROMPT_FILENAME = "script_overview.md"
#: Patch v3.0-7：Step 4A「故事编剧」提示词（说书体正文，Story-First）。
#: 文件在 ``backend/prompts/`` 下，与 ``04_script/story_draft.md``（人工稿）同名但不同目录。
STORY_PROMPT_FILENAME = "story_draft.md"
#: Patch v3.0-7：Step 4B「拆拍配图」提示词。
NARRATE_PROMPT_FILENAME = "script_narrate.md"
#: 机器可读的故事稿快照。
STORY_DRAFT_FILENAME = "story_draft.json"
#: 人工可编辑的故事稿（记事本直接改，改完用 ``w2v narrate-from-story`` 出片）。
STORY_DRAFT_MD_FILENAME = "story_draft.md"
SCRIPT_FILENAME = "script.json"
READABLE_FILENAME = "script_readable.md"
#: Patch v4.56：4B 定稿后的后置记忆归纳提示词与单话体检报告落盘文件名。
INDUCE_PROMPT_FILENAME = "memory_induce.md"
MEMORY_AUDIT_FILENAME = "memory_audit.json"

#: 单批撰稿覆盖的最大面板数。长话（实测 77 格）会被切成多批，每批输出体量
#: 远低于 ``max_tokens``，从根上消除 ``finish_reason=length`` 截断整份 JSON 的问题。
DEFAULT_BATCH_SIZE = 15
#: 概览段只产元数据（钩子/摘要/角色/伏笔），4000 token 充裕。
OVERVIEW_MAX_TOKENS = 4000
#: Patch v3.0-7：4A 说书体正文 550~1100 字 + 3~8 章章节稿，6000 不够用。
STORY_DRAFT_MAX_TOKENS = 12000
#: Patch v3.0-7：4B 单章拆拍的输出上限（整章约 5~20 条解说句）。
NARRATE_MAX_TOKENS = 8000
#: Patch v3.0-7：单章候选分镜上限，超出则按序拆成多次调用。
#: 单章 4B 调用的候选分镜上限。Patch v3.0 小修：40 太小，单章稍长就被拆成
#: 两批，而两批都带着同一份 chapter.story_prose，等于把同一段故事讲两遍。
#: 120 覆盖常规整话规模，只有极端超长话才会触发切片（并平分条数预算）。
CHAPTER_MAX_PANELS = 120
#: 百炼 qwen3 系模型默认开启长链思考（thinking），复杂撰稿任务的推理 token 会
#: 撞穿 180s 请求超时（实测 88 格 4A 连续 4 次 ReadTimeout）；compatible-mode 统一
#: 接受 ``enable_thinking=False``（qwen3.8-max / qwen-plus 均实测兼容），关掉后
#: 同一 4A 任务 34.2s 完成且产出过 schema 校验。所有 Stage 4 LLM 调用统一透传。
_NO_THINKING_KWARGS: dict[str, object] = {"enable_thinking": False}

#: Patch v3.3 Patch 15：Stage 4 新旗舰模型未开通/无权限时的有序降级链。
#: 配置的主模型在链中时取其后的候选；不在链中（自定义模型）时整条链都作为候选。
#: Patch v4.17：把百炼 DeepSeek（deepseek-v4.1-flash-1017）放到链首——
#: 它是控制台可选项里的高性价比主力，账号未开通该模型权限时按本链有序退回
#: qwen4-max → qwen3.8-max → qwen3.7-plus → qwen-plus；链中其余模型的行为不变
#: （主模型是 qwen 系时，候选依旧只取它之后的那些）。
MODEL_FALLBACK_CHAIN: tuple[str, ...] = (
    "deepseek-v4.1-flash-1017",
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.7-plus",
    "qwen-plus",
)

#: 模型不可用类错误的识别标记（百炼 ModelNotFound / AccessDenied /
#: InvalidParameter 与 HTTP 404/403，消息体均为英文错误码或中文「未开通」）。
_MODEL_ACCESS_ERROR_MARKERS: tuple[str, ...] = (
    "modelnotfound",
    "accessdenied",
    "invalidparameter",
    "permission denied",
    "not found",
    "no access",
    "404",
    "403",
    "未开通",
    "无权限",
    "没有权限",
)


def is_model_access_error(exc: BaseException) -> bool:
    """判断异常是否为「模型未开通/无权限/不存在」类（可降级重试）。

    只认 provider 层的 :class:`LLMError`，截断、JSON 结构等其他错误不触发降级。
    """
    if not isinstance(exc, LLMError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _MODEL_ACCESS_ERROR_MARKERS)


def _fallback_candidates(primary_model: str) -> list[str]:
    """主模型之后的降级候选（主模型不在链中时返回整条链）。"""
    if primary_model in MODEL_FALLBACK_CHAIN:
        index = MODEL_FALLBACK_CHAIN.index(primary_model)
        return list(MODEL_FALLBACK_CHAIN[index + 1 :])
    return list(MODEL_FALLBACK_CHAIN)


async def run_with_model_fallback(
    primary_model: str,
    call_async: Callable[[str], Awaitable[Any]],
    *,
    label: str = "Stage 4 LLM 调用",
) -> Any:
    """按 :data:`MODEL_FALLBACK_CHAIN` 执行一次带降级的模型调用。

    ``call_async(model)`` 接收实际使用的模型名、返回 awaitable；只有模型访问类
    错误（见 :func:`is_model_access_error`）才换下一个候选，其余异常原样抛出，
    候选耗尽后抛出最后一次异常。
    """
    candidates = _fallback_candidates(primary_model)
    current = primary_model
    while True:
        try:
            return await call_async(current)
        except Exception as exc:  # noqa: BLE001 - 按错误类型决定是否降级
            if not is_model_access_error(exc) or not candidates:
                raise
            next_model = candidates.pop(0)
            print(
                f"[s4_scriptwriter] 告警：{label} 模型 {current} 不可用"
                f"（{type(exc).__name__}: {exc}），自动回退到 {next_model}",
                file=sys.stderr,
            )
            current = next_model
#: Patch v2.6-5：顺位校验失败后，把错误详情打回模型重写的最大次数。
ALIGNMENT_MAX_RETRIES = 2
#: ``ScriptBeat.focus_hint`` 的合法取值（与 schemas 保持一致）。
FOCUS_HINTS = frozenset({"full", "top", "bottom", "center"})
#: Patch v3.0-7：``tts_text`` 里的拼音（含声调字母或连续 ASCII 字母）必须被拦下。
#: 模型自己写拼音会让 TTS 念成字母；多音字读音只能由 Stage 5 的发音词典注入。
TTS_PINYIN_PATTERN = re.compile(
    r"[a-zA-Zāáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜ]{2,}"
)
#: Patch v3.0-7：专有名词白名单（不是拼音，不拦）。
TTS_ALLOWED_WORDS = frozenset(
    {
        "webtoon",
        "line",
        "bgm",
        "ok",
        "mc",
        "dj",
        "tv",
        "mv",
        "op",
        "ed",
        "cd",
        "se",
        "pc",
        "npc",
        "id",
    }
)
#: 全话解说句条数规格（与 prompts/script_narrate.md 铁律一保持一致）。
#: Patch v3.1 Patch 10：整体收紧到 35~50 条，让成品稳定落在 2.5~3.5 分钟。
BEAT_TOTAL_MIN = 35
BEAT_TOTAL_MAX = 50

#: Patch v3.1 Patch 10：故事正文里禁止出现的「元词汇」黑名单。
#:
#: 这些词是「看图写话」的产物——把画面里的字、框、气泡当成可念的东西念出来，
#: 或者像旁白一样描述镜头本身。命中只告警（附带反馈给 4B），不阻断流水线。
META_VOCABULARY_BLACKLIST: tuple[str, ...] = (
    "手写体",
    "二字",
    "字幕",
    "幕布",
    "画面中",
    "画面上",
    "这一格",
    "镜头",
    "气泡",
    "文字框",
    "对话框",
)

#: 连续以「他 / 她」开头的句子达到该长度即视为「代词连环糊涂账」。
PRONOUN_RUN_LIMIT = 3

#: 句末标点（切句用）。
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


def _split_sentences(text: str) -> list[str]:
    """按句末标点切句，忽略空句。"""
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(text or "") if part.strip()]


def detect_meta_vocabulary(text: str) -> list[str]:
    """扫出故事正文里的元词汇与「他/她」连环开头。

    返回问题描述列表（空列表表示干净）。两项检查：

    1. **元词汇**：命中 :data:`META_VOCABULARY_BLACKLIST` 里的词（如「手写体」
       「幕布」「画面中」）——这些是把画面的字/框当实体念出来的典型痕迹；
    2. **代词连环**：连续 :data:`PRONOUN_RUN_LIMIT` 句以上以「他」「她」开头，
       观众闭眼听会分不清谁对谁做了什么。
    """
    problems: list[str] = []
    body = text or ""
    hits = [word for word in META_VOCABULARY_BLACKLIST if word in body]
    if hits:
        problems.append("正文出现元词汇：" + "、".join(hits))

    run = 0
    longest = 0
    for sentence in _split_sentences(body):
        if sentence[:1] in {"他", "她"}:
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    if longest >= PRONOUN_RUN_LIMIT:
        problems.append(f"正文有连续 {longest} 句以「他/她」开头，人物指代混乱")
    return problems


def _story_style_feedback(draft: object) -> str:
    """把 4A 产物里的元词汇/代词问题整理成给 4B 的附加反馈（非阻断）。"""
    chapters = getattr(draft, "chapters", None) or []
    problems: list[str] = []
    for chapter in chapters:
        prose = getattr(chapter, "story_prose", "") or ""
        for item in detect_meta_vocabulary(prose):
            problems.append(f"{item}（第 {getattr(chapter, 'chapter_index', '?')} 章）")
    full = getattr(draft, "full_story_markdown", "") or ""
    for item in detect_meta_vocabulary(full):
        problems.append(item)
    if not problems:
        return ""
    return (
        "【故事稿自检告警】"
        + "；".join(dict.fromkeys(problems))
        + "。解说句里请改用人物姓名或明确身份指代，不要念出画面里的字/框/镜头，"
        "也不要连续用「他/她」开头。"
    )


def _filter_feedback_for_window(
    errors: Sequence[str], window_panel_ids: Sequence[str]
) -> list[str]:
    """把全局校验错误过滤成「本章能修」的反馈。

    真机实测：把全话错误广播给每一章时，模型在自己窗口里根本看不到出错的
    panel（如第 1 章收到 p_047 的错误），反馈无效且干扰重写。规则：

    * 错误文本含 panel id（顺位类错误）：仅当至少一个 id 落在本章窗口才保留；
    * 不含 panel id（拼音、空绑定等）：任何章都可能犯，保留并全局广播。
    """
    window = set(window_panel_ids)
    matched: list[str] = []
    for item in errors:
        ids = _ERROR_PANEL_ID_RE.findall(item)
        if not ids or any(pid in window for pid in ids):
            matched.append(item)
    return matched


def _chapter_beat_budget(chapter_count: int) -> tuple[int, int]:
    """按章数平分全话 35~50 条的条数预算，返回单章 ``(下限, 上限)``。"""
    chapter_count = max(1, chapter_count)
    low = max(3, BEAT_TOTAL_MIN // chapter_count)
    high = max(low + 2, -(-BEAT_TOTAL_MAX // chapter_count))  # ceil 除法
    return low, high


def _merge_lead_beats(
    merged_beats: list[dict[str, Any]], characters: Any
) -> list[dict[str, Any]]:
    """把「只有引导词」的旁白 Beat 并回前一条旁白，并把体检条目打出来（Patch v4.82）。

    归并是幂等的（跑第二次结果相同），所以两条收口链（正常链路 / 兜底补入后的
    重跑链）都可以安全地各调一次。
    """
    merged, issues = merge_lead_into_previous_narration(
        merged_beats, characters=characters
    )
    for issue in issues:
        kind = str(issue.get("kind") or "")
        if kind == "lead_too_long":
            print(
                f"[s4] 提醒：{issue.get('beat_id')} 的引导句与上一句合并后会到 "
                f"{issue.get('merged_chars')} 字（上限 {issue.get('max_chars')}），"
                "保持分开不合并",
                file=sys.stderr,
            )
        elif kind == "contentful_lead_without_narrator":
            print(
                f"[s4] 提醒：{issue.get('beat_id')} 的开口引导句自带画面描写，"
                "但前面没有旁白可以并入（写稿时应把描写与引导写进同一条）",
                file=sys.stderr,
            )
    return merged


def _split_budget(budget_text: str, parts: int) -> list[str]:
    """把 ``"5~11 条"`` 形式的章预算按切片数平分；解析失败则首片保留原文。"""
    parts = max(1, parts)
    numbers = [int(value) for value in re.findall(r"\d+", budget_text or "")]
    if not numbers:
        return [budget_text] + [""] * (parts - 1)
    low = numbers[0]
    high = numbers[-1] if len(numbers) >= 2 else low
    per_low = max(1, low // parts)
    per_high = max(per_low + 1, -(-high // parts))
    return [f"{per_low}~{per_high} 条" for _ in range(parts)]


# --------------------------------------------------------------------------
# Patch v4.0 Patch 19：Scene-Grounded 逐幕撰稿（动态配额 + 覆盖校验）
# --------------------------------------------------------------------------
#: Patch v4.0 Patch 19：全话解说句条数的动态上限（旧写死 50 条已废弃）。
BEAT_TOTAL_HARD_MAX = 90
#: Patch v4.0 Patch 19：单话故事正文的动态字数区间。
STORY_WORD_HARD_MAX = 1700


def compute_episode_beat_budget(
    active_scene_count: int, valid_panel_count: int
) -> tuple[int, int]:
    """按「幕数 + 分镜密度」计算全话解说句条数预算，返回 ``(下限, 上限)``。

    * 每幕基础 6~10 条；
    * ``total_min = max(35, active_scene_count * 5)``；
    * ``total_max = min(90, max(55, active_scene_count * 10,
      round(valid_panel_count * 1.05)))``。

    例：8 幕 / 75 格 → ``(40, 80)``（旧写死的 50 条上限明显不够用）。
    """
    scenes = max(1, int(active_scene_count))
    panels = max(0, int(valid_panel_count))
    total_min = max(BEAT_TOTAL_MIN, scenes * 5)
    total_max = min(
        BEAT_TOTAL_HARD_MAX,
        max(55, scenes * 10, round(panels * 1.05)),
    )
    if total_max < total_min:
        total_max = total_min
    return total_min, total_max


def compute_story_word_budget(
    active_scene_count: int,
    valid_panel_count: int,
    locked_quote_chars: int = 0,
) -> tuple[int, int]:
    """按幕数、有效分镜数与必保台词字数计算故事正文字数预算。

    Patch v4.72：旧公式只看幕数（``scenes * 130`` / ``scenes * 210``），
    「3 幕 84 格」这种「幕少但分镜极密」的话会被压到 ``600~1000 字``，
    4A 故事反写只能把 67 格细节压缩成一两句。现在把 ``valid_panel_count``
    也纳入计算：

    * ``low = max(600, scenes * 130, round(panels * 10))``；
    * ``high = max(1000, low + 300, min(3200, max(scenes * 210, round(panels * 22))))``。

    Patch v4.73：再纳入``locked_quote_chars``（必保台词核心字数合计）。
    台词密集的话单靠分镜数算预算仍然不够——实测「3 幕 84 格」的第一幕
    有 103 句必保原话、核心 1755 字，而旧预算上限只有 1848 字，模型要么
    把台词合并成转述、要么整句删掉，4B 再怎么补也补不回来。所以台词部分
    按 ``1.15`` / ``1.6`` 倍水位给足，并把上限从 3200 放宽到 6000。

    兼容性：不传 ``locked_quote_chars`` 时行为与旧公式完全一致
    （``(1, 3)`` → ``(600, 1000)``、``(5, 15)`` → ``(650, 1050)``、
    ``(8, 75)`` → ``(1040, 1680)``）。
    """
    scenes = max(1, int(active_scene_count))
    panels = max(0, int(valid_panel_count))
    quotes = max(0, int(locked_quote_chars))
    low = max(600, scenes * 130, round(panels * 10))
    high = max(
        1000,
        low + 300,
        min(3200, max(scenes * 210, round(panels * 22))),
    )
    if quotes > 0:
        low = max(low, round(quotes * 1.15))
        high = max(high, round(quotes * 1.6))
    # 上限放宽到 6000 字，仍给一个封顶避免单话无限膨胀。
    high = min(max(high, low), 6000)
    if high < low:
        high = low
    return low, high


def compute_scene_story_word_budgets(
    active_scenes: Sequence[StoryboardScene],
    total: tuple[int, int],
) -> list[tuple[int, int]]:
    """把整话正文预算按各幕必保台词字数占比分配到每一幕。

    Patch v4.73：整话预算够，并不代表每章都够——实测 ep_018 的三章正文是
    ``1960 / 115 / 221`` 字，后两章远低于整话下限。这里按「台词字数 + 一个
    最小基数」分配，让台词多的幕拿到更长篇幅，同时保证每幕至少有
    ``MIN`` 字可用。

    返回与 ``active_scenes`` 一一对应的 ``(下限, 上限)`` 列表。
    """
    scenes = list(active_scenes or ())
    if not scenes:
        return []
    low_total, high_total = max(1, int(total[0])), max(1, int(total[1]))
    weights = [
        # 台词字数 + 60 字基数：没有台词的幕也保底拿到一小段叙述空间。
        sum(len(_quote_core(str(quote))) for quote in (scene.locked_quotes or ()))
        + 60
        for scene in scenes
    ]
    weight_sum = sum(weights) or len(scenes)
    budgets: list[tuple[int, int]] = []
    for weight in weights:
        share = weight / weight_sum
        scene_low = max(120, round(low_total * share))
        scene_high = max(scene_low + 60, round(high_total * share))
        budgets.append((scene_low, scene_high))
    return budgets

#: Patch v4.72：覆盖不足时最多补写几轮（每轮补完都重新做覆盖复检）。
COVERAGE_MAX_RETRIES = 2
#: Patch v4.72：单批定向补写的必保台词条数上限（超出则按分镜窗口分批）。
COVERAGE_BATCH_QUOTES = 15


def _split_pending_quotes(quotes: Sequence[str]) -> list[list[str]]:
    """把待补的必保台词按批切开（每批最多 :data:`COVERAGE_BATCH_QUOTES` 条）。

    旧实现把整幕 103 句拼成一条两千多字的反馈丢给模型，模型只能挑十几句；
    分批后每批 12~15 句，配合子段窗口，模型才念得全。空列表时返回
    ``[[]]``，让调用方走「未覆盖分镜」的整段补写分支。
    """
    items = [str(item) for item in quotes]
    if not items:
        return [[]]
    return [
        items[start : start + COVERAGE_BATCH_QUOTES]
        for start in range(0, len(items), COVERAGE_BATCH_QUOTES)
    ]


def _quote_batch_window(
    window: Sequence[str],
    batch_quotes: Sequence[str],
    owners: Mapping[str, Sequence[str]],
) -> list[str]:
    """某批缺失台词对应的分镜窗口（归属分镜的首尾区间，前后各留一格上下文）。"""
    panels = list(dict.fromkeys(str(item) for item in window))
    if not batch_quotes or not panels:
        return panels
    positions = [
        panels.index(panel_id)
        for quote in batch_quotes
        for panel_id in (owners.get(quote) or ())
        if panel_id in panels
    ]
    if not positions:
        return panels
    low = max(0, min(positions) - 1)
    high = min(len(panels) - 1, max(positions) + 1)
    return panels[low : high + 1]


#: 篇章摘要压缩器（Stage 4 用百炼 ``qwen-plus`` 压缩待归档原文）。
ArcCompressor = Callable[[str], Awaitable[str]]


class ScriptWriterError(RuntimeError):
    """Stage 4 撰稿失败。"""


def script_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """``04_script`` 目录路径。"""
    return Path(series_dir) / "episodes" / f"ep_{episode_no:03d}" / SCRIPT_DIR_NAME


def episode_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """某话根目录：``episodes/ep_XXX/``（Patch v4.28 自动分配动效要读 ``02_panels``）。"""
    return Path(series_dir) / "episodes" / f"ep_{episode_no:03d}"


def load_prompt_template(name: str) -> str:
    """读取撰稿提示词模板。"""
    path = Path(__file__).resolve().parents[2] / "prompts" / name
    if not path.is_file():
        raise ScriptWriterError(f"提示词模板缺失：{path}")
    return path.read_text(encoding="utf-8")


def load_style_guidance(style_profile: StyleProfileSpec | None) -> str:
    """读取风格提示词片段（Patch v4.44）。

    风格片段来自 ``backend/prompts/styles/<file>``；``drama_suspense`` 的片段
    **只复述既有铁律、不新增任何要求**（保证与 4.43 语义等价）。

    片段缺失时返回空串（只降级，不阻断流水线）。
    """
    profile = (
        style_profile
        if style_profile is not None
        else get_style_profile(DEFAULT_STYLE_PROFILE_ID)
    )
    fragment_file = profile.narrative.prompt_fragment_file
    if not fragment_file:
        return ""
    try:
        return load_prompt_template(f"styles/{fragment_file}").strip()
    except ScriptWriterError as exc:
        logger.warning("[stage4] 风格提示词片段缺失，按无片段继续：%s", exc)
        return ""


def render_prompt(template: str, mapping: dict[str, str]) -> str:
    """把模板中的 ``{{TOKEN}}`` 占位符替换为实际内容。"""
    rendered = template
    for key, value in mapping.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def format_panel_list(
    panels: Sequence[PanelVisionInfo],
    reference_only_ids: Iterable[str] | None = None,
) -> str:
    """把一批 Stage 3 面板渲染成撰稿 Prompt 片段。

    Patch v3.1 Patch 10：纯字卡（``is_pure_text_card=True``）会在分镜 ID 后面
    标上 ``[纯字卡]``，提示 4B 尽量跳过这类「白底黑字 PPT 格」。

    Patch v4.36：``reference_only_ids`` 里的分镜是「只在 4A 讲故事时作参考、
    不会出镜」的那些（被移出/跳过的分镜）。它们会被标上
    ``[仅参考剧情·不出镜]``——台词仍然保留（那也是真实剧情），但模型不能
    为它们单独开章、也不能在 4B 里引用它们的编号。
    """
    if not panels:
        return "（本话暂无视觉抽取结果）"
    reference_only = {str(item) for item in (reference_only_ids or ())}
    lines: list[str] = []
    for panel in panels:
        # Patch v4.44：繁中前置规范化 —— 视觉摘要与台词先转简体再喂给 LLM，
        # 避免同一话里「繁中原文 + 简体脚本」两套字形互相干扰。
        # to_simplified_chinese 只动汉字，MiniMax 标签与 [sfx:key] 原样透传。
        dialogues = "；".join(
            f"{item.speaker_guess}：{to_simplified_chinese(item.text)}"
            for item in panel.dialogues
        )
        parts = [f"- {panel.panel_id}："]
        if str(panel.panel_id) in reference_only:
            parts.append("[仅参考剧情·不出镜]")
        if getattr(panel, "is_pure_text_card", False):
            parts.append("[纯字卡]")
        # Patch v4.56：时空标签——回忆格中的年轻时代角色不得与当前时间线串名。
        # 旧 vision.json 没有 timeline_type 时 getattr 回落 present，不打标签。
        timeline_type = str(getattr(panel, "timeline_type", "present") or "present").lower()
        if timeline_type == "flashback":
            parts.append("[回忆/闪回]")
        elif timeline_type == "dream":
            parts.append("[梦境]")
        # Patch v4.77：人工在逐格检视器里标记的「画面出镜人物」。
        # 只给确定的主名，帮撰稿直接用人名而不是「金发西装男子」；
        # 旧 vision.json 没有该字段时不打标签，Prompt 与 v4.76 完全一致。
        # 与 [仅参考剧情·不出镜] 同口径：这格出镜的人是谁，模型说了不算。
        characters = [
            to_simplified_chinese(str(name)).strip()
            for name in (getattr(panel, "characters", ()) or ())
            if str(name).strip()
        ]
        if characters:
            parts.append(f"[出镜：{'、'.join(characters)}]")
        parts.append(to_simplified_chinese(panel.scene_summary))
        if dialogues:
            parts.append(f"对白：{dialogues}")
        if panel.sfx_list:
            parts.append(f"音效：{'、'.join(panel.sfx_list)}")
        # Patch v4.58：Stage 3 后置核查告警——该格人物归属存疑，提醒撰稿模型
        # 对该格保持保守（优先采信画面描述与用户备注，不要自行补全存疑人名）。
        # 旧 vision.json 没有 vision_warnings 字段时 getattr 回落空列表，不打标签。
        warnings = list(getattr(panel, "vision_warnings", ()) or ())
        if warnings:
            parts.append(f"[⚠️识图存疑：{'；'.join(warnings[:2])}]")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def chunk_panels(
    panels: Sequence[PanelVisionInfo], size: int = DEFAULT_BATCH_SIZE
) -> list[list[PanelVisionInfo]]:
    """把面板按固定大小切成多批（分批撰稿用）。"""
    if size <= 0:
        raise ValueError("分批大小必须为正整数")
    return [list(panels[i : i + size]) for i in range(0, len(panels), size)]


def validate_tts_text_no_pinyin(beats: Sequence[object]) -> list[str]:
    """校验 ``tts_text`` 里没有拼音（Patch v3.0-7）。

    配音文本由模型自己写时，只允许「标准汉字同音替代」（如「混蛋」「混账」「靠北」），
    **禁止**出现 ``hùn xiǎo`` 这类带声调字母或 ASCII 拼音——TTS 会照字母念出来。
    多音字读音的正确来源是 Stage 5 的发音词典（``pronunciation_overrides``），
    它在合成时注入，与模型产出的 ``tts_text`` 是两条互不干扰的通道。

    Patch v4.14：MiniMax 的语气词标签（``(coughs)`` / ``(clear-throat)`` …）
    全是拉丁字母，扫描前先把这些**完整标签**遮蔽成等长非字母占位符；
    裸单词（例如漏了括号的 ``coughs``）仍然会被拦下。

    返回错误列表，空列表表示通过。
    """
    errors: list[str] = []
    for position, beat in enumerate(beats, start=1):
        if isinstance(beat, dict):
            raw = beat.get("tts_text")
        else:
            raw = getattr(beat, "tts_text", None)
        if not isinstance(raw, str) or not raw.strip():
            continue
        for match in TTS_PINYIN_PATTERN.finditer(mask_minimax_tts_tags(raw)):
            token = match.group(0)
            if token.lower() in TTS_ALLOWED_WORDS:
                continue
            errors.append(
                f"第 {position} 条解说的配音文本含拼音「{token}」，"
                "请改写成标准汉字同音词（如「混蛋」「混账」「靠北」）"
            )
            break
    return errors


def _strip_pinyin_plain(text: str) -> str:
    """剥掉一段**不含 MiniMax 标签**的文本里的拼音片段。"""
    return TTS_PINYIN_PATTERN.sub(
        lambda match: match.group(0)
        if match.group(0).lower() in TTS_ALLOWED_WORDS
        else "",
        text,
    )


def strip_pinyin(text: str) -> str:
    """把 ``tts_text`` 里的拼音片段剥掉（兜底用）。

    白名单专有名词（``WEBTOON`` / ``BGM`` 等）不在剥除范围内。
    Patch v4.14：MiniMax 语气词标签与停顿标签**原样保留**（它们不是拼音），
    只剥除标签之外的拉丁字母片段。
    剥完若只剩空白或只剩标签，说明这句的配音文本全靠拼音承载 → 返回空串，
    调用方应把 ``tts_text`` 置 ``None``（字幕 ``narration_text`` 绝不受影响）。
    """
    out: list[str] = []
    cursor = 0
    for match in MINIMAX_TAG_SPLIT_PATTERN.finditer(text):
        out.append(_strip_pinyin_plain(text[cursor : match.start()]))
        out.append(match.group(0))
        cursor = match.end()
    out.append(_strip_pinyin_plain(text[cursor:]))
    cleaned = re.sub(r"\s{2,}", " ", "".join(out)).strip()
    if cleaned and not strip_minimax_tts_tags(cleaned):
        # 只剩语气词 / 停顿标签，没有任何可发音文字 → 等同于空文本。
        return ""
    return cleaned


def render_story_markdown(draft: EpisodeStoryDraft, *, episode_no: int = 0) -> str:
    """把故事稿渲染成**人工可编辑**的 Markdown（``04_script/story_draft.md``）。

    章节按 ``## 标题`` 分节，正文即该章节的说书体故事；人工改完直接用
    ``w2v narrate-from-story`` 续跑，解析时按同样的 ``## `` 规则回读。
    """
    lines: list[str] = [f"# 第 {episode_no} 话 · 故事初稿", ""]
    lines.extend(
        [
            "> 这是自动生成的故事初稿。可以直接改写下面的章节正文，"
            "改完运行 `w2v narrate-from-story` 继续出片。",
            "",
        ]
    )
    for chapter in draft.chapters:
        title = chapter.chapter_title or f"第 {chapter.chapter_index} 段"
        lines.append(f"## {title}")
        lines.append("")
        prose = chapter.story_prose.strip()
        lines.append(prose if prose else "（本章正文为空）")
        lines.append("")
    if not draft.chapters:
        lines.append("## （无章节）")
        lines.append("")
        lines.append(draft.full_story_markdown.strip() or "（无正文）")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def parse_story_markdown(text: str) -> list[tuple[str, str]]:
    """解析人工改写的故事稿 Markdown → ``[(章节标题, 章节正文), ...]``。

    规则与 :func:`render_story_markdown` 对称：以 ``## `` 开头的行是章节标题行，
    其后到下一个 ``## `` 之间的非空行都是该章节正文。
    """
    sections: list[tuple[str, str]] = []
    title: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if title is not None:
                sections.append((title, "\n".join(body).strip()))
            title = line[3:].strip()
            body = []
            continue
        if title is None:
            continue
        if line.strip():
            body.append(line.rstrip())
    if title is not None:
        sections.append((title, "\n".join(body).strip()))
    return sections


def story_draft_from_sections(
    episode_id: str,
    sections: Sequence[tuple[str, str]],
    *,
    ordered_panel_ids: Sequence[str],
    base: EpisodeStoryDraft | None = None,
) -> EpisodeStoryDraft:
    """用人工稿章节重建 :class:`EpisodeStoryDraft`。

    分镜区间沿用机器稿（``story_draft.json``）里已有的 ``panel_hint_range``；
    若人工改动了章节数量，则按顺序把分镜**均匀切分**给各章，保证候选分镜不重叠。
    """
    total = len(ordered_panel_ids)
    chapters: list[StoryChapter] = []
    count = len(sections)
    for index, (title, prose) in enumerate(sections, start=1):
        hint = ("", "")
        if base is not None and index <= len(base.chapters):
            hint = base.chapters[index - 1].panel_hint_range
        if not hint[0] or not hint[1]:
            if count <= 1:
                hint = (
                    ordered_panel_ids[0] if total else "",
                    ordered_panel_ids[-1] if total else "",
                )
            else:
                low = (index - 1) * total // count
                high = index * total // count - 1
                if low > high:
                    low = high
                hint = (
                    ordered_panel_ids[low] if total else "",
                    ordered_panel_ids[high] if total else "",
                )
        chapters.append(
            StoryChapter(
                chapter_index=index,
                chapter_title=title,
                panel_hint_range=hint,
                story_prose=prose,
            )
        )
    full_story = "\n\n".join(
        f"## {title}\n\n{prose}".strip() for title, prose in sections if prose
    )
    return EpisodeStoryDraft(
        episode_id=episode_id,
        hook_opening=base.hook_opening if base is not None else "",
        full_story_markdown=full_story,
        chapters=chapters,
    )


def _chapter_blocks(
    draft: EpisodeStoryDraft | None,
    ordered_panel_ids: Sequence[str],
) -> list[tuple[StoryChapter, list[str]]]:
    """把章节稿与分镜窗口配对：每一章给出它可以挑选的分镜 ID 列表。

    窗口来自 ``chapter.panel_hint_range``（4A 故事反写给的提示区间）；
    缺失或非法时按章节数均匀切分，保证窗口互不重叠且按时间递增，
    这样 4B 逐章顺位产出时全局单调不减天然成立。
    """
    if draft is None or not draft.chapters:
        return []
    windows = assign_chapter_panels(draft.chapters, list(ordered_panel_ids))
    return list(zip(draft.chapters, windows, strict=True))


def _format_panel_ids(
    panel_ids: Sequence[str], panel_map: dict[str, PanelVisionInfo]
) -> str:
    """按给定顺序渲染候选分镜清单（给 4B 挑图用）。

    Patch v3.1 Patch 10：过渡空页 / 窄条（``is_transition_blank=True``）在这里
    再过滤一次，保证送给 4B 的候选清单里绝不出现「纯黑过渡页」这种废帧。

    Patch v3.2 Patch 12：**纯字卡**（``is_pure_text_card=True``）在这里被硬剔除，
    从源头杜绝「白底黑字 PPT 朗读」；整章只剩纯字卡时才兜底保留。
    """
    panels = [
        panel_map[panel_id]
        for panel_id in panel_ids
        if panel_id in panel_map and not panel_map[panel_id].is_transition_blank
    ]
    return format_panel_list(exclude_pure_text_cards(panels))



def _format_character(character: object) -> str:
    """渲染单个角色（兼容 ``CharacterProfile`` 与带 ``.line`` 的 ``CharacterReference``）。

    Patch v4.56：角色名后强制带 ``[男]/[女]/[性别未知]`` 硬标签。
    ``CharacterReference.line`` 已含标签；直接传 ``CharacterProfile`` 时在此显式拼。
    """
    line = getattr(character, "line", None)
    if isinstance(line, str) and line:
        return f"- {line}"
    name = getattr(character, "name", "未知角色")
    tag = gender_tag(getattr(character, "gender", "unknown"))
    aliases = getattr(character, "aliases", None) or []
    alias_text = f"（别名：{'、'.join(aliases)}）" if aliases else ""
    traits = getattr(character, "visual_traits", "") or ""
    status = getattr(character, "current_status", "") or ""
    suffix = "；".join(part for part in (traits, f"当前状态：{status}" if status else "") if part)
    head = f"- {name}[{tag}]{alias_text}"
    return f"{head}：{suffix}" if suffix else head


def _minimal_memory_block(context: Stage4Context) -> str:
    """批次调用用的精简记忆：只留角色图谱与未回收伏笔（控 prompt 体量 + 防剧透）。"""
    lines: list[str] = ["【角色图谱】"]
    if context.characters:
        lines.extend(_format_character(ref) for ref in context.characters)
    else:
        lines.append("- （暂无已登记角色）")
    lines.extend(["", "【未回收伏笔】"])
    if context.open_threads:
        for thread in context.open_threads:
            lines.append(f"- {thread.thread_id} {thread.title}：{thread.description}")
    else:
        lines.append("- （暂无未回收伏笔）")
    return "\n".join(lines)


def _overview_brief(overview: dict) -> str:
    """把整话概览压成给批次 prompt 的短摘要。"""
    digest = overview.get("episode_digest")
    if not isinstance(digest, dict):
        digest = {}
    lines = [
        f"- 钩子标题：{overview.get('hook_title') or '（无）'}",
        f"- 一句话钩子：{digest.get('one_line_hook') or '（无）'}",
        f"- 本话摘要：{digest.get('summary') or '（无）'}",
    ]
    keywords = digest.get("keywords")
    if isinstance(keywords, list) and keywords:
        lines.append("- 关键词：" + "、".join(str(item) for item in keywords))
    characters = digest.get("characters_present")
    if isinstance(characters, list) and characters:
        lines.append("- 出场角色：" + "、".join(str(item) for item in characters))
    return "\n".join(lines)


def _tail_narration(beats: list[dict]) -> str:
    """取一批 beats 里最后一条有效解说句，用作下一批的衔接提示。"""
    for beat in reversed(beats):
        text = beat.get("narration_text") or beat.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


def _chapter_handoff_tail(
    prev_chapter: StoryChapter | None, *, max_chars: int = 120
) -> str:
    """Patch v4.51：取上一章正文的末尾 1~2 句，作为下一章的确定性衔接上下文。

    逐幕并发拆拍时，相邻两幕**不能**再靠「上一幕产出的最后一句解说」串行衔接
    （那会把两幕重新绑成串行依赖）。改用上一章 ``story_prose`` 的尾巴做衔接：
    它是定稿正文，与模型输出无关，因此各幕可以完全独立并发。
    """
    if prev_chapter is None:
        return ""
    prose = coerce_str(getattr(prev_chapter, "story_prose", "")) or ""
    prose = prose.strip()
    if not prose:
        return ""
    limit = max(1, int(max_chars))
    if len(prose) <= limit:
        return prose
    tail = prose[-limit:]
    # 尽量从句子边界切，避免半句衔接。
    for separator in ("。", "！", "？", "\n"):
        position = tail.find(separator)
        if 0 <= position <= limit // 3:
            tail = tail[position + len(separator) :]
            break
    tail = tail.strip()
    return tail or prose[-limit:].strip()


def render_readable_script(script: NarrationScript, *, base_source: str = "") -> str:
    """渲染可读版解说稿（``script_readable.md``）。

    ``narration_text``（字幕文本）与 ``tts_text``（配音文本）分列展示，
    杜绝多音字替换污染字幕。
    """
    digest = script.episode_digest
    lines: list[str] = [
        f"# 第 {digest.episode_no} 话 · {script.hook_title}",
        "",
    ]
    if base_source:
        lines.extend([f"> 记忆基线：`{base_source}`", ""])
    lines.extend(["## 解说稿", ""])
    for index, beat in enumerate(script.beats, start=1):
        lines.append(
            f"### {index}. `{beat.beat_id}` ｜ 运镜 `{getattr(beat.motion, 'value', beat.motion)}` ｜ 停顿 {beat.pause_after_ms}ms"
        )
        lines.append(f"- **旁白（字幕）**：{beat.narration_text}")
        if beat.tts_text:
            lines.append(f"- **配音文本**：{beat.tts_text}")
        else:
            lines.append("- **配音文本**：（与字幕一致）")
        lines.append(f"- **情绪指令**：{beat.emotion_instruction}")
        lines.append(f"- **目标分镜**：{'、'.join(beat.target_panel_ids)}")
        lines.append("")

    lines.extend(["## 本话摘要", ""])
    lines.append(f"- **钩子**：{digest.one_line_hook}")
    lines.append(f"- **摘要**：{digest.summary}")
    if digest.keywords:
        lines.append(f"- **关键词**：{'、'.join(digest.keywords)}")
    if digest.characters_present:
        lines.append(f"- **出场角色**：{'、'.join(digest.characters_present)}")
    lines.append("")

    if script.character_updates:
        lines.extend(["### 角色变更", ""])
        for character in script.character_updates:
            alias_text = f"（别名：{'、'.join(character.aliases)}）" if character.aliases else ""
            lines.append(
                f"- {character.name}{alias_text}：{character.visual_traits}｜{character.current_status}"
            )
        lines.append("")

    if script.new_plot_threads:
        lines.extend(["### 新埋伏笔", ""])
        for thread in script.new_plot_threads:
            lines.append(f"- `{thread.thread_id}` {thread.title}：{thread.description}")
        lines.append("")

    if script.resolved_thread_ids:
        lines.extend(["### 已回收伏笔", ""])
        for thread_id in script.resolved_thread_ids:
            lines.append(f"- `{thread_id}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _load_series_config_safe(series_dir: str | Path | None) -> SeriesConfig | None:
    """安全读取作品级配置（Patch v4.16）。

    读不到 / 校验失败一律返回 ``None``——Stage 4 不该因为作品配置里一个
    拼写错误就整话失败，角色名统一只是"锦上添花"。
    """
    if not series_dir:
        return None
    try:
        return load_series_config(Path(series_dir))
    except Exception:  # noqa: BLE001 - 配置异常不应阻断撰稿
        return None


def build_episode_canonicalizer(
    series_dir: str | Path | None,
    characters: Sequence[Any] | None,
    *,
    extra_names: Iterable[str] | None = None,
    extra_texts: Iterable[str] | None = None,
) -> CharacterNameCanonicalizer:
    """构建本话的角色名归一器（Patch v4.16）。

    规范名优先级：作品级专属音色 > 已有 StoryBible > 本话出现频次更高者。
    """
    series_config = _load_series_config_safe(series_dir)
    return build_character_canonicalizer(
        characters=characters,
        series_tts=getattr(series_config, "tts", None),
        series_aliases=getattr(series_config, "character_aliases", None),
        extra_names=extra_names,
        extra_texts=extra_texts,
    )


def _story_draft_texts(draft: Any) -> list[str]:
    """收集故事稿里的全部可读文本（Patch v4.16）。

    用来做同音写法的「出现即发现」——正文里出现过的写法才算数。
    """
    texts: list[str] = []
    for field_name in ("hook_opening", "full_story_markdown", "overall_plot_arc"):
        value = getattr(draft, field_name, None)
        if isinstance(value, str) and value:
            texts.append(value)
    for chapter in getattr(draft, "chapters", None) or []:
        title = getattr(chapter, "chapter_title", "") or ""
        prose = getattr(chapter, "story_prose", "") or ""
        if isinstance(title, str) and title:
            texts.append(title)
        if isinstance(prose, str) and prose:
            texts.append(prose)
    return texts


def _canonicalize_story_draft_with_text(
    draft: Any,
    canonicalizer: CharacterNameCanonicalizer,
    series_dir: str | Path | None,
    context: Any,
) -> Any:
    """用故事稿自身的正文重建归一器后再归一（Patch v4.16）。"""
    texts = _story_draft_texts(draft)
    if texts and series_dir is not None:
        canonicalizer = build_episode_canonicalizer(
            series_dir,
            getattr(context, "characters", None),
            extra_texts=texts,
        )
    return canonicalizer.canonicalize_story_draft(draft)


def _append_lock(memory_block: str, character_lock: str) -> str:
    """把「角色名锁定」提示追加到记忆块末尾（Patch v4.16）。"""
    if not character_lock:
        return memory_block
    return f"{memory_block}\n\n{character_lock}"


def canonicalizer_lock(canonicalizer: CharacterNameCanonicalizer | None) -> str:
    """取角色名锁定提示文本（Patch v4.16）。"""
    if canonicalizer is None:
        return ""
    return canonicalizer.prompt_lock_block()


async def _write_overview(
    client: LLMClient,
    *,
    model: str,
    context: Stage4Context,
    panels: list[PanelVisionInfo],
    episode_id: str,
    series_title: str,
    template: str | None,
    temperature: float,
    character_lock: str = "",
    reference_only_ids: Iterable[str] | None = None,
) -> dict:
    """第一段：通读整话，只产出钩子/摘要/角色/伏笔等元数据（不写解说句）。"""
    prompt = render_prompt(
        template if template is not None else load_prompt_template(OVERVIEW_PROMPT_FILENAME),
        {
            "MEMORY": _append_lock(context.prompt_block(), character_lock),
            "PANELS": format_panel_list(panels, reference_only_ids),
            "EPISODE_ID": episode_id,
            "EPISODE_NO": str(context.episode_no),
            "SERIES_TITLE": series_title or "未知作品",
            "BASE_SOURCE": context.base_source,
        },
    )
    # Patch v3.3 Patch 15：新模型未开通时按 MODEL_FALLBACK_CHAIN 自动降级。
    response = await run_with_model_fallback(
        model,
        lambda chosen: client.chat(
            [ChatMessage(role="user", content=prompt)],
            model=chosen,
            temperature=temperature,
            max_tokens=OVERVIEW_MAX_TOKENS,
            **_NO_THINKING_KWARGS,
        ),
        label="Stage 4 整话概览",
    )
    data = parse_json_response(response.content, finish_reason=response.finish_reason)
    if not isinstance(data, dict):
        raise ScriptWriterError("整话概览返回的 JSON 结构异常")
    return data


async def _write_story_draft(
    client: LLMClient,
    *,
    model: str,
    context: Stage4Context,
    panels: list[PanelVisionInfo],
    episode_id: str,
    series_title: str,
    template: str | None,
    temperature: float,
    story_word_budget: str = "",
    storyboard_constraints: str = "",
    character_lock: str = "",
    reference_only_ids: Iterable[str] | None = None,
) -> EpisodeStoryDraft:
    """Stage 4A：全话通读 + 说书体故事反写，产出按时间单调排列的章节稿。

    这一步是「先完整读完整话再逐页讲述」的第二道保险：先把因果与反转理顺，
    落成章节稿（``EpisodeStoryDraft``），再由 Stage 4B 按章节锚定到具体分镜拆拍。

    Patch v3.0-7：提示词换成 ``prompts/story_draft.md``（说书体正文，Story-First），
    模型默认走 ``story_model``（见 :func:`write_episode_script`）。

    Patch v4.0 Patch 19：新增动态字数配额（``story_word_budget``）与分幕约束
    （``storyboard_constraints``），章节数量/顺序必须与镜头组一一对应。
    """
    prompt = render_prompt(
        template if template is not None else load_prompt_template(STORY_PROMPT_FILENAME),
        {
            "MEMORY": _append_lock(context.prompt_block(), character_lock),
            "PANELS": format_panel_list(panels, reference_only_ids),
            "EPISODE_ID": episode_id,
            "EPISODE_NO": str(context.episode_no),
            "SERIES_TITLE": series_title or "未知作品",
            "BASE_SOURCE": context.base_source,
            "STORY_WORD_BUDGET": story_word_budget or "600~1000 字",
            "STORYBOARD_CONSTRAINTS": storyboard_constraints
            or "【分幕约束】章节数 3~8 章，按分镜时间顺序单调排列。",
        },
    )
    # Patch v3.3 Patch 15：qwen4-max 未开通时自动降级到 qwen3.8-max/qwen-plus。
    response = await run_with_model_fallback(
        model,
        lambda chosen: client.chat(
            [ChatMessage(role="user", content=prompt)],
            model=chosen,
            temperature=temperature,
            max_tokens=STORY_DRAFT_MAX_TOKENS,
            **_NO_THINKING_KWARGS,
        ),
        label="Stage 4A 故事反写",
    )
    data = parse_json_response(response.content, finish_reason=response.finish_reason)
    if not isinstance(data, dict):
        raise ScriptWriterError("故事反写返回的 JSON 结构异常")
    payload = dict(data)
    payload.setdefault("episode_id", episode_id)
    try:
        return EpisodeStoryDraft.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError
        raise ScriptWriterError(f"故事反写结果不合法：{exc}") from exc


def _fallback_story_draft(
    episode_id: str,
    panels: Sequence[PanelVisionInfo],
    overview_text: str,
    *,
    panel_range: tuple[str, str] | None = None,
) -> EpisodeStoryDraft:
    """故事反写失败时的兜底：用整话概览当唯一一章，保证 4B 仍有上下文。

    Patch v4.36：``panel_range`` 显式给出「能出镜的分镜区间」，避免参考分镜
    （仅参考剧情·不出镜）被写进章节锚点里。
    """
    if panel_range:
        first, last = panel_range
    else:
        first = panels[0].panel_id if panels else "panel_001"
        last = panels[-1].panel_id if panels else "panel_001"
    prose = overview_text or "（未获得结构化故事反写，改用整话概览作为参考）"
    return EpisodeStoryDraft(
        episode_id=episode_id,
        full_story_markdown=prose,
        chapters=[
            StoryChapter(
                chapter_index=1,
                chapter_title="整话概览兜底",
                panel_hint_range=(first, last),
                story_prose=prose,
            )
        ],
    )


def assign_chapter_panels(
    chapters: Sequence[StoryChapter],
    ordered_panel_ids: Sequence[str],
) -> list[list[str]]:
    """把有效分镜按章节切成一组**互不重叠、顺序递增**的候选窗口。

    章节的 ``panel_hint_range`` 由 4A 的故事反写给出（形如 ``p_001`` ~ ``p_020``），
    这里用 :class:`core.panel_ids.PanelIdResolver` 归一化后取对应区间；
    区间缺失或非法时退化为「按章节数均匀切分」。

    窗口互不重叠且顺序递增，是 Story-First 允许「跳过 30%~70% 分镜」的技术前提：
    4B 在本章窗口内自由挑图，既不会重复讲同一格，也不会回头讲上一章的画面。
    """
    total = len(ordered_panel_ids)
    count = len(chapters)
    if count == 0:
        return []
    if total == 0:
        return [[] for _ in chapters]

    resolver = PanelIdResolver(list(ordered_panel_ids))
    index_of = {panel_id: index for index, panel_id in enumerate(ordered_panel_ids)}
    windows: list[list[str]] = []
    prev_end = -1
    for position, chapter in enumerate(chapters):
        low: int | None = None
        high: int | None = None
        hint = chapter.panel_hint_range or ("", "")
        if hint[0] and hint[1]:
            start = resolver.resolve(hint[0])
            end = resolver.resolve(hint[1])
            if start in index_of and end in index_of:
                low, high = index_of[start], index_of[end]
        if low is None or high is None or high < low:
            # 兜底：按章节数均匀切分。
            low = position * total // count
            high = (position + 1) * total // count - 1
            if high < low:
                high = low
        low = max(low, prev_end + 1)
        if high < low:
            high = low
        if high > total - 1:
            high = total - 1
        if low > high or low > total - 1:
            windows.append([])
            continue
        windows.append(list(ordered_panel_ids[low : high + 1]))
        prev_end = high
    return windows


async def _write_narration_chapter(
    client: LLMClient,
    *,
    model: str,
    context: Stage4Context,
    chapter: StoryChapter,
    panel_ids: Sequence[str],
    panel_map: dict[str, PanelVisionInfo],
    story_full: str,
    previous_tail: str,
    alignment_feedback: str,
    episode_id: str,
    series_title: str,
    template: str | None,
    temperature: float,
    beat_budget: str = "",
    scene_directives: str = "",
    character_lock: str = "",
    style_profile: StyleProfileSpec | None = None,
    off_camera_notes: str = "",
) -> list[dict]:
    """Step 4B：对一章故事做一次拆拍调用，产出这一章的解说句草稿。

    * 模型只能从 ``panel_ids``（本章候选分镜）里挑图，**允许跳过**——
      Story-First 的核心就是「好故事是主角，分镜只是配合讲故事的插图」；
    * 章节窗口超过 ``CHAPTER_MAX_PANELS`` 时按上限切片，逐片调用；
    * 响应被 ``max_tokens`` 截断时按候选分镜对半拆开重跑，避免整章报废；
    * ``beat_budget`` 是给模型的条数配额文本（如「5~11 条」），切片时按片数平分；
    * ``scene_directives`` 是 Patch v4.0 Patch 19 的「本幕指令」（必讲要点 /
      必保原话 / 画面复核），让拆拍严格落在本幕镜头组里；
    * 返回原始 dict 列表（未归一化），由上层统一重排 ``beat_id`` 并做顺位校验。
    """
    if not panel_ids:
        return []
    if len(panel_ids) > CHAPTER_MAX_PANELS:
        chunks = list(_chunk_ids(list(panel_ids), CHAPTER_MAX_PANELS))
        per_chunk = _split_budget(beat_budget, len(chunks))
        total_panels = len(panel_ids)
        consumed = 0
        result: list[dict] = []
        for chunk, chunk_budget in zip(chunks, per_chunk, strict=True):
            # Patch v3.1 Patch 9：每片只带自己那一段章节正文，避免整章复述。
            ratio_start = consumed / total_panels
            consumed += len(chunk)
            ratio_end = consumed / total_panels
            result.extend(
                await _write_narration_chapter(
                    client,
                    model=model,
                    context=context,
                    chapter=_slice_chapter_prose(chapter, ratio_start, ratio_end),
                    panel_ids=chunk,
                    panel_map=panel_map,
                    story_full=story_full,
                    previous_tail=previous_tail,
                    alignment_feedback=alignment_feedback,
                    episode_id=episode_id,
                    series_title=series_title,
                    template=template,
                    temperature=temperature,
                    beat_budget=chunk_budget,
                    scene_directives=scene_directives,
                    character_lock=character_lock,
                    off_camera_notes=off_camera_notes,
                    style_profile=style_profile,
                )
            )
        return result

    chapter_title = chapter.chapter_title or f"第 {chapter.chapter_index} 段"
    prompt = render_prompt(
        template if template is not None else load_prompt_template(NARRATE_PROMPT_FILENAME),
        {
            "SERIES_TITLE": series_title or "未知作品",
            "EPISODE_NO": str(context.episode_no),
            "EPISODE_ID": episode_id,
            "CHAPTER_TITLE": chapter_title,
            "CHAPTER_STORY": chapter.story_prose
            or "（本章没有正文，请依据整话故事主干讲述这一段）",
            "STORY_FULL": story_full or chapter.story_prose,
            "MEMORY_MIN": _append_lock(_minimal_memory_block(context), character_lock),
            "PANELS": _format_panel_ids(panel_ids, panel_map),
            "PREVIOUS_TAIL": previous_tail or "（本话开头，没有上一句需要衔接）",
            "ALIGNMENT_FEEDBACK": alignment_feedback or "（首轮，没有需要修正的问题）",
            "BEAT_BUDGET": beat_budget or "按故事节奏自行决定条数",
            # Patch v4.45：画外参考（被剔除纯字卡上的剧情文字）跟着本幕一起给，
            # 让模型把它自然融进相邻镜头，而不是因为「画面被剔除」丢掉剧情。
            "SCENE_DIRECTIVES": "\n".join(
                part for part in (scene_directives, off_camera_notes) if part
            )
            or "（本幕没有额外约束）",
            "STYLE_GUIDANCE": load_style_guidance(style_profile)
            or "（本作品按标准剧情言情风格撰写）",
        },
    )
    try:
        # Patch v3.3 Patch 15：4B 拆拍同样享受新模型未开通降级保护。
        response = await run_with_model_fallback(
            model,
            lambda chosen: client.chat(
                [ChatMessage(role="user", content=prompt)],
                model=chosen,
                temperature=temperature,
                max_tokens=NARRATE_MAX_TOKENS,
                **_NO_THINKING_KWARGS,
            ),
            label="Stage 4B 章节拆拍",
        )
        data = parse_json_response(response.content, finish_reason=response.finish_reason)
    except LLMTruncatedError as exc:
        if len(panel_ids) <= 1:
            raise ScriptWriterError(
                f"章节「{chapter_title}」的单格解说输出仍被 max_tokens 截断，无法继续拆分"
            ) from exc
        midpoint = len(panel_ids) // 2
        half_budgets = _split_budget(beat_budget, 2)
        left = await _write_narration_chapter(
            client,
            model=model,
            context=context,
            chapter=chapter,
            panel_ids=panel_ids[:midpoint],
            panel_map=panel_map,
            story_full=story_full,
            previous_tail=previous_tail,
            alignment_feedback=alignment_feedback,
            episode_id=episode_id,
            series_title=series_title,
            template=template,
            temperature=temperature,
            beat_budget=half_budgets[0],
            scene_directives=scene_directives,
            character_lock=character_lock,
            off_camera_notes=off_camera_notes,
            style_profile=style_profile,
        )
        right = await _write_narration_chapter(
            client,
            model=model,
            context=context,
            chapter=chapter,
            panel_ids=panel_ids[midpoint:],
            panel_map=panel_map,
            story_full=story_full,
            previous_tail=_tail_narration(left),
            alignment_feedback=alignment_feedback,
            episode_id=episode_id,
            series_title=series_title,
            template=template,
            temperature=temperature,
            beat_budget=half_budgets[1],
            scene_directives=scene_directives,
            character_lock=character_lock,
            off_camera_notes=off_camera_notes,
            style_profile=style_profile,
        )
        return left + right
    if not isinstance(data, dict):
        raise ScriptWriterError("章节拆拍返回的 JSON 结构异常")
    beats = data.get("beats")
    if not isinstance(beats, list):
        return []
    return [item for item in beats if isinstance(item, dict)]


def _chunk_ids(ids: list[str], size: int) -> list[list[str]]:
    """把 ID 列表按固定长度切块。"""
    if size <= 0:
        raise ValueError("size must be positive")
    return [ids[index : index + size] for index in range(0, len(ids), size)]


def _slice_chapter_prose(
    chapter: StoryChapter, ratio_start: float, ratio_end: float
) -> StoryChapter:
    """按分片占比切一段章节正文，避免每一片都复述整章。

    超长章节（候选分镜超过 ``CHAPTER_MAX_PANELS``）会被切成多片逐片调用，
    如果每片都带同一份 ``story_prose``，模型就会把整章复述一遍（Patch v3.1
    把上限提到 120 格后这个风险更明显）。这里按每片候选分镜的占比，从章节正文
    里取对应的一段，切点尽量落在段落边界上。
    """
    prose = (chapter.story_prose or "").strip()
    if not prose or ratio_end <= ratio_start:
        return chapter
    paragraphs = [part for part in prose.split("\n\n") if part.strip()]
    if not paragraphs:
        return chapter
    total = sum(len(part) for part in paragraphs)
    if total <= 0:
        return chapter
    picked: list[str] = []
    offset = 0
    for part in paragraphs:
        end = offset + len(part)
        if end > total * ratio_start and offset < total * ratio_end:
            picked.append(part)
        offset = end
    if not picked:
        return chapter
    sliced = "\n\n".join(picked)
    if sliced == prose:
        return chapter
    return chapter.model_copy(update={"story_prose": sliced})


def _scene_location_labels(scenes: Sequence[StoryboardScene] | None) -> list[str]:
    """收集当前分幕的真实地点标签，供 Patch v4.66 的口语碎片体检使用。

    地点来自编导在分幕里填的 ``location``，以及幕标题 ``第 1 幕 · 病房``
    里 ``·`` 之后的部分。**不写死任何作品地名**——没有地点就返回空列表，
    体检函数会自然不命中「照抄标签」这一条。
    """
    labels: list[str] = []
    for scene in scenes or ():
        location = coerce_str(getattr(scene, "location", ""))
        if location.strip():
            labels.append(location.strip())
        title = coerce_str(getattr(scene, "title", ""))
        for separator in ("·", "・", "丨", "|"):
            if separator in title:
                tail = title.split(separator, 1)[1].strip()
                if tail:
                    labels.append(tail)
                break
    return labels


def _warn_telegraphic_fragments(
    beats: Sequence[dict[str, Any]],
    scenes: Sequence[StoryboardScene] | None,
    attempt: int | None,
) -> list[tuple[int, str]]:
    """Patch v4.66：体检「口语电报碎片」，只报警不改写。

    提示词层已经立下口语铁律（时间 / 地点必须说完整，禁止照抄 4~12 字
    ``location`` 标签，禁止半文言过渡词）。这里做一道**不阻断主流程**的
    体检：命中就把原文打进 ``WARNING`` 日志，方便在线上快速定位
    提示词是否又滑回电报文风——但绝不在这里做确定性改写，因为把
    ``黄昏巷弄。`` 换成什么完整句子必须由模型决定，硬拼只会产出
    机械句式（也违背「不写死作品词表」的约束）。

    :param beats: 已完成拆分 / 清洗的 Beat 序列。
    :param scenes: 当前分幕（取 ``location`` / 幕标题尾段作为地点参考）。
    :param attempt: 第几轮校验（日志用；补写分支传 ``None``）。
    :return: 命中的 ``(index, narration_text)`` 列表（便于测试与统计）。
    """
    labels = _scene_location_labels(scenes)
    hits = flag_telegraphic_fragments(beats, locations=labels)
    if not hits:
        return hits
    round_text = "补写" if attempt is None else f"第 {attempt + 1} 轮"
    logger.warning(
        "[stage4][v4.66] %s检出 %d 条口语电报碎片（地点标签照抄 / 文言过渡词），"
        "提示词需继续纠偏：%s",
        round_text,
        len(hits),
        "；".join(f"#{index + 1} {text}" for index, text in hits),
    )
    return hits


def _strip_pinyin_from_beats(beats: Sequence[dict]) -> None:
    """兜底：从 ``tts_text`` 里剥掉拼音。

    只动送音文本（``tts_text``），**绝不改字幕文本**（``narration_text``）；
    剥完为空则置 ``None``，由 Stage 5 用 ``narration_text`` 兜底配音。
    """
    for beat in beats:
        if not isinstance(beat, dict):
            continue
        tts_text = beat.get("tts_text")
        if not isinstance(tts_text, str) or not tts_text.strip():
            continue
        cleaned = strip_pinyin(tts_text)
        beat["tts_text"] = cleaned or None


def _apply_focus_hints(
    script: NarrationScript,
    raw_beats: Sequence[dict],
    valid_panel_ids: set[str] | None,
) -> None:
    """把模型给的 ``focus_hint`` 回填到剧本。

    ``core/normalize.py`` 不在本次补丁的允许清单内，而它输出的 beat 键里
    没有 ``focus_hint``，归一化时会被丢弃。这里用与归一化**完全相同**的
    存活规则（dict + 解说文字 ≥ ``MIN_NARRATION_CHARS`` + 目标分镜非空）
    复算一遍，保证与 ``script.beats`` 一一对应后再回填。
    """
    hints: list[str] = []
    for item in raw_beats:
        if not isinstance(item, dict):
            continue
        narration = coerce_str(item.get("narration_text") or item.get("text"))
        if len(narration) < MIN_NARRATION_CHARS:
            continue
        panel_ids = [
            panel_id
            for panel_id in coerce_str_list(item.get("target_panel_ids"))
            if valid_panel_ids is None or panel_id in valid_panel_ids
        ]
        if not panel_ids:
            continue
        raw_hint = coerce_str(item.get("focus_hint")).lower()
        hints.append(raw_hint if raw_hint in FOCUS_HINTS else "full")
    if len(hints) != len(script.beats):
        print(
            f"[s4_scriptwriter] focus_hint 回填跳过：原始 {len(hints)} 条 / "
            f"归一化后 {len(script.beats)} 条，无法安全对齐。",
            file=sys.stderr,
        )
        return
    for beat, hint in zip(script.beats, hints):
        beat.focus_hint = hint


#: Patch v4.78：代词告警落盘文件名（放在 04_script/，与 script.json 同级）。
PRONOUN_REPORT_FILENAME = "pronoun_report.json"


def _write_pronoun_report(
    series_dir: str | Path | None, episode_no: int, issues: Sequence[dict]
) -> None:
    """把没解决的裸代词写进 ``04_script/pronoun_report.json``，供人工逐句改。

    只记录**确实处理过或确实没解决**的文本，不落全篇：这是人的待办清单，
    不是审计日志。写盘失败只打日志，绝不影响定稿。
    """
    if series_dir is None:
        return
    try:
        target = script_dir_for(series_dir, episode_no) / PRONOUN_REPORT_FILENAME
    except Exception:  # noqa: BLE001 - 路径算不出来时不落盘
        return
    unresolved = [item for item in issues if item.get("unresolved")]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            target,
            {
                "episode_no": episode_no,
                "replaced_count": sum(len(item.get("replaced") or []) for item in issues),
                "unresolved_count": sum(
                    len(item.get("unresolved") or []) for item in issues
                ),
                "issues": issues,
            },
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[w2v] 代词告警落盘失败：{exc}", file=sys.stderr)
        return
    if unresolved:
        print(
            f"[w2v] 仍有 {len(unresolved)} 句旁白含无法唯一确定的代词，"
            f"已写入 {PRONOUN_REPORT_FILENAME}",
            file=sys.stderr,
        )


def _clear_pronoun_report(series_dir: str | Path | None, episode_no: int) -> None:
    """Patch v4.84：本次定稿已无任何代词告警时，清掉上一版遗留的报告。"""
    if series_dir is None:
        return
    try:
        target = script_dir_for(series_dir, episode_no) / PRONOUN_REPORT_FILENAME
        target.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 - 清理失败只打日志，不影响定稿
        print(f"[w2v] 清理过期代词告警失败：{exc}", file=sys.stderr)


def _sync_pronoun_report(
    series_dir: str | Path | None,
    episode_no: int,
    issues: Sequence[dict],
) -> None:
    """Patch v4.84：有告警写待办清单、无告警清理旧报告，供 S4 定稿统一收口。"""
    if issues:
        _write_pronoun_report(series_dir, episode_no, issues)
    else:
        _clear_pronoun_report(series_dir, episode_no)


def _panel_narration_beats(
    script: NarrationScript,
    rows: Sequence[dict],
    pre_injection_beats: Sequence[ScriptBeat],
    *,
    source: str | None = None,
) -> list[ScriptBeat]:
    """Patch v4.84：按 ``_inject_panel_narrations`` 返回的 rows 定位注入的 beat。

    ``rows`` 是对外契约（已有测试逐键断言），不往里加 beat_id；这里用注入前
    的 beat 对象集合区分「新插入」与「替换」：新插入的对象不在快照里，
    替换发生在原有唯一独占该格的 beat 上。返回顺序与 ``script.beats`` 一致。
    """
    pre_ids = {id(beat) for beat in pre_injection_beats}
    insert_panels: set[str] = set()
    replace_panels: set[str] = set()
    for row in rows or ():
        if source is not None and row.get("source") != source:
            continue
        mode = str(row.get("mode") or "")
        panel_id = str(row.get("panel_id") or "")
        if not panel_id:
            continue
        if mode == "insert":
            insert_panels.add(panel_id)
        elif mode == "replace":
            replace_panels.add(panel_id)
    located: list[ScriptBeat] = []
    for beat in script.beats:
        panel_ids = [str(item) for item in (beat.target_panel_ids or [])]
        if len(panel_ids) != 1:
            continue
        panel_id = panel_ids[0]
        if id(beat) in pre_ids:
            if panel_id in replace_panels:
                located.append(beat)
        elif panel_id in insert_panels:
            located.append(beat)
    return located


def _sanitize_pronouns_protecting_manual(
    script: NarrationScript,
    manual_beats: Sequence[ScriptBeat],
    *,
    vision: VisionWindowOutput | None,
    profiles: Sequence[Any],
) -> list[dict]:
    """Patch v4.84：注入后统一跑代词收口，但人工本格旁白原文豁免。

    先把人工注入 beat 的正文临时置空（``sanitize_script_pronouns`` 会跳过
    空文本），让整篇剧本（含 AI 补写 / 替换的 beat）在同一轮里用同一套
    候选人物与性别档案收口，得到的 ``beat_id`` 是重编号后的最终 id；随后
    原样恢复人工正文，保证人工原话一字不改、也不产生告警。
    """
    saved = [(beat, beat.narration_text) for beat in manual_beats]
    for beat, _text in saved:
        beat.narration_text = ""
    try:
        return sanitize_script_pronouns(script, vision=vision, profiles=profiles)
    finally:
        for beat, text in saved:
            beat.narration_text = text


def _refresh_inserted_narration_style(
    script: NarrationScript,
    pre_injection_beats: Sequence[ScriptBeat],
    *,
    panel_metas: Sequence[PanelMeta] = (),
    scenes: Sequence[StoryboardScene] | None = None,
    style_profile: StyleProfileSpec | None = None,
    pacing_enabled: bool = False,
) -> None:
    """Patch v4.84：只给本格旁白新插入的 beat 补算动效与停顿。

    与 Stage 4 全量链路同源：把注入后的完整 beats 转成 dict，先跑
    :func:`apply_narrative_pacing`（仅当原本的节奏门槛满足时），再跑
    :func:`apply_auto_motions`，最后**只把结果回写到新插入的 beat**；
    已有 beat 的 motion / pause_after_ms 保持原样，避免二次改动。
    """
    pre_ids = {id(beat) for beat in pre_injection_beats}
    inserted_indices = [
        index
        for index, beat in enumerate(script.beats)
        if id(beat) not in pre_ids
    ]
    if not inserted_indices:
        return
    beats = list(script.beats)
    beat_dicts = [beat.model_dump(mode="json") for beat in beats]
    if pacing_enabled:
        beat_dicts, _ = apply_narrative_pacing(
            beat_dicts, scenes=scenes, style_profile=style_profile
        )
    beat_dicts, _ = apply_auto_motions(
        beat_dicts,
        panel_metas=panel_metas,
        scenes=scenes,
        style_profile=style_profile,
    )
    for index in inserted_indices:
        source = beat_dicts[index]
        beat = beats[index]
        motion_value = str(source.get("motion") or CameraMotion.ZOOM_IN.value)
        try:
            beat.motion = CameraMotion(motion_value)
        except ValueError:
            beat.motion = CameraMotion.ZOOM_IN
        if pacing_enabled:
            beat.pause_after_ms = max(
                0, min(2000, int(source.get("pause_after_ms") or 0))
            )


async def _inject_panel_narrations(
    script: NarrationScript,
    *,
    client: LLMClient | None,
    model: str,
    context: Stage4Context,
    vision: VisionWindowOutput | None,
    storyboard: EpisodeStoryboard | None,
    series_dir: str | Path | None,
    series_title: str = "",
) -> list[dict]:
    """Patch v4.79：把人工标注的「本格旁白」注入定稿剧本。

    * sidecar 在话次根目录 ``panel_narration.json``（重跑 Stage 3 不会被冲掉）；
    * 人工写了文字 → 原样使用；只标记没写 → 小模型按画面摘要补一句；
    * 注入后再统一重编号，返回逐格处理结果（空列表 = 这一话没有标注）。

    任何一步失败都只打日志：人工标注是增强，不该让整话剧本写不出来。
    """
    if series_dir is None:
        return []
    try:
        episode_dir = episode_dir_for(series_dir, context.episode_no)
        marks = panel_narration.load_panel_narration(episode_dir)
    except Exception as exc:  # noqa: BLE001 - 坏 sidecar 不该阻断定稿
        print(f"[w2v] 本格旁白标注读取失败（按无标注继续）：{exc}", file=sys.stderr)
        return []
    if not marks:
        return []
    panels = list(getattr(vision, "panels", ()) or ())
    panel_map = {str(panel.panel_id): panel for panel in panels}
    missing = uncovered_marked_panels(script, marks)
    generated: dict[str, str] = {}
    if missing:
        generated = await generate_marked_narrations(
            client,
            model=model,
            panel_ids=missing,
            panel_map=panel_map,
            series_title=series_title,
            episode_no=context.episode_no,
        )
    try:
        rows = inject_marked_narrations(
            script,
            marks,
            panels=panels,
            storyboard=storyboard,
            generated=generated,
        )
    except Exception as exc:  # noqa: BLE001 - 注入失败退回模型原稿
        print(f"[w2v] 本格旁白注入失败（按模型原稿继续）：{exc}", file=sys.stderr)
        return []
    if rows:
        done = [row for row in rows if row.get("mode") != "skip"]
        print(
            f"[w2v] 本格旁白：注入 {len(done)} 格"
            f"（人工 {sum(1 for r in done if r.get('source') == 'manual')} / "
            f"AI 补 {sum(1 for r in done if r.get('source') == 'ai')}）",
            file=sys.stderr,
        )
    return rows


async def write_episode_script(
    client: LLMClient,
    *,
    model: str,
    context: Stage4Context,
    episode_id: str,
    vision: VisionWindowOutput | None = None,
    series_title: str = "",
    overview_template: str | None = None,
    beats_template: str | None = None,
    story_draft_template: str | None = None,
    story_draft_path: Path | None = None,
    temperature: float = 0.7,
    batch_size: int = DEFAULT_BATCH_SIZE,
    story_model: str = "",
    story_markdown_path: Path | None = None,
    story_source_markdown: str | None = None,
    require_story_source: bool = False,
    force_story_markdown: bool = False,
    storyboard: EpisodeStoryboard | None = None,
    storyboard_path: Path | None = None,
    vision_client: LLMClient | None = None,
    vision_model: str = "",
    panels_dir: Path | None = None,
    reset_storyboard: bool = False,
    storyboard_sink: list[EpisodeStoryboard] | None = None,
    canonicalizer: CharacterNameCanonicalizer | None = None,
    series_dir: str | Path | None = None,
    style_profile: StyleProfileSpec | None = None,
    chapter_concurrency: int | None = None,
    #: Patch v4.56：4B 定稿后是否启用 LLM 后置记忆归纳（失败无感回退早期概览）。
    induce_memory: bool = True,
) -> NarrationScript:
    """Story-First 两步撰稿：先讲清故事，再顺着故事挑图配解说。

    * **第一段（4A）**：整话通读 + 故事反写，产出说书体章节稿
      （``EpisodeStoryDraft``，落盘 ``04_script/story_draft.json`` 与
      人工可编辑的 ``04_script/story_draft.md``）；
    * **第二段（4B）**：以章节稿为唯一主干，**逐章**把故事切成解说句
      （``prompts/script_narrate.md``），每章只在自己的候选分镜窗口里挑图，
      允许跳过 30%~70% 的分镜；合并后用 :func:`validate_beat_alignment`
      做顺位硬校验、用 :func:`validate_tts_text_no_pinyin` 做配音文本硬校验，
      不通过就把错误详情打回模型重写（最多 ``ALIGNMENT_MAX_RETRIES`` 次）。

    人工介入：若 ``04_script/story_draft.md`` 已被人工改过（或直接传入
    ``story_source_markdown``），4B 直接采用人工稿，不再调用 4A。

    Patch v4.0 Patch 19（Scene-Grounded 逐幕撰稿）：传入 ``storyboard`` 或
    ``storyboard_path`` 时启用镜头组编排——

    * 4A 拿到「分幕约束」，章节数量与顺序必须与启用的镜头组一一对应；
    * 4B 逐幕拆拍（每幕只看自己的分镜窗口，并收到本幕必讲要点/必保原话）；
    * 条数配额改用 :func:`compute_episode_beat_budget` 动态伸缩；
    * 结束后用 :func:`validate_storyboard_coverage` 硬校验覆盖度，缺失幕
      **只对该幕**定向补写。
    """
    all_panels = list(vision.panels) if vision else []
    # Patch v2.5-1 第三重：版权声明/推广尾页/过渡空页硬过滤——既不进入 LLM
    # 上下文（overview 与章节拆拍都只看 story_panels），其 panel_id 也不会进入
    # 下方 valid_panel_ids，模型若违规引用，normalize_script_payload 会直接丢弃
    # 该条 beat（target_panel_ids 过滤后为空的 beat 整条剔除）。
    panels = [
        panel
        for panel in all_panels
        if not panel.is_transition_blank and panel.non_story_type == "none"
    ]
    filtered_ids = {panel.panel_id for panel in all_panels} - {
        panel.panel_id for panel in panels
    }
    if filtered_ids:
        print(
            f"[s4_scriptwriter] filtered non-story panels: {sorted(filtered_ids)}",
            file=sys.stderr,
        )

    # ------------------------------------------------------------------
    # Patch v4.29：镜头组编排先解析，再据此收敛撰稿范围
    # ------------------------------------------------------------------
    # 概览 / 4A 故事反写 / 4B 候选窗口必须看到**同一批**分镜：只要启用幕里
    # 没有的分镜（禁用幕独有、或「移除分镜」后残留的孤儿），就不该被写进
    # 解说。否则用户重排编排后重跑 S4 就会得到「讲的是 A、画的是 B」的错位稿。
    resolved_storyboard, active_scenes, scene_mode = await _resolve_storyboard_context(
        client=client,
        model=model,
        story_model=story_model,
        context=context,
        episode_id=episode_id,
        vision=vision,
        storyboard=storyboard,
        storyboard_path=storyboard_path,
        vision_client=vision_client,
        vision_model=vision_model,
        panels_dir=panels_dir,
        reset_storyboard=reset_storyboard,
        storyboard_sink=storyboard_sink,
        style_profile=style_profile,
    )
    (
        valid_panel_ids,
        ordered_panel_ids,
        panel_map,
        story_panels,
    ) = _converge_panel_pool(
        panels=panels,
        all_panels=all_panels,
        resolved_storyboard=resolved_storyboard,
        active_scenes=active_scenes,
        scene_mode=scene_mode,
    )

    # ------------------------------------------------------------------
    # Patch v4.36：4A（故事反写/概览）与 4B（选图）解耦
    # ------------------------------------------------------------------
    # 4A 看全貌：被移出/跳过的分镜仍然参与讲故事（标 [仅参考剧情·不出镜]），
    # 否则「跳过一格纯对话」就会把剧情剪断；只有整段被关掉的镜头组才真正
    # 从 4A 视野里消失。4B 仍然严格只用 valid_panel_ids，参考分镜一格都不会出镜。
    (
        story_context_panels,
        reference_only_ids,
    ) = _build_story_context_panels(
        panels=panels,
        all_panels=all_panels,
        valid_panel_ids=valid_panel_ids,
        resolved_storyboard=resolved_storyboard,
        active_scenes=active_scenes,
        scene_mode=scene_mode,
    )
    if reference_only_ids:
        print(
            "[s4_scriptwriter] 仅参考分镜（4A 可参考、4B 不出镜）："
            + "、".join(sorted(reference_only_ids)),
            file=sys.stderr,
        )

    # Patch v4.45：视觉池与语义通道解耦——被剔除的纯字卡不进画面，但它写着的
    # 剧情文字按「相邻分镜」收集成画外参考，回灌 4A / 4B，剧情不断。
    off_camera_notes_by_panel = collect_off_camera_text_notes(
        all_panels, ordered_panel_ids
    )
    if off_camera_notes_by_panel:
        print(
            "[s4_scriptwriter] 画外语义参考已收集："
            + "、".join(sorted(off_camera_notes_by_panel)),
            file=sys.stderr,
        )

    # Patch v3.2 Patch 12：纯字卡（白底黑字 PPT）从撰稿上下文里硬剔除，
    # overview / 4A 故事反写 / 4B 候选池都看不到它，避免被念成 PPT 朗读。
    overview = await _write_overview(
        client,
        model=model,
        context=context,
        panels=story_context_panels,
        episode_id=episode_id,
        series_title=series_title,
        template=overview_template,
        temperature=temperature,
        character_lock=canonicalizer_lock(canonicalizer),
        reference_only_ids=reference_only_ids,
    )
    overview_text = _overview_brief(overview)

    # Patch v4.73：正文预算必须把必保台词字数算进去，否则台词密集的幕
    # 会被逼成「合并转述」或整句删除，4B 无论怎么补写都补不回原话。
    locked_quote_chars = sum(
        len(_quote_core(str(quote)))
        for scene in (active_scenes if scene_mode else [])
        for quote in (scene.locked_quotes or ())
    )
    story_word_low, story_word_high = compute_story_word_budget(
        max(1, len(active_scenes)), len(ordered_panel_ids), locked_quote_chars
    )
    story_word_budget = f"{story_word_low}~{story_word_high} 字"
    scene_word_budgets = compute_scene_story_word_budgets(
        active_scenes if scene_mode else [],
        (story_word_low, story_word_high),
    )
    storyboard_constraints = _storyboard_constraints_block(
        active_scenes if scene_mode else [],
        reference_only_ids,
        scene_word_budgets=scene_word_budgets,
    )
    # Patch v4.45：4A 也拿到画外语义参考（整话范围），被剔除字卡上的剧情
    # 仍在故事反写里被讲出来，只是不会成为画面。
    off_camera_notes_text = _off_camera_notes_block(
        off_camera_notes_by_panel, ordered_panel_ids
    )
    if off_camera_notes_text:
        storyboard_constraints = (
            f"{storyboard_constraints}\n{off_camera_notes_text}".strip()
        )

    # ------------------------------------------------------------------
    # Stage 4A：整话通读 → 故事反写（章节稿）
    # ------------------------------------------------------------------
    previous_draft = _load_story_draft(story_draft_path)
    human_markdown = _resolve_human_markdown(
        story_markdown_path,
        previous_draft,
        episode_no=context.episode_no,
        explicit=story_source_markdown,
    )
    if require_story_source and human_markdown is None:
        raise ScriptWriterError(
            "没有找到可用的故事初稿（04_script/story_draft.md），"
            "请先执行 w2v story-draft 生成初稿并人工审阅"
        )

    story_draft: EpisodeStoryDraft | None = None
    if human_markdown is not None:
        sections = parse_story_markdown(human_markdown)
        if not sections:
            raise ScriptWriterError(
                "故事初稿里没有解析出任何章节（每章需要以 '## ' 开头的标题行）"
            )
        story_draft = story_draft_from_sections(
            episode_id,
            sections,
            ordered_panel_ids=ordered_panel_ids,
            base=previous_draft,
        )
        print(
            "[s4_scriptwriter] 检测到人工改稿的故事初稿，直接采用（跳过 4A 故事反写）。",
            file=sys.stderr,
        )
    else:
        # Patch v4.29：逐幕模式下若 4A 返回的章数与启用幕数不符，把明确的
        # 幕数与分镜边界打回模型，并重试一次 4A——章幕错位会让后续 4B 把
        # A 幕的解说配到 B 幕的分镜上。
        draft_attempts = 2 if (scene_mode and active_scenes) else 1
        for draft_attempt in range(draft_attempts):
            try:
                story_draft = await _write_story_draft(
                    client,
                    model=story_model or model,
                    context=context,
                    panels=story_context_panels,
                    episode_id=episode_id,
                    series_title=series_title,
                    template=story_draft_template,
                    temperature=temperature,
                    story_word_budget=story_word_budget,
                    storyboard_constraints=storyboard_constraints,
                    character_lock=canonicalizer_lock(canonicalizer),
                    reference_only_ids=reference_only_ids,
                )
            except Exception as exc:  # noqa: BLE001 - 故事反写失败不阻断流水线
                # 故事反写失败不阻断流水线：退回整话概览作为 4B 的锚点。
                print(
                    f"[s4_scriptwriter] 故事反写失败，退回概览兜底：{exc}",
                    file=sys.stderr,
                )
                story_draft = _fallback_story_draft(
                    episode_id,
                    story_context_panels,
                    overview_text,
                    panel_range=(
                        (ordered_panel_ids[0], ordered_panel_ids[-1])
                        if ordered_panel_ids
                        else None
                    ),
                )
                break
            chapter_count = len(story_draft.chapters or [])
            if not (scene_mode and active_scenes) or chapter_count == len(
                active_scenes
            ):
                break
            feedback = _scene_count_feedback(
                active_scenes, chapter_count, ordered_panel_ids
            )
            print(
                f"[s4_scriptwriter] 4A 返回 {chapter_count} 章，启用幕共 "
                f"{len(active_scenes)} 幕，重试一次 4A。",
                file=sys.stderr,
            )
            storyboard_constraints = f"{storyboard_constraints}\n{feedback}".strip()

    # Patch v4.16：故事稿里的角色名写法归一（4A 可能把「恩彗」写成「恩慧」）。
    # 人工改过的初稿（human_markdown 非空）不覆写，所以只在这里改自动稿。
    # 先用故事稿自身的正文重建归一器——「恩慧」这种同音写法只有出现在
    # 正文里才会被认出来，光有角色表是发现不了的。
    if canonicalizer is not None:
        story_draft = _canonicalize_story_draft_with_text(
            story_draft, canonicalizer, series_dir, context
        )

    if story_draft_path is not None:
        Path(story_draft_path).parent.mkdir(parents=True, exist_ok=True)
        save_model(story_draft, Path(story_draft_path))
    if story_markdown_path is not None:
        markdown_path = Path(story_markdown_path)
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        if human_markdown is None or force_story_markdown:
            # 自动稿只在「人工没改过」时覆写，避免抹掉人工改稿。
            markdown_path.write_text(
                render_story_markdown(story_draft, episode_no=context.episode_no),
                encoding="utf-8",
            )

    # ------------------------------------------------------------------
    # Stage 4B：逐章拆拍 + 顺位/配音文本硬校验（失败打回重写）
    # ------------------------------------------------------------------
    important_panel_ids = _important_panel_ids(
        panels,
        active_scenes,
        scene_mode=scene_mode,
    )
    chapter_blocks = _chapter_blocks(story_draft, ordered_panel_ids)
    if not chapter_blocks:
        chapter_blocks = [
            (
                StoryChapter(
                    chapter_index=1,
                    chapter_title="整话",
                    panel_hint_range=("", ""),
                    story_prose=story_draft.full_story_markdown,
                ),
                list(ordered_panel_ids),
            )
        ]

    merged_beats: list[dict] = []
    errors: list[str] = []
    budget_low, budget_high = _chapter_beat_budget(len(chapter_blocks))
    # Patch v4.0 Patch 19：Scene-Grounded 逐幕计划。
    #
    # * 默认仍按 4A 章节稿拆拍（向后兼容 Patch v3.x 的行为与历史单测）；
    # * 启用镜头组编排时，改为「一幕一章一章拍」，窗口锁定该幕自己的分镜。
    chapter_plan: list[tuple[StoryChapter, list[str], StoryboardScene | None]] = [
        (chapter, window, None) for chapter, window in chapter_blocks
    ]
    scene_budgets: list[str] = []
    if scene_mode and active_scenes:
        chapters = list(story_draft.chapters or [])
        if len(chapters) == len(active_scenes):
            # Patch v4.19：章数与幕数一致 → 按序数直接 1:1 锁定，
            # 并把每章的 panel_hint_range 钉死到对应幕的起止分镜。
            # 旧路径靠「区间重叠」配对：只要某一章的区间端点有偏差，
            # 末尾章节就会因为重叠度掉到 0 而被判成「没被任何幕选中」，
            # 正文被并进末章——后续章节的正文整体错位。
            pairs = {index: index for index in range(len(active_scenes))}
            for index, scene in enumerate(active_scenes):
                if not scene.panel_ids:
                    continue
                chapter = chapters[index]
                chapters[index] = chapter.model_copy(
                    update={
                        "panel_hint_range": (
                            scene.panel_ids[0],
                            scene.panel_ids[-1],
                        )
                    }
                )
        else:
            # Patch v4.0 Patch 20.1：章幕数量不等时按「分镜区间重叠」配对，
            # 避免按下标错位（详见 _pair_chapters_with_scenes）。
            pairs = _pair_chapters_with_scenes(chapters, active_scenes, ordered_panel_ids)
        used_chapters = set(pairs.values())
        unused = [
            index for index in range(len(chapters)) if index not in used_chapters
        ]
        if unused and pairs:
            chapters = _merge_unpaired_chapters(
                chapters, pairs, active_scenes, ordered_panel_ids
            )
        chapter_plan = []
        for index, scene in enumerate(active_scenes):
            chapter_index = pairs.get(index)
            if chapter_index is not None:
                chapter = chapters[chapter_index]
            else:
                chapter = StoryChapter(
                    chapter_index=index + 1,
                    chapter_title=scene.title or f"第 {index + 1} 幕",
                    panel_hint_range=(
                        (scene.panel_ids[0], scene.panel_ids[-1])
                        if scene.panel_ids
                        else ("", "")
                    ),
                    story_prose=scene.visual_recap or scene.user_note or "",
                )
            window = _scene_window(scene, valid_panel_ids)
            chapter_plan.append((chapter, window, scene))
    if scene_mode and active_scenes:
        # Patch v4.72：预算不再按幕均分——旧实现把全话 ``35~88 条`` 平分给各幕，
        # 「67 格 + 103 句必保台词」的大幕只能拿到 12~30 条，连一句一格都做不到。
        # 现在按「该幕分镜密度 + 必保台词条数」分别分配（幕内台词多则下限直接抬到
        # 台词条数），小幕仍然拿 4~9 条左右，不再被大幕稀释或反过来稀释大幕。
        scene_windows = [window for _chapter, window, _scene in chapter_plan]
        scene_budgets = allocate_scene_beat_budgets(active_scenes, scene_windows)

        # Patch v4.72：长幕 / 多必保台词幕在 4B 阶段自动切子段。
        #
        # 「67 格 + 103 句」一次性丢给模型，它会既挑不动图也念不全台词；这里按分镜
        # 顺序切成每段约 16~20 格，每段只带「出现该段分镜」的必保台词，条数预算
        # 也按子段自身分镜数与台词数独立计算。
        expanded_plan: list[tuple[StoryChapter, list[str], StoryboardScene | None]] = []
        expanded_budgets: list[str] = []
        for plan_index, (chapter, window, scene) in enumerate(chapter_plan):
            plan_budget = (
                scene_budgets[plan_index]
                if plan_index < len(scene_budgets)
                else f"{budget_low}~{budget_high} 条"
            )
            if scene is None or not window:
                expanded_plan.append((chapter, window, scene))
                expanded_budgets.append(plan_budget)
                continue
            segments = split_scene_for_4b(scene, window, panel_map)
            if len(segments) <= 1:
                expanded_plan.append((chapter, window, scene))
                expanded_budgets.append(plan_budget)
                continue
            print(
                f"[s4_scriptwriter] 第 {scene.scene_index} 幕"
                f"（{scene.title or '未命名'}）{len(window)} 格 / "
                f"{len(scene.locked_quotes or [])} 句必保台词，"
                f"切为 {len(segments)} 个子段分别拆拍。",
                file=sys.stderr,
            )
            total_panels = len(window) or 1
            consumed = 0
            for segment_window, segment_quotes in segments:
                ratio_start = consumed / total_panels
                consumed += len(segment_window)
                ratio_end = consumed / total_panels
                segment_scene = scene.model_copy(
                    update={
                        "panel_ids": list(segment_window),
                        "locked_quotes": list(segment_quotes),
                    }
                )
                expanded_plan.append(
                    (
                        _slice_chapter_prose(chapter, ratio_start, ratio_end),
                        list(segment_window),
                        segment_scene,
                    )
                )
                expanded_budgets.extend(
                    allocate_scene_beat_budgets([segment_scene], [segment_window])
                )
        chapter_plan = expanded_plan
        scene_budgets = expanded_budgets
    # 非逐幕模式：chapter_plan / scene_budgets 保持旧行为（不展开、不覆盖）。
    # Patch v3.1 Patch 10：4A 故事稿自检（元词汇 / 「他/她」连环开头）。
    # 只告警 + 把问题反馈给 4B，不阻断流水线。
    style_feedback = _story_style_feedback(story_draft)
    if style_feedback:
        print(f"[s4_scriptwriter] {style_feedback}", file=sys.stderr)
    # Patch v4.51：Stage 4B 逐幕并发拆拍 + 失败幕精准单幕局部重试。
    #
    # * 相邻两幕不再串行：上一幕的衔接上下文改用上一章**定稿正文**的尾巴
    #   （:func:`_chapter_handoff_tail`），各幕可完全独立并发；
    # * 重试轮只重跑「校验出错的那几幕」，已通过的幕零重复请求
    #   （:func:`_map_alignment_errors_to_plans` 负责精确归因）。
    effective_concurrency = max(
        1,
        int(chapter_concurrency)
        if chapter_concurrency is not None
        else ConcurrencyConfig().s4_chapters,
    )
    beats_by_plan: list[list[dict]] = [[] for _ in chapter_plan]
    pending_plans: list[int] = list(range(len(chapter_plan)))
    for attempt in range(ALIGNMENT_MAX_RETRIES + 1):
        merged_beats = []
        chapter_errors: list[str] = []

        async def _run_plan(plan_index: int) -> tuple[int, list[dict], str]:
            chapter, window, scene = chapter_plan[plan_index]
            # 真机修复：反馈按章过滤，模型只收到自己候选窗口内能修的错误
            # （不含 panel id 的拼音/空绑定类错误仍全局广播）。
            chapter_feedback = "\n".join(
                f"- {item}" for item in _filter_feedback_for_window(errors, window)
            )
            if style_feedback:
                chapter_feedback = (
                    f"{chapter_feedback}\n{style_feedback}" if chapter_feedback else style_feedback
                )
            chapter_budget = (
                scene_budgets[plan_index]
                if scene_budgets and plan_index < len(scene_budgets)
                else f"{budget_low}~{budget_high} 条"
            )
            # Patch v4.51：衔接上下文用上一章定稿正文的尾巴（并发安全，
            # 不再依赖上一幕「产出结果」，两幕之间解耦）。
            previous_tail = (
                _chapter_handoff_tail(chapter_plan[plan_index - 1][0])
                if plan_index > 0
                else ""
            )
            raw_beats = await _write_narration_chapter(
                client,
                model=model,
                context=context,
                chapter=chapter,
                panel_ids=window,
                panel_map=panel_map,
                story_full=story_draft.full_story_markdown or chapter.story_prose,
                previous_tail=previous_tail,
                alignment_feedback=chapter_feedback,
                episode_id=episode_id,
                series_title=series_title,
                template=beats_template,
                temperature=temperature,
                beat_budget=chapter_budget,
                scene_directives=_scene_directives_block(scene),
                character_lock=canonicalizer_lock(canonicalizer),
                style_profile=style_profile,
                off_camera_notes=_off_camera_notes_block(
                    off_camera_notes_by_panel, window
                ),
            )
            plan_error = ""
            if not raw_beats:
                plan_error = (
                    f"第 {chapter.chapter_index} 章"
                    f"（{chapter.chapter_title or '未命名'}）没有产出解说句"
                )
            # Patch v4.13：逐幕拍摄时显式记录归属幕。
            _assign_scene_id(raw_beats, scene)
            # Patch v4.13：单句语速收敛到合法区间。
            _clamp_beat_speed_overrides(raw_beats)
            return plan_index, raw_beats, plan_error

        semaphore = asyncio.Semaphore(effective_concurrency)

        async def _guarded(plan_index: int) -> tuple[int, list[dict], str]:
            async with semaphore:
                try:
                    return await _run_plan(plan_index)
                except Exception as exc:  # noqa: BLE001 - 单幕失败不该炸掉整话
                    # Patch v4.51：某一幕的网络 / 模型异常只记成本幕错误，
                    # 由「失败幕精准单幕局部重试」兜住（重试耗尽后走覆盖不足
                    # 补写），其余幕的结果照常保留 —— 并发下更不能因为一幕
                    # 抖动把整话的解说全丢掉。
                    chapter, _window, _scene = chapter_plan[plan_index]
                    return (
                        plan_index,
                        [],
                        f"第 {chapter.chapter_index} 章"
                        f"（{chapter.chapter_title or '未命名'}）生成失败：{exc}",
                    )

        results = await asyncio.gather(*[_guarded(index) for index in pending_plans])
        # 严格按 plan_index 归位，保证合并顺序与串行版完全一致。
        for plan_index, raw_beats, _plan_error in results:
            # Patch v4.51：深拷贝后再存，重试轮复用时不会被上一轮的
            # 拆分 / 重编号等原地修改污染。
            beats_by_plan[plan_index] = copy.deepcopy(raw_beats)
        for plan_index, _raw_beats, plan_error in sorted(results, key=lambda item: item[0]):
            if plan_error:
                chapter_errors.append(plan_error)
        for plan_index in range(len(chapter_plan)):
            merged_beats.extend(beats_by_plan[plan_index])

        # 各章模型可能各自从 b1 编号，合并后统一重排，保证 beat_id 全话唯一。
        for index, beat in enumerate(merged_beats, start=1):
            beat["beat_id"] = f"b{index}"

        # 模型/历史产物可能引用 panel_001 这类旧写法，先归一化成本话的规范 ID，
        # 顺位校验与后续 normalize_script_payload 才能认得它们。
        _canonicalize_beat_panel_ids(merged_beats, valid_panel_ids)

        # Patch v3.2 Patch 12：确定性拆分「旁白 + 引号对白」混写的 Beat，
        # 让角色原话由角色声线念出（拆分后会重新编号 b1, b2, …）。
        merged_beats = split_mixed_quote_beats(
            merged_beats, characters=context.characters
        )
        # Patch v4.82：把「只有引导词」的旁白 Beat 并回前一条旁白（INV-2）。
        # 必须放在拆分**之后**（拆分产出的引导句也是这个形态）、说话人继承与
        # 剧透清洗**之前**——归并后「旁白 → 台词」重新相邻，v4.65 / v4.68 那两条
        # 剧透清理链才能重新看得见彼此（INV-3）。
        merged_beats = _merge_lead_beats(merged_beats, context.characters)

        # Patch v3.4 Patch 17：相邻重复对白去重（同一句连说两遍）+ 连续对白
        # 说话人继承（没写「XX说：」的纯引号对白继承上一句的说话人）。
        merged_beats = deduplicate_adjacent_beats(merged_beats)
        # Patch v4.45：跨 Beat 话轮状态机——先锁心理 THOUGHT，再让连续开口
        # 对白继承说话人。顺序不能反：继承会把心理独白当成「同一人接着说」。
        merged_beats = apply_dialogue_turn_state_machine(
            merged_beats, characters=context.characters
        )
        merged_beats = apply_dialogue_speaker_inheritance(merged_beats)
        # Patch v4.65：清掉「旁白引导提前总结紧随其后台词」的剧透型引导句
        # （「角色A道歉道：」+「“对不起！”」→「角色A说道：」+「“对不起！”」）。
        # 必须放在拆分与说话人继承**之后**：它要看到拆分好的相邻 Beat 才能判断
        # 「后面紧跟的是不是角色台词」；也必须放在顺位校验**之前**，让校验看到
        # 最终文本。清洗只改 narration_text，不碰 speaker_role / tts_text。
        merged_beats = sanitize_spoiler_dialogue_leads(merged_beats)
        # Patch v4.68：v4.65 只管「总结动词 + 冒号」，模型改用「句号陈述句转述台词
        # 意图」或「剧透子句 + 逗号 + 中性引导」绕过；这里补上确定性命中-
        # 裁剪链路（放行否定/未果句与纯叙事句，绝不动非 narration_text 字段）。
        merged_beats = sanitize_spoiler_dialogue_paraphrases(merged_beats)
        # Patch v4.66：把「只问一句：」「仅答二字：」这类无主语电报引导收敛成
        # 口语开头。判定极窄——必须是整句引导 + 后面紧跟角色台词，不动正常句子。
        merged_beats = sanitize_telegraphic_leads(merged_beats)
        # Patch v4.82：结构不变量体检（只告警，不改内容）——画面增量（INV-1）与
        # 一格多句。归并已经处理了「引导词独占一条」这一类，剩下的是模型自己
        # 让同一格被多条旁白占用的情况，交人工判断。
        for _issue in check_beat_invariants(merged_beats):
            if _issue.get("kind") == "panel_reuse_overflow":
                print(
                    f"[s4] 提醒：分镜 {_issue.get('panel_id')} 被 "
                    f"{_issue.get('count')} 条解说引用（上限 {_issue.get('limit')}）",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[s4] 提醒：{_issue.get('kind')} { _issue.get('beat_id') or _issue.get('panel_id') }",
                    file=sys.stderr,
                )
        _warn_telegraphic_fragments(
            merged_beats, active_scenes if scene_mode else None, attempt
        )
        for index, beat in enumerate(merged_beats, start=1):
            beat["beat_id"] = f"b{index}"

        errors = chapter_errors
        # Patch v4.39：校验前先按「幕归属」重排一次。模型是逐幕写作的，
        # 合并后可能把 A 幕的句子落在 B 幕的句子中间（画面本身没错，位置错了），
        # 顺位校验必须建立在「按幕排好」的顺序上，否则报出来的「回看」是假阳性，
        # 而真的回看又会被淹没在假阳性里。
        merged_beats = _renumber_beats(
            _order_beats_by_scene(
                merged_beats, active_scenes if scene_mode else None
            )
        )
        errors += validate_beat_alignment(
            merged_beats,
            ordered_panel_ids,
            important_panel_ids=important_panel_ids,
        )
        errors += validate_tts_text_no_pinyin(merged_beats)
        if not errors:
            break
        print(
            f"[s4_scriptwriter] 第 {attempt + 1} 轮校验未通过（{len(errors)} 项），"
            "把错误详情打回模型重写。",
            file=sys.stderr,
        )
        for item in errors:
            print(f"[s4_scriptwriter]   - {item}", file=sys.stderr)
        # Patch v4.51：精确归因出错的那几幕，下一轮只重跑它们。
        retry_plans = sorted(
            _map_alignment_errors_to_plans(errors, merged_beats, chapter_plan)
        )
        pending_plans = retry_plans or list(range(len(chapter_plan)))
        if attempt + 1 < ALIGNMENT_MAX_RETRIES + 1:
            print(
                f"[s4_scriptwriter] 第 {attempt + 2} 轮只重跑第 "
                f"{[index + 1 for index in pending_plans]} 幕"
                f"（并发上限 {effective_concurrency}）。",
                file=sys.stderr,
            )
    if errors:
        print(
            "[s4_scriptwriter] 重写次数已用尽，采用最后一版结果（顺序可能仍有偏差）。",
            file=sys.stderr,
        )
        # 兜底 1：把 tts_text 里的拼音剥掉（字幕 narration_text 绝不受影响）。
        _strip_pinyin_from_beats(merged_beats)
        # 兜底 2：确定性钳制仍回看的 beat，保证落盘剧本 100% 全局单调不减。
        # Patch v4.51：钳制前先回拉「单条抢跑」——一条解说抢跑会让后面整段
        # 被钳制一起前推，正是「画面比解说快 1~2 格」的成因。
        repair_logs = _repair_isolated_lookahead_beats(
            merged_beats,
            ordered_panel_ids,
            scenes=active_scenes if scene_mode else None,
        )
        for line in repair_logs:
            print(f"[s4_scriptwriter]   - 抢跑回拉：{line}", file=sys.stderr)
        clamp_logs = _clamp_regressive_beats(
            merged_beats,
            ordered_panel_ids,
            scenes=active_scenes if scene_mode else None,
        )
        for line in clamp_logs:
            print(f"[s4_scriptwriter]   - 顺位钳制：{line}", file=sys.stderr)
        remaining = validate_beat_alignment(
            merged_beats,
            ordered_panel_ids,
            important_panel_ids=important_panel_ids,
        )
        if remaining:
            print(
                f"[s4_scriptwriter] 钳制后仍有 {len(remaining)} 项顺位异常：{remaining}",
                file=sys.stderr,
            )
        else:
            print(
                f"[s4_scriptwriter] 顺位钳制完成，共修正 {len(clamp_logs)} 条解说。",
                file=sys.stderr,
            )
    # ------------------------------------------------------------------
    # Patch v4.72：镜头组覆盖硬校验 + 精准缺失检出 + 分批定向补写 + 多轮复检
    # ------------------------------------------------------------------
    if scene_mode and active_scenes:
        for coverage_round in range(COVERAGE_MAX_RETRIES + 1):
            missing_scenes = validate_storyboard_coverage(merged_beats, active_scenes)
            if not missing_scenes:
                break
            titles = "、".join(
                f"第 {scene.scene_index} 幕（{scene.title or '未命名'}）"
                for scene in missing_scenes
            )
            print(
                f"[s4_scriptwriter] 镜头组覆盖不足（第 {coverage_round + 1} 轮）："
                f"{titles} 缺少解说或必保原话，逐幕定向补写。",
                file=sys.stderr,
            )
            for scene in missing_scenes:
                # 只补「真正没被念到」的那批台词，而不是把整幕 103 句重发一遍。
                missing_quotes = find_missing_locked_quotes(merged_beats, scene)
                missing_cores = {_quote_core(quote) for quote in missing_quotes}
                plan_indexes = [
                    index
                    for index, item in enumerate(chapter_plan)
                    if item[2] is not None and item[2].scene_id == scene.scene_id
                ]
                for plan_index in plan_indexes:
                    chapter, window, plan_scene = chapter_plan[plan_index]
                    if plan_scene is None:
                        continue
                    plan_quotes = [
                        str(quote) for quote in (plan_scene.locked_quotes or [])
                    ]
                    pending_quotes = [
                        quote
                        for quote in plan_quotes
                        if _quote_core(quote) in missing_cores
                    ]
                    covered = bool(_scene_hit_beats(merged_beats, plan_scene))
                    if not pending_quotes and covered:
                        continue
                    owners = locate_quote_panels(plan_scene, panel_map)
                    for batch_quotes in _split_pending_quotes(pending_quotes):
                        batch_window = _quote_batch_window(
                            window, batch_quotes, owners
                        )
                        # Patch v4.73：4B 顶部的「绝不改写故事」会让模型拒绝
                        # 补写正文里没有的原话，这里必须显式说明「对白还原不是
                        # 改写」，否则多轮补写会一直空转（ep_018 实测 3 轮 0 进展）。
                        reason = (
                            "上一稿漏掉了本幕必保台词「"
                            + "、".join(batch_quotes)
                            + "」。**必须**把这几个句子原样念进解说句：它们来自"
                            "分镜原文，属于**对白还原**，不算改写故事——即使上面的"
                            "故事正文没有逐字写到，也要按这里的原话补进去，不得"
                            "改写、不得合并成转述、不得省略。这是本稿唯一允许超出"
                            "正文的例外。同时完整讲述本幕冲突与反转。"
                            if batch_quotes
                            else "上一稿未覆盖本幕分镜，请完整讲述本幕冲突与反转。"
                        )
                        batch_low = max(
                            len(batch_window), round(len(batch_quotes) * 1.3)
                        )
                        batch_budget = (
                            f"{batch_low}~{batch_low + 6} 条"
                            if batch_quotes
                            else (
                                scene_budgets[plan_index]
                                if plan_index < len(scene_budgets)
                                else f"{budget_low}~{budget_high} 条"
                            )
                        )
                        new_beats = await _write_narration_chapter(
                            client,
                            model=model,
                            context=context,
                            chapter=chapter,
                            panel_ids=batch_window,
                            panel_map=panel_map,
                            story_full=story_draft.full_story_markdown
                            or chapter.story_prose,
                            previous_tail="",
                            alignment_feedback=reason,
                            episode_id=episode_id,
                            series_title=series_title,
                            template=beats_template,
                            temperature=temperature,
                            beat_budget=batch_budget,
                            scene_directives=_scene_directives_block(
                                plan_scene, locked_quotes_override=batch_quotes
                            ),
                            character_lock=canonicalizer_lock(canonicalizer),
                            style_profile=style_profile,
                            off_camera_notes=_off_camera_notes_block(
                                off_camera_notes_by_panel, batch_window
                            ),
                        )
                        if not new_beats:
                            continue
                        # Patch v4.13：补写的解说句同样归属本幕。
                        _assign_scene_id(new_beats, plan_scene)
                        _clamp_beat_speed_overrides(new_beats)
                        # Patch v4.73：合并作用域**严格限定到本批分镜窗口**，
                        # 整幕对象单独传入（保留判断要吃整幕的全部必保台词）。
                        #
                        # 旧实现把各批的 new_beats 攒成 collected 一次性合并，
                        # 并且按 ``scene_id`` 判定作用域——同幕被切出的其它子段
                        # 的旧句会被这批补写整段删掉（第 1 轮补好的句子在第 2 轮
                        # 被抹掉，ep_018 实测 85 句只剩 2 句）。现在按批、窗口级
                        # 合并，同幕其它子段与其它分镜的解说绝不会被牵连。
                        batch_scope = plan_scene.model_copy(
                            update={"panel_ids": list(batch_window)}
                        )
                        merged_beats = _merge_scene_beats(
                            merged_beats,
                            batch_scope,
                            new_beats,
                            ordered_panel_ids,
                            full_scene=scene,
                        )
            for index, beat in enumerate(merged_beats, start=1):
                beat["beat_id"] = f"b{index}"
            _canonicalize_beat_panel_ids(merged_beats, valid_panel_ids)
            merged_beats = split_mixed_quote_beats(
                merged_beats, characters=context.characters
            )
            merged_beats = deduplicate_adjacent_beats(merged_beats)
            # Patch v4.45：同主流程——状态机先于说话人继承。
            merged_beats = apply_dialogue_turn_state_machine(
                merged_beats, characters=context.characters
            )
            merged_beats = apply_dialogue_speaker_inheritance(merged_beats)
            # Patch v4.65：补写分支同样清掉剧透型旁白引导（与主流程一致）。
            merged_beats = sanitize_spoiler_dialogue_leads(merged_beats)
            # Patch v4.68：补写分支同样补上转述型剧透清洗（与主流程一致）。
            merged_beats = sanitize_spoiler_dialogue_paraphrases(merged_beats)
            # Patch v4.66：补写分支同样收敛电报引导（与主流程一致）。
            merged_beats = sanitize_telegraphic_leads(merged_beats)
            _warn_telegraphic_fragments(
                merged_beats, active_scenes if scene_mode else None, None
            )
            # Patch v4.39：补写是「整幕重讲」，补进来的句子必须回到本幕的
            # 位置上，否则会挂在别的幕的句子中间（画面是对的、位置是错的）。
            merged_beats = _renumber_beats(
                _order_beats_by_scene(
                    merged_beats, active_scenes if scene_mode else None
                )
            )
            errors = validate_beat_alignment(
                merged_beats,
                ordered_panel_ids,
                important_panel_ids=important_panel_ids,
            )
            errors += validate_tts_text_no_pinyin(merged_beats)
            if errors:
                # Patch v4.0 Patch 20.1：补写合并后若仍有顺位/拼音问题，
                # 与 4B 重试耗尽时走同一套兜底（剥拼音 + 夹逼顺位），
                # 避免因为补写引入的异常直接漏到下游渲染。
                _strip_pinyin_from_beats(merged_beats)
                # Patch v4.51：同样先回拉单条抢跑，再走全局钳制。
                for line in _repair_isolated_lookahead_beats(
                    merged_beats,
                    ordered_panel_ids,
                    scenes=active_scenes if scene_mode else None,
                ):
                    print(f"[s4_scriptwriter]   - 抢跑回拉：{line}", file=sys.stderr)
                _clamp_regressive_beats(
                    merged_beats,
                    ordered_panel_ids,
                    scenes=active_scenes if scene_mode else None,
                )
                errors = validate_beat_alignment(
                    merged_beats,
                    ordered_panel_ids,
                    important_panel_ids=important_panel_ids,
                )
                errors += validate_tts_text_no_pinyin(merged_beats)
                if errors:
                    print(
                        f"[s4_scriptwriter] 补写后仍有 {len(errors)} 项校验异常：{errors}",
                        file=sys.stderr,
                    )
        # Patch v4.72：多轮补写后仍缺的必保台词必须显式曝光，不许静默吞掉。
        # Patch v4.73：曝光之后**立刻**走确定性兜底补入——只报错不补齐，
        # 成片里那几句就会凭空消失（ep_018 实测 85 句只剩 2 句）。
        missing_after = validate_storyboard_coverage(merged_beats, active_scenes)
        for scene in missing_after:
            remaining = find_missing_locked_quotes(merged_beats, scene)
            print(
                f"[s4_scriptwriter] 第 {scene.scene_index} 幕"
                f"（{scene.title or '未命名'}）经 {COVERAGE_MAX_RETRIES + 1} 轮补写"
                f"仍有 {len(remaining)} 条必保台词未念到（将执行确定性兜底补入）："
                + "；".join(remaining),
                file=sys.stderr,
            )
        if missing_after:
            injected_beats, injected_records = inject_missing_locked_quotes(
                merged_beats,
                active_scenes,
                panel_map,
                ordered_panel_ids,
            )
            if injected_records:
                merged_beats = injected_beats
                print(
                    f"[s4_scriptwriter] 确定性兜底补入 {len(injected_records)} 条"
                    "必保台词（按分镜原文与真实归属面板插入）："
                    + "；".join(
                        f"第 {scene_index} 幕「{quote}」→ {'、'.join(panels)}"
                        for scene_index, quote, panels in injected_records
                    ),
                    file=sys.stderr,
                )
                # 补插后立刻重跑收口链，确保顺序 / 说话人 / 拆句全部合法。
                _canonicalize_beat_panel_ids(merged_beats, valid_panel_ids)
                merged_beats = split_mixed_quote_beats(
                    merged_beats, characters=context.characters
                )
                # Patch v4.82：兜底补入的必保台词也会带出「只有引导词」的旁白，
                # 收口链要再归并一次（归并幂等，跑第二次安全）。
                merged_beats = _merge_lead_beats(merged_beats, context.characters)
                merged_beats = deduplicate_adjacent_beats(merged_beats)
                merged_beats = apply_dialogue_turn_state_machine(
                    merged_beats, characters=context.characters
                )
                merged_beats = apply_dialogue_speaker_inheritance(merged_beats)
                merged_beats = sanitize_spoiler_dialogue_leads(merged_beats)
                merged_beats = sanitize_spoiler_dialogue_paraphrases(merged_beats)
                merged_beats = sanitize_telegraphic_leads(merged_beats)
                merged_beats = _renumber_beats(
                    _order_beats_by_scene(
                        merged_beats, active_scenes if scene_mode else None
                    )
                )
                inject_errors = validate_beat_alignment(
                    merged_beats,
                    ordered_panel_ids,
                    important_panel_ids=important_panel_ids,
                )
                if inject_errors:
                    print(
                        "[s4_scriptwriter] 兜底补入后仍有 "
                        f"{len(inject_errors)} 项顺位异常：{inject_errors}",
                        file=sys.stderr,
                    )
                still_missing = validate_storyboard_coverage(
                    merged_beats, active_scenes
                )
                if still_missing:
                    print(
                        "[s4_scriptwriter] 兜底补入后仍有 "
                        f"{len(still_missing)} 幕未完全覆盖："
                        + "、".join(
                            f"第 {scene.scene_index} 幕" for scene in still_missing
                        ),
                        file=sys.stderr,
                    )
                else:
                    print(
                        "[s4_scriptwriter] 兜底补入后镜头组覆盖校验通过。",
                        file=sys.stderr,
                    )

    # Patch v4.6：叙事节奏自动留白。短剧本（<6 拍且非多幕）保持模型原始停顿，
    # 避免把一两句话的短解说也按长篇节奏拉开；S4 阶段尚无真实 TTS 时长，
    # 规则 C 的句长按字幕字数估算（真实时长在 Web 端 auto-pacing 接口里补齐）。
    if len(merged_beats) >= 6 or (scene_mode and len(active_scenes) >= 2):
        merged_beats, pacing_report = apply_narrative_pacing(
            merged_beats,
            scenes=active_scenes if scene_mode else None,
            style_profile=style_profile,
        )
        if pacing_report.updated_count > 0:
            print(
                "[s4_scriptwriter] 自动节奏留白："
                f"共调整 {pacing_report.updated_count} 处停顿"
                f"（跨幕 {pacing_report.scene_end_count} / "
                f"转折 {pacing_report.turn_count} / "
                f"换气 {pacing_report.breath_count} / "
                f"切分镜 {pacing_report.panel_switch_count}），"
                f"beat={pacing_report.changed_beat_ids}",
                file=sys.stderr,
            )

    # Patch v4.39：落盘前最后按幕排一次（幂等）。保证 script.json 里的
    # beats 顺序 = 成片播放顺序 = 审核台分组展示顺序，三者只有一个口径。
    merged_beats = _renumber_beats(
        _order_beats_by_scene(merged_beats, active_scenes if scene_mode else None)
    )

    # Patch v4.28：全自动分配画面动效。按分镜几何（超长竖格 / 横向宽格）与
    # 情绪（冲击 / 紧张）自动挑运镜，用户不必再手工调动效。分镜尺寸从本话
    # ``02_panels`` 的清单读取（拿不到就退回普通竖格兜底）。
    if merged_beats:
        auto_panel_metas: list[PanelMeta] = []
        if series_dir is not None:
            auto_panel_metas = load_episode_panel_metas(
                episode_dir_for(series_dir, context.episode_no)
            )
        merged_beats, motion_report = apply_auto_motions(
            merged_beats,
            panel_metas=auto_panel_metas,
            scenes=active_scenes if scene_mode else None,
            style_profile=style_profile,
        )
        if motion_report.updated_count > 0:
            print(
                "[s4_scriptwriter] 自动分配动效："
                f"共调整 {motion_report.updated_count} 处"
                f"（横扫 {motion_report.wide_pan_count} / "
                f"竖扫 {motion_report.tall_pan_count} / "
                f"震动 {motion_report.shake_count} / "
                f"推拉 {motion_report.push_pull_count} / "
                f"静止 {motion_report.static_count}），"
                f"beat={motion_report.changed_beat_ids}",
                file=sys.stderr,
            )

    # Patch v4.43：按上下文规则补全**音效建议**（方案 B 的建议栏数据源）。
    # 模型给的建议是第一手判断，这里再用「台词关键词 / 画面拟声词 / 切幕语境」
    # 三条确定性规则补一遍，用户在审核台的建议栏里能直接看到可插入的音效。
    if merged_beats:
        merged_beats = enrich_sfx_suggestions(
            merged_beats,
            vision.panels if vision is not None else None,
            scenes=active_scenes if scene_mode else None,
        )

    payload = {
        "hook_title": overview.get("hook_title"),
        "episode_digest": overview.get("episode_digest"),
        "character_updates": overview.get("character_updates"),
        "new_plot_threads": overview.get("new_plot_threads"),
        "resolved_thread_ids": overview.get("resolved_thread_ids"),
        "beats": merged_beats,
    }
    # Patch v4.16：4B 汇聚后**重建**角色名归一器——这一轮才知道本话真正出现了
    # 哪些角色写法（第 1 话没有历史 StoryBible 时尤其重要：靠本话高频自发现
    # 规范名），随后把归一结果交给 normalize_script_payload 收口。
    final_canonicalizer = canonicalizer
    if series_dir is not None:
        extra_names = {
            str(beat.get("speaker_role") or "").strip()
            for beat in merged_beats
            if isinstance(beat, dict)
        }
        extra_texts = [
            str(beat.get("narration_text") or beat.get("tts_text") or "")
            for beat in merged_beats
            if isinstance(beat, dict)
        ]
        final_canonicalizer = build_episode_canonicalizer(
            series_dir,
            context.characters,
            extra_names=[name for name in extra_names if name],
            extra_texts=extra_texts,
        )

    # Patch v4.45：匿名说话人安全路由——开放世界占位（未登记男性 / 神秘角色…）
    # 收敛到性别化通用声线槽位，绝不借用主角专属音色。
    merged_beats = route_anonymous_speaker_beats(merged_beats)
    payload["beats"] = merged_beats

    # Patch v4.56：4B 定稿后做后置记忆归纳——以定稿分句/识图为事实主依据，
    # 覆盖 4A 早期概览的五个记忆字段；client 缺失、调用失败或结构不合法时，
    # synthesize 内部无感回退早期概览，绝不中断 Stage 4。
    if induce_memory:
        story_text = (
            render_story_markdown(story_draft, episode_no=context.episode_no)
            if story_draft is not None
            else ""
        )
        induced = await synthesize_episode_memory_from_script(
            client,
            model=str(story_model or model),
            context=context,
            beats=merged_beats,
            vision=vision,
            episode_id=episode_id,
            series_title=series_title,
            overview=overview,
            story_text=story_text,
        )
        for key in (
            "hook_title",
            "episode_digest",
            "character_updates",
            "new_plot_threads",
            "resolved_thread_ids",
        ):
            if induced.get(key) is not None:
                payload[key] = induced[key]

    normalized = normalize_script_payload(
        payload,
        episode_id=episode_id,
        episode_no=context.episode_no,
        valid_panel_ids=valid_panel_ids,
        canonicalizer=final_canonicalizer,
    )
    try:
        script = NarrationScript.model_validate(normalized)
    except Exception as exc:  # pydantic ValidationError
        raise ScriptWriterError(f"模型返回的剧本不合法：{exc}") from exc
    if not script.beats:
        raise ScriptWriterError("模型没有产出任何可用的解说句（beats 为空）")
    _apply_focus_hints(script, merged_beats, valid_panel_ids)
    # 话号与话次 ID 由流水线决定，模型给出的值一律以流水线为准。
    script.episode_id = episode_id
    script.episode_digest.episode_no = context.episode_no
    # Patch v4.48：确定性补录「本话新角色」——
    # 4A 的概览在 4B 写剧本**之前**执行，4B 才冒出来的新说话人永远进不了
    # character_updates，于是第 2 话起新角色漏进 story_bible.json 与按话快照。
    # 这里按剧本实况兜底补录，保证与 run_stage4 里 memory.apply_episode_result()
    # 收到的是同一份 character_updates。
    missing_characters = collect_missing_characters_from_script(
        script.beats,
        characters_present=script.episode_digest.characters_present,
        existing_characters=load_existing_character_profiles(series_dir),
        character_updates=script.character_updates,
        canonicalizer=final_canonicalizer,
        episode_no=context.episode_no,
        # Patch v4.49：把本话识图产物带进来，新角色自动带上外貌特征。
        vision=vision,
    )
    if missing_characters:
        script.character_updates = [*script.character_updates, *missing_characters]
    # Patch v4.56：零 LLM 定稿记忆收口——对齐 characters_present、清泛称别名、
    # 回填未知性别、补全空外貌，并幂等兜底漏记角色（induce_memory=False 时
    # 仍执行确定性收口，保证离线链路与老测试的记忆质量不降级）。
    script = reconcile_episode_memory_with_script(
        script,
        canonicalizer=final_canonicalizer,
        existing_characters=load_existing_character_profiles(series_dir),
        vision=vision,
    )
    # Patch v4.79：人工在逐格检视器里标注的「本格旁白」注入。
    # 纯字卡按 v3.2 契约不进画面池，模型不会为它写句子；人工明确要讲的那几格
    # 由这里确定性补一条 beat（写了文字就原样用，只标记就让小模型补一句），
    # 于是这一格既被讲、也作为画面出镜。
    existing_profiles = load_existing_character_profiles(series_dir)
    pre_injection_beats = list(script.beats)
    narration_rows = await _inject_panel_narrations(
        script,
        client=client,
        model=model,
        context=context,
        vision=vision,
        storyboard=resolved_storyboard,
        series_dir=series_dir,
        series_title=series_title,
    )
    # Patch v4.78 / v4.84：人称点名收口——旁白 / 标题 / 简介 / 总结里的裸代词，
    # 能唯一确定是谁就换成角色名，确定不了原样保留并写进 pronoun_report.json。
    # 放在注入之后统一收口：重编号后的 beat_id 与最终正文一次算准；人工本格
    # 旁白原文豁免（不改写、不产生告警），AI 补写 / 替换的正文走同一套规则。
    manual_narration_beats = _panel_narration_beats(
        script, narration_rows, pre_injection_beats, source="manual"
    )
    pronoun_issues = _sanitize_pronouns_protecting_manual(
        script,
        manual_narration_beats,
        vision=vision,
        profiles=existing_profiles,
    )
    # Patch v4.84：新插入的旁白 beat 不能停在默认动效 / 零上下文停顿上——
    # 按当前话次的分镜尺寸、启用幕与风格预设复算，只回写新插入的 beat。
    if any(row.get("mode") == "insert" for row in narration_rows):
        narration_panel_metas: list[PanelMeta] = []
        if series_dir is not None:
            try:
                narration_panel_metas = load_episode_panel_metas(
                    episode_dir_for(series_dir, context.episode_no)
                )
            except Exception as exc:  # noqa: BLE001 - 尺寸读不到按普通竖格兜底
                print(f"[w2v] 本格旁白动效读取分镜尺寸失败：{exc}", file=sys.stderr)
        _refresh_inserted_narration_style(
            script,
            pre_injection_beats,
            panel_metas=narration_panel_metas,
            scenes=active_scenes if scene_mode else None,
            style_profile=style_profile,
            pacing_enabled=len(script.beats) >= 6
            or (scene_mode and len(active_scenes) >= 2),
        )
    # Patch v4.50：Stage 4 产出的剧本一律不预填 tts_text。
    # 送音文本（语气词标签 / 句中停顿 / [sfx:key] / 脱敏词改写）只由
    # Stage 4B「AI 一键校正」或审核台人工编辑写入；这里强收口，
    # 即使模型违规顺手吐了 tts_text，落盘的剧本也 100% 干净。
    for beat in script.beats:
        beat.tts_text = None
    # Patch v4.84：最终告警清单统一写一次（含 AI 注入新增）；无告警时清掉
    # 上一版遗留的 pronoun_report.json，避免过期待办清单残留误导人工。
    _sync_pronoun_report(series_dir, context.episode_no, pronoun_issues)
    return script


def _load_story_draft(story_draft_path: Path | None) -> EpisodeStoryDraft | None:
    """读取上一轮落盘的故事稿（用于人工稿回填分镜区间）。"""
    if story_draft_path is None:
        return None
    path = Path(story_draft_path)
    if not path.is_file():
        return None
    try:
        return load_model(EpisodeStoryDraft, path)
    except Exception:  # noqa: BLE001 - 历史产物格式异常时按「没有旧稿」处理
        return None


def _resolve_human_markdown(
    story_markdown_path: Path | None,
    previous_draft: EpisodeStoryDraft | None,
    *,
    episode_no: int,
    explicit: str | None = None,
) -> str | None:
    """判断是否有人工改稿，返回人工稿正文（没有则返回 ``None``）。

    判定规则：磁盘上的 ``story_draft.md`` 与「上一轮自动稿渲染结果」不一致，
    就认为被人工改过；没有历史 JSON 时，磁盘上存在的稿子一律当人工稿。
    """
    if explicit is not None and explicit.strip():
        return explicit
    if story_markdown_path is None:
        return None
    path = Path(story_markdown_path)
    if not path.is_file():
        return None
    try:
        on_disk = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not on_disk.strip():
        return None
    if previous_draft is None:
        return on_disk
    auto_markdown = render_story_markdown(previous_draft, episode_no=episode_no)
    if on_disk.strip() != auto_markdown.strip():
        return on_disk
    return None


def extract_vision_keywords(vision: VisionWindowOutput | None) -> list[str]:
    """从视觉结果里抽取召回关键词（角色名 + 对白里的角色名）。"""
    keywords: list[str] = []
    if vision is None:
        return keywords
    for panel in vision.panels:
        for dialogue in panel.dialogues:
            speaker = (dialogue.speaker_guess or "").strip()
            if speaker and speaker not in {"未知角色", "旁白"} and speaker not in keywords:
                keywords.append(speaker)
    return keywords


async def _archive_arc(
    manager: StoryBibleManager,
    script: NarrationScript,
    *,
    compressor: ArcCompressor | None,
) -> ArcSummary | None:
    """每满 N 话归档一条篇章摘要（压缩器可用时走百炼 ``qwen-plus``）。"""
    episode_no = script.episode_digest.episode_no
    if compressor is None:
        return None
    raw = manager.build_arc_raw_text(episode_no, extra_digest=script.episode_digest)
    if raw is None:
        return None
    interval = manager.arc_summary_interval
    start = episode_no - interval + 1
    summary = await compressor(raw)
    return ArcSummary(
        arc_name=f"第{start}-{episode_no}话篇章",
        ep_range=(start, episode_no),
        summary=summary,
    )


async def build_arc_for_confirmed_script(
    manager: StoryBibleManager,
    script: NarrationScript,
    *,
    arc_compressor: ArcCompressor | None,
) -> ArcSummary | None:
    """Patch v4.57：人工确认入库时刻补跑满 N 话篇章压缩。

    Web 门禁模式下 S4 出稿时跳过了 ``_archive_arc``，确认入库接口调用本函数
    在写入 ``story_bible.json`` 前把本批次篇章摘要一并产出；压缩器缺失或
    未到归档间隔时返回 ``None``，与自动路径行为完全一致。
    """
    return await _archive_arc(manager, script, compressor=arc_compressor)


async def write_story_draft_document(
    series_dir: str | Path,
    episode_no: int,
    client: LLMClient,
    *,
    model: str,
    vision: VisionWindowOutput | None = None,
    manager: StoryBibleManager | None = None,
    episode_id: str = "",
    series_title: str = "",
    template: str | None = None,
    temperature: float = 0.7,
    force: bool = False,
) -> tuple[EpisodeStoryDraft, Path, Path]:
    """只跑 Stage 4A：生成故事初稿并落盘，返回 ``(故事稿, json 路径, md 路径)``。

    供 ``w2v story-draft`` 使用：产出 ``04_script/story_draft.json`` 与
    人工可编辑的 ``04_script/story_draft.md``，然后停下等待人工审阅。
    已有初稿时默认拒绝覆写（``force=True`` 才覆盖）。
    """
    series_root = Path(series_dir)
    memory = manager or StoryBibleManager(series_root, series_title=series_title)
    if vision is None:
        vision_path = (
            series_root / "episodes" / f"ep_{episode_no:03d}" / "03_vision" / "vision.json"
        )
        if vision_path.is_file():
            vision = load_model(VisionWindowOutput, vision_path)
    panels = [
        panel
        for panel in (vision.panels if vision else [])
        if not panel.is_transition_blank and panel.non_story_type == "none"
    ]
    target_dir = script_dir_for(series_root, episode_no)
    json_path = target_dir / STORY_DRAFT_FILENAME
    markdown_path = target_dir / STORY_DRAFT_MD_FILENAME
    if markdown_path.is_file() and not force:
        raise ScriptWriterError(
            f"故事初稿已存在：{markdown_path}（如需重新生成请加 --force）"
        )
    context = memory.build_stage4_context(
        episode_no, vision_keywords=extract_vision_keywords(vision)
    )
    # Patch v4.16：角色名归一器（作品配置 + StoryBible 角色表）。
    canonicalizer = build_episode_canonicalizer(series_root, context.characters)
    draft = await _write_story_draft(
        client,
        model=model,
        context=context,
        panels=panels,
        episode_id=episode_id or f"ep_{episode_no:03d}",
        series_title=series_title,
        template=template,
        temperature=temperature,
        character_lock=canonicalizer_lock(canonicalizer),
    )
    # Patch v4.16：故事稿落盘前统一角色名写法。
    draft = _canonicalize_story_draft_with_text(draft, canonicalizer, series_root, context)
    target_dir.mkdir(parents=True, exist_ok=True)
    save_model(draft, json_path)
    markdown_path.write_text(
        render_story_markdown(draft, episode_no=episode_no), encoding="utf-8"
    )
    return draft, json_path, markdown_path


def _merge_visual_recap_into_human_storyboard(
    final_storyboard: EpisodeStoryboard,
    storyboard_path: str | Path,
) -> EpisodeStoryboard | None:
    """把本次视觉复核新得到的 ``visual_recap`` 回填进人工编排（Patch v4.29）。

    人工编排（``source == "human"``）此前一律不落盘，导致用户重排编排后
    重跑 S4，整幕复核算出来的画面摘要永远存不下来，下一轮 4A 又拿不到
    画面复核信息。

    这里**只补空**：以磁盘上的编排为基底，只在「该幕磁盘上 ``visual_recap``
    为空、且本次复核确实给出了摘要」时写入。其余字段（``source``、``scenes``
    结构、``panel_ids``、``enabled``、``user_note``、``locked_quotes``、
    BGM 配置）原样不动——人工编排的显式意图绝不覆盖。

    没有可回填内容时返回 ``None``，调用方无需落盘。
    """
    from stages import s3b_scenes

    disk = s3b_scenes.load_storyboard(storyboard_path)
    if disk is None:
        return None
    recap_by_scene = {
        scene.scene_id: (scene.visual_recap or "").strip()
        for scene in final_storyboard.scenes
    }
    new_scenes: list[StoryboardScene] = []
    changed = False
    for scene in disk.scenes:
        recap = recap_by_scene.get(scene.scene_id, "")
        if recap and not (scene.visual_recap or "").strip():
            new_scenes.append(scene.model_copy(update={"visual_recap": recap}))
            changed = True
        else:
            new_scenes.append(scene)
    if not changed:
        return None
    return disk.model_copy(update={"scenes": new_scenes})


async def run_stage4(
    series_dir: str | Path,
    episode_no: int,
    client: LLMClient,
    *,
    model: str,
    episode_id: str = "",
    series_title: str = "",
    vision: VisionWindowOutput | None = None,
    manager: StoryBibleManager | None = None,
    overview_template: str | None = None,
    beats_template: str | None = None,
    story_draft_template: str | None = None,
    arc_compressor: ArcCompressor | None = None,
    story_model: str = "",
    story_markdown_path: str | Path | None = None,
    story_source_markdown: str | None = None,
    require_story_source: bool = False,
    force_story_markdown: bool = False,
    storyboard: EpisodeStoryboard | None = None,
    storyboard_path: str | Path | None = None,
    vision_client: LLMClient | None = None,
    vision_model: str = "",
    panels_dir: str | Path | None = None,
    reset_storyboard: bool = False,
    #: Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发上限（None = 用配置默认值）。
    chapter_concurrency: int | None = None,
    #: Patch v4.56：4B 定稿后是否启用 LLM 后置记忆归纳（失败无感回退）。
    induce_memory: bool = True,
    #: Patch v4.57：True（默认）= 出稿即把记忆写入 story_bible 与快照（CLI/旧行为不变）；
    #: False = 只落 ``memory_draft.json`` 待人工确认，绝不碰全局记忆体。
    commit_memory: bool = True,
) -> tuple[NarrationScript, Path]:
    """执行 Stage 4：出稿 → 落盘 → 更新记忆与快照，返回 ``(剧本, script.json 路径)``。

    产物：``04_script/script.json``、``04_script/script_readable.md``、
    ``04_script/story_draft.json``（Stage 4A 的故事稿）与
    ``04_script/story_draft.md``（人工可编辑的故事初稿）。

    Patch v4.0 Patch 19：传入 ``storyboard_path`` 时启用 Scene-Grounded 逐幕撰稿，
    并把镜头组编排落盘到 ``04_script/storyboard.json``（人工编排不会被覆写）。
    """
    series_root = Path(series_dir)
    resolved_episode_id = episode_id or f"ep_{episode_no:03d}"
    memory = manager or StoryBibleManager(series_root, series_title=series_title)

    if vision is None:
        vision_path = (
            series_root / "episodes" / f"ep_{episode_no:03d}" / "03_vision" / "vision.json"
        )
        if vision_path.is_file():
            vision = load_model(VisionWindowOutput, vision_path)

    base, source = memory.resolve_base_bible(episode_no)
    context = memory.build_stage4_context(
        episode_no, vision_keywords=extract_vision_keywords(vision)
    )
    target_dir = script_dir_for(series_root, episode_no)
    target_dir.mkdir(parents=True, exist_ok=True)
    markdown_path = (
        Path(story_markdown_path)
        if story_markdown_path is not None
        else target_dir / STORY_DRAFT_MD_FILENAME
    )
    # Patch v4.0 Patch 19：镜头组编排（缺失时自动聚类并落盘；人工编排原样保留）。
    # Patch v4.19：改走语义切幕（LLM 通看整话摘要定幕边界，失败无感回退规则切幕）。
    resolved_storyboard = storyboard
    if storyboard_path is not None:
        from stages import s3b_scenes

        board_path = Path(storyboard_path)
        if resolved_storyboard is None and vision is not None:
            resolved_storyboard = await s3b_scenes.resolve_or_build_storyboard(
                client,
                episode_id=resolved_episode_id,
                vision=vision,
                storyboard_path=board_path,
                model=story_model or model,
                reset=reset_storyboard,
            )
    storyboard_sink: list[EpisodeStoryboard] = []
    # Patch v4.44：作品级风格预设（默认 drama_suspense 基线 → 与 4.43 等价）。
    style_profile = resolve_series_style_profile(
        _load_series_config_safe(series_root)
    )
    # Patch v4.16：构建角色名归一器（作品配置 + StoryBible 角色表）。
    episode_canonicalizer = build_episode_canonicalizer(
        series_root, context.characters
    )
    script = await write_episode_script(
        client,
        model=model,
        context=context,
        episode_id=resolved_episode_id,
        vision=vision,
        series_title=series_title,
        overview_template=overview_template,
        beats_template=beats_template,
        story_draft_template=story_draft_template,
        story_draft_path=target_dir / STORY_DRAFT_FILENAME,
        story_model=story_model,
        story_markdown_path=markdown_path,
        story_source_markdown=story_source_markdown,
        require_story_source=require_story_source,
        force_story_markdown=force_story_markdown,
        storyboard=resolved_storyboard,
        storyboard_path=storyboard_path,
        vision_client=vision_client,
        vision_model=vision_model,
        panels_dir=panels_dir,
        reset_storyboard=reset_storyboard,
        storyboard_sink=storyboard_sink,
        canonicalizer=episode_canonicalizer,
        series_dir=series_root,
        style_profile=style_profile,
        # Patch v4.51 收尾：章节并发上限由配置下发（None 时用默认 4）。
        chapter_concurrency=chapter_concurrency,
        induce_memory=induce_memory,
    )
    # Patch v4.0 Patch 20.1：auto 版镜头组**总是**回写（把整幕视觉复核得到的
    # visual_recap 落盘，下次打开镜头编排 Tab 直接能看到摘要）；
    # 人工编排（source == "human"）此前一律不覆写用户的 user_note / locked_quotes。
    final_storyboard = storyboard_sink[-1] if storyboard_sink else resolved_storyboard
    if storyboard_path is not None and final_storyboard is not None:
        from stages import s3b_scenes

        if final_storyboard.source != "human":
            s3b_scenes.save_storyboard(final_storyboard, Path(storyboard_path))
        else:
            # Patch v4.29：人工编排也回写**新填的** visual_recap，
            # 但只补「磁盘上原本为空」的幕，用户的编排结构与备注一律不动。
            merged = _merge_visual_recap_into_human_storyboard(
                final_storyboard, Path(storyboard_path)
            )
            if merged is not None:
                s3b_scenes.save_storyboard(merged, Path(storyboard_path))

    script_path = target_dir / SCRIPT_FILENAME
    save_model(script, script_path)
    (target_dir / READABLE_FILENAME).write_text(
        render_readable_script(script, base_source=source), encoding="utf-8"
    )
    # Patch v4.56：单话记忆确定性体检随 script.json 一起落盘（零 LLM），
    # 供审核台与 GET memory-audit 接口读取；体检只报告不阻断出稿。
    audit_report = audit_episode_memory(script, base_bible=base, vision=vision)
    save_model(audit_report, target_dir / MEMORY_AUDIT_FILENAME)

    if commit_memory:
        # 默认路径（CLI 与既有离线测试）：出稿即入库，行为与 v4.56 完全一致。
        arc = await _archive_arc(memory, script, compressor=arc_compressor)
        memory.apply_episode_result(script, base=base, arc_summary=arc)
        draft = build_draft_from_script(
            script,
            status="confirmed",
            base_source=source,
            confirmed_by="auto",
            confirmed_at=utc_now(),
        )
        save_memory_draft(series_root, draft)
    else:
        # Patch v4.57：Web 端开启记忆确认门禁时，只暂存待确认草稿，
        # 绝不碰 story_bible.json 与 bible_snapshots/ep_K.json；
        # S5 配音 / S6 / S7 不依赖记忆体，仍可继续执行。
        draft = build_draft_from_script(
            script,
            status="pending",
            base_source=source,
        )
        save_memory_draft(series_root, draft)
        print(
            "[Stage 4] 本话记忆已暂存为待确认草稿，请在审核台确认入库后再推进下一话",
            file=sys.stderr,
        )
    return script, script_path


def build_arc_compressor(
    client: LLMClient,
    *,
    model: str,
    max_chars: int = 600,
) -> ArcCompressor:
    """构造走百炼 ``qwen-plus`` 的篇章摘要压缩器。"""

    async def compress(raw: str) -> str:
        prompt = (
            "下面是某部漫画连续若干话的剧情详摘，请压缩成一段不超过 "
            f"{max_chars} 字的阶段性剧情摘要，保留关键转折与人物变化，不要评价、不要抒情。\n\n{raw}"
        )
        response = await run_with_model_fallback(
            model,
            lambda chosen: client.chat(
                [ChatMessage(role="user", content=prompt)],
                model=chosen,
                temperature=0.3,
                **_NO_THINKING_KWARGS,
            ),
            label="篇章记忆压缩",
        )
        text = response.content.strip()
        if len(text) > max_chars:
            text = text[: max(1, max_chars - 1)] + "…"
        return text

    return compress
