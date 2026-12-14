"""PATCH v4.67 —— 单话「AI 发布文案」（标题 / 介绍文案 / 发布标签）。

这一层是**发布阶段**的交付物，**不参与渲染链路**：Stage 4~7 的任何产物都不依赖它，
读不到 / 坏档一律安全降级（``None``），绝不阻断话次列表与详情读取。

设计约束（跨题材通用）：

* 本模块里的**兜底词池、清洗规则、Prompt 变量**都不含任何单部作品名、
  角色名或固定流派标签——一切内容都由「本话真实剧本」推导；
* 模型输出**永远**被归一化成「标签数 >= 4」的形状，哪怕模型只给了 0 个标签；
* 落盘走既有原子写盘（:func:`core.io_utils.write_json_atomic`）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from core.character_unify import is_generic_alias_candidate
from core.io_utils import write_json_atomic
from core.pronoun_guard import sanitize_text
from core.schemas import (
    EpisodePublishCopy,
    EpisodeStoryDraft,
    NarrationScript,
    StoryBibleV2,
    load_model,
)
from providers.llm_base import ChatMessage, LLMClient, parse_json_response

__all__ = [
    "FALLBACK_TAGS",
    "MAX_TAG_COUNT",
    "MIN_TAG_COUNT",
    "PUBLISH_COPY_FILENAME",
    "PUBLISH_COPY_PROMPT_FILENAME",
    "PublishCopyError",
    "build_episode_script_context",
    "build_series_context",
    "ensure_minimum_tags",
    "export_publish_copy_text",
    "generate_publish_copy",
    "load_publish_copy",
    "load_publish_copy_prompt",
    "normalize_publish_copy",
    "normalize_tags",
    "publish_copy_path",
    "render_publish_copy_prompt",
    "save_publish_copy",
]


class PublishCopyError(RuntimeError):
    """发布文案相关的业务错误（缺剧本 / 模板缺失 / 模型输出不合法）。"""


#: 落盘文件名（与 ``render_options.json`` 同级：``episodes/ep_XXX/``）。
PUBLISH_COPY_FILENAME = "publish_copy.json"

#: 全局 Prompt 模板文件名（``backend/prompts/``）。
PUBLISH_COPY_PROMPT_FILENAME = "publish_copy.md"

#: 发布标签的硬下限 / 上限。
MIN_TAG_COUNT = 4
MAX_TAG_COUNT = 8

#: 单个标签的字数区间（不含前导 ``#``）。
MIN_TAG_LENGTH = 2
MAX_TAG_LENGTH = 8

#: 跨题材通用兜底标签词池。
#:
#: 这里**只描述内容形态与观看体验**（漫画 / 漫剧 / 剧情 / 悬念 / 高能 / 追更），
#: 不含任何作品名、角色名或具体流派标签，因此对任何题材都成立。
FALLBACK_TAGS: tuple[str, ...] = (
    "漫画解说",
    "二次元漫剧",
    "剧情向",
    "悬念反转",
    "高能名场面",
    "追更必看",
)

#: 生成时给模型的系统角色说明（保持极短，细则全在 Prompt 模板里）。
PUBLISH_COPY_SYSTEM_PROMPT = (
    "你是漫画解说号的发布编辑。你只依据用户提供的本话剧本原文，"
    "输出严格 JSON 的发布标题、介绍文案与发布标签，不做任何额外解释。"
)


#: 成对包裹的引号 / 书名号（清洗标题与简介的首尾时剥掉）。
_WRAPPING_QUOTES = "\"'“”‘’《》「」『』"

#: 前导 ``#``（可能连续多个）。
_LEADING_HASH_RE = re.compile(r"^#+\s*")
#: 标签里的任意空白（标签必须是「纯词条」）。
_WHITESPACE_RE = re.compile(r"\s+")


def _prompts_dir() -> Path:
    """提示词模板目录（``backend/prompts/``）。"""
    return Path(__file__).resolve().parents[2] / "prompts"


def episode_character_names(
    episode_dir: Path | str,
) -> tuple[list[str], dict[str, str]]:
    """Patch v4.78：从本话定稿剧本里取出「可点名的角色」与性别表。

    发布文案也要点名（用户 2026-12 决策）：观众刷到标题/简介时，「她被赶出
    病房」远不如「恩彗被赶出病房」看得懂。候选来自剧本的 ``character_updates``
    与 ``characters_present``，缺剧本时返回空（那就只告警、不替换）。
    """
    path = Path(episode_dir) / "04_script" / "script.json"
    if not path.is_file():
        return [], {}
    try:
        script = load_model(NarrationScript, path)
    except Exception:  # noqa: BLE001 - 坏档不阻断文案生成
        return [], {}
    names: list[str] = []
    genders: dict[str, str] = {}
    for item in list(script.character_updates or []) + list(
        script.episode_digest.characters_present or []
    ):
        name = str(getattr(item, "name", "") or "").strip()
        gender = str(getattr(item, "gender", "") or "").strip().lower()
        if not name:
            # characters_present 是纯名字列表。
            name = str(item or "").strip()
        if not name or name in names:
            continue
        names.append(name)
        if gender in {"male", "female"}:
            genders[name] = gender
    return names, genders


def publish_copy_path(episode_dir: Path | str) -> Path:
    """本话发布文案的落盘路径（``episodes/ep_XXX/publish_copy.json``）。"""
    return Path(episode_dir) / PUBLISH_COPY_FILENAME


def load_publish_copy(episode_dir: Path | str) -> EpisodePublishCopy | None:
    """读取本话发布文案。

    缺档 / 坏 JSON / 字段非法一律返回 ``None``——**绝不抛异常**，
    保证话次列表与详情接口不会因为发布文案而整体失败。
    """
    path = publish_copy_path(episode_dir)
    try:
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return EpisodePublishCopy.model_validate(payload)
    except ValidationError:
        return None


def save_publish_copy(
    episode_dir: Path | str, publish_copy: EpisodePublishCopy
) -> Path:
    """原子落盘本话发布文案，返回目标路径。"""
    path = publish_copy_path(episode_dir)
    write_json_atomic(path, publish_copy.model_dump())
    return path


def _strip_wrapping_quotes(text: str) -> str:
    """剥掉首尾成对包裹的引号 / 书名号。"""
    value = text.strip()
    while (
        len(value) >= 2
        and value[0] in _WRAPPING_QUOTES
        and value[-1] in _WRAPPING_QUOTES
    ):
        value = value[1:-1].strip()
    return value


def normalize_publish_title(raw: Any) -> str:
    """标题清洗：去首尾空白与包裹引号。"""
    return _strip_wrapping_quotes(str(raw or "")).strip()


def normalize_publish_summary(raw: Any) -> str:
    """简介清洗：去首尾空白与包裹引号。"""
    return _strip_wrapping_quotes(str(raw or "")).strip()


def normalize_tags(raw: Any) -> list[str]:
    """标签清洗：剥前导 ``#``、去空白、去重保序、超长截断、过短丢弃。

    * 模型可能给 ``"#"``、``"# 标签"``、``"标签 "``、``"#标签 #标签"`` 等脏形状；
    * 重复项按**大小写不敏感**去重，保留首次出现的顺序；
    * 单条超过 8 字截断，低于 2 字丢弃。
    """
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    items: list[str] = []
    for entry in raw:
        if entry is None:
            continue
        value = entry if isinstance(entry, str) else str(entry)
        value = _LEADING_HASH_RE.sub("", value.strip())
        value = _WHITESPACE_RE.sub("", value)
        value = _strip_wrapping_quotes(value)
        value = _LEADING_HASH_RE.sub("", value)
        if not value:
            continue
        if len(value) > MAX_TAG_LENGTH:
            value = value[:MAX_TAG_LENGTH]
        if len(value) < MIN_TAG_LENGTH:
            continue
        if any(value.lower() == existing.lower() for existing in items):
            continue
        items.append(value)
        if len(items) >= MAX_TAG_COUNT:
            break
    return items


def ensure_minimum_tags(tags: list[str]) -> list[str]:
    """标签不足 4 个时用跨题材通用兜底词池补齐（上限 8 个）。"""
    result = [tag for tag in tags if tag]
    seen = {tag.lower() for tag in result}
    for fallback in FALLBACK_TAGS:
        if len(result) >= MIN_TAG_COUNT or len(result) >= MAX_TAG_COUNT:
            break
        if fallback.lower() in seen:
            continue
        result.append(fallback)
        seen.add(fallback.lower())
    return result[:MAX_TAG_COUNT]


def normalize_publish_copy(payload: Any, *, model: str = "") -> EpisodePublishCopy:
    """把模型返回的原始 payload 归一化成 :class:`EpisodePublishCopy`。

    **任何形状的输入都不抛异常**：不是 dict / ``tags`` 不是数组 / 标签不足 4 个，
    只会退化成一个「标题为空、标签已兜底」的安全对象。
    """
    data = payload if isinstance(payload, dict) else {}
    tags = ensure_minimum_tags(normalize_tags(data.get("tags")))
    return EpisodePublishCopy(
        title=normalize_publish_title(data.get("title")),
        summary=normalize_publish_summary(data.get("summary")),
        tags=tags,
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        model=str(model or ""),
        edited_by_user=False,
    )


def load_publish_copy_prompt() -> str:
    """读取发布文案 Prompt 模板（``backend/prompts/publish_copy.md``）。"""
    path = _prompts_dir() / PUBLISH_COPY_PROMPT_FILENAME
    if not path.is_file():
        raise PublishCopyError(f"发布文案提示词模板缺失：{path}")
    return path.read_text(encoding="utf-8")


def render_publish_copy_prompt(template: str, mapping: dict[str, str]) -> str:
    """把模板中的 ``{{TOKEN}}`` 占位符替换为实际内容。"""
    rendered = template
    for key, value in mapping.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def build_episode_script_context(episode_dir: Path | str) -> str:
    """读取本话剧本，渲染成给发布文案模型的正文素材。

    只取**本话已发生**的内容：本话标题 / 一句话钩子 / 概要 / 关键词 /
    逐句解说 / 故事初稿的 ``hook_opening`` 与章节标题。
    绝不喂入后续话次的摘要（那是剧透）。
    """
    episode_dir = Path(episode_dir)
    script_path = episode_dir / "04_script" / "script.json"
    if not script_path.is_file():
        raise PublishCopyError("该话还没有 Stage 4 剧本，请先生成脚本")
    try:
        script = load_model(NarrationScript, script_path)
    except Exception as exc:  # noqa: BLE001 - 坏档按「没有剧本」处理
        raise PublishCopyError(f"读取本话剧本失败：{exc}") from exc
    if not script.beats:
        raise PublishCopyError("该话还没有 Stage 4 剧本，请先生成脚本")

    lines: list[str] = []
    hook_title = str(script.hook_title or "").strip()
    if hook_title:
        lines.append(f"本话标题：{hook_title}")
    digest = script.episode_digest
    one_line_hook = str(digest.one_line_hook or "").strip()
    if one_line_hook:
        lines.append(f"一句话钩子：{one_line_hook}")
    digest_summary = str(digest.summary or "").strip()
    if digest_summary:
        lines.append(f"本话概要：{digest_summary}")
    keywords = [str(item).strip() for item in digest.keywords if str(item).strip()]
    if keywords:
        lines.append("关键词：" + "、".join(keywords))
    for index, beat in enumerate(script.beats, start=1):
        narration = str(beat.narration_text or "").strip()
        if narration:
            lines.append(f"{index}. {narration}")

    # 故事初稿只取「钩子 + 章节标题」：足以让模型知道本话的推进节奏，
    # 又不会把长篇正文灌进上下文。
    draft_path = episode_dir / "04_script" / "story_draft.json"
    if draft_path.is_file():
        try:
            draft = load_model(EpisodeStoryDraft, draft_path)
        except Exception:  # noqa: BLE001 - 辅助素材缺失不影响生成
            draft = None
        if draft is not None:
            hook_opening = str(draft.hook_opening or "").strip()
            if hook_opening:
                lines.append(f"开篇钩子：{hook_opening}")
            chapter_titles = [
                str(chapter.chapter_title or "").strip()
                for chapter in draft.chapters
                if str(chapter.chapter_title or "").strip()
            ]
            if chapter_titles:
                lines.append(
                    "章节：\n" + "\n".join(f"- {title}" for title in chapter_titles)
                )
    return "\n".join(lines)


def build_series_context(series_dir: Path | str, *, series_title: str = "") -> str:
    """作品级背景概要。

    只取作品名与整体风格，**不含任何话次摘要**——记忆库里存着后续话次的情节，
    喂给发布文案模型会直接导致剧透。
    """
    title = str(series_title or "").strip()
    narration_style = ""
    bible_path = Path(series_dir) / "story_bible.json"
    if bible_path.is_file():
        try:
            bible = load_model(StoryBibleV2, bible_path)
        except Exception:  # noqa: BLE001 - 记忆库异常不影响生成
            bible = None
        if bible is not None:
            title = title or str(bible.series_title or "").strip()
            narration_style = str(bible.narration_style or "").strip()
    parts: list[str] = []
    if title:
        parts.append(f"作品名：{title}")
    if narration_style:
        parts.append(f"整体风格：{narration_style}")
    return "\n".join(parts)


async def generate_publish_copy(
    client: LLMClient | None,
    *,
    model: str,
    series_title: str,
    episode_no: int,
    series_context: str,
    episode_script: str,
    character_names: Sequence[str] = (),
    character_genders: Mapping[str, str] | None = None,
    temperature: float = 0.6,
    max_tokens: int = 1600,
) -> EpisodePublishCopy:
    """调用 LLM 生成发布文案（返回前已完成归一化，标签数恒 ``>= 4``）。"""
    if client is None:
        raise PublishCopyError("当前没有可用的 LLM 客户端，无法生成发布文案")
    model_name = str(model or "").strip()
    if not model_name:
        raise PublishCopyError("当前没有配置可用的文案模型，无法生成发布文案")

    template = load_publish_copy_prompt()
    prompt = render_publish_copy_prompt(
        template,
        {
            "SERIES_TITLE": series_title or "（未命名作品）",
            "EPISODE_NO": str(episode_no),
            "SERIES_CONTEXT": series_context or "（无额外背景资料）",
            "EPISODE_SCRIPT": episode_script or "（无剧本内容）",
        },
    )
    messages = [
        ChatMessage(role="system", content=PUBLISH_COPY_SYSTEM_PROMPT),
        ChatMessage(role="user", content=prompt),
    ]
    response = await client.chat(
        messages, model=model_name, temperature=temperature, max_tokens=max_tokens
    )
    try:
        payload = parse_json_response(
            response.text, finish_reason=str(getattr(response, "finish_reason", ""))
        )
    except Exception as exc:  # noqa: BLE001 - 模型输出不合法统一转业务错误
        raise PublishCopyError(f"模型返回的发布文案不是合法 JSON：{exc}") from exc
    publish_copy = normalize_publish_copy(payload, model=model_name)
    # Patch v4.78：标题 / 简介里的裸代词按候选角色点名（唯一可确定才换）。
    if character_names:
        updates: dict[str, str] = {}
        for attr in ("title", "summary"):
            text = str(getattr(publish_copy, attr, "") or "")
            if not text:
                continue
            new_text, report = sanitize_text(
                text,
                candidates=list(character_names),
                genders=character_genders,
                field_name=f"publish_copy.{attr}",
                # 描写型称呼（金发短发男子 / 警察）只挡不换：标题里写它比写「她」更糟。
                replaceable=lambda name: not is_generic_alias_candidate(name),
            )
            if report.changed:
                updates[attr] = new_text
        if updates:
            publish_copy = publish_copy.model_copy(update=updates)
    return publish_copy


def export_publish_copy_text(publish_copy: EpisodePublishCopy) -> str:
    """导出可直接粘贴到平台的纯文本：标题 + 空行 + 简介 + 空行 + ``#标签`` 行。"""
    tags_line = " ".join(f"#{tag}" for tag in publish_copy.tags)
    blocks = [
        str(publish_copy.title or "").strip(),
        "",
        str(publish_copy.summary or "").strip(),
        "",
        tags_line,
    ]
    return "\n".join(blocks).strip() + "\n"
