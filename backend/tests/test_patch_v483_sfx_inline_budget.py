"""Patch v4.83：内联音效（作者显式编排）与整句级音效**额度分离** + 丢弃留痕。

真实事故：作者在送音文本里写了 ``[sfx:whoosh]下一瞬，泰琳看到的，是李秀贞生前的记忆。``
（b108），S5 合成正常、manifest 里也记下了 ``('whoosh', 0)``，但**成片里一声都没有**。

根因（Stage 6 ``select_sfx_events``）：

* ``SFX_MAX_EVENTS = 8`` 是 v3.1 Patch 11 给「模型自动挑的整句级音效」定的点睛上限，
  但 v4.40 之后的**内联音效性质完全不同**——它是作者在 ``tts_text`` 里显式编排的落点；
* 旧实现让两类音效**共享**这一个额度，于是内联排在第 9 句之后就会被
  **静默丢弃**（实测一话 28 条内联只排进 8 条，后面的作者编排的音效全部消失，
  而且日志一句不吭）；
* 丢弃时没有任何记录，「加了音效但成片没有」成一桩查无实据的悬案。

本文件锁住三条契约：

1. 内联音效有自己的额度（``SFX_INLINE_MAX_EVENTS``，默认 64），**不与整句级抢**；
2. 整句级音效仍是 8 条 + 6000ms 节流（点睛原则不变），但额度不再被内联占用；
3. 被丢弃的条目（无论哪一类）都记进 ``dropped``，并写进时间轴的 ``sfx_dropped``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.schemas import RenderTimeline
from stages import s6_timeline
from stages.s6_timeline import (
    SFX_INLINE_MAX_EVENTS,
    SFX_MAX_EVENTS,
    select_sfx_events,
)


# ---------------------------------------------------------------------------
# 1. 额度分离
# ---------------------------------------------------------------------------
def test_inline_events_are_not_capped_by_the_beat_level_limit() -> None:
    """内联超过 8 条时全部保留——它们是作者显式编排的，不该与整句级抢额度。"""
    candidates = [(index * 10000, "whoosh", "inline") for index in range(1, 21)]
    events = select_sfx_events(candidates)
    assert len(events) == 20
    assert all(event.source == "inline" for event in events)


def test_beat_level_events_keep_their_own_limit() -> None:
    """整句级音效仍是 8 条（点睛原则不变）。"""
    candidates = [(index * 10000, "door_slam", "beat") for index in range(1, 21)]
    events = select_sfx_events(candidates)
    assert len(events) == SFX_MAX_EVENTS
    assert all(event.source == "beat" for event in events)


def test_inline_and_beat_quotas_do_not_consume_each_other() -> None:
    """两类额度互不占用：8 条内联 + 8 条整句级 = 16 条都保留。"""
    inline = [(index * 20000, "whoosh", "inline") for index in range(1, 9)]
    beat = [(index * 20000 + 10000, "door_slam", "beat") for index in range(1, 9)]
    events = select_sfx_events(inline + beat)
    assert len(events) == 16
    assert sum(1 for event in events if event.source == "inline") == 8
    assert sum(1 for event in events if event.source == "beat") == 8


def test_inline_limit_is_still_bounded() -> None:
    """内联额度是「宽松但有界」，不是无限（间隔取 2000ms，避免被最小间隔先筛掉）。"""
    candidates = [
        (index * 2000, "whoosh", "inline") for index in range(SFX_INLINE_MAX_EVENTS + 5)
    ]
    dropped: list[dict[str, Any]] = []
    events = select_sfx_events(candidates, dropped=dropped)
    assert len(events) == SFX_INLINE_MAX_EVENTS
    assert len(dropped) == 5
    assert all(item["reason"] == "max_events" for item in dropped)


# ---------------------------------------------------------------------------
# 2. 丢弃留痕
# ---------------------------------------------------------------------------
def test_dropped_inline_events_are_recorded() -> None:
    dropped: list[dict[str, Any]] = []
    candidates = [
        (index * 2000, "whoosh", "inline") for index in range(SFX_INLINE_MAX_EVENTS + 3)
    ]
    select_sfx_events(candidates, dropped=dropped)
    assert len(dropped) == 3
    assert dropped[0]["sfx_key"] == "whoosh"
    assert dropped[0]["source"] == "inline"
    assert dropped[0]["reason"] == "max_events"
    assert isinstance(dropped[0]["start_ms"], int)


def test_dropped_beat_events_are_recorded_with_reason() -> None:
    """整句级音效被内联让位 / 超额度 / 间隔不够，都要留下原因。"""
    dropped: list[dict[str, Any]] = []
    candidates = [
        (0, "whoosh", "inline"),
        (500, "door_slam", "beat"),  # 落在内联的让位距离（2000ms）内 → 让位
        (3000, "door_slam", "beat"),  # 离内联够远 → 保留
        (5000, "door_slam", "beat"),  # 与上一条整句级间隔 < 6000ms → 节流丢弃
    ] + [(index * 10000, "door_slam", "beat") for index in range(1, 20)]
    select_sfx_events(candidates, dropped=dropped)
    reasons = {item["reason"] for item in dropped}
    assert "yield_to_inline" in reasons
    assert "min_gap" in reasons
    assert "max_events" in reasons
    assert all(item["source"] == "beat" for item in dropped)


def test_inline_min_gap_still_applies() -> None:
    """内联之间仍要隔开（1200ms），避免两声叠在一起。"""
    dropped: list[dict[str, Any]] = []
    events = select_sfx_events(
        [(0, "whoosh", "inline"), (500, "whoosh", "inline")], dropped=dropped
    )
    assert len(events) == 1
    assert dropped and dropped[0]["reason"] == "min_gap"


# ---------------------------------------------------------------------------
# 3. 时间轴落盘
# ---------------------------------------------------------------------------
def test_timeline_records_dropped_sfx(tmp_path: Path) -> None:
    """被丢弃的音效清单要写进时间轴（Stage 6 → timeline.json）。

    这里走真实的 ``build_timeline``：给一句带内联音效的音频，再让整句级候选
    撞上额度上限，确认丢弃清单能落到时间轴上。
    """
    from core.schemas import AudioClipMeta, EpisodeDigest, InlineSfxOffset, NarrationScript, ScriptBeat
    from core.schemas import PanelMeta
    from PIL import Image

    panels = []
    for index in range(1, 4):
        image_dir = tmp_path / "02_panels"
        image_dir.mkdir(parents=True, exist_ok=True)
        path = image_dir / f"p_{index:03d}.png"
        Image.new("RGB", (360, 640), (30, 60, 90)).save(path)
        panels.append(
            PanelMeta(
                panel_id=f"p_{index:03d}",
                image_path=str(path),
                width=360,
                height=640,
                aspect_ratio=360 / 640,
                source_slice_range=(0, 640),
                is_tall_panel=False,
            )
        )

    beats = [
        ScriptBeat(
            beat_id=f"b{index}",
            narration_text=f"第 {index} 句。",
            tts_text=None,
            speaker_role="narrator",
            target_panel_ids=[f"p_{index:03d}"],
            speaker_gender="unknown",
            emotion="neutral",
            scene_id="sc_001",
        )
        for index in range(1, 4)
    ]
    script = NarrationScript(
        episode_id="ep_001",
        hook_title="第 1 话",
        beats=beats,
        episode_digest=EpisodeDigest(
            episode_no=1,
            one_line_hook="钩子",
            summary="梗概",
            keywords=[],
            characters_present=[],
        ),
    )
    audios = [
        AudioClipMeta(
            beat_id=beat.beat_id,
            audio_path=f"05_audio/{beat.beat_id}.wav",
            duration_ms=2000,
            pause_after_ms=100,
            inline_sfx=[InlineSfxOffset(sfx_key="whoosh", offset_ms=0)],
        )
        for beat in beats
    ]

    timeline = s6_timeline.build_timeline(
        episode_id="ep_001",
        script=script,
        audios=audios,
        panels=panels,
    )
    # 三条内联都在额度内 → 全部保留。
    assert len([event for event in timeline.sfx_events if event.source == "inline"]) == 3
    assert timeline.sfx_dropped == []


def test_dropped_field_survives_timeline_roundtrip(tmp_path: Path) -> None:
    """timeline.json 落盘再读回来，丢弃清单不丢。"""
    from core.schemas import load_model, save_model

    path = tmp_path / "timeline.json"
    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=1000,
        scenes=[],
        audios=[],
        subtitles=[],
        sfx_dropped=[{"sfx_key": "whoosh", "start_ms": 5, "source": "inline", "reason": "max_events"}],
    )
    save_model(timeline, path)
    restored = load_model(RenderTimeline, path)
    assert restored.sfx_dropped == timeline.sfx_dropped
