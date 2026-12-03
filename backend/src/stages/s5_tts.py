"""Stage 5：TTS 语音合成（规范 M4-T2）。

职责边界：把 Stage 4 的 ``NarrationScript`` 变成 ``05_audio/`` 下的音频片段与清单。

铁律（与 :mod:`core.schemas` 的锁定契约一致）：

* **字幕与读音双文本分离**。屏幕字幕用的是 ``narration_text``，送进 TTS 的是
  ``spoken_text``（``tts_text`` + 多音字替换）。本模块**只**改写送音文本，
  ``narration_text`` 一个字都不动，也不会写回 ``04_script/script.json``。
* **情绪指令原样透传**。``emotion_instruction`` 直接作为 ``instruction`` 传给合成器，
  不改写、不追加情绪词（模型自己写的情绪指令比模板更贴题）。

静音裁剪：用系统 ``ffmpeg`` 的 ``silenceremove`` 滤镜裁掉首尾静音，
内部停顿**必须保留**（解说稿句间的留白是节奏的一部分）。
实测（ffmpeg 9.0.1）：``silenceremove`` 的 ``stop_periods=1`` 会把音频截断成
「最后一段非静音」，中间的停顿全部丢失；因此本模块采用 ``areverse`` 链式方案：
正向裁头、反向裁尾、再反回来。裁剪失败**不会**让整话失败——保留原音频并记录问题。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import tempfile
import wave
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from core.character_unify import are_homophone_name_variants
from core.config import SeriesTTSConfig, VoiceSpec, resolve_voice_for_tts_model
from core.normalize import resolve_dialogue_speaker_inheritance, to_simplified_chinese
from core.schemas import (
    MINIMAX_SOUND_EFFECTS,
    MINIMAX_STABLE_EMOTIONS,
    AudioClipMeta,
    CharacterProfile,
    InlineSfxOffset,
    NarrationScript,
    ScriptBeat,
    StoryBibleV2,
    load_model,
)
from providers.tts_base import TTSResult
from providers.tts_minimax import DEFAULT_VOICE
from utils.tts_tags import (
    INLINE_SFX_TAG_PATTERN,
    MINIMAX_INTERJECTION_TAGS,
    MINIMAX_PAUSE_TAG_PATTERN,
    MINIMAX_TAG_SPLIT_PATTERN,
    normalize_minimax_pause_tags,
    strip_minimax_tts_tags,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AUDIO_DIR_NAME",
    "AUDIO_MANIFEST_FILENAME",
    "AUDIO_ISSUES_FILENAME",
    "BeatVoiceAssignment",
    "MAX_SPEED",
    "MIN_SPEED",
    "LOUDNESS_RESAMPLE_FILTER",
    "LOUDNESS_TRIM_FILTER",
    "LOUDNORM_FILTER",
    "SILENCE_TRIM_FILTER",
    "TTSStageError",
    "align_inline_sfx_offsets",
    "apply_pronunciation",
    "audio_dir_for",
    "audition_single_beat",
    "build_spoken_text",
    "clean_stale_audio",
    "load_audio_manifest",
    "load_bible_characters",
    "normalize_speed",
    "resolve_beat_voice",
    "resolve_beat_voice_assignment",
    "resolve_beat_voice_spec",
    "resynthesize_single_beat",
    "run_stage5",
    "synthesize_episode",
]

#: ``05_audio`` 目录名（与 :data:`core.manifest.STAGE_DIR_NAMES` 保持一致）。
AUDIO_DIR_NAME = "05_audio"

#: 音频清单文件名（JSON 数组，元素为 :class:`AudioClipMeta`）。
AUDIO_MANIFEST_FILENAME = "audio_manifest.json"

#: 降级问题记录（裁剪失败等），单独成文件便于 CLI/Web 展示，不污染音频清单契约。
AUDIO_ISSUES_FILENAME = "audio_issues.json"

#: Patch v4.16：Stage 5 音频增量检测与缓存复用。
#: 缓存放在 ``05_audio/_cache/``（**不用** beat_*.wav 命名，避免与清单里的音频文件混淆），
#: 索引文件 ``05_audio/_cache/index.json`` 记录「指纹 → 缓存文件 + 时长」。
AUDIO_CACHE_DIRNAME = "_cache"
AUDIO_CACHE_INDEX_FILENAME = "index.json"
#: 缓存指纹的版本号：合成链路（裁剪 / 响度 / 采样率 / 音色解析）一旦变化就换版本，
#: 旧缓存自然失效，不会被误当成「同一段音频」。
AUDIO_CACHE_PIPELINE_VERSION = "v4.18-trim-lufs16"

#: ``pause_after_ms`` 缺省值（与 :class:`core.schemas.ScriptBeat` 的默认值一致）。
DEFAULT_PAUSE_AFTER_MS = 250

#: 静音裁剪滤镜。
#:
#: 为什么用 ``areverse`` 链而不是一次 ``silenceremove`` 同时写 ``start_*``/``stop_*``：
#: ffmpeg 的 ``silenceremove`` 在 ``stop_periods=1`` 时的实际行为是「只保留最后一段
#: 非静音」，句中停顿会被整段丢弃——实测 1.9s 的「静音+音A+静音+音B+静音」被裁成
#: 0.557s 的「音B+尾静音」。因此头尾各用一次 ``start_periods=1``（第二次作用在
#: 反向流上），只动两端，内部停顿原样保留。
#:
#: 头端 ``start_silence=0``：完全不保留前导静音，裁完的第一个采样就是人声，
#: 时间轴对齐更准；阈值 ``-50dB`` 极低，不会切掉可听发音。
#: 尾端 ``start_silence=0.05``：反向流里保留 50ms 缓冲，避免句末被硬切出现爆音。
SILENCE_TRIM_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0:detection=peak,"
    "areverse,"
    "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05:detection=peak,"
    "areverse"
)

#: 单句响度归一滤镜（Patch v3.4 Patch 17）。
#:
#: 目标响度 ``-16 LUFS``（播客 / 有声书常用值）、峰值上限 ``-1.5 dBTP``、
#: 响度范围 ``LRA=7``。放在同一条滤镜链末尾，**逐句**归一——
#: 逐句归一比整话归一更稳：整话归一会被最响的一句拉低，正常句反而变轻。
LOUDNORM_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=7"

#: ``loudnorm`` 会把输出采样率强制拉高到 192kHz（体积膨胀约 6 倍），
#: 因此归一后立刻重采样回 24kHz（与既有百炼链路保持一致：不改变下游对
#: 时长 / 采样率的既有假设，也避免 192kHz 的体积膨胀）。
LOUDNESS_RESAMPLE_FILTER = "aresample=24000"

#: 归一之后的二次首尾裁剪（Patch v3.4 Patch 17）。
#:
#: ``loudnorm`` 的升采样滤波会在音频开头/结尾留下约 ``-43dB`` 的极低电平振铃，
#: 破坏「裁完的第一个采样就是人声」这个不变式（实测首采样从 9830 掉到 218）。
#: 归一后再裁一次即可清掉振铃：阈值取 ``-35dB``（约 1.8% 幅度，远低于人声
#: 起音电平），正常人声的首尾样本都在 ``-30dB`` 以上，不会被误裁。
#:
#: Patch v4.10：**尾端**（作用在反向流上的那一段）放宽到 ``-40dB`` +
#: ``start_silence=0.08``——四声 / 轻声收尾的音节尾部会自然衰减到 ``-35dB``
#: 以下，旧阈值容易被过早切断，出现「最后一个字被削掉」的听感；``-40dB``
#: 仍高于 loudnorm 振铃的 ``-43~-47dB``，振铃照样清得掉。头端保持
#: ``-35dB:start_silence=0`` 不变（起音必须贴紧时间轴，不留前导静音）。
LOUDNESS_TRIM_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-35dB:start_silence=0:detection=peak,"
    "areverse,"
    "silenceremove=start_periods=1:start_threshold=-40dB:start_silence=0.08:detection=peak,"
    "areverse"
)

#: ffmpeg 子进程超时（秒）。
FFMPEG_TIMEOUT_S = 120.0

#: 语速倍率的安全区间（Patch v3.2 Patch 13 B3）。
#:
#: ``atempo`` 滤镜在 0.5 ~ 100 之间都不失真，但 0.6 以下听感已明显拖沓、
#: 1.8 以上会明显失真，因此配置层与运行层都锁在这个区间。
MIN_SPEED = 0.6
MAX_SPEED = 1.8

#: 旧槽位 → 性别（Patch v3.2 Patch 13 B2 的兜底推断）。
_SLOT_GENDER: dict[str, str] = {
    "male": "male",
    "male_lead": "male",
    "male_antagonist": "male",
    # Patch v4.27：Stage 4 也会写这两个槽位，缺一项就会按「未知性别」兜底。
    "male_mature": "male",
    # Patch v4.45：未登记角色的性别化通用声线槽位。
    "male_supporting": "male",
    "female": "female",
    "female_supporting": "female",
    "female_lead": "female",
    "female_mature": "female",
    "female_antagonist": "female",
}

#: 旁白角色名（大小写无关）。
# Patch v4.47e：纳入「讲解者」，与 s4b_calibrator 的旁白口径对齐。
_NARRATOR_ROLES = frozenset({"narrator", "旁白", "解说", "讲解者"})


def normalize_speed(speed: float | int | None) -> float:
    """把语速倍率收敛到 ``[MIN_SPEED, MAX_SPEED]``；空值按原速 1.0 处理。"""
    if speed is None:
        return 1.0
    try:
        value = float(speed)
    except (TypeError, ValueError):
        return 1.0
    if value <= 0:
        return 1.0
    return max(MIN_SPEED, min(MAX_SPEED, value))


class TTSStageError(RuntimeError):
    """Stage 5 执行失败（剧本缺失、全部合成失败、清单非法等）。"""


# ----------------------------------------------------------------------
# 文本：双文本分离的唯一入口
# ----------------------------------------------------------------------
#: Patch v4.47：MiniMax 拼音声调词典的识别。
#:
#: 发音词典的 value 有两种写法：
#:
#: * **汉字替换**（老写法，Patch v3.x 起就有）——``{"银行": "银杭"}``，
#:   直接把送音文本里的汉字换成另一个汉字/拼音；
#: * **拼音声调**（Patch v4.47 新增）——``{"银行": "(yin2)(hang2)"}`` 或
#:   ``{"银行": "yin2 hang2"}``，交给 MiniMax 原生 ``pronunciation_dict.tone``
#:   处理，**汉字本体必须保留**（换掉汉字会让画面字幕与配音对不上）。
#:
#: 识别规则：去掉所有括号与空白后，必须整串都是「拉丁字母 + 声调数字(1-5)」
#: 的音节。于是 ``yín háng``（无声调数字）仍走汉字替换老路径，行为 100% 不变。
_PINYIN_TONE_TOKEN_RE = re.compile(r"[a-z]{1,6}[1-5]", re.IGNORECASE)


def normalize_pinyin_tone_value(value: str | None) -> str | None:
    """把 MiniMax 拼音声调写法归一化成 ``(yin2)(hang2)``。

    不是拼音声调格式（普通汉字替换、老式 ``yín háng`` 拼音替换）一律返回
    ``None``，调用方据此走原来的字符替换路径——**老行为一字不改**。
    """
    text = (value or "").strip()
    if not text:
        return None
    compact = re.sub(r"[()\s]+", "", text)
    if not compact:
        return None
    tokens = _PINYIN_TONE_TOKEN_RE.findall(compact)
    if not tokens or "".join(tokens).lower() != compact.lower():
        return None
    return "".join(f"({token.lower()})" for token in tokens)


def split_pronunciation_overrides(
    overrides: Mapping[str, str] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """把发音词典拆成「汉字替换」与「拼音声调」两堆。

    返回 ``(plain, tones)``：

    * ``plain``——老式替换词条，值原样保留；
    * ``tones``——拼音声调词条，值已归一化成 ``(yin2)(hang2)``。

    Patch v4.47：拼音声调词条**不进字符替换**（汉字必须留在文本里），
    只作为 MiniMax ``pronunciation_dict.tone`` 下发。
    """
    plain: dict[str, str] = {}
    tones: dict[str, str] = {}
    for key, value in (overrides or {}).items():
        if not key:
            continue
        tone = normalize_pinyin_tone_value(value)
        if tone is not None:
            tones[key] = tone
        else:
            plain[key] = value
    return plain, tones


def collect_pronunciation_tones(
    spoken: str, overrides: Mapping[str, str] | None
) -> tuple[str, ...]:
    """挑出**本句正文里真的出现**的拼音声调词条。

    Patch v4.47：MiniMax 的 ``pronunciation_dict.tone`` 收的是
    ``"汉字/(拼音声调)"`` 形式的词条。这里只下发本句**可发音正文**里
    真正命中的词条——把整本词典一股脑塞过去既浪费配额，又可能让
    模型对根本没出现的字做发音矫正。

    词条格式：``银行/(yin2)(hang2)``。
    """
    if not spoken or not overrides:
        return ()
    _plain, tones = split_pronunciation_overrides(overrides)
    if not tones:
        return ()
    body = strip_minimax_tts_tags(spoken)
    hits: list[str] = []
    for key in sorted(tones, key=len, reverse=True):
        if not key or key not in body:
            continue
        hits.append(f"{key}/{tones[key]}")
    return tuple(hits)


def _normalize_beat_emotion(value: Any) -> str | None:
    """把 beat 上的离散情绪收敛到 MiniMax 白名单内（非法值丢弃）。"""
    if not isinstance(value, str):
        return None
    emotion = value.strip().lower()
    if emotion not in MINIMAX_STABLE_EMOTIONS:
        return None
    return emotion


def _normalize_beat_sound_effect(value: Any) -> str | None:
    """把 beat 上的声场特效收敛到 MiniMax 白名单内（非法值丢弃）。"""
    if not isinstance(value, str):
        return None
    effect = value.strip().lower()
    if effect not in MINIMAX_SOUND_EFFECTS:
        return None
    return effect


def _normalize_beat_intensity(value: Any) -> int | None:
    """把力度收敛到 ``[-100, 100]``；0 视为「不干预」。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        intensity = int(value)
    except (TypeError, ValueError):
        return None
    if intensity == 0:
        return None
    return max(-100, min(100, intensity))


def _normalize_beat_pitch(value: Any) -> int | None:
    """把音高收敛到 ``[-12, 12]``；0 视为「不干预」。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        pitch = int(value)
    except (TypeError, ValueError):
        return None
    if pitch == 0:
        return None
    return max(-12, min(12, pitch))


#: Patch v4.47：可以安全透传给 provider 的表现力参数。
ACOUSTIC_SYNTH_KWARGS = (
    "emotion",
    "sound_effect",
    "intensity",
    "pitch",
    "pronunciation_tones",
)


def _explicit_synthesize_params(client: Any) -> set[str]:
    """``client.synthesize`` 签名里**显式声明**的关键字参数名集合。

    Patch v4.55：刻意**不看** ``**kwargs``（VAR_KEYWORD）——百炼 Qwen、Edge
    与测试用的 FakeClient 的 ``synthesize`` 都带 ``**kwargs``，把新关键字塞进去
    不会报错，但 provider 根本不认，等于静默失效。认不认某个参数，只能看
    签名里有没有显式写出来。
    """
    try:
        signature = inspect.signature(client.synthesize)
    except (TypeError, ValueError):  # pragma: no cover - 兜底：签名读不到就不传
        return set()
    return {
        name
        for name, param in signature.parameters.items()
        if param.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


def acoustic_synth_kwargs(client: Any, plan: "_BeatSynthPlan") -> dict[str, Any]:
    """按 provider 的 ``synthesize`` 签名挑出可以安全透传的表现力参数。

    Patch v4.47：只有 MiniMax 支持 ``emotion`` / ``sound_effect`` /
    ``intensity`` / ``pitch`` / ``pronunciation_tones``；百炼 Qwen、Edge
    与测试用的 FakeClient 的签名里没有这些关键字，无条件传会直接
    ``TypeError`` 让整句失败。这里按签名过滤——**不支持就一个都不传**，
    行为与 v4.46 完全一致。

    Patch v4.55：新增 ``infer_emotion_from_instruction``（旁白为 False）。
    这个关键字**只按显式签名判定**，不走 ``**kwargs``——FakeTTS / Qwen /
    Edge 的 ``**kwargs`` 收下它也不会生效，塞进去只是自欺欺人。
    """
    values: dict[str, Any] = {
        "emotion": plan.emotion,
        "sound_effect": plan.sound_effect,
        "intensity": plan.intensity,
        "pitch": plan.pitch,
        "pronunciation_tones": list(plan.pronunciation_tones),
    }
    values = {
        key: value
        for key, value in values.items()
        if value not in (None, [], (), "")
    }
    try:
        signature = inspect.signature(client.synthesize)
    except (TypeError, ValueError):  # pragma: no cover - 兜底：签名读不到就不传
        return {}
    parameters = signature.parameters
    accepts_var_kwargs = any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()
    )
    allowed = {
        name
        for name, param in parameters.items()
        if param.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    out: dict[str, Any] = {
        key: value
        for key, value in values.items()
        if accepts_var_kwargs or key in allowed
    }
    # Patch v4.55：旁白关闭「从 instruction 反推情绪」。只有 provider 显式
    # 支持这个关键字时才传，认不出的 provider 一个字节都不变。
    if not plan.infer_emotion_from_instruction and "infer_emotion_from_instruction" in allowed:
        out["infer_emotion_from_instruction"] = False
    return out


def apply_pronunciation(text: str, overrides: Mapping[str, str] | None) -> str:
    """把发音词典套到**送音文本**上。

    为什么要按 key 长度从长到短替换：短 key 往往是长 key 的前缀
    （「重」与「重霄」），先替换短的会把长的彻底破坏掉，长 key 优先才能保证
    「重霄」被完整命中。

    Patch v4.14：替换**不进入 MiniMax 标签内部**——``(clear-throat)`` 里的
    拉丁字母不是台词，多音字字典不该去动它；标签被改坏模型端会直接报错。

    本函数只返回新字符串（``str`` 不可变），绝不修改入参，也绝不触碰字幕文本。

    Patch v4.47：**拼音声调词条不在这里替换**（汉字必须留在送音文本里，
    读音交给 MiniMax 原生 ``pronunciation_dict.tone`` 处理），
    只有老式「汉字 → 汉字/拼音」词条才走字符替换。
    """
    if not text or not overrides:
        return text
    plain, _tones = split_pronunciation_overrides(overrides)
    if not plain:
        return text
    overrides = plain
    if "<#" in text or any(tag in text for tag in MINIMAX_INTERJECTION_TAGS):
        # 文本里带标签：按标签边界切段，只在标签之外替换。
        out: list[str] = []
        cursor = 0
        for match in MINIMAX_TAG_SPLIT_PATTERN.finditer(text):
            out.append(_apply_pronunciation_plain(text[cursor : match.start()], overrides))
            out.append(match.group(0))
            cursor = match.end()
        out.append(_apply_pronunciation_plain(text[cursor:], overrides))
        return "".join(out)
    return _apply_pronunciation_plain(text, overrides)


def _apply_pronunciation_plain(text: str, overrides: Mapping[str, str]) -> str:
    """对**不含 MiniMax 标签**的文本套发音词典（按 key 长度倒序替换）。"""
    result = text
    for key in sorted(overrides, key=len, reverse=True):
        value = overrides[key]
        if not key or not value or key not in result:
            continue
        result = result.replace(key, value)
    return result


#: ``tts_text`` 相对 ``narration_text`` 的长度占比下限。
#:
#: Stage 4 的 ``tts_text`` 契约是**整句送音文本**（与 ``narration_text`` 等量级，
#: 仅个别脱敏字被换成标准汉字同音词）。若它明显短于字幕原句，说明模型写的是
#: 「被替换的那一个词」（如「混蛋」）而不是整句——此时若直接拿它去合成，整句解说
#: 会退化成两三个字，画面与字幕随音频时长一起塌缩，后面直接跳过
#: （实测 wt_5081 ep_001 的 b33：字幕 35 字，音频只剩 0.35s，时间轴只有 0.96s）。
#:
#: 因此低于该占比、或只是字幕原句的子串时，一律回退字幕原句。
TTS_FRAGMENT_RATIO = 0.6


#: Patch v4.50：送音文本里的对白外层双引号（中文 / 英文 / 直角引号）。
#:
#: Stage 4 起不再预填 ``tts_text``，字幕原句可能形如 ``“别怕，有我在。”``；
#: 直接送进 TTS 会把引号也念出来（或在引号处产生怪异停顿），因此在送音阶段
#: 兜底剥除。字幕用的 ``narration_text`` 在这里**只读**，一个字都不改。
_SPOKEN_QUOTE_TRANS = str.maketrans("", "", "“”「」\"")


def build_spoken_text(beat: ScriptBeat, overrides: Mapping[str, str] | None = None) -> str:
    """构造某个 beat 的送音文本。

    ``tts_text`` 是 Stage 4 写好的**整句配音文本**，只有当它与字幕原句等量级
    （见 :data:`TTS_FRAGMENT_RATIO`）时才用它替代字幕原句；模型偶尔只写「被替换
    的那个词」（如「混蛋」），那不是整句，直接拿去合成会让整条解说只剩两三个字，
    此时回退字幕原句再套发音词典。字幕用的 ``narration_text`` 在这里**只读**。

    Patch v4.13 / v4.14：

    * 送音文本统一转简体（最后一道兜底，防止上游漏转）；
    * 停顿标签先规范化（合并相邻、钳位秒数、剥除贴首贴尾）；
    * 长度占比按**剥离标签后的可发音正文**算——标签不是台词，不能让
      ``(laughs)`` 这类标记把整句判定成「碎片」。
    """
    narration = to_simplified_chinese(beat.narration_text)
    tts_text = to_simplified_chinese((beat.tts_text or "").strip())
    spoken = narration
    if tts_text:
        tts_text = normalize_minimax_pause_tags(tts_text)
    narration_body = strip_minimax_tts_tags(narration)
    tts_body = strip_minimax_tts_tags(tts_text)
    if (
        tts_text
        and tts_text not in narration
        and len(tts_body) >= len(narration_body) * TTS_FRAGMENT_RATIO
    ):
        spoken = tts_text
    elif tts_text and tts_text != narration:
        logger.warning(
            "[s5_tts] %s：tts_text 不是整句送音文本（%d 字 vs 字幕 %d 字），已回退字幕原句",
            beat.beat_id,
            len(tts_body),
            len(narration_body),
        )
    # Patch v4.50：剥除对白外层引号（只动送音文本，字幕原句不受影响）。
    spoken = spoken.translate(_SPOKEN_QUOTE_TRANS).strip() or spoken
    return apply_pronunciation(spoken, overrides)


#: Patch v4.48：宽松停顿标签（用于剥除不合规写法，如 ``<#abc#>``）。
_LOOSE_PAUSE_TAG_RE: re.Pattern[str] = re.compile(r"<#[^<>]{0,32}#>")


def _strip_narrator_tts_tags(text: str, *, keep_pause_tags: bool = False) -> str:
    """剥掉旁白送音文本里的语气词与句中停顿标签，**保留** ``[sfx:key]``。

    Patch v4.48：旁白是客观叙述，不该念出 ``(sighs)`` 这类表演性语气词，也不该
    有 ``<#0.5#>`` 这种刻意戏剧停顿。但句中动作 / 环境音效 ``[sfx:key]`` 是
    **画面事实**，必须保留——S5 靠它切分句内音效时段。

    Patch v4.55：``keep_pause_tags=True`` 时**保留** ``<#...#>`` 停顿标签
    （仍剥除表演性语气词）。用户在审核台手工编辑送音框时，Studio 会把
    ``tts_text`` 自动写进 ``manual_locks``；锁定的旁白送音允许人工用
    ``<#0.2#>`` 拉开逗号气口，S5 必须尊重这份人工意图。未锁定时仍然全部
    剥除（AI 自动校正与老剧本旁白继续禁用停顿标签）。
    """
    if not text:
        return text
    cleaned = text
    for tag in MINIMAX_INTERJECTION_TAGS:
        cleaned = cleaned.replace(tag, "")
    if not keep_pause_tags:
        cleaned = _LOOSE_PAUSE_TAG_RE.sub("", cleaned)
    return cleaned


#: MiniMax 语气词 / 停顿标签需要 speech-2.8 系列模型才生效。
_MINIMAX_TAG_MODEL_PREFIX = "speech-2.8"


def _warn_if_tag_model_unsupported(client: Any, *, tts_model: str | None = None) -> None:
    """当前 TTS 模型不支持语气词 / 停顿标签时给出清晰提示（Patch v4.14）。

    语气词标签（``(laughs)``）与停顿标签（``<#0.5#>``）是 MiniMax Speech 2.8
    的能力；换用别的模型合成时，标签要么被当普通文本念出来、要么被模型忽略，
    用户会误以为是自己写错了标签。这里提前打一行提示，避免这种静默失败。
    """
    model = tts_model or getattr(client, "model", "") or ""
    if not isinstance(model, str) or not model:
        return
    if model.startswith(_MINIMAX_TAG_MODEL_PREFIX):
        return
    logger.warning(
        "[s5_tts] 当前 TTS 模型 %s 不支持 MiniMax 语气词 / 停顿标签"
        "（(laughs)、<#0.5#> 需要 speech-2.8-hd 或 speech-2.8-turbo），"
        "这些标签可能不会被读出来。",
        model,
    )


def audio_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    """``05_audio`` 目录路径：``series_dir/episodes/ep_{no:03d}/05_audio``。"""
    return Path(series_dir) / "episodes" / f"ep_{episode_no:03d}" / AUDIO_DIR_NAME


def safe_beat_id(beat_id: str) -> str:
    """把 ``beat_id`` 安全化为文件名片段。

    清单里仍然保留原始 ``beat_id``（契约字段），只有文件名做安全化，
    避免 ``/``、空格等字符把音频写到别的目录里去。
    """
    cleaned = re.sub(r"[^\w\-]+", "_", (beat_id or "").strip(), flags=re.UNICODE)
    cleaned = cleaned.strip("_")
    return cleaned or "beat"


# --------------------------------------------------------------------------
# Patch v4.40：句中内联音效标签（``[sfx:key]``）
# --------------------------------------------------------------------------
#: 句中内联音效两侧的默认静音间隙（毫秒）。
#:
#: 内联音效**不进入配音音频**——它是时间轴上的一个独立事件。间隙的作用是
#: 在配音里真的留出一段空白，让音效落在空白上而不是压在字上。
INLINE_SFX_DEFAULT_GAP_MS = 80

#: 句尾音效的落点提前量（毫秒）：音效落在音频结束前这么久的位置。
INLINE_SFX_TAIL_OFFSET_MS = 120

#: 拼接后统一响度目标（LUFS）与采样率。
#:
#: 子段分别合成时每段的响度都可能偏（短句尤甚），拼起来更不平；统一过一遍
#: loudnorm 才不会出现「前半句轻、后半句响」。
INLINE_SFX_TARGET_LUFS = -16.0
INLINE_SFX_SAMPLE_RATE = 24000

#: 停顿标签（用于把「紧贴音效标签的停顿」转成拼接间隙）。
_LEADING_PAUSE_RE: re.Pattern[str] = re.compile(r"^\s*<#(\d+(?:\.\d{1,2})?)#>")
_TRAILING_PAUSE_RE: re.Pattern[str] = re.compile(r"<#(\d+(?:\.\d{1,2})?)#>\s*$")

#: Patch v4.55：句中 ``[sfx:key]`` 标签**连同紧邻横向空白**一起匹配。
#:
#: 只剥标签不收空白会留下「将 牛皮信封」这种空隙，MiniMax 会把空格念成
#: 约 100ms 的停顿，中文听起来像断句。
_INLINE_SFX_WITH_GAPS_RE: re.Pattern[str] = re.compile(
    r"([ \t\u3000]*)(?:\[\s*sfx\s*:\s*[a-zA-Z0-9_\-]+\s*\][ \t\u3000]*)+"
)


def _strip_inline_sfx_for_tts(text: str) -> str:
    """把送进 TTS 引擎的文本里的 ``[sfx:key]`` 标签**连同残余空白**剥干净。

    Patch v4.55：只做 ``INLINE_SFX_TAG_PATTERN.sub("", text)`` 会留下标签两侧的
    空格（``将 [sfx:paper_rustle] 牛皮信封`` → ``将 牛皮信封``），引擎会把空格
    念成约 100ms 停顿，中文像断句。这里按两侧邻接字符决定收敛方式：

    * 标签已到首尾 → 直接删空；
    * 两侧**都是 ASCII 字母 / 数字**且匹配区原本含空白 → 保留**一个**空格
      （``Hello [sfx:ding] world`` → ``Hello world``，英文词间距不能吞）；
    * 其余（至少一侧是汉字、中文标点或标签）→ 一律删空。

    ``[sfx:key]`` 的语义信息不受影响——音效落点由 ``plan.spoken`` 计算，
    这里只负责给引擎一份干净的朗读文本。
    """
    if not text:
        return text

    def _repl(match: re.Match[str]) -> str:
        left = text[match.start() - 1] if match.start() > 0 else ""
        right = text[match.end()] if match.end() < len(text) else ""
        if not left or not right:
            return ""
        both_ascii_word = (
            left.isascii() and left.isalnum() and right.isascii() and right.isalnum()
        )
        if both_ascii_word and any(c in match.group(0) for c in " \t\u3000"):
            return " "
        return ""

    return _INLINE_SFX_WITH_GAPS_RE.sub(_repl, text).strip()


@dataclass(frozen=True)
class _InlineSfxPart:
    """送音文本按 ``[sfx:key]`` 切开后的一段。

    * ``kind="text"``：可发音文字段；
    * ``kind="sfx"``：音效标签段（``text`` 存音效键）。

    ``gap_before_ms`` / ``gap_after_ms`` 是这一段**两侧**的静音间隙
    （由紧贴的 ``<#x#>`` 停顿标签换算而来；没有显式停顿则用默认 80ms）。
    """

    kind: str
    text: str
    gap_before_ms: int = 0
    gap_after_ms: int = 0


def _split_edge_pauses(chunk: str) -> tuple[str, int, int]:
    """把一段文字里的首尾停顿标签摘出来。

    返回 ``(剩余正文, 开头停顿毫秒, 结尾停顿毫秒)``。
    """
    leading = _LEADING_PAUSE_RE.match(chunk)
    lead_ms = int(round(float(leading.group(1)) * 1000)) if leading else 0
    if leading is not None:
        chunk = chunk[leading.end() :]
    trailing = _TRAILING_PAUSE_RE.search(chunk)
    tail_ms = int(round(float(trailing.group(1)) * 1000)) if trailing else 0
    if trailing is not None:
        chunk = chunk[: trailing.start()]
    return chunk, lead_ms, tail_ms


def split_inline_sfx(text: str) -> list[_InlineSfxPart]:
    """把送音文本按 ``[sfx:key]`` 标签切成「文字段 / 音效段」交替序列。

    * 紧贴音效标签**前面**的停顿标签 → 该音效**之前**的间隙；
    * 紧贴音效标签**后面**的停顿标签 → 该音效**之后**的间隙；
    * 没有显式停顿时，间隙由调用方按 :data:`INLINE_SFX_DEFAULT_GAP_MS` 兜底。

    参数
    ----
    text:
        送音文本（可能含 ``[sfx:key]``）。

    返回
    ----
    ``list[_InlineSfxPart]``
        切分后的段落序列；文本里没有音效标签时返回空列表。
    """
    if not text or "[sfx" not in text.lower():
        return []
    parts: list[_InlineSfxPart] = []
    cursor = 0
    for match in INLINE_SFX_TAG_PATTERN.finditer(text):
        chunk = text[cursor : match.start()]
        body, lead_ms, tail_ms = _split_edge_pauses(chunk)
        if lead_ms and parts and parts[-1].kind == "sfx":
            parts[-1] = replace(parts[-1], gap_after_ms=lead_ms)
        if body.strip():
            parts.append(_InlineSfxPart(kind="text", text=body))
        parts.append(
            _InlineSfxPart(
                kind="sfx",
                text=match.group(1).strip().lower(),
                gap_before_ms=tail_ms,
            )
        )
        cursor = match.end()
    chunk = text[cursor:]
    body, lead_ms, _tail_ms = _split_edge_pauses(chunk)
    if lead_ms and parts and parts[-1].kind == "sfx":
        parts[-1] = replace(parts[-1], gap_after_ms=lead_ms)
    if body.strip():
        parts.append(_InlineSfxPart(kind="text", text=body))
    return parts


def _inline_sfx_edge_kind(parts: Sequence[_InlineSfxPart]) -> str | None:
    """判断音效标签是不是**只在句首或只在句尾**。

    返回 ``"start"``（全部标签都在正文之前）、``"end"``（全部标签都在正文之后）
    或 ``None``（标签落在句中，需要拆分合成）。
    """
    text_positions = [
        index
        for index, part in enumerate(parts)
        if part.kind == "text" and part.text.strip()
    ]
    sfx_positions = [index for index, part in enumerate(parts) if part.kind == "sfx"]
    if not text_positions or not sfx_positions:
        return None
    if max(sfx_positions) < text_positions[0]:
        return "start"
    if min(sfx_positions) > text_positions[-1]:
        return "end"
    return None


def inline_sfx_edge_offsets(
    parts: Sequence[_InlineSfxPart], duration_ms: int
) -> list[InlineSfxOffset] | None:
    """标签只在句首 / 句尾时，算出落点（**不必**拆分整句）。

    * 标签全在正文**之前** → 句首音效：落点 = 0（配音一开口就响）；
    * 标签全在正文**之后** → 句尾音效：落点 = 音频结束前
      :data:`INLINE_SFX_TAIL_OFFSET_MS` 毫秒。

    返回 ``None`` 表示标签落在句中、需要拆分合成。
    """
    kind = _inline_sfx_edge_kind(parts)
    if kind is None:
        return None
    if kind == "start":
        offset = 0
    else:
        offset = max(0, int(duration_ms) - INLINE_SFX_TAIL_OFFSET_MS)
    return [
        InlineSfxOffset(sfx_key=part.text, offset_ms=offset)
        for part in parts
        if part.kind == "sfx"
    ]


# --------------------------------------------------------------------------
# Patch v4.54：句中音效落点双层对齐（字级时间戳 + 加权字符估算）
# --------------------------------------------------------------------------
#: 可发音字符（汉字 / 字母 / 数字）——标点与空白不参与发音时长。
_PRONOUNCEABLE_RE: re.Pattern[str] = re.compile(r"[^0-9A-Za-z一-鿿]")

#: 句末标点：停顿权重最高（3.5）。
_WEIGHT_SENTENCE_END = 3.5
#: 省略号 / 破折号：权重 3.0。
_WEIGHT_DASH = 3.0
#: 句内标点：权重 2.0。
_WEIGHT_CLAUSE = 2.0
#: 汉字 / 数字：权重 1.0。
_WEIGHT_CHAR = 1.0
#: 拉丁字母：每字母 0.6。
_WEIGHT_LATIN = 0.6

#: 各类标点的权重表。
_PUNCT_WEIGHTS: dict[str, float] = {
    "。": _WEIGHT_SENTENCE_END,
    "！": _WEIGHT_SENTENCE_END,
    "？": _WEIGHT_SENTENCE_END,
    "!": _WEIGHT_SENTENCE_END,
    "?": _WEIGHT_SENTENCE_END,
    "…": _WEIGHT_DASH,
    "—": _WEIGHT_DASH,
    "，": _WEIGHT_CLAUSE,
    "、": _WEIGHT_CLAUSE,
    "；": _WEIGHT_CLAUSE,
    "：": _WEIGHT_CLAUSE,
    ",": _WEIGHT_CLAUSE,
    ";": _WEIGHT_CLAUSE,
    ":": _WEIGHT_CLAUSE,
}


def _strip_control_tags(text: str) -> str:
    """剥掉停顿标签、语气标签与音效标签，只留可发音正文。"""
    cleaned = INLINE_SFX_TAG_PATTERN.sub("", text)
    for tag in MINIMAX_INTERJECTION_TAGS:
        cleaned = cleaned.replace(tag, "")
    cleaned = MINIMAX_PAUSE_TAG_PATTERN.sub("", cleaned)
    return cleaned


def _pronounceable_chars(text: str) -> str:
    """取文本里的可发音字符序列（汉字 / 字母 / 数字）。"""
    return _PRONOUNCEABLE_RE.sub("", _strip_control_tags(text))


def _explicit_pause_ms(text: str) -> int:
    """文本里显式停顿标签（``<#0.4#>``）的总毫秒数。"""
    total = 0
    for match in MINIMAX_PAUSE_TAG_PATTERN.finditer(text):
        try:
            total += int(round(float(match.group(1)) * 1000))
        except (TypeError, ValueError):  # pragma: no cover - 正则已保证可解析
            continue
    return total


def _text_weight(text: str) -> float:
    """文本的「发音时长权重」。

    * 句末标点 3.5；省略号 / 破折号 3.0；句内标点 2.0；
    * 汉字与数字 1.0；拉丁字母每字母 0.6；引号 / 括号 / 空白 0.0。
    """
    weight = 0.0
    for char in _strip_control_tags(text):
        if char in _PUNCT_WEIGHTS:
            weight += _PUNCT_WEIGHTS[char]
        elif char.isdigit():
            weight += _WEIGHT_CHAR
        elif "一" <= char <= "鿿":
            weight += _WEIGHT_CHAR
        elif char.isascii() and char.isalpha():
            weight += _WEIGHT_LATIN
    return weight


def _match_word_timing(word_timings: Sequence[Any], char_count: int) -> int | None:
    """按前缀可发音字数匹配字级时间戳，返回目标时间（毫秒）。

    匹配到某个字词内部时按字符比例线性插值；前缀超出全部发音字时返回 ``None``。
    """
    cursor = 0
    for timing in word_timings:
        token = _pronounceable_chars(str(getattr(timing, "text", "") or ""))
        if not token:
            continue
        start = int(getattr(timing, "start_ms", 0) or 0)
        end = int(getattr(timing, "end_ms", 0) or 0)
        if cursor + len(token) >= char_count:
            if end <= start:
                return start
            ratio = (char_count - cursor) / len(token)
            return int(round(start + ratio * (end - start)))
        cursor += len(token)
    return None


def _estimate_inline_offsets(spoken: str, duration_ms: int) -> list[InlineSfxOffset]:
    """兜底落点估算：中文标点停顿权重 + 显式 ``<#x#>`` 停顿权重。

    Patch v4.54：无字级时间戳时（服务端不支持字幕，或字幕下载失败）用它估算
    每个句中音效的落点。

    * 句末标点 3.5；省略号 / 破折号 3.0；句内标点 2.0；
    * 汉字与数字 1.0；拉丁字母每字母 0.6；引号 / 括号 / 空白 0.0；
    * 显式停顿 ``<#0.4#>`` 单独计入停顿时间池（不参与字符权重）。
    """
    duration_ms = max(0, int(duration_ms))
    offsets: list[InlineSfxOffset] = []
    matches = list(INLINE_SFX_TAG_PATTERN.finditer(spoken))
    if not matches:
        return offsets

    total_weight = _text_weight(spoken)
    total_pause_ms = _explicit_pause_ms(spoken)
    total_chars = len(_pronounceable_chars(spoken))

    for match in matches:
        key = match.group(1).strip().lower()
        prefix_raw = spoken[: match.start()]
        prefix_chars = _pronounceable_chars(prefix_raw)

        if not prefix_chars:
            # 音效紧跟在句首（前面没有可发音字）→ 落点 0。
            offsets.append(InlineSfxOffset(sfx_key=key, offset_ms=0))
            continue
        if total_chars and len(prefix_chars) >= total_chars:
            # 音效紧跟在全部发音字之后 → 落到句尾。
            offsets.append(
                InlineSfxOffset(
                    sfx_key=key,
                    offset_ms=max(0, duration_ms - INLINE_SFX_TAIL_OFFSET_MS),
                )
            )
            continue

        speech_budget = max(1, duration_ms - total_pause_ms)
        prefix_weight = _text_weight(prefix_raw)
        prefix_pause_ms = _explicit_pause_ms(prefix_raw)
        value = int(
            round(
                prefix_pause_ms
                + speech_budget * (prefix_weight / max(0.0001, total_weight))
            )
        )
        offsets.append(
            InlineSfxOffset(sfx_key=key, offset_ms=max(0, min(duration_ms, value)))
        )
    return offsets


def align_inline_sfx_offsets(
    spoken: str,
    duration_ms: int,
    *,
    word_timings: Sequence[Any] = (),
) -> list[InlineSfxOffset]:
    """算句中音效的落点（毫秒，相对本句音频起点）。

    Patch v4.54 双层策略：

    1. **主路径**：有字级时间戳（MiniMax ``subtitle_enable``）时，按前缀可发音
       字数匹配到对应字词的结束时刻，并按「原始时间跨度 → 裁剪后时长」线性
       映射（自动扣掉首尾静音裁剪与倍速带来的偏移）；
    2. **兜底路径**：没有字级时间戳时，用「中文标点停顿权重 + 显式 ``<#x#>``
       停顿权重」估算落点（见 :func:`_estimate_inline_offsets`）。

    边界：前缀没有可发音字 → 落点 0；前缀覆盖了全部发音字 → 落点落在句尾
    （音频结束前 :data:`INLINE_SFX_TAIL_OFFSET_MS` 毫秒）。
    """
    duration_ms = max(0, int(duration_ms))
    offsets = _estimate_inline_offsets(spoken, duration_ms)
    if not offsets:
        return offsets

    timings = [
        timing
        for timing in word_timings
        if str(getattr(timing, "text", "") or "").strip()
    ]
    if len(timings) < 2:
        # 字级时间戳不足（整体只有一条）→ 维持加权估算。
        return offsets

    speech_start = int(getattr(timings[0], "start_ms", 0) or 0)
    speech_end = int(getattr(timings[-1], "end_ms", 0) or 0)
    speech_span = max(1, speech_end - speech_start)
    matches = list(INLINE_SFX_TAG_PATTERN.finditer(spoken))
    total_chars = len(_pronounceable_chars(spoken))

    refined: list[InlineSfxOffset] = []
    for index, match in enumerate(matches):
        offset = offsets[index]
        prefix_chars = _pronounceable_chars(spoken[: match.start()])
        if not prefix_chars or (total_chars and len(prefix_chars) >= total_chars):
            refined.append(offset)
            continue
        target_raw_ms = _match_word_timing(timings, len(prefix_chars))
        if target_raw_ms is None:
            refined.append(offset)
            continue
        value = int(round((target_raw_ms - speech_start) * (duration_ms / speech_span)))
        refined.append(
            InlineSfxOffset(
                sfx_key=offset.sfx_key, offset_ms=max(0, min(duration_ms, value))
            )
        )
    return refined


# ----------------------------------------------------------------------
# 音频处理：ffmpeg 静音裁剪与时长探测
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class _Issue:
    """一条降级/失败记录。"""

    beat_id: str
    stage: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"beat_id": self.beat_id, "stage": self.stage, "message": self.message}


def _resolve_binary(name: str) -> str | None:
    """定位可执行文件：先按绝对/相对路径找，再查 ``PATH``。"""
    if not name:
        return None
    candidate = Path(name).expanduser()
    if candidate.is_file() and candidate.stat().st_mode & 0o111:
        return str(candidate)
    return shutil.which(name)


def _ffprobe_bin(ffmpeg_bin: str) -> str | None:
    """由 ``ffmpeg_bin`` 推导 ``ffprobe`` 路径（同目录优先，否则查 ``PATH``）。"""
    candidate = Path(ffmpeg_bin).expanduser()
    if candidate.is_file():
        sibling = candidate.with_name("ffprobe")
        if sibling.is_file():
            return str(sibling)
    return shutil.which("ffprobe")


async def _run_command(cmd: Sequence[str], *, timeout: float = FFMPEG_TIMEOUT_S) -> tuple[int, str, str]:
    """执行外部命令，返回 ``(退出码, stdout, stderr)``；启动失败不抛异常。"""
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, ValueError) as exc:  # 命令不存在 / 不可执行
        return -1, "", f"命令启动失败：{type(exc).__name__}: {exc}"
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return -1, "", f"命令超时（{timeout}s）：{' '.join(cmd)}"
    return (
        process.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def _wav_duration_ms(path: Path) -> int | None:
    """用 ``wave`` 模块读 WAV 帧数算时长；不是合法 WAV 时返回 ``None``。"""
    try:
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate()
            frames = handle.getnframes()
    except (wave.Error, EOFError, OSError):
        return None
    if not rate:
        return None
    return int(round(frames * 1000.0 / rate))


async def _probe_duration_ms(path: Path, *, ffmpeg_bin: str = "ffmpeg") -> int:
    """读取音频真实时长（毫秒）。

    先用 ``wave`` 直读（WAV 最快、不依赖外部进程），失败再退回 ``ffprobe``，
    两者都拿不到时返回 0（由调用方记为问题）。
    """
    if path.suffix.lower() == ".wav":
        duration = _wav_duration_ms(path)
        if duration is not None:
            return duration
    ffprobe = _ffprobe_bin(ffmpeg_bin)
    if ffprobe:
        code, stdout, stderr = await _run_command(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ]
        )
        if code == 0:
            try:
                return int(round(float(stdout.strip()) * 1000))
            except ValueError:
                pass
        elif stderr.strip():
            logger.warning("ffprobe 读取时长失败（%s）：%s", path.name, stderr.strip()[:300])
    return 0


async def _trim_silence(
    src: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout: float = FFMPEG_TIMEOUT_S,
    speed: float = 1.0,
) -> tuple[Path | None, str | None]:
    """裁掉首尾静音（并按需变速 + 响度归一），返回 ``(处理后文件, 问题描述)``。

    失败时返回 ``(None, 原因)``，调用方保留原音频——单条裁剪失败不允许拖垮整话。

    Patch v3.2 Patch 13 B3：变速用 ffmpeg ``atempo`` 滤镜（不变调、不发尖），
    并**合并进同一条滤镜链**（裁剪 + 变速只跑一次 ffmpeg，零额外子进程开销）。

    Patch v3.4 Patch 17：链尾再串 ``loudnorm=I=-16:TP=-1.5:LRA=7`` 做**单句**
    响度归一（-16 LUFS），归一后用 ``aresample=24000`` 把 ``loudnorm`` 撑到
    192kHz 的输出拉回 24kHz，再补一次 ``-35dB`` 首尾裁剪清掉归一带来的振铃。
    """
    ffmpeg = _resolve_binary(ffmpeg_bin)
    if not ffmpeg:
        return None, f"未找到 ffmpeg 可执行文件（{ffmpeg_bin}），跳过静音裁剪"

    normalized_speed = normalize_speed(speed)
    audio_filter = SILENCE_TRIM_FILTER
    if abs(normalized_speed - 1.0) > 1e-6:
        audio_filter = f"{audio_filter},atempo={normalized_speed:.4f}".rstrip("0").rstrip(".")
    # Patch v3.4 Patch 17：同一条滤镜链末尾串上单句 -16 LUFS 归一 + 重采样，
    # 仍然是「裁剪 + 变速 + 归一」一次 ffmpeg 跑完，零额外子进程开销。
    # 归一后再做一次首尾裁剪：清掉 loudnorm 升采样留下的 -47dB 振铃。
    audio_filter = (
        f"{audio_filter},{LOUDNORM_FILTER},{LOUDNESS_RESAMPLE_FILTER},{LOUDNESS_TRIM_FILTER}"
    )

    tmp_path = src.with_name(f".trim_{src.stem}.wav")
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-af",
        audio_filter,
        "-c:a",
        "pcm_s16le",
        str(tmp_path),
    ]
    code, _stdout, stderr = await _run_command(cmd, timeout=timeout)
    if code != 0:
        tmp_path.unlink(missing_ok=True)
        return None, f"静音裁剪失败（ffmpeg 退出码 {code}）：{stderr.strip()[:300] or '无错误输出'}"
    if not tmp_path.is_file() or tmp_path.stat().st_size <= 44:
        # 全静音输入会被裁成空音频：这种情况保留原音频。
        tmp_path.unlink(missing_ok=True)
        return None, "静音裁剪结果为空（全静音？），保留原音频"

    if src.suffix.lower() == ".wav":
        tmp_path.replace(src)
        return src, None
    # 非 WAV 来源：裁剪结果是 PCM WAV，直接作为正式产物（原始文件删除）。
    final_path = src.with_suffix(".wav")
    tmp_path.replace(final_path)
    src.unlink(missing_ok=True)
    return final_path, None


# --------------------------------------------------------------------------
# Patch v4.40：内联音效的子段合成与拼接
# --------------------------------------------------------------------------
async def _normalize_audio_format(src: Path, dst: Path, *, ffmpeg_bin: str) -> bool:
    """把任意音频转成统一格式（24kHz / 单声道 / 16bit PCM wav）。

    拼接（concat demuxer）要求各段参数完全一致，否则会错位甚至直接失败。
    """
    ffmpeg = _resolve_binary(ffmpeg_bin)
    if not ffmpeg:
        return False
    code, _stdout, stderr = await _run_command(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-ar",
            str(INLINE_SFX_SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ]
    )
    if code != 0 or not dst.is_file() or dst.stat().st_size <= 44:
        dst.unlink(missing_ok=True)
        logger.warning(
            "[s5_tts] 音频格式统一失败（%s）：%s", src.name, stderr.strip()[:200]
        )
        return False
    return True


async def _make_silence(dst: Path, *, duration_ms: int, ffmpeg_bin: str) -> bool:
    """生成一段静音 wav。

    Patch v4.54：句中音效不再切段拼接，本函数不再被句内音效路径调用，
    但作为通用工具保留（不删除，避免破坏外部引用）。
    """
    """生成一段指定时长的静音 wav（参数与拼接格式一致）。"""
    ffmpeg = _resolve_binary(ffmpeg_bin)
    if not ffmpeg:
        return False
    seconds = max(0, int(duration_ms)) / 1000.0
    code, _stdout, stderr = await _run_command(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r={INLINE_SFX_SAMPLE_RATE}:cl=mono",
            "-t",
            f"{seconds:.3f}",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ]
    )
    if code != 0 or not dst.is_file():
        dst.unlink(missing_ok=True)
        logger.warning(
            "[s5_tts] 生成静音间隙失败（%d ms）：%s", duration_ms, stderr.strip()[:200]
        )
        return False
    return True


async def _concat_wav_files(
    parts: Sequence[Path], out_path: Path, *, ffmpeg_bin: str
) -> bool:
    """用 concat demuxer 拼接同格式 wav（参数一致，可直接 copy）。

    Patch v4.54：句中音效改为整句一次合成，本函数不再被句内音效路径调用，
    但作为通用工具保留（不删除，避免破坏外部引用）。
    """
    ffmpeg = _resolve_binary(ffmpeg_bin)
    if not ffmpeg or not parts:
        return False
    list_path = out_path.with_suffix(".concat.txt")
    try:
        list_path.write_text(
            "".join(f"file '{item.resolve()}'\n" for item in parts), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("[s5_tts] 写拼接清单失败：%s", exc)
        return False
    code, _stdout, stderr = await _run_command(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-c:a",
            "copy",
            str(out_path),
        ]
    )
    list_path.unlink(missing_ok=True)
    if code != 0 or not out_path.is_file() or out_path.stat().st_size <= 44:
        out_path.unlink(missing_ok=True)
        logger.warning(
            "[s5_tts] 拼接音频失败（ffmpeg 退出码 %s）：%s", code, stderr.strip()[:200]
        )
        return False
    return True


async def _apply_inline_sfx_loudness(src: Path, dst: Path, *, ffmpeg_bin: str) -> bool:
    """把拼接结果统一到 -16 LUFS / 24kHz 单声道。

    子段分别合成时每段的响度都可能偏（短句尤甚），拼起来更不平；统一过一遍
    loudnorm 才不会出现「前半句轻、后半句响」。

    Patch v4.54：句中音效改为整句一次合成（响度由引擎一次性给出，与普通句
    路径一致），本函数不再被句内音效路径调用，但作为通用工具保留。
    """
    ffmpeg = _resolve_binary(ffmpeg_bin)
    if not ffmpeg:
        return False
    code, _stdout, stderr = await _run_command(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-af",
            (
                f"loudnorm=I={INLINE_SFX_TARGET_LUFS}:TP=-1.5:LRA=11,"
                f"aresample={INLINE_SFX_SAMPLE_RATE}"
            ),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ]
    )
    if code != 0 or not dst.is_file() or dst.stat().st_size <= 44:
        dst.unlink(missing_ok=True)
        logger.warning(
            "[s5_tts] 内联音效拼接结果归一失败：%s", stderr.strip()[:200]
        )
        return False
    return True


async def _synthesize_text_segment(
    client: Any,
    text: str,
    *,
    instruction: str,
    extra: Mapping[str, Any],
    out_path: Path,
    ffmpeg_bin: str,
    trim_silence: bool,
    speed: float = 1.0,
    subtitle_enable: bool = False,
) -> tuple[Path | None, int, str | None, tuple[Any, ...]]:
    """合成**一段**文本，返回 ``(音频路径, 时长毫秒, 错误描述, 字级时间戳)``。

    与整句路径的行为保持一致：静音裁剪失败**不**让这条 beat 失败，
    只是保留原音频并返回错误描述（由调用方决定要不要记 issue）。

    Patch v4.54：``subtitle_enable=True`` 时向引擎请求字级时间戳（仅
    支持该能力的合成器才会真的带上这个参数）。
    """
    if not text.strip():
        return None, 0, "空文本", ()
    call_extra = dict(extra)
    if subtitle_enable:
        call_extra["subtitle_enable"] = True
    try:
        result: TTSResult = await client.synthesize(text, instruction=instruction, **call_extra)
    except Exception as exc:  # noqa: BLE001 - 单段失败由调用方兜底
        return None, 0, f"合成失败：{type(exc).__name__}: {exc}", ()
    audio = getattr(result, "audio", b"") or b""
    if not audio:
        return None, 0, "合成结果为空音频", ()
    suffix = getattr(result, "suffix", None) or ".wav"
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    # 原始音频按引擎给的真实后缀落盘（ffmpeg 靠后缀/内容识别格式）。
    raw_path = out_path.with_name(f"{out_path.stem}{suffix}")
    try:
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(audio)
    except OSError as exc:
        return None, 0, f"写入音频失败：{exc}", ()
    final_path = raw_path
    if trim_silence:
        trimmed, problem = await _trim_silence(
            raw_path, ffmpeg_bin=ffmpeg_bin, speed=speed
        )
        if trimmed is not None:
            final_path = trimmed
        else:
            logger.warning("[s5_tts] 子段静音裁剪失败：%s", problem)
    duration = await _probe_duration_ms(final_path, ffmpeg_bin=ffmpeg_bin)
    word_timings = tuple(getattr(result, "word_timings", ()) or ())
    if duration <= 0:
        return final_path, 0, "无法读取音频时长", word_timings
    return final_path, duration, None, word_timings


# ----------------------------------------------------------------------
# 合成
# ----------------------------------------------------------------------
def resolve_beat_voice(
    beat: ScriptBeat,
    *,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
) -> str | None:
    """按 ``beat.speaker_role`` 查角色音色表（Patch v3.1 Patch 11 A3）。

    查表顺序：

    1. 角色名精确匹配 ``voice_cast``；
    2. 角色名小写后匹配（容忍 ``Male_Lead`` / ``male_lead`` 混写）；
    3. 都没命中 → 回退 ``voice_cast["narrator"]``，再回退 ``default_voice``。

    ``voice_cast`` 为空时不改变既有行为（返回 ``default_voice`` 或 ``None``，
    由 provider 决定默认音色）。
    """
    cast = {
        str(key): str(value)
        for key, value in (voice_cast or {}).items()
        if str(key).strip() and str(value).strip()
    }
    role = str(getattr(beat, "speaker_role", "") or "").strip()
    if role and cast:
        if role in cast:
            return cast[role]
        lowered = role.lower()
        for key, value in cast.items():
            if key.lower() == lowered:
                return value
    fallback = cast.get("narrator") or default_voice
    return fallback or None


def _character_gender_index(
    characters: Sequence[CharacterProfile] | None,
) -> dict[str, str]:
    """角色名/别名 → 性别（小写键）。"""
    index: dict[str, str] = {}
    for character in characters or ():
        gender = str(getattr(character, "gender", "") or "unknown").lower()
        if gender not in {"male", "female"}:
            continue
        keys = [getattr(character, "name", "")] + list(getattr(character, "aliases", []) or [])
        for key in keys:
            cleaned = str(key or "").strip().lower()
            if cleaned:
                index[cleaned] = gender
    return index


def _role_gender(role: str, gender_index: Mapping[str, str]) -> str:
    """角色名/性别槽位 → 性别；说不清时返回空串。

    Patch v3.4 审核台：用户在审核台把一句改成「通用女声」或某个角色名之后，
    ``beat.speaker_gender`` 往往还留着 Stage 4 写下的旧值（男角色改成女角色后
    仍然是 ``male``）。所以角色（角色名 / 性别槽位）优先于 ``speaker_gender``，
    后者只当角色说不清时的兜底。
    """
    lowered = str(role or "").strip().lower()
    if not lowered:
        return ""
    found = gender_index.get(lowered)
    if found:
        return found
    return _SLOT_GENDER.get(lowered, "")


def _explicit_gender(beat: ScriptBeat) -> str:
    """``beat.speaker_gender`` 里的合法性别值（非法值当空）。"""
    value = str(getattr(beat, "speaker_gender", "") or "").lower()
    return value if value in {"male", "female"} else ""


def _resolve_gender(
    beat: ScriptBeat,
    *,
    gender_index: Mapping[str, str],
) -> str:
    """按「角色 → ``beat.speaker_gender``」推断说话人性别。"""
    role = str(getattr(beat, "speaker_role", "") or "").strip()
    role_gender = _role_gender(role, gender_index)
    if role_gender:
        return role_gender
    return _explicit_gender(beat) or "unknown"


@dataclass(frozen=True)
class BeatVoiceAssignment:
    """一个 beat 的配音落点：音色 + 来源说明（Patch v3.4 审核台用）。

    Stage 5 解析音色时顺手留下「这句话是谁在念」的出处，审核台直接渲染这份结果，
    避免前端另写一套判定，导致「界面上看到的」和「实际听到的」不一致。
    """

    #: 最终使用的音色 + 语速。
    spec: VoiceSpec
    #: 来源代号：``narrator`` / ``character`` / ``default_male`` / ``default_female`` /
    #: ``legacy_male`` / ``legacy_female`` / ``legacy_cast`` / ``voice_override``。
    source: str
    #: 人类可读的来源说明，例如「讲解者（旁白）」「角色专属 · 恩彗」「通用女声」。
    label: str
    #: 命中的角色名（没命中则空串）。
    role: str
    #: 解析出的说话人性别：``male`` / ``female`` / ``unknown``。
    gender: str


def resolve_beat_voice_assignment(
    beat: ScriptBeat,
    *,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
) -> BeatVoiceAssignment:
    """解析「音色 + 语速 + 来源」，并处理逐句指定音色（Patch v4.2）。

    先按四级规则解析（见 :func:`_resolve_beat_voice_assignment_base`），再叠加
    ``beat.voice_override``：非空时强制使用该音色（语速沿用解析结果），
    来源标记为 ``voice_override``，界面显示「指定音色」。

    Patch v4.4：最后叠加 ``beat.speed_override``——非 ``None`` 时只替换语速
    （经 :func:`normalize_speed` 收敛），``source`` / ``label`` / ``role`` /
    ``gender`` 全部保留，音色来源不因为语速微调而改变。

    跨供应商兜底不在这里做：MiniMax 模型收到百炼音色时，统一在合成阶段
    （:func:`resolve_voice_for_tts_model`）换成同定位的 MiniMax 音色。
    """
    assignment = _resolve_beat_voice_assignment_base(
        beat,
        series_tts=series_tts,
        characters=characters,
        default_voice=default_voice,
        voice_cast=voice_cast,
    )
    override = str(getattr(beat, "voice_override", "") or "").strip()
    if override:
        assignment = BeatVoiceAssignment(
            spec=VoiceSpec(voice=override, speed=assignment.spec.speed),
            source="voice_override",
            label="指定音色",
            role=assignment.role,
            gender=assignment.gender,
        )
    speed_override = getattr(beat, "speed_override", None)
    if speed_override is not None:
        # 单句语速微调与音色解析正交：只换 spec.speed，来源标记保持角色 / 指定音色原样。
        assignment = BeatVoiceAssignment(
            spec=VoiceSpec(
                voice=assignment.spec.voice,
                speed=normalize_speed(speed_override),
            ),
            source=assignment.source,
            label=assignment.label,
            role=assignment.role,
            gender=assignment.gender,
        )
    return assignment


def resolve_beat_voice_assignment_without_override(
    beat: ScriptBeat,
    *,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
) -> BeatVoiceAssignment:
    """忽略 ``beat.voice_override`` 的角色解析结果（Patch v4.2）。

    审核台需要同时展示「本句指定的音色」和「如果清空指定、按角色会用哪个音色」，
    这里单独暴露一份不含 override 的解析结果，避免前端另写一套角色判定。
    """
    return _resolve_beat_voice_assignment_base(
        beat,
        series_tts=series_tts,
        characters=characters,
        default_voice=default_voice,
        voice_cast=voice_cast,
    )


def _resolve_beat_voice_assignment_base(
    beat: ScriptBeat,
    *,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
) -> BeatVoiceAssignment:
    """四级解析「音色 + 语速 + 来源」（Patch v3.2 Patch 13 B2 的来源可解释版）。

    解析顺序：

    1. ``beat.speaker_role`` 是旁白（``narrator`` / ``旁白``）→ ``series_tts.narrator``；
    2. ``series_tts.character_voices`` 命中该角色（精确 → 忽略大小写）
       → 该角色的专属音色；
    3. 按性别兜底：``male`` → ``series_tts.default_male``，``female`` →
       ``series_tts.default_female``（性别取自 ``beat.speaker_gender``、
       StoryBible 角色表或旧槽位）；作品级槽位没配音色时才回落到全局
       ``voice_cast`` 的旧音色（Patch v3.1 旧行为）。
    4. 仍判不出 → 回退 ``series_tts.narrator``。

    ``series_tts`` 为 ``None``（没配作品级模板）时退化为 Patch v3.1 的旧行为：
    只按 ``voice_cast`` 查音色、语速恒为 1.0（原速，不改变既有产物）。
    """
    role = str(getattr(beat, "speaker_role", "") or "").strip()
    lowered = role.lower()

    if series_tts is None:
        voice = resolve_beat_voice(beat, default_voice=default_voice, voice_cast=voice_cast)
        return BeatVoiceAssignment(
            spec=VoiceSpec(voice=voice or DEFAULT_VOICE, speed=1.0),
            source="legacy_cast",
            label="旧槽位音色",
            role=role,
            gender="unknown",
        )

    gender_index = _character_gender_index(characters)
    role_gender = _role_gender(role, gender_index)
    explicit_gender = _explicit_gender(beat)
    # 角色名（作品级专属音色 / 角色表里的名字）说明「这句是谁说的」，
    # 比 Stage 4 留下的 speaker_gender 更可信；角色名判不出性别时宁可回到
    # 旁白，也不要用陈旧的性别把它错配成男声 / 女声。
    role_is_character = bool(role) and (
        role in series_tts.character_voices
        or lowered in {str(name).strip().lower() for name in series_tts.character_voices}
        or lowered in gender_index
    )
    if role_is_character:
        gender = role_gender or "unknown"
    else:
        gender = role_gender or explicit_gender or "unknown"

    if lowered in _NARRATOR_ROLES or role in _NARRATOR_ROLES:
        return BeatVoiceAssignment(
            spec=series_tts.narrator,
            source="narrator",
            label="讲解者（旁白）",
            role=role,
            gender=gender,
        )

    # 2) 已识别角色的专属音色：精确 → 忽略大小写。
    if role and role in series_tts.character_voices:
        return BeatVoiceAssignment(
            spec=series_tts.character_voices[role],
            source="character",
            label=f"角色专属 · {role}",
            role=role,
            gender=gender,
        )
    if lowered:
        for name, spec in series_tts.character_voices.items():
            if str(name).strip().lower() == lowered:
                return BeatVoiceAssignment(
                    spec=spec,
                    source="character",
                    label=f"角色专属 · {name}",
                    role=str(name),
                    gender=gender,
                )

    # Patch v4.16：同音错字 / 显式别名兜底——Stage 4 可能把「恩彗」写成
    # 「恩慧」「恩惠」，这里仍要命中该角色的专属音色，而不是退回通用女声。
    homophone_match = _match_character_voice_by_variant(
        role, series_tts=series_tts, characters=characters
    )
    if homophone_match is not None:
        name, spec = homophone_match
        return BeatVoiceAssignment(
            spec=spec,
            source="character",
            label=f"角色专属 · {name}",
            role=str(name),
            gender=gender,
        )

    # 3) 按性别兜底。
    #
    # 作品级配置优先：作品已经配了「通用男声 / 通用女声」时，就用作品里的音色，
    # 这样在审核台改作品配音设置（或在这里改角色）能真正生效；作品级没配音色
    # 才回落到全局旧槽位表 ``voice_cast``（保持 Patch v3.1 的旧行为）。
    if gender in {"male", "female"}:
        spec = series_tts.default_male if gender == "male" else series_tts.default_female
        slot_label = "通用男声" if gender == "male" else "通用女声"
        if spec.voice:
            return BeatVoiceAssignment(
                spec=spec,
                source="default_male" if gender == "male" else "default_female",
                label=slot_label,
                role=role,
                gender=gender,
            )
        legacy_voice = None
        cast = {str(k): str(v) for k, v in (voice_cast or {}).items()}
        if role and role in cast:
            legacy_voice = cast[role]
        elif lowered and lowered in cast:
            legacy_voice = cast[lowered]
        if legacy_voice:
            return BeatVoiceAssignment(
                spec=VoiceSpec(voice=legacy_voice, speed=spec.speed),
                source="legacy_male" if gender == "male" else "legacy_female",
                label=f"{slot_label}（旧槽位音色）",
                role=role,
                gender=gender,
            )
        return BeatVoiceAssignment(
            spec=spec,
            source="default_male" if gender == "male" else "default_female",
            label=slot_label,
            role=role,
            gender=gender,
        )

    # 4) 判不出性别 → 回退旁白。
    return BeatVoiceAssignment(
        spec=series_tts.narrator,
        source="narrator",
        label="讲解者（旁白）",
        role=role,
        gender=gender,
    )


def resolve_beat_voice_spec(
    beat: ScriptBeat,
    *,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
) -> VoiceSpec:
    """四级解析「音色 + 语速」（Patch v3.2 Patch 13 B2）。

    解析顺序见 :func:`resolve_beat_voice_assignment`；本函数只取其中的音色部分，
    保证「审核台展示的来源」与「Stage 5 实际合成的音色」出自同一份逻辑。
    """
    return resolve_beat_voice_assignment(
        beat,
        series_tts=series_tts,
        characters=characters,
        default_voice=default_voice,
        voice_cast=voice_cast,
    ).spec


def _match_character_by_variant(
    role: str,
    *,
    characters: Sequence[CharacterProfile] | None = None,
) -> CharacterProfile | None:
    """角色名（含同音 / 别名变体）→ StoryBible 里的角色档案（Patch v4.16）。

    精确匹配由调用方先行处理；这里只补「同音异写」与「别名」两条兜底：
    Stage 4 可能把角色写成「恩慧」，而角色表里的正式名是「恩彗」。
    """
    name = str(role or "").strip()
    if not name:
        return None
    for character in characters or []:
        canonical = str(getattr(character, "name", "") or "").strip()
        if not canonical:
            continue
        aliases = [str(item).strip() for item in getattr(character, "aliases", []) or []]
        if name == canonical or name in aliases:
            return character
        if are_homophone_name_variants(name, canonical):
            return character
        for alias in aliases:
            if are_homophone_name_variants(name, alias):
                return character
    return None


def _match_character_voice_by_variant(
    role: str,
    *,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
) -> tuple[str, VoiceSpec] | None:
    """角色名（含同音 / 别名变体）→ 作品级专属音色（Patch v4.16）。

    两种命中方式：

    1. 作品级 ``character_voices`` 的键与角色名同音（如「恩慧」↔「恩彗」）；
    2. 角色名是某个角色的别名 / 同音变体，而该角色的正式名配了专属音色。
    """
    name = str(role or "").strip()
    if not name or series_tts is None:
        return None
    voices = series_tts.character_voices
    for key, spec in voices.items():
        if are_homophone_name_variants(name, str(key).strip()):
            return str(key), spec
    character = _match_character_by_variant(name, characters=characters)
    if character is not None:
        canonical = str(getattr(character, "name", "") or "").strip()
        for key, spec in voices.items():
            if str(key).strip() == canonical:
                return str(key), spec
    return None


def _voice_role_kind(
    beat: ScriptBeat,
    *,
    characters: Sequence[CharacterProfile] | None = None,
) -> str:
    """判定 beat 的音色角色定位（``narrator`` / ``male`` / ``female``）。

    Patch v3.4 Patch 16：跨模型音色兜底时需要知道「这个音色本来是给谁用的」，
    才能换成同定位的 MiniMax 音色（旁白 / 男配 / 女配）。

    Patch v4.16：角色名写错一个字（「恩彗」→「恩慧」）时也要能认出是同一个人，
    否则会退回旁白音色，角色声线在成片里突然变掉。
    """
    role = str(getattr(beat, "speaker_role", "") or "").strip()
    if role.lower() in _NARRATOR_ROLES or role in _NARRATOR_ROLES:
        return "narrator"
    gender_index = _character_gender_index(characters)
    role_gender = _role_gender(role, gender_index)
    if role_gender:
        return role_gender
    if role and role.lower() in gender_index:
        # 角色名但角色表没写性别：不采信可能过期的 speaker_gender，按旁白定位。
        return "narrator"
    # Patch v4.16：同音/别名变体也当「认得出的角色名」，不采信旧 speaker_gender。
    if _match_character_by_variant(role, characters=characters):
        return "narrator"
    explicit = _explicit_gender(beat)
    return explicit if explicit in {"male", "female"} else "narrator"


# ----------------------------------------------------------------------
# Patch v4.16：合成计划（指纹）与音频缓存
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class _BeatSynthPlan:
    """一条 beat 的合成计划（Patch v4.16）。

    **指纹与合成共用同一份解析结果**：只有这样「缓存命中」和「真实合成」
    才一定产出同样的音频——否则改了音色解析逻辑却仍命中旧缓存，
    就会出现「界面上换了音色、听到的还是旧声音」。
    """

    #: 应用了对白说话人继承后的 beat。
    beat: ScriptBeat
    #: 最终送进 TTS 的文本（含多音字替换与语气/停顿标签）。
    spoken: str
    #: 情绪指令，原样透传。
    instruction: str
    #: 最终音色（已做跨模型兜底）。
    voice: str
    #: 最终语速。
    speed: float
    #: provider 是否自带语速控制（自带时 ffmpeg 不再二次变速）。
    native_speed: bool
    #: ffmpeg 侧的变速倍率（provider 自带语速时恒为 1.0）。
    trim_speed: float
    #: 合成指纹（sha256 前 24 位）。
    synth_hash: str
    #: 指纹的原始载荷（调试用）。
    fingerprint: dict[str, Any]
    # -- Patch v4.47：MiniMax 全参数表现力（都可选，默认 None/空） --------
    #: 显式离散情绪（白名单 8 值之一）；None 表示交给 provider 按 instruction 推断。
    emotion: str | None = None
    #: 声场特效（lofi_telephone / spacious_echo / auditorium_echo / robotic）。
    sound_effect: str | None = None
    #: 表现力度（-100~100）；0 表示不干预。
    intensity: int | None = None
    #: 音高（-12~12）；0 表示不干预。
    pitch: int | None = None
    #: MiniMax 原生拼音声调词条（形如 ``银行/(yin2)(hang2)``）。
    pronunciation_tones: tuple[str, ...] = ()
    # -- Patch v4.55：旁白屏蔽隐式情绪 -------------------------------
    #: 是否允许 provider 从 ``instruction`` 关键词反推情绪。
    #: 旁白为 False——默认指令含「流畅」二字会被映射成 ``fluent``，
    #: 让旁白连读加速、吞掉逗号气口；角色句保持 True。
    infer_emotion_from_instruction: bool = True


def _cache_dir(audio_dir: Path) -> Path:
    """``05_audio/_cache`` 目录。"""
    return Path(audio_dir) / AUDIO_CACHE_DIRNAME


def _read_cache_index(cache_dir: Path) -> dict[str, Any]:
    """读缓存索引（读不到就当空索引）。"""
    empty: dict[str, Any] = {"version": AUDIO_CACHE_PIPELINE_VERSION, "entries": {}}
    path = cache_dir / AUDIO_CACHE_INDEX_FILENAME
    if not path.is_file():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[s5_tts] 读音频缓存索引失败（%s）：%s", path, exc)
        return empty
    if not isinstance(raw, dict):
        return empty
    entries = raw.get("entries")
    return {
        "version": str(raw.get("version") or AUDIO_CACHE_PIPELINE_VERSION),
        "entries": entries if isinstance(entries, dict) else {},
    }


def _write_cache_index(cache_dir: Path, index: Mapping[str, Any]) -> None:
    """原子写缓存索引。"""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / AUDIO_CACHE_INDEX_FILENAME
        tmp = cache_dir / f".{AUDIO_CACHE_INDEX_FILENAME}.tmp"
        tmp.write_text(
            json.dumps(dict(index), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError as exc:  # pragma: no cover - 索引写失败只影响命中率
        logger.warning("[s5_tts] 写音频缓存索引失败（%s）：%s", cache_dir, exc)


def _cache_lookup(
    cache_dir: Path, synth_hash: str
) -> tuple[Path, int, list[InlineSfxOffset]] | None:
    """查缓存命中：``(缓存文件, 时长毫秒, 内联音效落点)``，没命中返回 ``None``。

    命中条件：索引里有记录、缓存文件真实存在、大小大于 44 字节（空 WAV 头）、
    时长大于 0——避免把「半截文件」当成可复用音频。

    Patch v4.40：索引里的 ``inline_sfx`` 会被一并恢复（句内音效落点）。
    旧缓存没有这个字段时按「无内联音效」处理，不影响命中。
    """
    if not synth_hash:
        return None
    index = _read_cache_index(cache_dir)
    entry = index["entries"].get(synth_hash)
    if not isinstance(entry, dict):
        return None
    name = str(entry.get("file") or "")
    try:
        duration_ms = int(entry.get("duration_ms") or 0)
    except (TypeError, ValueError):
        duration_ms = 0
    if not name or duration_ms <= 0:
        return None
    path = cache_dir / Path(name).name
    try:
        if not path.is_file() or path.stat().st_size <= 44:
            return None
    except OSError:
        return None
    return path, duration_ms, _inline_sfx_from_cache(entry.get("inline_sfx"))


def _inline_sfx_from_cache(raw: Any) -> list[InlineSfxOffset]:
    """从缓存索引里还原内联音效落点（旧缓存缺字段 → 空列表）。"""
    if not isinstance(raw, list):
        return []
    items: list[InlineSfxOffset] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("sfx_key") or "").strip()
        if not key:
            continue
        try:
            offset = int(entry.get("offset_ms") or 0)
        except (TypeError, ValueError):
            offset = 0
        items.append(InlineSfxOffset(sfx_key=key, offset_ms=max(0, offset)))
    return items


def _inline_sfx_to_cache(items: Sequence[InlineSfxOffset]) -> list[dict[str, Any]]:
    """把内联音效落点序列化成可写进索引的 JSON 结构。"""
    return [
        {"sfx_key": item.sfx_key, "offset_ms": int(item.offset_ms)}
        for item in items
    ]


def _cache_store(
    cache_dir: Path,
    synth_hash: str,
    source: Path,
    *,
    duration_ms: int,
    beat_id: str,
    overwrite: bool = False,
    inline_sfx: Sequence[InlineSfxOffset] | None = None,
) -> dict[str, Any] | None:
    """把合成结果存进缓存，返回待写入索引的记录。

    **只有真实合成且探测成功**的音频才会进来；失败静音占位（Patch v4.3）
    走的是另一条路径，永远不会污染缓存。

    Patch v4.18：``overwrite=True`` 时**无条件覆盖**同名缓存文件。
    单句重配（``resynthesize_single_beat``）的音频可能与旧音频**字节长度完全相同**
    （同一句话重配，采样率与时长不变），只比大小会误判「内容没变」而保留旧音频，
    于是重配结果被旧缓存吞掉。

    Patch v4.40：一并记录 ``inline_sfx``（句内音效落点），命中缓存时原样恢复。
    """
    if not synth_hash or duration_ms <= 0:
        return None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        suffix = source.suffix or ".wav"
        target = cache_dir / f"{synth_hash}{suffix}"
        if overwrite or not target.is_file() or target.stat().st_size != source.stat().st_size:
            tmp = cache_dir / f".{synth_hash}{suffix}.tmp"
            shutil.copyfile(source, tmp)
            os.replace(tmp, target)
    except OSError as exc:
        logger.warning("[s5_tts] 写音频缓存失败（%s）：%s", cache_dir, exc)
        return None
    return {
        "synth_hash": synth_hash,
        "file": f"{synth_hash}{suffix}",
        "duration_ms": int(duration_ms),
        "beat_id": beat_id,
        "inline_sfx": _inline_sfx_to_cache(inline_sfx or []),
    }


def _flush_cache_index(cache_dir: Path, records: Sequence[Mapping[str, Any]]) -> None:
    """把缓存记录合并进索引（读-改-写，原子替换）。"""
    if not records:
        return
    index = _read_cache_index(cache_dir)
    entries = dict(index["entries"])
    for record in records:
        key = str(record.get("synth_hash") or "")
        if not key:
            continue
        entries[key] = {
            "file": str(record.get("file") or ""),
            "duration_ms": int(record.get("duration_ms") or 0),
            "beat_id": str(record.get("beat_id") or ""),
            "inline_sfx": record.get("inline_sfx")
            if isinstance(record.get("inline_sfx"), list)
            else [],
        }
    _write_cache_index(
        cache_dir,
        {"version": AUDIO_CACHE_PIPELINE_VERSION, "entries": entries},
    )


def _copy_cached_audio(cache_path: Path, target: Path) -> bool:
    """把缓存音频复制到 ``05_audio/beat_xxx.wav``（原子替换）。"""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp")
        shutil.copyfile(cache_path, tmp)
        os.replace(tmp, target)
    except OSError as exc:
        logger.warning("[s5_tts] 复制缓存音频失败（%s）：%s", target, exc)
        return False
    return True


def _resolve_beat_synth_plan(
    client: Any,
    beat: ScriptBeat,
    *,
    overrides: Mapping[str, str] | None,
    voice: str | None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    trim_silence: bool = True,
    tts_model: str | None = None,
    inheritance: Mapping[str, tuple[str, str]] | None = None,
) -> _BeatSynthPlan | None:
    """解析一条 beat 的合成计划（Patch v4.16）：送音文本 + 音色 + 语速 + 指纹。

    送音文本为空时返回 ``None``（由调用方记 issue 并跳过）。

    指纹载荷（**只包含真正影响音频的输入**）：

    * ``v``：合成链路版本；
    * ``spoken_text``：最终送音文本（含多音字替换与标签）；
    * ``voice``：最终实际音色；
    * ``speed`` / ``native_speed``：语速；
    * ``tts_model`` / ``provider`` / ``sample_rate``：合成器身份；
    * ``trim_silence``：是否做静音裁剪与响度归一。

    **明确不纳入**：``emotion_instruction`` / ``beat_id`` / ``pause_after_ms`` /
    ``target_panel_ids`` / ``motion`` / ``focus_hint`` / ``sfx_cue`` / ``scene_id``
    ——它们不参与「是不是同一段音频」的判定，纳入只会让缓存白白失效。

    Patch v4.18：``emotion_instruction`` **明确不纳入**缓存指纹——情绪指令只是送音
    语气提示，改了它绝不触发重新 TTS 合成（否则调个语气就把整话配音全部重算一遍）。
    指纹之外的 ``plan.instruction`` 仍然原样透传给 ``client.synthesize``。
    """
    # Patch v3.4 Patch 17：连续对白说话人继承。没写「XX说：」的纯引号对白
    # 继承上一句对白的说话人 / 性别，避免「男角色说一半突然变女声」。
    inherited = (inheritance or {}).get(beat.beat_id)
    if inherited:
        logger.info(
            "[s5_tts] %s：继承对白说话人 %s（%s）",
            beat.beat_id,
            inherited[0],
            inherited[1],
        )
        beat = beat.model_copy(
            update={"speaker_role": inherited[0], "speaker_gender": inherited[1]}
        )
    # Patch v4.48：旁白彻底保持客观干净 —— 文本里残留的语气词 / 句中停顿标签
    # 必须在送入 build_spoken_text **之前**剥掉（[sfx:key] 句中音效必须保留）。
    # 这样即使不重跑 S4 / 校正，老剧本里的旁白配音也不会念出多余语气词与停顿。
    _plan_role = str(getattr(beat, "speaker_role", "") or "").strip()
    _is_narrator = (
        not _plan_role
        or _plan_role.lower() in _NARRATOR_ROLES
        or _plan_role in _NARRATOR_ROLES
    )
    # Patch v4.55：人工锁定的旁白送音保留 ``<#...#>`` 停顿标签（Studio 编辑
    # 送音框时会自动把 ``tts_text`` 写进 ``manual_locks``）；未锁定的旁白
    # （AI 自动校正 / 老剧本）继续禁用停顿标签。
    _tts_locked = "tts_text" in (getattr(beat, "manual_locks", None) or ())
    if _is_narrator:
        beat = beat.model_copy(
            update={
                "narration_text": _strip_narrator_tts_tags(beat.narration_text),
                "tts_text": _strip_narrator_tts_tags(
                    beat.tts_text or "", keep_pause_tags=_tts_locked
                )
                or None,
            }
        )
    spoken = build_spoken_text(beat, overrides)
    if not spoken.strip():
        return None

    # Patch v4.47：MiniMax 全参数表现力。
    #
    # * ``emotion``：只有白名单内的离散情绪才下发（非法值不发，交给 provider
    #   按 ``instruction`` 关键词兜底）。
    # * ``sound_effect`` / ``intensity`` / ``pitch``：声场与音高力度，
    #   默认值（None / 0）一律不下发，保持旧工程的请求体不变。
    # * ``pronunciation_tones``：只挑**本句正文里真的出现**的拼音声调词条，
    #   避免把整本词典一股脑塞给 MiniMax。
    emotion = _normalize_beat_emotion(getattr(beat, "emotion", None))
    sound_effect = _normalize_beat_sound_effect(getattr(beat, "tts_sound_effect", None))
    intensity = _normalize_beat_intensity(getattr(beat, "tts_intensity", None))
    pitch = _normalize_beat_pitch(getattr(beat, "tts_pitch", None))
    pronunciation_tones = collect_pronunciation_tones(spoken, overrides)

    # Patch v4.47e：旁白只作客观叙述，情绪 / 声场 / 力度强制不下发
    # （不进指纹、不进合成请求）；音高 tts_pitch 不在此列，仍按显式配置走。
    # Patch v4.48：旁白判定与上面的文本净化共用同一个 ``_is_narrator``。
    if _is_narrator:
        emotion = None
        sound_effect = None
        intensity = None

    # Patch v4.55：旁白**禁止** provider 从 ``instruction`` 关键词反推情绪。
    # 默认指令「用自然、流畅且有代入感的漫评解说语气说出」含「流畅」二字，
    # 会被映射成 MiniMax 的 ``fluent``，让旁白连读加速、吞掉逗号气口。
    # ``plan.instruction`` 本身原值保留（不清空），只是不再让它反推情绪。
    infer_emotion_from_instruction = not _is_narrator

    # 显式指定的音色优先（命令行 ``--voice`` / Web 单音覆盖）。
    # 没有作品级模板（series_tts=None）时保留 Patch v3.1 旧契约：只查
    # voice_cast，未命中返回 None，由 provider 自己决定默认音色（不硬塞）。
    # 有作品级模板时走四级音色 + 语速解析（Patch v3.2 Patch 13 B2）。
    speed = 1.0
    if voice:
        beat_voice: str | None = voice
    elif series_tts is None:
        # Patch v4.2：逐句指定音色优先于旧槽位表。
        override = str(getattr(beat, "voice_override", "") or "").strip()
        beat_voice = override or resolve_beat_voice(
            beat, default_voice=default_voice, voice_cast=voice_cast
        )
    else:
        spec = resolve_beat_voice_spec(
            beat,
            series_tts=series_tts,
            characters=characters,
            default_voice=default_voice,
            voice_cast=voice_cast,
        )
        beat_voice = spec.voice
        speed = normalize_speed(spec.speed)
    # Patch v4.4：单句语速微调对三条分支一视同仁——显式 ``--voice`` 与
    # ``series_tts is None`` 的旧契约分支原本语速恒为 1.0，这里同样覆盖；
    # 四级解析分支里 ``resolve_beat_voice_spec`` 已应用过一次，再赋同值
    # （``normalize_speed`` 对区间内值幂等），保证三条路径行为一致。
    beat_speed_override = getattr(beat, "speed_override", None)
    if beat_speed_override is not None:
        speed = normalize_speed(beat_speed_override)
    if beat_voice:
        # Patch v3.4 Patch 16：跨模型音色兜底。把百炼/Edge 音色（如 Cherry）
        # 发给 MiniMax 会直接返回 2013 invalid voice_id 并让整话失败，
        # 这里统一换成同定位（旁白/男配/女配）的 MiniMax 音色。
        model_name = tts_model or str(getattr(client, "model", "") or "")
        if model_name:
            beat_voice = resolve_voice_for_tts_model(
                beat_voice,
                tts_model=model_name,
                role_kind=_voice_role_kind(beat, characters=characters),
            )
        logger.info(
            "[s5_tts] %s：speaker_role=%s → 音色 %s（语速 %.2fx）",
            beat.beat_id,
            getattr(beat, "speaker_role", "") or "narrator",
            beat_voice,
            speed,
        )

    # Patch v3.4 Patch 16：provider 自带语速控制（MiniMax）时把语速交给它，
    # ffmpeg 不再二次变速，避免「两段变速」导致语速失真。
    native_speed = bool(getattr(client, "supports_native_speed", False))
    trim_speed = 1.0 if native_speed else speed

    fingerprint: dict[str, Any] = {
        "v": AUDIO_CACHE_PIPELINE_VERSION,
        "spoken_text": spoken,
        # Patch v4.18：情绪指令不进指纹——改了它不重新合成（仍原样透传给合成器）。
        "voice": str(beat_voice or ""),
        "speed": round(float(speed), 4),
        "native_speed": bool(native_speed),
        "tts_model": str(tts_model or getattr(client, "model", "") or ""),
        "provider": str(getattr(client, "provider_name", "") or type(client).__name__),
        "sample_rate": str(getattr(client, "sample_rate", None) or ""),
        "trim_silence": bool(trim_silence),
    }
    # Patch v4.47：全参数表现力进指纹，但**只在真正设了值时**才进——
    # 老工程（没情绪、没声场、没力度音高、没拼音声调）的指纹载荷一个字节
    # 都不变，缓存命中率与 v4.46 完全一致，不会因为升级就整话重配。
    if emotion:
        fingerprint["emotion"] = emotion
    if sound_effect:
        fingerprint["sound_effect"] = sound_effect
    if intensity is not None:
        fingerprint["intensity"] = int(intensity)
    if pitch is not None:
        fingerprint["pitch"] = int(pitch)
    if pronunciation_tones:
        fingerprint["pronunciation_tones"] = list(pronunciation_tones)
    # Patch v4.54：句中音效从「切段 + 80ms 静音拼接」升级为「整句一次合成 +
    # 同步叠放」，含 ``[sfx:`` 的句子必须重配。**只有含音效标签的句子会变**，
    # 普通句子的指纹一个字节都不变（缓存命中率不受影响）。
    if INLINE_SFX_TAG_PATTERN.search(spoken):
        fingerprint["inline_sfx_mode"] = "sync_v2"
    # Patch v4.55：旁白关闭指令推断情绪后，此前被暗中按 ``fluent`` 合成的
    # 旁白旧缓存必须失效重配。**只有 provider 显式支持该关键字时才写进
    # 指纹**——角色句与不支持的 provider（如测试替身）指纹一个字节都不变。
    if (
        not infer_emotion_from_instruction
        and "infer_emotion_from_instruction" in _explicit_synthesize_params(client)
    ):
        fingerprint["infer_emotion_from_instruction"] = False
    digest = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:24]

    return _BeatSynthPlan(
        beat=beat,
        spoken=spoken,
        instruction=str(getattr(beat, "emotion_instruction", "") or ""),
        voice=str(beat_voice or ""),
        speed=speed,
        native_speed=native_speed,
        trim_speed=trim_speed,
        synth_hash=digest,
        fingerprint=fingerprint,
        emotion=emotion,
        sound_effect=sound_effect,
        intensity=intensity,
        pitch=pitch,
        pronunciation_tones=pronunciation_tones,
        infer_emotion_from_instruction=infer_emotion_from_instruction,
    )


async def _synthesize_beat_with_inline_sfx(
    client: Any,
    plan: _BeatSynthPlan,
    *,
    audio_dir: Path,
    ffmpeg_bin: str,
    trim_silence: bool,
    extra: Mapping[str, Any],
    cache_dir: Path,
    write_cache: bool,
    use_cache: bool,
    cache_records: list[dict[str, Any]] | None,
    stats_out: dict[str, int] | None,
) -> tuple[AudioClipMeta | None, list[_Issue]]:
    """合成**带句内音效标签**的 beat，返回 ``(清单项, 问题列表)``。

    Patch v4.40 起的规则，Patch v4.54 收敛为「**整句一次合成 + 音效同步叠放**」：

    * ``[sfx:key]`` 标签**绝不会**被送进 TTS 引擎（引擎会把拉丁字母读成拼音）；
    * 标签只在句首 / 句尾时落点 = 音频开头 / 结尾前 120ms；
    * 标签落在句中时同样**整句一次合成**（不再切成多段各自合成、中间硬塞
      80ms 静音），人声连续不断；音效只作为时间轴上的独立事件叠放在
      对应字词处，落点由字级时间戳（主路径）或加权字符估算（兜底）给出；
    * 任何合成失败 → 记 issue 并放弃这条 beat 的音效（绝不因此丢掉整条配音）。

    内联音效**不进入配音音频**：它是时间轴上的独立事件（见
    :class:`core.schemas.InlineSfxOffset`），由 Stage 6 排到时间轴上。
    """
    issues: list[_Issue] = []
    beat = plan.beat
    parts = split_inline_sfx(plan.spoken)
    if not parts:
        return None, issues
    plain = _strip_inline_sfx_for_tts(plan.spoken)
    if not plain:
        plain = "".join(part.text for part in parts if part.kind == "text").strip()

    target_path = Path(audio_dir) / f"beat_{safe_beat_id(beat.beat_id)}.wav"
    edge_kind = _inline_sfx_edge_kind(parts)

    # ------------------------------------------------------------------
    # 边缘模式：句首 / 句尾音效 —— 整句合成，不拆分
    # ------------------------------------------------------------------
    if edge_kind is not None:
        seg_path, duration_ms, error, _word_timings = await _synthesize_text_segment(
            client,
            plain,
            instruction=plan.instruction,
            extra=extra,
            out_path=target_path,
            ffmpeg_bin=ffmpeg_bin,
            trim_silence=trim_silence,
            speed=plan.trim_speed,
        )
        if seg_path is None or duration_ms <= 0:
            issues.append(
                _Issue(beat.beat_id, "inline_sfx", error or "句内音效句合成失败")
            )
            return None, issues
        offsets = inline_sfx_edge_offsets(parts, duration_ms) or []
        return _finalize_inline_sfx_beat(
            beat,
            audio_path=seg_path,
            duration_ms=duration_ms,
            offsets=offsets,
            issues=issues,
            cache_dir=cache_dir,
            plan=plan,
            write_cache=write_cache,
            use_cache=use_cache,
            cache_records=cache_records,
            stats_out=stats_out,
        )

    # ------------------------------------------------------------------
    # 句中模式（Patch v4.54）：整句一次合成，音效在人声不停顿处同步叠放
    # ------------------------------------------------------------------
    # 旧实现按标签把句子切成多段分别合成、中间硬塞 80ms 静音再拼回，
    # 人声被切成两截、「恩彗」之后出现生硬断句。新契约：剥掉音效标签后
    # **整句一次合成**（停顿标签与语气标签留给引擎原生处理），音效只在
    # 时间轴上对齐落点，不打断人声。
    supports_subtitles = bool(getattr(client, "supports_subtitles", False))
    seg_path, duration_ms, error, word_timings = await _synthesize_text_segment(
        client,
        plain,
        instruction=plan.instruction,
        extra=extra,
        out_path=target_path,
        ffmpeg_bin=ffmpeg_bin,
        trim_silence=trim_silence,
        speed=plan.trim_speed,
        subtitle_enable=supports_subtitles,
    )
    if seg_path is None or duration_ms <= 0:
        issues.append(_Issue(beat.beat_id, "inline_sfx", error or "整句合成失败"))
        return None, issues
    offsets = align_inline_sfx_offsets(
        plan.spoken, duration_ms, word_timings=word_timings
    )
    return _finalize_inline_sfx_beat(
        beat,
        audio_path=seg_path,
        duration_ms=duration_ms,
        offsets=offsets,
        issues=issues,
        cache_dir=cache_dir,
        plan=plan,
        write_cache=write_cache,
        use_cache=use_cache,
        cache_records=cache_records,
        stats_out=stats_out,
    )


def _finalize_inline_sfx_beat(
    beat: ScriptBeat,
    *,
    audio_path: Path,
    duration_ms: int,
    offsets: Sequence[InlineSfxOffset],
    issues: list[_Issue],
    cache_dir: Path,
    plan: _BeatSynthPlan,
    write_cache: bool,
    use_cache: bool,
    cache_records: list[dict[str, Any]] | None,
    stats_out: dict[str, int] | None,
) -> tuple[AudioClipMeta, list[_Issue]]:
    """内联音效 beat 的收尾：写缓存 + 生成清单项。"""
    if write_cache and duration_ms > 0:
        record = _cache_store(
            cache_dir,
            plan.synth_hash,
            audio_path,
            duration_ms=duration_ms,
            beat_id=beat.beat_id,
            overwrite=not use_cache and write_cache,
            inline_sfx=offsets,
        )
        if record is not None and cache_records is not None:
            cache_records.append(record)
    if stats_out is not None:
        stats_out["synthesized"] = int(stats_out.get("synthesized", 0)) + 1
    meta = AudioClipMeta(
        beat_id=beat.beat_id,
        audio_path=audio_path.name,
        duration_ms=duration_ms,
        pause_after_ms=(
            beat.pause_after_ms if beat.pause_after_ms is not None else DEFAULT_PAUSE_AFTER_MS
        ),
        word_timestamps=[],
        inline_sfx=list(offsets),
    )
    return meta, issues


async def _synthesize_beat(
    client: Any,
    beat: ScriptBeat,
    *,
    audio_dir: Path,
    overrides: Mapping[str, str] | None,
    voice: str | None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    ffmpeg_bin: str,
    trim_silence: bool,
    tts_model: str | None = None,
    inheritance: Mapping[str, tuple[str, str]] | None = None,
    use_cache: bool = True,
    write_cache: bool = True,
    cache_records: list[dict[str, Any]] | None = None,
    stats_out: dict[str, int] | None = None,
    cache_dir_override: Path | None = None,
) -> tuple[AudioClipMeta | None, list[_Issue]]:
    """合成单个 beat 的音频，返回 ``(清单项, 问题列表)``。

    Patch v4.16：命中音频缓存时**不调用** TTS、也不跑静音裁剪，
    直接把缓存里的成品音频复制成本 beat 的文件名。

    ``use_cache`` 控制「是否读缓存」，``write_cache`` 控制「是否写缓存」——
    单句重配要「不读缓存但写回缓存」。

    Patch v4.49：``cache_dir_override`` 让「临时目录里合成、成品写进正式缓存」
    成为可能（即时试听用）；缺省仍是 ``audio_dir`` 下的 ``_cache/``，
    所有既有调用方行为 100% 不变。
    """
    issues: list[_Issue] = []
    # Patch v4.16：指纹与合成共用同一份解析结果（plan）。
    plan = _resolve_beat_synth_plan(
        client,
        beat,
        overrides=overrides,
        voice=voice,
        default_voice=default_voice,
        voice_cast=voice_cast,
        series_tts=series_tts,
        characters=characters,
        trim_silence=trim_silence,
        tts_model=tts_model,
        inheritance=inheritance,
    )
    if plan is None:
        issues.append(_Issue(beat.beat_id, "synthesize", "送音文本为空，已跳过"))
        return None, issues
    beat = plan.beat

    # Patch v4.16：命中缓存 → 直接复用成品音频（不调 TTS、不跑裁剪）。
    # Patch v4.49：允许外部指定缓存目录（即时试听在临时目录合成、成品落正式缓存）。
    cache_dir = cache_dir_override or _cache_dir(audio_dir)
    if use_cache:
        cached = _cache_lookup(cache_dir, plan.synth_hash)
        if cached is not None:
            cache_path, cached_duration, cached_inline_sfx = cached
            suffix = cache_path.suffix or ".wav"
            target = Path(audio_dir) / f"beat_{safe_beat_id(beat.beat_id)}{suffix}"
            if _copy_cached_audio(cache_path, target):
                logger.info(
                    "[s5_tts] %s：命中音频缓存（%s，%d ms），跳过合成",
                    beat.beat_id,
                    plan.synth_hash[:12],
                    cached_duration,
                )
                if stats_out is not None:
                    stats_out["reused"] = int(stats_out.get("reused", 0)) + 1
                return (
                    AudioClipMeta(
                        beat_id=beat.beat_id,
                        audio_path=target.name,
                        duration_ms=cached_duration,
                        pause_after_ms=(
                            beat.pause_after_ms
                            if beat.pause_after_ms is not None
                            else DEFAULT_PAUSE_AFTER_MS
                        ),
                        word_timestamps=[],
                        # Patch v4.40：句内音效落点随缓存一起恢复。
                        inline_sfx=list(cached_inline_sfx),
                    ),
                    issues,
                )

    extra: dict[str, Any] = {}
    if plan.voice:
        extra["voice"] = plan.voice
    if plan.native_speed:
        extra["speed"] = plan.speed
    # Patch v4.47：把情绪 / 声场 / 力度 / 音高 / 拼音声调透传给支持它们的
    # provider（按签名过滤，不支持的 provider 一个都不传）。
    # 整句路径与句内拼接路径共用同一份 ``extra``，两条路径表现力完全一致。
    extra.update(acoustic_synth_kwargs(client, plan))

    # Patch v4.40：送音文本里带 ``[sfx:key]`` 标签 → 走句内音效专用合成路径。
    if INLINE_SFX_TAG_PATTERN.search(plan.spoken):
        return await _synthesize_beat_with_inline_sfx(
            client,
            plan,
            audio_dir=audio_dir,
            ffmpeg_bin=ffmpeg_bin,
            trim_silence=trim_silence,
            extra=extra,
            cache_dir=cache_dir,
            write_cache=write_cache,
            use_cache=use_cache,
            cache_records=cache_records,
            stats_out=stats_out,
        )

    try:
        result: TTSResult = await client.synthesize(
            plan.spoken,
            instruction=plan.instruction,
            **extra,
        )
    except Exception as exc:  # 单条失败不影响其他 beat
        issues.append(
            _Issue(beat.beat_id, "synthesize", f"合成失败：{type(exc).__name__}: {exc}")
        )
        return None, issues

    audio = getattr(result, "audio", b"") or b""
    if not audio:
        issues.append(_Issue(beat.beat_id, "synthesize", "合成结果为空音频"))
        return None, issues

    suffix = getattr(result, "suffix", None) or ".wav"
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    raw_path = audio_dir / f"beat_{safe_beat_id(beat.beat_id)}{suffix}"
    raw_path.write_bytes(audio)

    final_path = raw_path
    trim_ok = True
    if trim_silence:
        # 静音裁剪与变速合并在同一条 ffmpeg 滤镜链里（Patch v3.2 Patch 13 B3）：
        # 一次子进程同时完成「去首尾静音」+「atempo 不变调变速」。
        trimmed, problem = await _trim_silence(
            raw_path, ffmpeg_bin=ffmpeg_bin, speed=plan.trim_speed
        )
        if trimmed is not None:
            final_path = trimmed
        else:
            trim_ok = False
            issues.append(_Issue(beat.beat_id, "trim_silence", problem or "静音裁剪失败"))

    duration_ms = await _probe_duration_ms(final_path, ffmpeg_bin=ffmpeg_bin)
    if duration_ms <= 0:
        issues.append(_Issue(beat.beat_id, "probe", f"无法读取音频时长：{final_path.name}"))

    # Patch v4.16：真实合成且探测成功才进缓存。裁剪失败的音频不进缓存——
    # 否则下一次命中缓存会把「没裁干净」的音频当成成品复用。
    # ``write_cache`` 与 ``use_cache`` 分开：单句重配不读缓存（用户明确要重合成），
    # 但合成成功后**仍然要写回缓存**，后续整话重跑才能直接复用。
    if write_cache and trim_ok and duration_ms > 0:
        record = _cache_store(
            cache_dir,
            plan.synth_hash,
            final_path,
            duration_ms=duration_ms,
            beat_id=beat.beat_id,
            # Patch v4.18：单句重配（不读缓存但写回缓存）必须**无条件覆盖**同名缓存文件。
            # 重配后的音频可能与旧音频字节长度完全相同，只比大小会留下旧音频，
            # 导致「重配完再跑整话」又变回旧声音。
            overwrite=not use_cache and write_cache,
        )
        if record is not None and cache_records is not None:
            cache_records.append(record)

    if stats_out is not None:
        stats_out["synthesized"] = int(stats_out.get("synthesized", 0)) + 1

    meta = AudioClipMeta(
        beat_id=beat.beat_id,
        audio_path=final_path.name,
        duration_ms=duration_ms,
        pause_after_ms=(
            beat.pause_after_ms if beat.pause_after_ms is not None else DEFAULT_PAUSE_AFTER_MS
        ),
        # qwen3-tts-flash 非流式不返回词级时间戳，契约里就留空，
        # 避免下游拿到不完整的时间轴当成对齐依据。
        word_timestamps=[],
    )
    return meta, issues


def load_bible_characters(series_dir: str | Path) -> list[CharacterProfile]:
    """读 ``story_bible.json`` 里已登记的角色（含性别），读不到就返回空列表。

    Patch v3.2 Patch 13 B2：角色性别用于「未指定角色 → 按性别选通用音色」。
    """
    path = Path(series_dir) / "story_bible.json"
    if not path.is_file():
        return []
    try:
        bible = load_model(StoryBibleV2, path)
    except Exception as exc:  # 记忆体损坏不应拖垮配音
        logger.warning("[s5_tts] 读取角色表失败（%s）：%s", path, exc)
        return []
    return list(bible.characters)


#: 上一轮遗留音频的文件名模式（Patch v3.4 Patch 17）。
_STALE_AUDIO_PATTERNS: tuple[str, ...] = ("beat_*.wav", "beat_*.mp3")


def clean_stale_audio(
    audio_dir: Path,
    *,
    keep_names: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """清理 ``05_audio`` 里上一轮遗留的 beat 音频（Patch v3.4 Patch 17）。

    重跑撰稿后 beat 编号会变（相邻去重少几条、拆拍多几条都会让编号错位），
    上一轮的 ``beat_*.wav`` 会原地留下：下游按文件名引用时会拿到**旧音频**，
    音频清单与目录内容也会对不上。

    只删 ``beat_`` 前缀的音频文件，不碰其它素材。

    Patch v4.16：``keep_names`` 非空时**保留**这些文件名（本轮产出），
    只清掉多余的旧文件；``keep_names`` 为 ``None`` 时行为与旧版完全一致
    （全删）。无论哪种情况都不会碰 ``05_audio/_cache/``（缓存目录里的
    文件名是 ``{指纹}.wav``，不在 ``beat_*`` 模式内）。
    """
    removed: list[str] = []
    keep = {str(name) for name in keep_names} if keep_names is not None else None
    for pattern in _STALE_AUDIO_PATTERNS:
        for path in sorted(audio_dir.glob(pattern)):
            if not path.is_file():
                continue
            if keep is not None and path.name in keep:
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("[s5_tts] 删除旧音频失败（%s）：%s", path.name, exc)
                continue
            removed.append(path.name)
    if removed:
        logger.info(
            "[s5_tts] 清理旧音频 %d 个：%s", len(removed), ", ".join(removed[:10])
        )
    return removed


async def synthesize_episode(
    client: Any,
    *,
    script: NarrationScript,
    audio_dir: Path,
    overrides: Mapping[str, str] | None = None,
    voice: str | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    concurrency: int = 4,
    retry_rounds: int = 1,
    placeholder_on_failure: bool = False,
    ffmpeg_bin: str = "ffmpeg",
    trim_silence: bool = True,
    tts_model: str | None = None,
    use_cache: bool = True,
    stats_out: dict[str, int] | None = None,
) -> list[AudioClipMeta]:
    """合成整话音频，返回音频清单（顺序与剧本 beats 一致）。

    * 普通 provider 按 ``concurrency`` 并发；带 ``serial_requests`` 标记的
      provider（MiniMax）严格串行，配合其进程内 RPM 闸门避免限流雪崩。
    * 单条 beat 失败只记录问题并跳过；**全部**失败才抛 :class:`TTSStageError`。
    * ``overrides`` 是发音词典，只作用于送音文本。
    * ``voice`` 为显式指定音色（优先）；否则按 ``beat.speaker_role`` 查
      ``voice_cast``，再回退 ``default_voice``（Patch v3.1 Patch 11 A3）。
    * ``series_tts`` 存在时改走四级音色 + 语速解析（Patch v3.2 Patch 13 B2），
      ``characters`` 用于按角色表判定性别。
    * ``tts_model`` 是当前 TTS 模型名（Patch v3.4 Patch 16）；用于跨模型音色兜底，
      缺省时从 client 的 ``model`` 属性推断。
    * ``retry_rounds`` 是失败 beat 的**串行**补齐轮数（Patch v4.3）。
    * ``placeholder_on_failure`` 打开后，补齐仍失败的 beat 用等长静音占位，
      保证时间轴与字幕不错位（默认关闭，保持"失败 beat 不进音频清单"的既有契约）。
    * ``use_cache`` 打开后（默认），逐条按「合成指纹」查 ``05_audio/_cache/``：
      命中就直接复用成品音频（**不调 TTS、不跑静音裁剪**），未命中才真合成；
      ``stats_out`` 会被填上 ``reused`` / ``synthesized`` 两个计数。
    """
    if not script.beats:
        raise TTSStageError("剧本里没有任何 beat，无法合成音频")

    _warn_if_tag_model_unsupported(client, tts_model=tts_model)

    target_dir = Path(audio_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TTSStageError(f"音频目录不可写：{target_dir}：{exc}") from exc

    # Patch v4.16：不再开头无条件清空旧音频——那样会把「内容没变」的 beat
    # 也逼着重新合成。改为**整轮结束后**按本轮产出清单清理多余旧文件，
    # 期间复用缓存命中的音频不受影响。
    stale_issues = target_dir / AUDIO_ISSUES_FILENAME
    try:
        if stale_issues.is_file():
            stale_issues.unlink()
    except OSError as exc:  # pragma: no cover - 清理失败不应阻断合成
        logger.warning("[s5_tts] 删除旧问题记录失败（%s）：%s", stale_issues, exc)

    # Patch v3.4 Patch 17：连续对白说话人继承（没写「XX说：」的纯引号对白
    # 继承上一句的说话人与性别），在这里先算好，供各 beat 合成时套用。
    inheritance = resolve_dialogue_speaker_inheritance(
        [beat.model_dump() for beat in script.beats]
    )

    # Patch v4.16：缓存索引与本轮缓存命中统计。
    cache_dir = _cache_dir(target_dir)
    cache_records: list[dict[str, Any]] = []

    async def synth_one(beat: ScriptBeat) -> tuple[AudioClipMeta | None, list[_Issue]]:
        return await _synthesize_beat(
            client,
            beat,
            audio_dir=target_dir,
            overrides=overrides,
            voice=voice,
            default_voice=default_voice,
            voice_cast=voice_cast,
            series_tts=series_tts,
            characters=characters,
            ffmpeg_bin=ffmpeg_bin,
            trim_silence=trim_silence,
            tts_model=tts_model,
            inheritance=inheritance,
            use_cache=use_cache,
            write_cache=use_cache,
            cache_records=cache_records,
            stats_out=stats_out,
        )

    # Patch v4.3：带进程内 RPM 闸门的 provider（MiniMax）要求严格串行。
    # 79 个协程 gather + 双层信号量时，一次限流重试的长冷却会独占 provider 闸门，
    # 排队协程预先分到的节流时隙在冷却结束后全部过期，进而突发连打触发 1002 雪崩
    # （实测 6 路并发下前 21 条成功、其后整批 1002）。串行调度下 limiter 时隙始终
    # 与真实时间同步，与独立探针「12 RPM 连续 60/60 成功」的节奏一致。
    serial_mode = bool(getattr(client, "serial_requests", False)) or int(concurrency) <= 1
    if serial_mode:
        results: list[tuple[AudioClipMeta | None, list[_Issue]] | BaseException] = []
        for beat in script.beats:
            try:
                results.append(await synth_one(beat))
            except BaseException as exc:  # noqa: BLE001 - 对齐 gather(return_exceptions=True)
                results.append(exc)
    else:
        semaphore = asyncio.Semaphore(max(1, int(concurrency)))

        async def worker(beat: ScriptBeat) -> tuple[AudioClipMeta | None, list[_Issue]]:
            async with semaphore:
                return await synth_one(beat)

        results = await asyncio.gather(
            *(worker(beat) for beat in script.beats), return_exceptions=True
        )

    # metas 与 script.beats **同序**：缺音频的 beat 先留 None，
    # 补齐 / 占位后再回填，保证下游时间轴与字幕不错位。
    metas: list[AudioClipMeta | None] = []
    issues: list[_Issue] = []
    failed: list[tuple[int, ScriptBeat, list[_Issue]]] = []
    for index, (beat, outcome) in enumerate(zip(script.beats, results)):
        if isinstance(outcome, BaseException):
            issue = _Issue(
                beat.beat_id, "synthesize", f"合成异常：{type(outcome).__name__}: {outcome}"
            )
            issues.append(issue)
            metas.append(None)
            failed.append((index, beat, [issue]))
            continue
        meta, beat_issues = outcome
        metas.append(meta)
        issues.extend(beat_issues)
        if meta is None:
            failed.append((index, beat, list(beat_issues)))

    # Patch v4.3：失败 beat **串行**补齐。并发补齐在限流场景只会更快撞限，
    # 串行 + provider 侧的 RPM 闸门才能稳定把缺的句子补回来。
    # 补齐成功的 beat 其首轮失败记录随后从 issues 清除，避免 audio_issues.json
    # 里残留「已救回的假警报」误导排查（只保留真正没救回来的问题）。
    resolved_by_retry: set[str] = set()
    for round_index in range(max(0, int(retry_rounds))):
        if not failed:
            break
        pending = failed
        failed = []
        logger.info(
            "[s5_tts] 第 %d 轮补齐 %d 条失败 beat（串行）",
            round_index + 1,
            len(pending),
        )
        for index, beat, _beat_issues in pending:
            meta, extra_issues = await synth_one(beat)
            issues.extend(extra_issues)
            if meta is not None:
                metas[index] = meta
                resolved_by_retry.add(beat.beat_id)
            else:
                failed.append((index, beat, list(extra_issues)))

    if resolved_by_retry:
        before = len(issues)
        issues = [
            item
            for item in issues
            if not (item.beat_id in resolved_by_retry and item.stage == "synthesize")
        ]
        logger.info(
            "[s5_tts] 补齐轮救回 %d 条 beat，已清除其首轮失败记录（%d → %d 条 issue）",
            len(resolved_by_retry),
            before,
            len(issues),
        )

    # Patch v4.3：仍然失败的 beat 用等长静音占位，保住时间轴与字幕不错位，
    # 同时把问题写进 audio_issues.json（不静默吞掉）。
    # 占位是**可选**行为（默认关闭，保持"失败 beat 不进音频清单"的既有契约）；
    # 打开后时间轴与字幕不再因个别句子失败而错位。
    if placeholder_on_failure:
        for index, beat, beat_issues in failed:
            placeholder = _write_silence_placeholder(
                target_dir,
                beat,
                text=build_spoken_text(beat, overrides),
            )
            if placeholder is None:
                continue
            metas[index] = placeholder
            detail = beat_issues[-1].message if beat_issues else "未知原因"
            issues.append(
                _Issue(
                    beat.beat_id,
                    "synthesize",
                    f"合成失败且补齐未成功，已用静音占位（时间轴/字幕不错位）：{detail}",
                )
            )

    final_metas = [meta for meta in metas if meta is not None]
    if not final_metas:
        detail = "\n".join(f"- [{item.stage}] {item.beat_id}：{item.message}" for item in issues)
        raise TTSStageError(f"本话所有 beat 合成失败（共 {len(script.beats)} 条）：\n{detail}")

    _write_issues(target_dir, issues)

    # Patch v4.16：整轮结束后清理「本轮没用到」的旧音频（保留本轮产出）。
    # 缓存目录 05_audio/_cache/ 不在 beat_* 匹配范围内，不会被误删。
    clean_stale_audio(
        target_dir,
        keep_names={meta.audio_path for meta in final_metas},
    )
    if cache_records:
        _flush_cache_index(cache_dir, cache_records)
    if stats_out is not None:
        reused = int(stats_out.get("reused", 0))
        synthesized = int(stats_out.get("synthesized", 0))
        logger.info(
            "[s5_tts] 音频缓存：复用 %d 条，新合成 %d 条", reused, synthesized
        )
        stats_out.setdefault("reused", 0)
        stats_out.setdefault("synthesized", 0)
    return final_metas


async def resynthesize_single_beat(
    client: Any,
    series_dir: str | Path,
    episode_no: int,
    beat_id: str,
    *,
    overrides: Mapping[str, str] | None = None,
    voice: str | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    ffmpeg_bin: str = "ffmpeg",
    trim_silence: bool = True,
    tts_model: str | None = None,
) -> AudioClipMeta:
    """只重新合成一个 beat（Patch v4.12），其余 beat 的 WAV 与清单顺序保持不变。

    与整话 :func:`synthesize_episode` 的关键差异：

    * **绝不调用** :func:`clean_stale_audio`，不删除任何其它 beat 的音频文件；
    * 读现有 ``audio_manifest.json``，原位替换目标 beat 的条目；清单里原本缺该句时，
      按 ``script.beats`` 的顺序插回正确位置；
    * ``audio_issues.json`` 里该 beat 的旧问题记录被移除，没有剩余问题时整文件删除；
    * 静音裁剪 / 响度归一 / 尾端保留 / 时长探测与主链路完全一致（同一个
      :func:`_synthesize_beat`），包括连续对白说话人继承。
    """
    series_root = Path(series_dir)
    episode_dir = series_root / "episodes" / f"ep_{episode_no:03d}"
    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        raise TTSStageError(f"缺少 Stage 4 剧本文件：{script_path}")
    _warn_if_tag_model_unsupported(client, tts_model=tts_model)
    try:
        script = load_model(NarrationScript, script_path)
    except Exception as exc:
        raise TTSStageError(f"剧本文件解析失败：{script_path}：{exc}") from exc

    target = next((beat for beat in script.beats if beat.beat_id == beat_id), None)
    if target is None:
        raise TTSStageError(f"剧本里找不到 beat：{beat_id}")

    audio_dir = audio_dir_for(series_root, episode_no)
    manifest_path = audio_dir / AUDIO_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise TTSStageError(
            f"该话还没跑过 Stage 5，缺少音频清单：{manifest_path}，请先运行 Stage 5 配音"
        )
    metas = load_audio_manifest(audio_dir)
    audio_dir.mkdir(parents=True, exist_ok=True)

    # 连续对白说话人继承按整话剧本重算，单句重配也能继承前句角色声线。
    inheritance = resolve_dialogue_speaker_inheritance(
        [beat.model_dump() for beat in script.beats]
    )

    old_index = next(
        (index for index, item in enumerate(metas) if item.beat_id == beat_id), None
    )
    old_audio_name = metas[old_index].audio_path if old_index is not None else None

    cache_records: list[dict[str, Any]] = []
    meta, new_issues = await _synthesize_beat(
        client,
        target,
        audio_dir=audio_dir,
        overrides=overrides,
        voice=voice,
        default_voice=default_voice,
        voice_cast=voice_cast,
        series_tts=series_tts,
        characters=characters,
        ffmpeg_bin=ffmpeg_bin,
        trim_silence=trim_silence,
        tts_model=tts_model,
        inheritance=inheritance,
        cache_records=cache_records,
        # Patch v4.16：单句重配是用户显式要求「重新合成」，
        # 不读缓存（否则点重配会拿回同一份旧音频）；合成成功后再写回缓存。
        use_cache=False,
    )
    if meta is None:
        detail = "；".join(item.message for item in new_issues) or "未知原因"
        raise TTSStageError(f"单句重配失败（{beat_id}）：{detail}")

    # Patch v4.16：单句重配同样把成品写进音频缓存，后续整话重跑可直接复用。
    if cache_records:
        _flush_cache_index(_cache_dir(audio_dir), cache_records)

    # 新合成换了后缀（如旧 mp3 → 新 wav）时，只清理该 beat 自己的旧文件，
    # 其它 beat 的文件一个都不碰。
    if old_audio_name and old_audio_name != meta.audio_path:
        stale_path = audio_dir / Path(old_audio_name).name
        try:
            if stale_path.is_file():
                stale_path.unlink()
        except OSError as exc:  # 清理失败不阻断：新音频与清单已经可用
            logger.warning("[s5_tts] 单句重配清理旧音频失败（%s）：%s", stale_path, exc)

    if old_index is not None:
        metas[old_index] = meta
    else:
        # 清单原本缺该句：按 script.beats 顺序插回正确位置。
        script_order = {beat.beat_id: index for index, beat in enumerate(script.beats)}
        target_order = script_order.get(beat_id, len(script.beats))
        insert_at = len(metas)
        for index, item in enumerate(metas):
            if script_order.get(item.beat_id, len(script.beats) + 1) > target_order:
                insert_at = index
                break
        metas.insert(insert_at, meta)

    manifest_path.write_text(
        json.dumps(
            [item.model_dump(mode="json") for item in metas],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 问题记录：移除该 beat 的旧条目，追加本次新问题；没有剩余问题就删文件。
    issues_path = audio_dir / AUDIO_ISSUES_FILENAME
    remaining: list[dict[str, str]] = []
    if issues_path.is_file():
        try:
            raw_issues = json.loads(issues_path.read_text(encoding="utf-8"))
            if isinstance(raw_issues, list):
                remaining = [
                    item
                    for item in raw_issues
                    if isinstance(item, dict) and item.get("beat_id") != beat_id
                ]
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[s5_tts] 读取旧问题记录失败（%s）：%s", issues_path, exc)
            remaining = []
    remaining.extend(item.as_dict() for item in new_issues)
    try:
        if remaining:
            issues_path.write_text(
                json.dumps(remaining, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        elif issues_path.is_file():
            issues_path.unlink()
    except OSError as exc:  # pragma: no cover - 问题记录落盘失败不影响主结果
        logger.warning("[s5_tts] 问题记录写回失败（%s）：%s", issues_path, exc)

    return meta


async def audition_single_beat(
    client: Any,
    series_dir: str | Path,
    episode_no: int,
    beat_id: str,
    *,
    beat_override: ScriptBeat | None = None,
    overrides: Mapping[str, str] | None = None,
    voice: str | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    ffmpeg_bin: str = "ffmpeg",
    trim_silence: bool = True,
    tts_model: str | None = None,
) -> tuple[Path, int, bool]:
    """Stage 5 之前的单句即时试听（Patch v4.49）。

    返回 ``(音频文件, 时长毫秒, 是否命中缓存)``。

    与 :func:`resynthesize_single_beat` 的关键差异（这是**试听**，不是重配）：

    * **不要求该话跑过 Stage 5**（没有 ``audio_manifest.json`` 也照样能听）；
    * **不写** ``beat_*.wav``、**不写** ``audio_manifest.json``、**不改** ``script.json``；
    * 成品直接落进 ``05_audio/_cache/``（与整话 S5 共享同一份缓存），
      于是「先试听、满意后再跑 S5」不会重复计费，S5 跑起来会直接命中这份缓存；
    * ``beat_override`` 只在内存里替换目标分句（表格上还没保存的草稿也能试听）。

    连续对白说话人继承按**整话**剧本重算，保证试听与整话 S5 的声线一致。
    """
    series_root = Path(series_dir)
    episode_dir = series_root / "episodes" / f"ep_{episode_no:03d}"
    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        raise TTSStageError(f"缺少 Stage 4 剧本文件：{script_path}")
    try:
        script = load_model(NarrationScript, script_path)
    except Exception as exc:
        raise TTSStageError(f"剧本文件解析失败：{script_path}：{exc}") from exc

    target = next((beat for beat in script.beats if beat.beat_id == beat_id), None)
    if target is None:
        raise TTSStageError(f"剧本里找不到 beat：{beat_id}")
    if beat_override is not None:
        target = beat_override

    audio_dir = audio_dir_for(series_root, episode_no)
    cache_dir = _cache_dir(audio_dir)

    # 连续对白说话人继承按整话剧本重算（与整话 S5 完全一致）。
    inheritance = resolve_dialogue_speaker_inheritance(
        [beat.model_dump() for beat in script.beats]
    )

    plan = _resolve_beat_synth_plan(
        client,
        target,
        overrides=overrides,
        voice=voice,
        default_voice=default_voice,
        voice_cast=voice_cast,
        series_tts=series_tts,
        characters=characters,
        trim_silence=trim_silence,
        tts_model=tts_model,
        inheritance=inheritance,
    )
    if plan is None:
        raise TTSStageError("送音文本为空，无法试听")

    # 已经合成过同一份内容 → 直接复用缓存成品，零费用零等待。
    cached = _cache_lookup(cache_dir, plan.synth_hash)
    if cached is not None:
        cache_path, cached_duration, _ = cached
        return cache_path, cached_duration, True

    cache_records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="w2v_audition_") as tmp_dir:
        work_dir = Path(tmp_dir)
        meta, new_issues = await _synthesize_beat(
            client,
            target,
            audio_dir=work_dir,
            overrides=overrides,
            voice=voice,
            default_voice=default_voice,
            voice_cast=voice_cast,
            series_tts=series_tts,
            characters=characters,
            ffmpeg_bin=ffmpeg_bin,
            trim_silence=trim_silence,
            tts_model=tts_model,
            inheritance=inheritance,
            cache_records=cache_records,
            # 试听要么用现成缓存，要么真合成一份新的；不读旧缓存（避免拿到过时音频）。
            use_cache=False,
            write_cache=True,
            # 成品直接写进正式缓存目录，S5 后续跑起来能命中这一份。
            cache_dir_override=cache_dir,
        )
        if meta is None:
            detail = "；".join(item.message for item in new_issues) or "未知原因"
            raise TTSStageError(f"单句试听失败（{beat_id}）：{detail}")

        if cache_records:
            _flush_cache_index(cache_dir, cache_records)

        cached = _cache_lookup(cache_dir, plan.synth_hash)
        if cached is not None:
            cache_path, cached_duration, _ = cached
            return cache_path, cached_duration, False

        # 极端兜底：静音裁剪失败导致没进正式缓存，但音频本身是好的。
        # 把临时文件原子复制进缓存目录（隐藏的 .preview_ 前缀），临时目录退出即可删。
        duration_ms = int(meta.duration_ms or 0)
        if duration_ms > 0:
            source = work_dir / meta.audio_path
            if source.is_file():
                try:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    suffix = source.suffix or ".wav"
                    preview_path = cache_dir / f".preview_{safe_beat_id(beat_id)}{suffix}"
                    tmp_path = cache_dir / f".preview_{safe_beat_id(beat_id)}{suffix}.tmp"
                    shutil.copyfile(source, tmp_path)
                    os.replace(tmp_path, preview_path)
                    return preview_path, duration_ms, False
                except OSError as exc:  # pragma: no cover - 兜底路径失败不影响试听
                    logger.warning(
                        "[s5_tts] 试听兜底文件写入失败（%s）：%s", cache_dir, exc
                    )
        raise TTSStageError(f"单句试听失败（{beat_id}）：未产出可用音频")


def _write_silence_placeholder(
    audio_dir: Path,
    beat: ScriptBeat,
    *,
    text: str,
) -> AudioClipMeta | None:
    """为合成失败的 beat 写一段等长静音（Patch v4.3）。

    目的不是"假装合成成功"，而是让下游时间轴与字幕**不错位**：缺失的一句
    仍然占住它应有的时长，问题同时写进 ``audio_issues.json``。
    """
    duration_ms = max(400, int(len(text.strip()) / 4.5 * 1000))
    path = Path(audio_dir) / f"beat_{safe_beat_id(beat.beat_id)}.wav"
    frames = int(32000 * duration_ms / 1000)
    try:
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(32000)
            handle.writeframes(b"\x00\x00" * frames)
    except (OSError, wave.Error) as exc:
        logger.warning(
            "[s5_tts] 静音占位写入失败（%s）：%s", beat.beat_id, exc
        )
        return None
    return AudioClipMeta(
        beat_id=beat.beat_id,
        audio_path=path.name,
        duration_ms=duration_ms,
        pause_after_ms=(
            beat.pause_after_ms if beat.pause_after_ms is not None else DEFAULT_PAUSE_AFTER_MS
        ),
        word_timestamps=[],
    )


def _write_issues(audio_dir: Path, issues: Sequence[_Issue]) -> None:
    """把降级问题写到 ``audio_issues.json`` 并打日志（不静默吞掉）。"""
    if not issues:
        return
    for item in issues:
        logger.warning("[s5_tts][%s] %s：%s", item.stage, item.beat_id, item.message)
    payload = [item.as_dict() for item in issues]
    path = Path(audio_dir) / AUDIO_ISSUES_FILENAME
    try:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:  # pragma: no cover - 落盘失败不应影响主流程
        logger.warning("[s5_tts] 问题记录写入失败（%s）：%s", path, exc)


# ----------------------------------------------------------------------
# 阶段入口
# ----------------------------------------------------------------------
async def run_stage5(
    series_dir: str | Path,
    episode_no: int,
    client: Any,
    *,
    script: NarrationScript | None = None,
    overrides: Mapping[str, str] | None = None,
    voice: str | None = None,
    default_voice: str | None = None,
    voice_cast: Mapping[str, str] | None = None,
    series_tts: SeriesTTSConfig | None = None,
    characters: Sequence[CharacterProfile] | None = None,
    concurrency: int = 4,
    retry_rounds: int = 1,
    placeholder_on_failure: bool = False,
    ffmpeg_bin: str = "ffmpeg",
    trim_silence: bool = True,
    tts_model: str | None = None,
    use_cache: bool = True,
    stats_out: dict[str, int] | None = None,
) -> Path:
    """执行 Stage 5，返回 ``05_audio/audio_manifest.json`` 路径。

    ``script`` 为 ``None`` 时从 ``04_script/script.json`` 读取；文件不存在直接报错
    （Stage 5 的输入只能是 Stage 4 的产物，不能凭空造稿）。

    ``voice`` 是显式音色；``voice_cast`` 是角色音色表；``default_voice`` 是兜底音色
    （Patch v3.1 Patch 11 A3）。``series_tts`` / ``characters`` 启用作品级
    四级音色 + 语速路由（Patch v3.2 Patch 13 B2）。
    ``tts_model`` 是当前 TTS 模型名（Patch v3.4 Patch 16），用于跨模型音色兜底。
    ``retry_rounds`` 是失败 beat 的串行补齐轮数（Patch v4.3）。
    ``placeholder_on_failure`` 打开后，失败的 beat 用等长静音占位保住时间轴（Patch v4.3）。
    ``use_cache`` 打开后（Patch v4.16），逐条按「合成指纹」复用 ``05_audio/_cache/``
    里的成品音频；``stats_out`` 会被填上 ``reused`` / ``synthesized`` 两个计数。
    """
    series_root = Path(series_dir)
    script_path = series_root / "episodes" / f"ep_{episode_no:03d}" / "04_script" / "script.json"
    if script is None:
        if not script_path.is_file():
            raise TTSStageError(f"缺少 Stage 4 剧本文件：{script_path}")
        try:
            script = load_model(NarrationScript, script_path)
        except Exception as exc:
            raise TTSStageError(f"剧本文件解析失败：{script_path}：{exc}") from exc

    audio_dir = audio_dir_for(series_root, episode_no)
    metas = await synthesize_episode(
        client,
        script=script,
        audio_dir=audio_dir,
        overrides=overrides,
        voice=voice,
        default_voice=default_voice,
        voice_cast=voice_cast,
        series_tts=series_tts,
        characters=characters,
        concurrency=concurrency,
        retry_rounds=retry_rounds,
        placeholder_on_failure=placeholder_on_failure,
        ffmpeg_bin=ffmpeg_bin,
        trim_silence=trim_silence,
        tts_model=tts_model,
        use_cache=use_cache,
        stats_out=stats_out,
    )

    audio_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = audio_dir / AUDIO_MANIFEST_FILENAME
    payload = [meta.model_dump(mode="json") for meta in metas]
    manifest_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest_path


def load_audio_manifest(audio_dir: str | Path) -> list[AudioClipMeta]:
    """读回音频清单（用 :class:`AudioClipMeta` 校验字段）。"""
    path = Path(audio_dir) / AUDIO_MANIFEST_FILENAME
    if not path.is_file():
        raise TTSStageError(f"音频清单不存在：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise TTSStageError(f"音频清单不是合法 JSON：{path}：{exc}") from exc
    if not isinstance(raw, list):
        raise TTSStageError(f"音频清单必须是 JSON 数组：{path}")
    metas: list[AudioClipMeta] = []
    for index, item in enumerate(raw):
        try:
            metas.append(AudioClipMeta.model_validate(item))
        except Exception as exc:
            raise TTSStageError(f"音频清单第 {index} 条非法：{path}：{exc}") from exc
    return metas
