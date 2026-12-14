"""Patch v4.81：出片「时间轴 × 剧本」同源闸门（全离线）。

真实事故：一条草稿成片**开头凭空多出一句旁白**，而这句在解说词与 TTS 里都不存在。
排查结论（见 ``PATCH_v4.81_RENDER_TIMELINE_GATE.md``）：

* Stage 6 排布时对 ``duration_ms <= 0`` 的音频片段直接 ``continue``——它**既没有画面
  落点也没有字幕**，却仍然留在 ``timeline.audios`` 里；
* Stage 7 混音时用「时间轴 scenes」反推每条旁白的落点，反推不到的片段被**兜底成
  0 秒**——排在清单最前的那条就被塞到**片头**，画面没有、字幕没有、原位置静音，
  而整条链路一句警告都没有。

本文件锁住三条契约：

1. ``core.memory_draft.compute_script_content_hash``：剧本内容指纹，正文 / 目标分镜
   变了指纹就变；
2. Stage 6：零时长音频**不进时间轴**，并把剧本指纹写进 ``timeline.json``；
3. Stage 7：没有落点的音频片段**跳过并计数**（不再兜底 0 秒），出片登记里写明条数；
   时间轴与现盘剧本指纹不一致 → **拒绝出片**。
"""

from __future__ import annotations

import io
import math
import wave
from pathlib import Path

import pytest
from PIL import Image

from core.memory_draft import compute_script_content_hash
from core.schemas import (
    AudioClipMeta,
    CameraMotion,
    EpisodeDigest,
    NarrationScript,
    PanelMeta,
    RenderTimeline,
    ScriptBeat,
    TimelineScene,
    load_model,
    save_model,
)
from stages import s6_timeline, s7_renderer
from stages.s7_parts.s7_audio_mix import _beat_start_map
from stages.s7_parts.s7_filters import RenderError


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
def _beat(beat_id: str, text: str, panels: list[str]) -> ScriptBeat:
    return ScriptBeat(
        beat_id=beat_id,
        narration_text=text,
        tts_text=None,
        speaker_role="narrator",
        target_panel_ids=list(panels),
        speaker_gender="unknown",
        emotion="neutral",
        scene_id="sc_001",
    )


def _script(beats: list[ScriptBeat]) -> NarrationScript:
    return NarrationScript(
        episode_id="ep_001",
        hook_title="第 1 话",
        beats=list(beats),
        episode_digest=EpisodeDigest(
            episode_no=1,
            one_line_hook="钩子",
            summary="梗概",
            keywords=[],
            characters_present=[],
        ),
    )


def _panel(panel_id: str, image_dir: Path) -> PanelMeta:
    image_dir.mkdir(parents=True, exist_ok=True)
    path = image_dir / f"{panel_id}.png"
    Image.new("RGB", (360, 640), (30, 60, 90)).save(path)
    return PanelMeta(
        panel_id=panel_id,
        image_path=str(path),
        width=360,
        height=640,
        aspect_ratio=360 / 640,
        source_slice_range=(0, 640),
        is_tall_panel=False,
    )


def _audio(beat_id: str, duration_ms: int = 1000, pause_after_ms: int = 200) -> AudioClipMeta:
    return AudioClipMeta(
        beat_id=beat_id,
        audio_path=f"05_audio/{beat_id}.wav",
        duration_ms=duration_ms,
        pause_after_ms=pause_after_ms,
    )


def _tone_wav_bytes(seconds: float, rate: int = 44100, freq: float = 440.0) -> bytes:
    total = int(rate * seconds)
    frames = bytearray()
    for index in range(total):
        value = 0.3 * math.sin(2 * math.pi * freq * index / rate)
        frames += int(value * 32767).to_bytes(2, "little", signed=True)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


class _RecordingFFmpeg:
    """替换 ``s7_renderer.run_ffmpeg``：记录命令并造占位产物。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: object) -> str:
        self.calls.append(list(args))
        target = Path(args[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fake")
        return ""

    @property
    def joined(self) -> str:
        return " ".join(" ".join(call) for call in self.calls)


# ---------------------------------------------------------------------------
# 1. 剧本内容指纹
# ---------------------------------------------------------------------------
def test_content_hash_is_stable() -> None:
    script = _script([_beat("b1", "第一句。", ["p_001"])])
    assert compute_script_content_hash(script) == compute_script_content_hash(script)


def test_content_hash_changes_with_narration_text() -> None:
    before = compute_script_content_hash(_script([_beat("b1", "第一句。", ["p_001"])]))
    after = compute_script_content_hash(_script([_beat("b1", "第一句改了。", ["p_001"])]))
    assert before != after


def test_content_hash_changes_with_target_panels() -> None:
    before = compute_script_content_hash(_script([_beat("b1", "第一句。", ["p_001"])]))
    after = compute_script_content_hash(
        _script([_beat("b1", "第一句。", ["p_001", "p_002"])])
    )
    assert before != after


def test_content_hash_changes_with_beat_count() -> None:
    before = compute_script_content_hash(_script([_beat("b1", "第一句。", ["p_001"])]))
    after = compute_script_content_hash(
        _script([_beat("b1", "第一句。", ["p_001"]), _beat("b2", "第二句。", ["p_002"])])
    )
    assert before != after


# ---------------------------------------------------------------------------
# 2. Stage 6：零时长音频不进时间轴 + 写入指纹
# ---------------------------------------------------------------------------
def test_build_timeline_drops_zero_duration_audio(tmp_path: Path) -> None:
    """零时长的音频片段既没有落点也没有字幕，不能留在时间轴里。"""
    panels = [_panel("p_001", tmp_path / "02_panels")]
    script = _script([_beat("b1", "一句。", ["p_001"]), _beat("b2", "零时长。", ["p_001"])])
    timeline = s6_timeline.build_timeline(
        episode_id="ep_001",
        script=script,
        audios=[_audio("b1", 1000), _audio("b2", 0)],
        panels=panels,
    )
    assert [clip.beat_id for clip in timeline.audios] == ["b1"]
    # b2 没有画面落点、也没有字幕——不能出现「有音频条目、没场景」的孤儿。
    scene_beats = {scene.beat_id for scene in timeline.scenes}
    assert scene_beats == {"b1"}
    assert all(clip.beat_id in scene_beats for clip in timeline.audios)


def test_build_timeline_writes_script_hash(tmp_path: Path) -> None:
    panels = [_panel("p_001", tmp_path / "02_panels")]
    script = _script([_beat("b1", "一句。", ["p_001"])])
    timeline = s6_timeline.build_timeline(
        episode_id="ep_001",
        script=script,
        audios=[_audio("b1", 1000)],
        panels=panels,
    )
    assert timeline.script_hash == compute_script_content_hash(script)


# ---------------------------------------------------------------------------
# 3. Stage 7：没有落点的片段不进落点表
# ---------------------------------------------------------------------------
def test_beat_start_map_excludes_clips_without_scene() -> None:
    """没有场景的 beat **不进落点表**——旧实现会兜底成 cursor（首条即 0 秒 = 片头）。"""
    scenes = [
        TimelineScene(
            scene_index=0,
            beat_id="b1",
            panel_id="p_001",
            image_path="02_panels/p_001.png",
            start_ms=0,
            end_ms=1000,
            duration_ms=1000,
            motion=CameraMotion.ZOOM_IN,
        )
    ]
    clips = [_audio("b1", 1000), _audio("b9", 800)]
    starts = _beat_start_map(scenes, clips)
    assert starts == {"b1": 0}
    assert "b9" not in starts


def test_prepare_audio_skips_clip_without_scene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有落点的音频不进混音输入（绝不被放到片头），并计数进 report。"""
    recorder = _RecordingFFmpeg()
    monkeypatch.setattr(s7_renderer, "run_ffmpeg", recorder)

    episode_dir = tmp_path / "episodes" / "ep_001"
    audio_dir = episode_dir / "05_audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    (audio_dir / "b1.wav").write_bytes(_tone_wav_bytes(0.5, freq=300.0))
    (audio_dir / "b9.wav").write_bytes(_tone_wav_bytes(0.5, freq=700.0))

    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=2000,
        scenes=[
            TimelineScene(
                scene_index=0,
                beat_id="b1",
                panel_id="p_001",
                image_path="02_panels/p_001.png",
                start_ms=0,
                end_ms=1000,
                duration_ms=1000,
                motion=CameraMotion.ZOOM_IN,
            )
        ],
        audios=[
            AudioClipMeta(
                beat_id="b1", audio_path="b1.wav", duration_ms=500, pause_after_ms=100
            ),
            # 有音频条目、时间轴里没有对应场景 → 旧实现会兜底到 0 秒（片头）。
            AudioClipMeta(
                beat_id="b9", audio_path="b9.wav", duration_ms=500, pause_after_ms=100
            ),
        ],
        subtitles=[],
    )

    report: dict = {}
    s7_renderer._prepare_audio(
        timeline,
        episode_dir=episode_dir,
        work_dir=tmp_path / "work",
        total_s=2.0,
        bgm_path=None,
        bgm_gain_db=-8.0,
        ffmpeg_bin="ffmpeg",
        enable_sfx=False,
        report=report,
    )
    assert report["audio_without_scene"] == 1
    assert report["audio_beats_without_scene"] == ["b9"]
    # 孤儿的音频文件不进 ffmpeg 输入（更不会出现在片头）。
    assert "b9.wav" not in recorder.joined
    assert "b1.wav" in recorder.joined


# ---------------------------------------------------------------------------
# 4. 同源闸门
# ---------------------------------------------------------------------------
def _write_script(episode_dir: Path, script: NarrationScript) -> Path:
    path = episode_dir / "04_script" / "script.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    save_model(script, path)
    return path


def test_gate_rejects_timeline_from_another_script(tmp_path: Path) -> None:
    """时间轴是上一版剧本的 → 拒绝出片。"""
    episode_dir = tmp_path / "episodes" / "ep_001"
    old_script = _script([_beat("b1", "旧的一句。", ["p_001"])])
    _write_script(episode_dir, old_script)
    stale = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=1000,
        scenes=[],
        audios=[],
        subtitles=[],
        script_hash=compute_script_content_hash(old_script),
    )
    # 剧本已被人工改过（正文变了）→ 指纹不再一致。
    new_script = _script([_beat("b1", "新的一句。", ["p_001"])])
    _write_script(episode_dir, new_script)
    with pytest.raises(RenderError) as excinfo:
        s7_renderer._assert_timeline_matches_script(stale, episode_dir)
    assert "不是同一版" in str(excinfo.value)


def test_gate_allows_matching_script(tmp_path: Path) -> None:
    episode_dir = tmp_path / "episodes" / "ep_001"
    script = _script([_beat("b1", "同一句。", ["p_001"])])
    _write_script(episode_dir, script)
    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=1000,
        scenes=[],
        audios=[],
        subtitles=[],
        script_hash=compute_script_content_hash(script),
    )
    s7_renderer._assert_timeline_matches_script(timeline, episode_dir)


def test_gate_allows_legacy_timeline_without_hash(tmp_path: Path) -> None:
    """旧档时间轴没有指纹 → 只告警放行，历史产物照常能出片。"""
    episode_dir = tmp_path / "episodes" / "ep_001"
    _write_script(episode_dir, _script([_beat("b1", "一句。", ["p_001"])]))
    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=1000,
        scenes=[],
        audios=[],
        subtitles=[],
    )
    assert timeline.script_hash == ""
    s7_renderer._assert_timeline_matches_script(timeline, episode_dir)


def test_gate_allows_when_script_missing(tmp_path: Path) -> None:
    """没有剧本文件可比对 → 放行（不拦历史存档的出片）。"""
    episode_dir = tmp_path / "episodes" / "ep_001"
    timeline = RenderTimeline(
        episode_id="ep_001",
        total_duration_ms=1000,
        scenes=[],
        audios=[],
        subtitles=[],
        script_hash="deadbeefdeadbeef",
    )
    s7_renderer._assert_timeline_matches_script(timeline, episode_dir)


def test_timeline_model_defaults_script_hash_for_legacy_files(tmp_path: Path) -> None:
    """旧 timeline.json（没有 script_hash 字段）照常反序列化，默认空串。"""
    path = tmp_path / "timeline.json"
    path.write_text(
        '{"episode_id": "ep_001", "total_duration_ms": 1000, '
        '"scenes": [], "audios": [], "subtitles": []}',
        encoding="utf-8",
    )
    timeline = load_model(RenderTimeline, path)
    assert timeline.script_hash == ""
