"""Patch v4.79：Stage 4 定稿的「本格旁白」注入。

## 解决的问题

Stage 4 的纯字卡契约（v3.2 Patch 12）让白底黑字的寻人启事 / 系统弹窗**整格
不进入画面池**——它一旦被选进候选池就会被念成 PPT 朗读。但这类格子常常正是
剧情关键，人工想单独给它配一句旁白时，连一条 beat 都不存在，无处可改。

这个模块在 S4 定稿之后做一次**确定性注入**（不依赖模型是否听话）：

* 人工写了文字 → 生成/替换一条 beat，``target_panel_ids`` 就是这一格，
  正文**原样使用**，不做任何改写（代词收口在其后执行且豁免人工原文）；
* 人工只标记没写文字 → 由 :func:`generate_marked_narrations` 调一次小模型，
  按该格画面摘要补一句口语解说，再走同样的注入；
* 这一格因此会**作为画面出镜**（S6 按 beat 的画面算时间轴）。

## 为什么放在 S4 末尾而不是拆拍阶段

拆拍阶段的画面池是「模型挑图」的候选，塞进纯字卡等于推翻 v3.2 的契约；
而人工意图是**确定的**——它不需要模型同意。定稿后按分镜序号插一条 beat，
既不动画面池，也不会被顺位校验打回。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.schemas import ScriptBeat
from providers.llm_base import ChatMessage, LLMClient, parse_json_response

logger = logging.getLogger(__name__)

__all__ = [
    "PANEL_NARRATION_PROMPT_FILENAME",
    "generate_marked_narrations",
    "inject_marked_narrations",
    "uncovered_marked_panels",
]

#: 小模型补写用的 Prompt 模板。
PANEL_NARRATION_PROMPT_FILENAME = "panel_narration.md"

#: 本格旁白正文长度上下限（与 :class:`core.schemas.ScriptBeat` 对齐）。
_MIN_TEXT_CHARS = 2
_MAX_TEXT_CHARS = 120


def _prompts_dir() -> Path:
    """``backend/prompts``（本文件在 ``backend/src/stages/s4_parts/``）。"""
    return Path(__file__).resolve().parents[3] / "prompts"


def _load_prompt_template(name: str) -> str:
    return (_prompts_dir() / name).read_text(encoding="utf-8")


def _render(template: str, mapping: Mapping[str, str]) -> str:
    rendered = template
    for key, value in mapping.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def _panel_ids_of(beat: Any) -> list[str]:
    return [str(item) for item in (getattr(beat, "target_panel_ids", ()) or ())]


def _panel_order(panels: Sequence[Any]) -> dict[str, int]:
    """``panel_id → 自然序号``（按 ``vision.panels`` 的顺序）。"""
    order: dict[str, int] = {}
    for index, panel in enumerate(panels or ()):
        panel_id = str(getattr(panel, "panel_id", "") or "")
        if panel_id and panel_id not in order:
            order[panel_id] = index
    return order


def _scene_of_panel(storyboard: Any) -> dict[str, str]:
    """``panel_id → 所属幕``（同一格被编进多幕时取第一个）。"""
    mapping: dict[str, str] = {}
    for scene in getattr(storyboard, "scenes", ()) or ():
        scene_id = str(getattr(scene, "scene_id", "") or "")
        if not scene_id:
            continue
        for panel_id in getattr(scene, "panel_ids", ()) or ():
            mapping.setdefault(str(panel_id), scene_id)
    return mapping


def uncovered_marked_panels(script: Any, marks: Mapping[str, str]) -> list[str]:
    """只标记、没写文字、且**还没有任何 beat 覆盖**的格子（需要小模型补写）。"""
    covered: set[str] = set()
    for beat in getattr(script, "beats", ()) or ():
        covered.update(_panel_ids_of(beat))
    return [
        panel_id
        for panel_id, text in marks.items()
        if not str(text or "").strip() and panel_id not in covered
    ]


def _build_beat(panel_id: str, text: str, scene_id: str | None) -> ScriptBeat:
    return ScriptBeat(
        # 临时 id，注入完成后统一重编号成 b1..bN（与拆拍产物同口径）。
        beat_id=f"pn_{panel_id}",
        narration_text=text,
        tts_text=None,
        speaker_role="narrator",
        target_panel_ids=[panel_id],
        scene_id=scene_id or None,
    )


def _can_replace_sole_beat(beat: Any) -> bool:
    """Patch v4.84：唯一覆盖本格的 beat 是否允许被旁白原文替换。

    人工旁白 / AI 补写都是「旁白」；原来只要本格恰好一条 beat 就整句换掉，
    会把原本是角色台词的对白 beat 静默吞掉。只有旁白 beat（``is_dialogue``
    为假且 ``speaker_role`` 是旁白 / 空）才允许替换，其余一律改为插入新 beat，
    完整保留原角色台词。
    """
    if getattr(beat, "is_dialogue", False):
        return False
    role = str(getattr(beat, "speaker_role", "") or "").strip().lower()
    return role in {"", "narrator", "旁白"}


def _insert_position(
    beats: Sequence[Any], target_order: int, order: Mapping[str, int]
) -> int:
    """第一条「画面序号在本格之后」的 beat 之前；没有则追加到末尾。"""
    for index, beat in enumerate(beats):
        positions = [order[pid] for pid in _panel_ids_of(beat) if pid in order]
        if positions and min(positions) > target_order:
            return index
    return len(beats)


def inject_marked_narrations(
    script: Any,
    marks: Mapping[str, str],
    *,
    panels: Sequence[Any] = (),
    storyboard: Any = None,
    generated: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """把人工标注的旁白注入定稿剧本（就地修改），返回逐格处理结果。

    每个结果的 ``mode``：

    * ``replace``：这条 beat 本来就只讲这一格，正文换成人工文本；
    * ``insert``：新建一条 beat，插在该格序号对应的位置；
    * ``skip``：没有可用文本（只标记但补写失败 / 太短），这一格按原样不动。

    ``generated`` 是「只标记没写字」那一批由小模型补出来的文本，
    人工自己写的文本永远优先。
    """
    marks = dict(marks or {})
    if not marks:
        return []
    generated = dict(generated or {})
    order = _panel_order(panels)
    scene_of_panel = _scene_of_panel(storyboard)
    beats = list(getattr(script, "beats", ()) or ())

    rows: list[dict[str, Any]] = []
    inserted = False
    for panel_id in sorted(marks, key=lambda pid: order.get(pid, len(order))):
        text = str(marks.get(panel_id) or "").strip()
        source = "manual"
        if not text:
            text = str(generated.get(panel_id) or "").strip()
            source = "ai"
        if len(text) < _MIN_TEXT_CHARS:
            rows.append({"panel_id": panel_id, "mode": "skip", "source": source})
            continue
        if len(text) > _MAX_TEXT_CHARS:
            # 剧本正文有 120 字上限（一条 beat 就是一句解说）：截断但显式记录，
            # 人工在检视器里仍能看到自己写的全文。
            text = text[:_MAX_TEXT_CHARS]
            logger.warning(
                "本格旁白超过 %d 字，已按上限截断：%s", _MAX_TEXT_CHARS, panel_id
            )
        # 只有「恰好一条 beat、它只讲这一格、且它是旁白 beat」才换正文
        # （否则同一格被讲两遍，或角色台词被静默吞掉）。
        # 真实话次里一格常有多条独占 beat（一句台词一条），这时换掉第一条会
        # 静默吞掉原解说——所以多条时改成插入，原有句子一句不动。
        # Patch v4.84：即使恰好一条，若它是对白 / 角色台词 beat（非旁白；
        # 注： ScriptBeat 当前没有 is_dialogue 字段，保护实际由 speaker_role
        # 白名单承担，is_dialogue 兼容未来字段），也不允许替换——改为插入
        # 新旁白 beat，原角色台词原样保留。
        sole_beats = [beat for beat in beats if _panel_ids_of(beat) == [panel_id]]
        sole = (
            sole_beats[0]
            if len(sole_beats) == 1 and _can_replace_sole_beat(sole_beats[0])
            else None
        )
        if sole is not None:
            sole.narration_text = text
            sole.tts_text = None
            rows.append(
                {"panel_id": panel_id, "mode": "replace", "source": source, "text": text}
            )
            continue
        target_order = order.get(panel_id, len(order))
        insert_at = _insert_position(beats, target_order, order)
        beats.insert(
            insert_at, _build_beat(panel_id, text, scene_of_panel.get(panel_id))
        )
        inserted = True
        rows.append(
            {"panel_id": panel_id, "mode": "insert", "source": source, "text": text}
        )

    if inserted:
        # 与拆拍产物同口径重编号：新增句子不能再靠下标对不上（Patch v4.39 契约）。
        for index, beat in enumerate(beats, start=1):
            beat.beat_id = f"b{index}"
    if rows:
        script.beats = beats
    return rows


def _format_marked_panels(
    panel_ids: Sequence[str], panel_map: Mapping[str, Any]
) -> str:
    """给补写 Prompt 用的分镜清单（只列被标注的格子）。"""
    lines: list[str] = []
    for panel_id in panel_ids:
        panel = panel_map.get(panel_id)
        if panel is None:
            lines.append(f"- {panel_id}：（找不到这一格）")
            continue
        parts = [f"- {panel_id}："]
        if getattr(panel, "is_pure_text_card", False):
            parts.append("[纯字卡]")
        summary = str(getattr(panel, "scene_summary", "") or "").strip()
        parts.append(summary or "（无画面描述）")
        dialogues = [
            f"{getattr(item, 'speaker_guess', '')}：{getattr(item, 'text', '')}"
            for item in (getattr(panel, "dialogues", ()) or ())
            if str(getattr(item, "text", "") or "").strip()
        ]
        if dialogues:
            parts.append("｜台词：" + "；".join(dialogues))
        lines.append("".join(parts))
    return "\n".join(lines)


async def generate_marked_narrations(
    client: LLMClient | None,
    *,
    model: str,
    panel_ids: Sequence[str],
    panel_map: Mapping[str, Any],
    series_title: str = "",
    episode_no: int = 0,
    context_hint: str = "",
    temperature: float = 0.6,
    max_tokens: int = 800,
) -> dict[str, str]:
    """为「只标记要讲、没写文字」的格子各补一句解说，返回 ``{panel_id: 文本}``。

    一次调用覆盖全部待补格子（通常 1~5 格）。任何失败都返回空字典并把原因
    写进日志——补写是锦上添花，绝不能因为它让整话剧本写不出来。
    """
    if client is None or not model or not panel_ids:
        return {}
    try:
        template = _load_prompt_template(PANEL_NARRATION_PROMPT_FILENAME)
    except Exception as exc:  # noqa: BLE001 - 模板缺失不应阻断 S4
        logger.warning("本格旁白补写模板读取失败，跳过补写：%s", exc)
        return {}
    prompt = _render(
        template,
        {
            "SERIES_TITLE": series_title or "未知作品",
            "EPISODE_NO": str(episode_no),
            "PANELS": _format_marked_panels(panel_ids, panel_map),
            "CONTEXT_HINT": context_hint.strip() or "（没有额外上下文）",
        },
    )
    try:
        response = await client.chat(
            [ChatMessage(role="user", content=prompt)],
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        payload = parse_json_response(
            str(getattr(response, "content", "") or ""),
            finish_reason=str(getattr(response, "finish_reason", "") or ""),
        )
    except Exception as exc:  # noqa: BLE001 - 模型抖动不该毁掉定稿
        logger.warning("本格旁白补写失败（按没有补写继续）：%s", exc)
        return {}
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("narrations")
    if isinstance(raw, list):
        # 兼容「数组 + panel_id」的写法。
        raw = {
            str(item.get("panel_id") or ""): item.get("text")
            for item in raw
            if isinstance(item, dict)
        }
    if not isinstance(raw, Mapping):
        return {}
    wanted = {str(pid) for pid in panel_ids}
    out: dict[str, str] = {}
    for key, value in raw.items():
        panel_id = str(key or "").strip()
        text = str(value or "").strip()
        if panel_id in wanted and len(text) >= _MIN_TEXT_CHARS:
            out[panel_id] = text[: _MAX_TEXT_CHARS]
    return out
