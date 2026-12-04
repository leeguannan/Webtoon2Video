"""Patch v4.60：动态逐字高亮字幕（ASS）。

覆盖 ``core.subtitle_render.build_dynamic_ass`` 的两条产出路径：

* ``pysubs2`` 可用 → 走 ``pysubs2.SSAFile`` 分支（用最小 API 替身覆盖，
  不需要联网安装依赖）；
* ``pysubs2`` 缺失 → 自动回退到等价的纯 Python ASS 生成实现。

同时覆盖逐字扫色切分、中文避头尾禁则、原子写盘与字体缺失降级。
全部用例离线运行：不下载字体、不联网。
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import subtitle_render

# --------------------------------------------------------------------------
# 解析辅助
# --------------------------------------------------------------------------

_DIALOGUE_RE = re.compile(
    r"^Dialogue: (?P<layer>-?\d+),(?P<start>[\d:.]+),(?P<end>[\d:.]+),"
    r"(?P<style>[^,]*),(?P<name>[^,]*),(?P<ml>-?\d+),(?P<mr>-?\d+),(?P<mv>-?\d+),"
    r"(?P<effect>[^,]*),(?P<text>.*)$"
)

_BLOCK_RE = re.compile(r"\{[^}]*\}")


def _dialogues(ass_text: str) -> list[dict[str, str]]:
    """解析 ASS 文本里的所有 Dialogue 行。"""
    rows: list[dict[str, str]] = []
    for raw in ass_text.splitlines():
        if not raw.startswith("Dialogue:"):
            continue
        match = _DIALOGUE_RE.match(raw)
        assert match is not None, raw
        row = match.groupdict()
        # pysubs2 1.x 会在行尾追加 ``Marked=0``，这里剥掉以便断言正文。
        row["text"] = re.sub(r",?\s*Marked=\d+$", "", row["text"])
        rows.append(row)
    return rows


def _cs(stamp: str) -> int:
    """``H:MM:SS.cc`` → 厘秒。"""
    hours, minutes, rest = stamp.split(":")
    seconds, centis = rest.split(".")
    return (
        int(hours) * 360000 + int(minutes) * 6000 + int(seconds) * 100 + int(centis)
    )


def _plain(text: str) -> str:
    """去掉 ASS 样式块（``{...}``），保留 ``\\N`` 换行。"""
    return _BLOCK_RE.sub("", text)


# --------------------------------------------------------------------------
# 假字体 / 假 pysubs2
# --------------------------------------------------------------------------


class _FakeFont:
    """只实现 ``wrap_text`` 需要的 ``getlength``：每字符固定宽度。

    用固定宽度才能让「折行落点」在测试里完全确定，不依赖本机字体。
    """

    def __init__(self, char_width: float = 100.0) -> None:
        self.char_width = float(char_width)

    def getlength(self, text: str) -> float:
        return self.char_width * len(text or "")


class _FakeColor:
    """``pysubs2.ASSColor`` 替身。"""

    def __init__(self, r: int = 0, g: int = 0, b: int = 0, a: int = 0) -> None:
        self.r = int(r)
        self.g = int(g)
        self.b = int(b)
        self.a = int(a)

    def __str__(self) -> str:
        return "&H%02X%02X%02X%02X&" % (self.a, self.b, self.g, self.r)


class _FakeStyle:
    """``pysubs2.SSAStyle`` 替身。"""

    def __init__(self) -> None:
        self.fontname = ""
        self.fontsize = 0
        self.primarycolor = _FakeColor()
        self.secondarycolor = _FakeColor()
        self.outlinecolor = _FakeColor()
        self.backcolor = _FakeColor()
        self.outline = 0.0
        self.shadow = 0.0
        self.alignment = 0
        self.marginl = 0
        self.marginr = 0
        self.marginv = 0


class _FakeEvent:
    """``pysubs2.Event`` 替身（毫秒整数时间）。"""

    def __init__(
        self, start: object = 0, end: object = 0, text: str = "", style: str = "Default"
    ) -> None:
        self.start = start
        self.end = end
        self.text = text
        self.style = style


class _FakeEventDelta(_FakeEvent):
    """``pysubs2.Event`` 替身（pysubs2 1.x 的 ``timedelta`` 时间）。"""

    def __init__(
        self,
        start: object = timedelta(),
        end: object = timedelta(),
        text: str = "",
        style: str = "Default",
    ) -> None:
        super().__init__(start=start, end=end, text=text, style=style)


def _fake_timestamp(value: object) -> str:
    """毫秒整数 / ``timedelta`` → ``H:MM:SS.cc``。"""
    if isinstance(value, timedelta):
        total_ms = int(value.total_seconds() * 1000)
    else:
        total_ms = int(value)
    total_cs = max(0, total_ms // 10)
    hours, rest = divmod(total_cs, 360000)
    minutes, rest = divmod(rest, 6000)
    seconds, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


class _FakeSSAFile:
    """``pysubs2.SSAFile`` 替身（能序列化回标准 ASS 文本）。"""

    def __init__(self) -> None:
        self.info: dict[str, object] = {}
        self.styles: dict[str, _FakeStyle] = {"Default": _FakeStyle()}
        self.events: list[_FakeEvent] = []

    def __str__(self) -> str:
        style = self.styles.get("Default") or _FakeStyle()
        lines = [
            "[Script Info]",
            "ScriptType: %s" % self.info.get("ScriptType", "v4.00+"),
            "PlayResX: %s" % self.info.get("PlayResX", 384),
            "PlayResY: %s" % self.info.get("PlayResY", 288),
            "ScaledBorderAndShadow: %s" % self.info.get("ScaledBorderAndShadow", "yes"),
            "WrapStyle: %s" % self.info.get("WrapStyle", 0),
            "YCbCr Matrix: %s" % self.info.get("YCbCr Matrix", "TV.709"),
            "",
            "[V4+ Styles]",
            (
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
                "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                "Alignment, MarginL, MarginR, MarginV, Encoding"
            ),
            (
                f"Style: Default,{style.fontname},{style.fontsize},"
                f"{style.primarycolor},{style.secondarycolor},"
                f"{style.outlinecolor},{style.backcolor},0,0,0,0,100,100,0,0,1,"
                f"{style.outline:g},{style.shadow:g},{style.alignment},"
                f"{style.marginl},{style.marginr},{style.marginv},1"
            ),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV,"
            " Effect, Text",
        ]
        for event in self.events:
            lines.append(
                f"Dialogue: 0,{_fake_timestamp(event.start)},"
                f"{_fake_timestamp(event.end)},{event.style},,0,0,0,,{event.text}"
            )
        return "\n".join(lines) + "\n"


class _FakePysubs2(SimpleNamespace):
    """``pysubs2`` 模块替身（记录是否真的走了 pysubs2 分支）。"""

    def __init__(self, *, timedelta_times: bool = False) -> None:
        super().__init__(
            Event=_FakeEventDelta if timedelta_times else _FakeEvent,
            ASSColor=_FakeColor,
            SSAStyle=_FakeStyle,
        )
        self.ssa_file_calls = 0

    def SSAFile(self) -> _FakeSSAFile:  # noqa: N802 - 模拟第三方 API 命名
        self.ssa_file_calls += 1
        return _FakeSSAFile()


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def fake_font(monkeypatch: pytest.MonkeyPatch) -> None:
    """用固定宽度假字体接管折行，折行落点完全确定。"""
    monkeypatch.setattr(
        subtitle_render, "resolve_font_path", lambda font_name: Path("/fake/font.ttf")
    )
    monkeypatch.setattr(
        subtitle_render, "load_font", lambda font_path, font_size: _FakeFont()
    )


def _lines() -> list[subtitle_render.SubtitleLine]:
    return [
        subtitle_render.SubtitleLine(
            index=0,
            beat_id="beat-1",
            text="你好世界",
            start_ms=1000,
            end_ms=2500,
        ),
        subtitle_render.SubtitleLine(
            index=1,
            beat_id="beat-2",
            text="第二句",
            start_ms=4000,
            end_ms=5200,
        ),
    ]


def _words() -> list[subtitle_render.WordTimestamp]:
    return [
        subtitle_render.WordTimestamp(text="你", start_ms=0, end_ms=350),
        subtitle_render.WordTimestamp(text="好", start_ms=350, end_ms=700),
        subtitle_render.WordTimestamp(text="世", start_ms=700, end_ms=1050),
        subtitle_render.WordTimestamp(text="界", start_ms=1050, end_ms=1400),
    ]


# --------------------------------------------------------------------------
# 1. 无字级时间戳 → 退化整句事件
# --------------------------------------------------------------------------


def test_without_word_timestamps_emits_plain_event(fake_font: None) -> None:
    ass = subtitle_render.build_dynamic_ass(_lines())

    assert "\\kf" not in ass
    assert subtitle_render.dynamic_ass_has_karaoke(ass) is False
    fade = "{\\fad(%d,%d)}" % (
        subtitle_render.ASS_DYNAMIC_FADE_MS,
        subtitle_render.ASS_DYNAMIC_FADE_MS,
    )
    assert fade in ass
    assert "[Script Info]" in ass
    assert "[V4+ Styles]" in ass
    assert "[Events]" in ass
    assert "Style: Default," in ass

    rows = _dialogues(ass)
    assert len(rows) == 2
    assert rows[0]["start"] == "0:00:01.00"
    assert rows[0]["end"] == "0:00:02.50"
    assert rows[1]["start"] == "0:00:04.00"
    assert rows[1]["end"] == "0:00:05.20"
    # 整句正文不丢字
    assert _plain(rows[0]["text"]).replace(r"\N", "") == "你好世界"


# --------------------------------------------------------------------------
# 2 & 3. 有字级时间戳 → 逐字扫色，且事件时长不变
# --------------------------------------------------------------------------


def test_with_word_timestamps_emits_karaoke_and_keeps_duration(
    fake_font: None,
) -> None:
    lines = _lines()
    ass = subtitle_render.build_dynamic_ass(
        lines, word_timestamps_by_beat={"beat-1": _words()}
    )

    assert subtitle_render.dynamic_ass_has_karaoke(ass) is True
    rows = _dialogues(ass)
    assert len(rows) == 2

    # 切分不改变时长：Start/End 恒等于字幕行的 start_ms/end_ms
    assert rows[0]["start"] == "0:00:01.00"
    assert rows[0]["end"] == "0:00:02.50"
    assert (_cs(rows[0]["end"]) - _cs(rows[0]["start"])) * 10 == 2500 - 1000

    # 逐字切分数量 == 字级时间戳条数
    assert rows[0]["text"].count("{\\kf") == len(_words())

    # 切分后正文与原句逐字一致（不丢字、不改字）
    assert _plain(rows[0]["text"]).replace(r"\N", "") == "你好世界"

    # 没有字级时间戳的 beat 仍然走普通整句（不产 \kf）
    assert "\\kf" not in rows[1]["text"]


def test_karaoke_durations_follow_word_timestamps(fake_font: None) -> None:
    lines = [_lines()[0]]
    ass = subtitle_render.build_dynamic_ass(
        lines, word_timestamps_by_beat={"beat-1": _words()}
    )
    text = _dialogues(ass)[0]["text"]
    durations = [int(value) for value in re.findall(r"\{\\kf(\d+)\}", text)]
    # 每个字一段，时长（厘秒）= 「上一词结束 → 本词结束」
    assert durations == [35, 35, 35, 35]
    assert sum(durations) == 140


# --------------------------------------------------------------------------
# 4. 中文避头尾禁则
# --------------------------------------------------------------------------


def test_chinese_kinsoku_keeps_punctuation_off_line_start(fake_font: None) -> None:
    lines = [
        subtitle_render.SubtitleLine(
            index=0, beat_id="beat-1", text="这是文字。", start_ms=0, end_ms=1000
        )
    ]
    # 可用宽度 = width - 2 * margin_h = 600 - 160 = 440（每字 100px → 每行 4 字）
    ass = subtitle_render.build_dynamic_ass(lines, width=600, height=800, margin_h=80)
    rows = _dialogues(ass)
    text = _plain(rows[0]["text"])

    assert r"\N" in text
    wrapped = text.split(r"\N")
    assert len(wrapped) >= 2
    for line in wrapped:
        assert line, "不应出现空行"
        assert line[0] not in subtitle_render._NO_LINE_START_CHARS, line
    # 句号必须留在行尾，不能孤立在行首
    assert wrapped[-1].endswith("。")
    # 折行不丢字
    assert "".join(wrapped) == "这是文字。"


# --------------------------------------------------------------------------
# 5. pysubs2 分支 / 缺失时回退
# --------------------------------------------------------------------------


def test_pysubs2_branch_produces_same_key_markers(
    monkeypatch: pytest.MonkeyPatch, fake_font: None
) -> None:
    lines = _lines()
    fake = _FakePysubs2()
    monkeypatch.setattr(subtitle_render, "pysubs2", fake)

    ass = subtitle_render.build_dynamic_ass(
        lines, word_timestamps_by_beat={"beat-1": _words()}
    )

    assert fake.ssa_file_calls == 1, "应当走 pysubs2 分支"
    assert subtitle_render.dynamic_ass_has_karaoke(ass) is True
    assert "{\\fad(" in ass
    assert "Style: Default," in ass
    assert "[Events]" in ass

    rows = _dialogues(ass)
    assert rows[0]["start"] == "0:00:01.00"
    assert rows[0]["end"] == "0:00:02.50"
    assert rows[0]["text"].count("{\\kf") == len(_words())
    assert _plain(rows[0]["text"]).replace(r"\N", "") == "你好世界"


def test_pysubs2_timedelta_branch_supported(
    monkeypatch: pytest.MonkeyPatch, fake_font: None
) -> None:
    """pysubs2 1.x 用 ``timedelta`` 表示时间，这里模拟该形态。"""
    fake = _FakePysubs2(timedelta_times=True)
    monkeypatch.setattr(subtitle_render, "pysubs2", fake)

    ass = subtitle_render.build_dynamic_ass(
        [_lines()[0]], word_timestamps_by_beat={"beat-1": _words()}
    )
    rows = _dialogues(ass)
    assert rows[0]["start"] == "0:00:01.00"
    assert rows[0]["end"] == "0:00:02.50"


def test_fallback_when_pysubs2_missing(
    monkeypatch: pytest.MonkeyPatch, fake_font: None
) -> None:
    lines = _lines()
    words = _words()

    fake = _FakePysubs2()
    monkeypatch.setattr(subtitle_render, "pysubs2", fake)
    ass_pysubs2 = subtitle_render.build_dynamic_ass(
        lines, word_timestamps_by_beat={"beat-1": words}
    )

    monkeypatch.setattr(subtitle_render, "pysubs2", None)
    ass_fallback = subtitle_render.build_dynamic_ass(
        lines, word_timestamps_by_beat={"beat-1": words}
    )

    # 两条路径的关键标记一致
    for marker in ("[Script Info]", "[V4+ Styles]", "[Events]", "Style: Default,"):
        assert marker in ass_pysubs2
        assert marker in ass_fallback
    assert subtitle_render.dynamic_ass_has_karaoke(ass_fallback) is True
    assert "{\\fad(" in ass_fallback

    rows_pysubs2 = _dialogues(ass_pysubs2)
    rows_fallback = _dialogues(ass_fallback)
    assert len(rows_pysubs2) == len(rows_fallback) == 2
    for left, right in zip(rows_pysubs2, rows_fallback):
        assert left["start"] == right["start"]
        assert left["end"] == right["end"]
        assert left["text"] == right["text"]


# --------------------------------------------------------------------------
# 6. 原子写盘 + karaoke 判定
# --------------------------------------------------------------------------


def test_write_ass_file_writes_atomically(tmp_path: Path) -> None:
    ass_text = "[Script Info]\nScriptType: v4.00+\n\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,{\\kf10}你\n"
    target = tmp_path / "nested" / "dir" / "subtitles.ass"

    result = subtitle_render.write_ass_file(ass_text, target)

    assert result == target
    assert target.read_text(encoding="utf-8") == ass_text
    # 临时文件已被 os.replace 换掉，不应残留
    assert not (target.parent / (target.name + ".tmp")).exists()


def test_dynamic_ass_has_karaoke_detection() -> None:
    assert subtitle_render.dynamic_ass_has_karaoke("{\\kf50}你") is True
    assert subtitle_render.dynamic_ass_has_karaoke("{\\fad(80,80)}你好") is False
    assert subtitle_render.dynamic_ass_has_karaoke("") is False


# --------------------------------------------------------------------------
# 7. 字体不可用 → 降级为不折行，不抛异常
# --------------------------------------------------------------------------


def test_missing_font_falls_back_to_single_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(font_name: object) -> Path:
        raise subtitle_render.SubtitleRenderError("字体缺失：%s" % font_name)

    monkeypatch.setattr(subtitle_render, "resolve_font_path", _boom)

    lines = [
        subtitle_render.SubtitleLine(
            index=0, beat_id="beat-1", text="这是文字。", start_ms=0, end_ms=1000
        )
    ]
    ass = subtitle_render.build_dynamic_ass(lines)

    rows = _dialogues(ass)
    assert len(rows) == 1
    assert r"\N" not in rows[0]["text"]
    assert "这是文字。" in rows[0]["text"]


# --------------------------------------------------------------------------
# 8. 文本转义
# --------------------------------------------------------------------------


def test_escape_ass_text_matches_stage6_semantics() -> None:
    assert subtitle_render.escape_ass_text("a{b}c") == r"a\{b\}c"
    assert subtitle_render.escape_ass_text("第一行\n第二行") == r"第一行\N第二行"
    assert subtitle_render.escape_ass_text("") == ""
