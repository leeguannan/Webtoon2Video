# PATCH v4.54 —— 句内音效整句同步合成 + MiniMax 字级时间戳对齐

- 基线提交：`80af193`（PATCH v4.53：AI 校正送音显示与写入修复 + S5/S6 单步重跑与 S7 正片/草稿全链路）
- 变更规模：5 个文件改动 +891/−219；新增 0 个文件（`backend/tests/test_patch_v454_inline_sfx_sync.py` 为新增 396 行 / 7 条用例）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v454_inline_sfx_sync.py tests/test_patch_v440_inline_sfx_timing.py`、`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile`、`cd backend && /opt/homebrew/bin/ruff check src tests`

---

## 一、为什么做这个补丁

v4.40 给句中音效定的实现是「按 `[sfx:key]` 把句子切成多段，各自合成，中间硬塞 80ms 静音，再拼回一条音频」。
落点当然准（等于前段真实耗时累加），但代价是**人声被切断了**：

| 维度 | v4.40 分段拼接 | 想要的行为 |
| :--- | :--- | :--- |
| 听觉 | 「恩彗心头一紧」与「朴敏赫是」之间出现 80ms 硬断句 | 人声连续，音效只是叠上去的一层事件 |
| 落点依据 | 拼接结果里前段音频的真实时长（受裁剪、倍速、拼接点影响） | 引擎给的字级时间戳，直接映射到成品时间轴 |
| 失败处理 | 任一段失败 → 整句回退重合成，音效落点降级为字符比例估算 | 整句本来就只有一次合成 → 失败即失败，不再有「回退」分支 |
| 响度 | 各子段分别合成，短句响度偏，拼接后「前半句轻、后半句响」 | 整句一次合成，响度天然一致 |
| 指纹 | 所有含音效的句子都可能因实现调整而变 | 只有含音效标签的句子指纹加一笔，普通句零变化 |

关键洞察：**音效本来就不在配音音频里**（`InlineSfxOffset` 是时间轴上的独立事件，由 Stage 6 排布）。
既然音效不进音频，切段拼接就毫无必要——需要的是「一条连续人声 + 若干精确落点」。

落点精度的上限由引擎决定。MiniMax `t2a_v2` 支持 `subtitle_enable` 请求字级字幕，因此本补丁做**双层落点**：
有字级时间戳走时间戳，没有就退回「标点停顿权重 + 显式 `<#x#>` 停顿」估算。

## 二、五条铁律

1. **`[sfx:key]` 标签永不进 TTS 引擎**：引擎会把拉丁字母读成拼音。
2. **整句只合成一次**：句中音效不再切子段、不再插人工静音、不再做 loudnorm 后处理。
3. **普通句指纹一个字节不变**：只有 `INLINE_SFX_TAG_PATTERN` 命中的句子多写 `inline_sfx_mode`。
4. **字级时间戳是增强项，不是依赖项**：服务端不支持 / 字幕下载失败只 `logger.warning` 降级到加权估算，绝不拖垮主合成。
5. **音效不进配音音频**：S5 只产出「成品音频 + 落点列表」，混音在 S6。

## 三、实现细节

### Part 1 —— 数据契约（`backend/src/providers/tts_base.py`，+17）

```python
@dataclass(frozen=True)
class WordTiming:
    """字级时间戳（毫秒，相对本次返回音频起点）。"""
    text: str
    start_ms: int
    end_ms: int
```

`TTSResult` 新增 `word_timings: tuple[WordTiming, ...] = ()`；既有的 `word_timestamps: list[WordTimestamp]` 保留不动。
`WordTiming` 加入 `__all__`。

### Part 2 —— MiniMax 字级字幕（`backend/src/providers/tts_minimax.py`，+172）

**2.1 请求侧**

`synthesize(...)` 新增 `subtitle_enable: bool = False`，只有显式要求时才写请求体：

```python
if subtitle_enable:
    payload["subtitle_enable"] = True
    payload["subtitle_type"] = "word"
```

普通句子请求体零变化（避免多传无用字段）。类属性 `MiniMaxTTS.supports_subtitles: bool = True` 供 S5 探测。

**2.2 响应侧宽容解析**

```python
_SUBTITLE_CONTAINER_KEYS = ("words", "sentences", "subtitles", "subtitle")
_SUBTITLE_BEGIN_KEYS = ("time_begin", "begin_time", "start_time")
_SUBTITLE_END_KEYS = ("time_end", "end_time")
```

`parse_minimax_subtitles(raw: Any) -> tuple[WordTiming, ...]` 依次兼容：

1. 顶层列表；
2. dict 里的容器键（`words` / `sentences` / `subtitles` / `subtitle`）；
3. 单条 dict（含 `text` 或 `word`）；
4. 句子条目内嵌 `words` 展开。

`_word_timing_from_entry` 的文本取 `text` / `word`，起止取候选键，`end_ms < start_ms` 的条目丢弃；
空 `text` 条目丢弃；任何异常一律返回 `()`，不抛。

**2.3 字幕下载与降级**

`_extract_audio(client, data, voice, *, want_word_timings=False)` 在需要时先取时间戳：

```python
word_timings = await self._fetch_word_timings(client, data) if want_word_timings else ()
```

`_fetch_word_timings` 从 `data["data"]["subtitle_file"]` 或 `data["subtitle_file"]` 取 URL（必须以 `http` 开头），
下载后 `response.json()` → `parse_minimax_subtitles`。下载异常 / 非 200 / JSON 异常 / 解析异常全部
`logger.warning` 后返回 `()`。

### Part 3 —— S5 落点双层对齐（`backend/src/stages/s5_tts.py`，+501）

**3.1 权重常量（兜底路径的唯一参数来源）**

```python
_PRONOUNCEABLE_RE: re.Pattern[str] = re.compile(r"[^0-9A-Za-z一-鿿]")

_WEIGHT_SENTENCE_END = 3.5   # 。！？!?
_WEIGHT_DASH         = 3.0   # … —
_WEIGHT_CLAUSE       = 2.0   # ，、；：,;:
_WEIGHT_CHAR         = 1.0   # 汉字 / 数字
_WEIGHT_LATIN        = 0.6   # 拉丁字母（每字母）

_PUNCT_WEIGHTS: dict[str, float] = { ... }   # 字符 → 权重映射表，另含引号/括号/空白 = 0
```

**3.2 工具函数**

| 函数 | 作用 |
| :--- | :--- |
| `_strip_control_tags(text)` | 剥 `[sfx:]`、`MINIMAX_INTERJECTION_TAGS`、`MINIMAX_PAUSE_TAG_PATTERN`，只留正文 |
| `_pronounceable_chars(text)` | 正文里的汉字 / 字母 / 数字序列 |
| `_explicit_pause_ms(text)` | `<#0.4#>` 等显式停顿的总毫秒（秒 × 1000 后 `round`） |
| `_text_weight(text)` | 按上表累加发音权重 |
| `_match_word_timing(word_timings, char_count)` | 按前缀可发音字数匹配字级时间戳；落在字词内部时按比例线性插值，前缀超出全部发音字返回 `None` |

**3.3 兜底估算 `_estimate_inline_offsets(spoken, duration_ms)`**

- 句首音效（前缀无可发音字）→ `offset_ms = 0`；
- 前缀覆盖全部发音字 → `offset_ms = duration_ms - INLINE_SFX_TAIL_OFFSET_MS`（常量 = 120）；
- 其余：

```python
speech_budget = max(1, duration_ms - total_pause_ms)
value = int(round(
    prefix_pause_ms + speech_budget * (prefix_weight / max(0.0001, total_weight))
))
offset = max(0, min(duration_ms, value))
```

**3.4 主路径 `align_inline_sfx_offsets(spoken, duration_ms, *, word_timings=())`**

```python
offsets = _estimate_inline_offsets(spoken, duration_ms)   # 先算兜底
timings = [t for t in word_timings if str(getattr(t, "text", "") or "").strip()]
if len(timings) < 2:
    return offsets                                        # 时间戳不足 → 用估算
speech_start = int(getattr(timings[0], "start_ms", 0) or 0)
speech_end   = int(getattr(timings[-1], "end_ms", 0) or 0)
speech_span  = max(1, speech_end - speech_start)
...
value = int(round((target_raw_ms - speech_start) * (duration_ms / speech_span)))
offset = max(0, min(duration_ms, value))
```

`duration_ms / speech_span` 这一步把「原始返回音频的绝对时间」映射到「裁剪 + 倍速之后的成品时长」，
自动抵消首尾静音裁剪与 atempo 带来的偏移。句首 / 句尾两个边界直接沿用估算值。

**3.5 句中分支重写**

旧分支（约 200 行）整体删除：切子段 → 各自 `_synthesize_text_segment` → `_make_silence` 造 80ms 间隙 →
`_concat_wav_files` 拼接 → `_apply_inline_sfx_loudness` 归一 → 按子段真实耗时累加落点。
新的分支只有一条直线：

```python
supports_subtitles = bool(getattr(client, "supports_subtitles", False))
seg_path, duration_ms, error, word_timings = await _synthesize_text_segment(
    client, plain, instruction=plan.instruction, extra=extra,
    out_path=target_path, ffmpeg_bin=ffmpeg_bin,
    trim_silence=trim_silence, speed=plan.trim_speed,
    subtitle_enable=supports_subtitles,
)
if seg_path is None or duration_ms <= 0:
    issues.append(_Issue(beat.beat_id, "inline_sfx", error or "整句合成失败"))
    return None, issues
offsets = align_inline_sfx_offsets(plan.spoken, duration_ms, word_timings=word_timings)
return _finalize_inline_sfx_beat(...)
```

`_synthesize_text_segment` 的返回值从 3 元组扩为 4 元组
`(音频路径, 时长毫秒, 错误描述, word_timings)`，新增 `subtitle_enable: bool = False` 参数
（`call_extra = dict(extra)`，需要时 `call_extra["subtitle_enable"] = True`），
末尾 `word_timings = tuple(getattr(result, "word_timings", ()) or ())`。
句首 / 句尾（边缘）分支同步解包 4 元组，落点逻辑不变（0 / `duration - 120`）。

**3.6 指纹升级**

```python
if INLINE_SFX_TAG_PATTERN.search(spoken):
    fingerprint["inline_sfx_mode"] = "sync_v2"
```

只有含音效标签的句子指纹变化 → 旧的「分段拼接」缓存自动失效；普通句子的缓存命中率不受影响。

**3.7 旧工具函数保留**

`_make_silence` / `_concat_wav_files` / `_apply_inline_sfx_loudness` 不再被句内音效路径调用，
但**不删除**（通用工具 + 外部引用），仅更新 docstring 标注「Patch v4.54 起句中音效路径不再调用」。
`align_inline_sfx_offsets` 加入 `__all__`。

## 四、验收与测试覆盖

`backend/tests/test_patch_v454_inline_sfx_sync.py`（7 条）：

| 用例 | 断言要点 |
| :--- | :--- |
| 请求侧契约 | 开启时 `payload["subtitle_enable"] is True`、`payload["subtitle_type"] == "word"`，`result.word_timings` 与伪造字幕逐条一致；关闭时两个键**都不出现**于请求体，`word_timings == ()` |
| `test_parse_minimax_subtitles_accepts_multiple_shapes` | 顶层列表 / 别名字段（`word`、`begin_time`、`end_time`）/ `{"sentences":[{"words":[...]}]}` 嵌套均解析；空 `text` 条目返回 `()` |
| `test_mid_inline_sfx_uses_single_tts_call_and_word_timings` | `len(client.calls) == 1`；`client.calls[0] == "恩彗心头一紧。朴敏赫是……"` 且不含 `[sfx:`；`subtitle_flags == [True]`；`meta.duration_ms` 落在 1650~1950；`sfx_key == "heart_thump"`；落点与「按字级时间戳算出的期望值」差 `<= 5ms`，且 `0 < offset < duration_ms` |
| `test_mid_inline_sfx_weighted_fallback_without_timings` | `subtitle_flags == [False]`；单次调用；`offset_ms == expected`（加权估算值精确相等）；`0 < expected < duration_ms // 2` |
| `test_explicit_pause_tag_before_inline_sfx_preserved` | 送音文本 `client.calls[0] == "恩彗<#0.4#>心头一紧"`（停顿标签留给引擎）；落点 `offset >= 400`（显式停顿计入时间池）且 `< duration_ms` |
| `test_inline_sfx_fingerprint_upgrade_does_not_affect_plain_beats` | 普通句 `"inline_sfx_mode" not in plain.fingerprint`，且键集合与旧版一致；含标签句 `tagged.fingerprint["inline_sfx_mode"] == "sync_v2"` |

旧测试同步改写：`backend/tests/test_patch_v440_inline_sfx_timing.py`
`test_mid_inline_sfx_splits_and_computes_exact_offset` → `test_mid_inline_sfx_synthesizes_whole_sentence_once`：

| 断言 | v4.40（旧） | v4.54（新） |
| :--- | :--- | :--- |
| 合成次数 | `len(client.calls) == 2` | `len(client.calls) == 1`，`"句中音效不该把整句拆开"` |
| 送入文本 | 两次调用都无 `[sfx:` | `client.calls[0] == "他一拳挥出，鲜血飞溅。"` |
| 落点 | `520 <= offset <= 680`（≈前段 600ms） | `0 <= offset <= 400`（贴近前缀「他」之后） |
| 总时长 | `2100 <= duration_ms <= 2260`（含 80ms 人工间隙） | `1350 <= duration_ms <= 1650`（不含人工静音） |

## 五、兼容性与回滚

**兼容性**

- `TTSResult.word_timings` 默认 `()`；非 MiniMax provider（Qwen / Edge / 测试替身）不实现 `supports_subtitles`，
  走 `getattr(client, "supports_subtitles", False)` → `False`，请求体与 v4.53 逐字节一致。
- `parse_minimax_subtitles` 对未知结构返回 `()`，不抛异常。
- 普通句子指纹零变化，`_tts_cache` 命中率不受影响；只有含音效标签的句子因 `inline_sfx_mode=sync_v2` 重配。
- 三个旧工具函数保留导出，外部引用不破。
- 句首 / 句尾音效的落点规则（0 / `duration - 120ms`）未变。

**回滚**

1. 整体回滚：`git revert cb634eb`（provider + stage + 两条测试一次撤销）。
2. 只回滚落点精度（保留整句合成）：把 `align_inline_sfx_offsets` 的 `word_timings` 实参改成 `()`，
   即恒走加权估算——不触碰 provider 与指纹。
3. 只回滚字幕请求（保留整句合成与时间戳路径）：`supports_subtitles = False` 一处即可，
   provider 侧 `subtitle_enable` 缺省为 `False` 不会再被触发。

**已知限制**

- 加权估算的精度上限受语速与标点结构影响：`test_mid_inline_sfx_weighted_fallback_without_timings`
  只校验「精确等于估算函数自身的结果」，不代表它等于真机感知落点。真机精度依赖字级时间戳。
- 字级时间戳只在 MiniMax 上可用；百炼 Qwen / Edge 的句中音效仍走估算路径。
- 落点均匀性未做听觉回归：本补丁的验收全部是数值断言 + 单次合成次数断言，不含人工听感评估。
