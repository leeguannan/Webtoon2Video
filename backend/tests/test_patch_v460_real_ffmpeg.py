"""Patch v4.60：转场链与动态字幕的**真机 FFmpeg** 验证（slow）。

为什么要有这组用例：转场链是拼字符串拼出来的，单元测试只做「子串包含」断言，
曾经出现过两种**只有真跑 FFmpeg 才会暴露**的语法错误：

1. ``format=yuv420p`` 与 ``xfade=...`` 之间少了逗号 → 拼成 ``format=yuv420pxfade=...``，
   FFmpeg 报 ``Error applying option 'yuv420pxfade' to filter 'format': Option not found``；
2. ``[a][b]settb=AVTB,...,xfade=...`` 写成一个链 → FFmpeg 报
   ``More input link labels specified for filter 'settb' than it has inputs: 2 > 1``。

两种错误的产物在单元测试里都「看起来正常」（字符串里有 xfade、时长也对），
必须由真机跑一次才能拦住。慢档执行（真拉起 ffmpeg 做视频编码）。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.schemas import TimelineScene
from stages.s7_parts.s7_filters import (
    build_transition_chain,
    validate_transition_chain,
)
from stages.s7_parts.s7_motion import probe_libass_support

#: Homebrew 的 ffmpeg-full（keg-only）：带 libass，用于验证 ass= 烧录。
_FFMPEG_FULL = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _ffprobe_bin(ffmpeg_bin: str) -> str:
    candidate = Path(ffmpeg_bin).parent / "ffprobe"
    if candidate.exists():
        return str(candidate)
    return shutil.which("ffprobe") or "ffprobe"


def _scene(index: int, image: Path, *, kind: str = "none", duration_ms: int = 1000):
    return TimelineScene(
        scene_index=index,
        beat_id=f"b{index}",
        panel_id=f"p{index}",
        image_path=str(image),
        start_ms=index * 1000,
        end_ms=index * 1000 + duration_ms,
        duration_ms=duration_ms,
        motion="zoom_in",
        focus_region=None,
        transition_in=kind,
        transition_duration_ms=(250 if kind != "none" else 0),
    )


def _make_panels(tmp_path: Path, count: int) -> list[Path]:
    ffmpeg = _ffmpeg_bin()
    panels: list[Path] = []
    colors = ["0x3050a0", "0xa05030", "0x30a050"]
    for index in range(count):
        target = tmp_path / f"p{index}.png"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={colors[index % len(colors)]}:s=1080x1920:d=1:r=30",
                "-frames:v",
                "1",
                str(target),
            ],
            check=True,
            capture_output=True,
        )
        panels.append(target)
    return panels


def _run_chain(tmp_path: Path, scenes, out_name: str = "out.mp4") -> float:
    """真跑一次 filter_complex，返回输出时长（秒）。"""
    ffmpeg = _ffmpeg_bin()
    chain, out_label = build_transition_chain(scenes, fps=30)
    assert validate_transition_chain(chain) == [], "转场链语法自检未通过"

    args: list[str] = []
    for scene in scenes:
        args += ["-loop", "1", "-t", "1", "-i", scene.image_path]
    target = tmp_path / out_name
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            *args,
            "-filter_complex",
            ";".join(chain),
            "-map",
            f"[{out_label}]",
            "-r",
            "30",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(target),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"ffmpeg 失败：\n{result.stderr[-2000:]}"
    probe = subprocess.run(
        [
            _ffprobe_bin(ffmpeg),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(target),
        ],
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr
    return float(probe.stdout.strip())


@pytest.mark.slow
def test_real_ffmpeg_runs_hard_cut_chain(tmp_path: Path) -> None:
    """历史路径（全硬切 concat）真跑一次。"""
    panels = _make_panels(tmp_path, 3)
    scenes = [_scene(i, panels[i]) for i in range(3)]
    duration = _run_chain(tmp_path, scenes)
    assert duration == pytest.approx(3.0, abs=0.05)


@pytest.mark.slow
def test_real_ffmpeg_runs_mixed_hard_cut_and_xfade(tmp_path: Path) -> None:
    """硬切 + xfade 混合链真跑一次，且总时长一帧不丢（补偿生效）。"""
    panels = _make_panels(tmp_path, 3)
    scenes = [
        _scene(0, panels[0]),
        _scene(1, panels[1]),
        _scene(2, panels[2], kind="fadeblack"),
    ]
    duration = _run_chain(tmp_path, scenes)
    # xfade 会吃掉 0.25s 重叠，但左侧 tpad 补了同样长度 → 总时长仍是 3.0s。
    assert duration == pytest.approx(3.0, abs=0.05)


@pytest.mark.slow
def test_real_ffmpeg_runs_all_xfade_chain(tmp_path: Path) -> None:
    """全部转场（含 fadewhite）真跑一次。"""
    panels = _make_panels(tmp_path, 3)
    scenes = [
        _scene(0, panels[0]),
        _scene(1, panels[1], kind="fadeblack"),
        _scene(2, panels[2], kind="fadewhite"),
    ]
    duration = _run_chain(tmp_path, scenes)
    assert duration == pytest.approx(3.0, abs=0.05)


@pytest.mark.slow
def test_real_ffmpeg_burns_dynamic_ass_with_libass(tmp_path: Path) -> None:
    """ffmpeg-full 真烧录含 ``\\kf`` 的动态字幕（本机无 libass 时跳过）。"""
    ffmpeg = _FFMPEG_FULL
    if not Path(ffmpeg).exists() or not probe_libass_support(ffmpeg):
        pytest.skip("本机没有带 libass 的 ffmpeg-full")

    from core.schemas import SubtitleLine, WordTimestamp
    from core.subtitle_render import build_dynamic_ass, write_ass_file

    text = "真机烧录验证"
    lines = [SubtitleLine(index=1, beat_id="b1", text=text, start_ms=0, end_ms=1500)]
    words = [
        WordTimestamp(text=char, start_ms=index * 150, end_ms=(index + 1) * 150)
        for index, char in enumerate(text)
    ]
    ass = build_dynamic_ass(lines, word_timestamps_by_beat={"b1": words})
    ass_path = write_ass_file(ass, tmp_path / "subtitles.ass")
    assert "\\kf" in ass

    target = tmp_path / "burned.mp4"
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x202020:s=1080x1920:d=3:r=30",
            "-vf",
            f"ass=filename='{ass_path}'",
            "-t",
            "3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(target),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"libass 烧录失败：\n{result.stderr[-2000:]}"
    assert target.exists() and target.stat().st_size > 0


# --------------------------------------------------------------------------
# 语法自检（非 slow）：把两个历史 bug 的形态固化成回归用例
# --------------------------------------------------------------------------


def test_validate_transition_chain_accepts_generated_chain() -> None:
    panels = [Path(f"p{i}.png") for i in range(3)]
    scenes = [
        _scene(0, panels[0]),
        _scene(1, panels[1]),
        _scene(2, panels[2], kind="fadeblack"),
    ]
    chain, _ = build_transition_chain(scenes, fps=30)
    assert validate_transition_chain(chain) == []


def test_validate_transition_chain_catches_missing_comma() -> None:
    """少了逗号 → ``format=yuv420pxfade=...``，必须被自检拦下。"""
    broken = [
        "[s0]settb=AVTB,fps=30,format=yuv420p,tpad=stop_duration=0.250:stop_mode=clone[accpad1]",
        "[accpad1][s1]settb=AVTB,fps=30,format=yuv420pxfade=transition=fadeblack:"
        "duration=0.250:offset=1.000[acc1]",
        "[acc1]null[vcat]",
    ]
    problems = validate_transition_chain(broken)
    assert problems, "滤镜名粘连必须被拦下"
    assert any("粘连" in item for item in problems)


def test_validate_transition_chain_catches_too_many_inputs() -> None:
    """``[a][b]settb=...`` → 单输入滤镜收到 2 个输入，必须被拦下。"""
    broken = [
        "[s0][s1]settb=AVTB,fps=30,format=yuv420p,xfade=transition=fadeblack:"
        "duration=0.250:offset=1.000[acc1]",
    ]
    problems = validate_transition_chain(broken)
    assert problems, "输入数超限必须被拦下"
    assert any("只接受" in item for item in problems)


def test_validate_transition_chain_accepts_single_scene_concat() -> None:
    """单场景话次 → ``concat=n=1``（1 个输入）**合法**，不得误报降级。

    FFmpeg 实测接受 ``concat=n=1``（exit 0）；自检器若把 concat 的输入下限
    写死成 2，单场景话次就会白白打印「降级为硬切」告警并走无效分支。
    """
    single = ["[s0]concat=n=1:v=1:a=0[vcat]"]
    assert validate_transition_chain(single) == []

    # 反过来：n=3 却只喂 2 个输入，仍然必须被拦下。
    broken = ["[s0][s1]concat=n=3:v=1:a=0[vcat]"]
    problems = validate_transition_chain(broken)
    assert problems
    assert any("至少需要 3 个输入" in item for item in problems)

