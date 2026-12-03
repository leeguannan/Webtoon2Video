# PATCH v4.55 —— 旁白屏蔽隐式 fluent 情绪 + 逗号停顿恢复 + [sfx:] 残余空白收敛

- 基线提交：`cb634eb`（PATCH v4.54：句内音效整句同步合成 + MiniMax 字级时间戳对齐）
- 变更规模：7 个文件改动 +486/−15；新增 1 个测试文件（`backend/tests/test_patch_v455_narrator_and_inline_pause_fix.py`，361 行 / 4 条用例），无新增源码文件
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v455_narrator_and_inline_pause_fix.py tests/test_patch_v32_tts_settings.py tests/test_patch_v33_voices_and_models.py`、`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile`、`cd backend && /opt/homebrew/bin/ruff check src tests`

---

## 一、为什么做这个补丁

v4.48 起旁白送音走一条固定指令：

```python
NARRATOR_INSTRUCTION = "用自然、流畅且有代入感的漫评解说语气说出"
```

MiniMax 的 `synthesize` 在没收到显式 `emotion` 时会拿 `instruction` 去反推情绪，
而「流畅」二字命中 `fluent`。`fluent` 在 t2a_v2 上是**连读加速**模式：逗号处的
百毫秒级微气口被压掉，整句变成一条不带呼吸的流水线。听感上就是「旁白一口气念完、
没有标点节奏」。

三处独立故障叠在一起：

| 编号 | 现象 | 根因 |
| :--- | :--- | :--- |
| A | 旁白连读、没有逗号气口 | 默认指令含「流畅」→ 隐式映射 `emotion=fluent`；S5 无从得知，也无法关掉 |
| B | 旁白整体偏快，标点几乎听不出 | 旁白默认语速 1.18（`atempo` 加速再压一层间隔）；且旁白剥离逻辑把人工写的 `<#0.2#>` 也一起删了 |
| C | 中文句子中间出现「将 牛皮信封」式的断裂 | `[sfx:key]` 只剥标签不收两侧空白，引擎把空格念成约 100ms 停顿 |

修复思路的关键是**不要试图跟引擎讲道理**：既不能改指令文案（旁白指令本身是要原值透传给
下游的契约，且有指纹依赖），也不能指望 prompt 层把「流畅」删掉——正确做法是给
`MiniMaxTTS.synthesize` 一个**显式的开关**，让 S5 对旁白说「不要从 instruction 反推情绪」。

## 二、五条铁律

1. **`plan.instruction` 原值保留，不清空**：旁白指令继续按原文透传，只关掉「反推情绪」这条路径。
   改文案会污染指纹与下游调试视图，属于回退契约。
2. **能力探测只看显式签名，不看 `**kwargs`**：Qwen / Edge / 测试替身的 `synthesize` 都带
   `**kwargs`，塞新键不会报错但 provider 根本不认——等于静默失效。认不认，只能看签名。
3. **角色句零变化**：角色句 `infer_emotion_from_instruction` 恒 `True`，指纹与请求体一个字节不动。
4. **指纹变更是有意的**：旁白指纹写入 `infer_emotion_from_instruction: False`，让此前暗中按
   `fluent` 合成过的旧旁白缓存失效重配；不支持的 provider 不写，避免无意义缓存击穿。
5. **剥离只动空白与表演标签**：模块 C 只收敛 `[sfx:]` 两侧空白，不改动 `[sfx:]` 位置信息，
   音效落点仍由 `plan.spoken` 计算。

## 三、实现细节

### Part 1 —— 模块 A：provider 侧显式开关（`backend/src/providers/tts_minimax.py`，+9/−1）

`synthesize(...)` 在 `subtitle_enable: bool = False` 之后新增参数：

```python
infer_emotion_from_instruction: bool = True,
```

情绪判定由一行拆成两段：

```python
# 旧：effective_emotion = normalize_minimax_emotion(emotion) or _map_emotion(instruction)
effective_emotion = normalize_minimax_emotion(emotion)
if effective_emotion is None and infer_emotion_from_instruction:
    effective_emotion = _map_emotion(instruction)
if effective_emotion:
    voice_setting["emotion"] = effective_emotion
```

语义：**显式 `emotion` 永远优先**；`infer_emotion_from_instruction=False` 时，
即使 `instruction` 里满是「流畅/激动/悲伤」也不会写进 `voice_setting`。
docstring 补明：「默认指令含『流畅』会被映射成 `fluent`，让旁白连读加速、吞掉逗号气口，
**旁白必须传 False**」。

默认值 `True` 保证所有既有调用方（含单句试听、非 S5 直调）行为逐字节不变。

### Part 2 —— 模块 A：S5 计划与能力探测（`backend/src/stages/s5_tts.py`）

**2.1 新工具函数 `_explicit_synthesize_params(client) -> set[str]`**

```python
def _explicit_synthesize_params(client: Any) -> set[str]:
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
```

只收「显式声明」的两种参数种类，`VAR_KEYWORD`（`**kwargs`）被刻意排除。

**2.2 `acoustic_synth_kwargs` 改造**

- 删掉旧的 `if not values: return {}` 早退——现在即使表现力参数全空，也可能只剩
  `infer_emotion_from_instruction` 一个键要下发；
- 签名读取改调 `_explicit_synthesize_params(client)`；
- 末尾追加：

```python
if not plan.infer_emotion_from_instruction and "infer_emotion_from_instruction" in allowed:
    out["infer_emotion_from_instruction"] = False
```

注意这一条**不走** `accepts_var_kwargs` 分支：`**kwargs` provider 判断为「不接受」。

**2.3 `_BeatSynthPlan` 新字段**

```python
# -- Patch v4.55：旁白屏蔽隐式情绪 -------------------------------
infer_emotion_from_instruction: bool = True
```

在 `_resolve_beat_synth_plan` 中，表情 / 音效解析之后、音色解析之前定值：

```python
infer_emotion_from_instruction = not _is_narrator
```

并透传进 `_BeatSynthPlan(...)`。

**2.4 指纹**

```python
if (
    not infer_emotion_from_instruction
    and "infer_emotion_from_instruction" in _explicit_synthesize_params(client)
):
    fingerprint["infer_emotion_from_instruction"] = False
```

三重复合条件：旁白（`not True`）、且 provider 显式支持。因此
角色句指纹不变、测试替身（`**kwargs`）指纹不变，只有「真正支持该开关的 provider + 旁白」
这一种组合触发缓存失效。

### Part 3 —— 模块 B：语速回调与人工停顿标签保留

**3.1 语速 1.18 → 1.08（4 处默认值）**

| 文件 | 位置 | 改动 |
| :--- | :--- | :--- |
| `backend/src/core/config.py` | `VoiceSpec.speed` | `Field(default=1.08, ge=0.6, le=1.8)`（原 1.18） |
| `backend/src/core/config.py` | `SeriesTTSConfig.narrator` | `VoiceSpec(voice="Elias", speed=1.08)` |
| `backend/src/core/config.py` | `TTSConfig.narrator` | `VoiceSpec(voice="Elias", speed=1.08)` |
| `backend/src/web/server.py` | `VoiceSpecRequest.speed` | `speed: float = 1.08` |

**男女配音 1.15 不动**（`default_male` = Ethan、`default_female` = Cherry），
`ge=0.6, le=1.8` 的安全区间不动。1.08 的取舍：仍略快于原速 1.0 以维持漫评节奏，
但不至于让 `atempo` 把逗号处的微气口整体抹平。

**3.2 `_strip_narrator_tts_tags` 增加 `keep_pause_tags`**

签名：`def _strip_narrator_tts_tags(text: str, *, keep_pause_tags: bool = False) -> str`

```python
for tag in MINIMAX_INTERJECTION_TAGS:
    cleaned = cleaned.replace(tag, "")
if not keep_pause_tags:
    cleaned = _LOOSE_PAUSE_TAG_RE.sub("", cleaned)
```

`_LOOSE_PAUSE_TAG_RE = re.compile(r"<#[^<>]{0,32}#>")` 未改。语义分两档：

- `keep_pause_tags=False`（AI 自动校正旁白 / 老剧本）：语气词与 `<#...#>` 全剥，同 v4.48；
- `keep_pause_tags=True`（人工锁定旁白）：**只剥语气词**，`<#...#>` 原样留给引擎。

**3.3 锁定判定**

```python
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
```

关键细节：**只有 `tts_text` 享受 `keep_pause_tags`**，`narration_text`（字幕）仍无条件全剥——
字幕里出现 `<#0.2#>` 会直接污染观众看到的文本。锁定来源是 Studio 审核台编辑送音框时
自动写入 `manual_locks` 的 `tts_text`，即「人工改过的送音」才继承人工意图。

### Part 4 —— 模块 C：`[sfx:]` 残余空白收敛

**4.1 新正则**

```python
#: Patch v4.55：句中 ``[sfx:key]`` 标签**连同紧邻横向空白**一起匹配。
_INLINE_SFX_WITH_GAPS_RE: re.Pattern[str] = re.compile(
    r"([ \t\u3000]*)(?:\[\s*sfx\s*:\s*[a-zA-Z0-9_\-]+\s*\][ \t\u3000]*)+"
)
```

注意量词 `+`：**连续多个** `[sfx:a][sfx:b]` 会被一次性吃掉，避免替换后残留孤儿空白。
空白集合限定为空格 / 制表符 / 全角空格（不含换行，换行本就会被 `.strip()` 与引擎忽略）。

**4.2 新函数 `_strip_inline_sfx_for_tts(text)`**

```python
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
```

三分支：

| 情形 | 结果 | 例子 |
| :--- | :--- | :--- |
| 标签在首 / 尾 | 删空 | `[sfx:ding]他抬头` → `他抬头` |
| 两侧都是 ASCII 字母数字，且匹配区原本含空白 | 保留**一个**空格 | `Hello [sfx:ding] world` → `Hello world` |
| 其余（至少一侧是汉字 / 中文标点） | 删空 | `将 [sfx:paper_rustle] 牛皮信封` → `将牛皮信封` |

「原本含空白」这一守卫很重要：`Hello[sfx:ding]world` 这种完全没有空格的紧贴写法
不应被凭空插入空格。

**4.3 接入点**

`_synthesize_beat_with_inline_sfx` 中：

```python
# 旧：plain = INLINE_SFX_TAG_PATTERN.sub("", plan.spoken).strip()
plain = _strip_inline_sfx_for_tts(plan.spoken)
```

`INLINE_SFX_TAG_PATTERN` 仍保留，继续用于 `plan.spoken` 的音效切分与落点计算，
二者职责分离：**切分用旧正则（保位置），送音用新函数（保干净）**。

### Part 5 —— 既有测试的同步修订

| 文件 | 改动 |
| :--- | :--- |
| `backend/tests/test_patch_v32_tts_settings.py` | `test_series_tts_config_defaults` 中 `config.narrator == VoiceSpec(voice="Elias", speed=1.08)`（附注释说明 1.18 会压缩逗号百毫秒级微气口）；`test_series_tts_config_roundtrip` 中 `payload["narrator"] == {"voice": "Elias", "speed": 1.08}` |
| `backend/tests/test_patch_v33_voices_and_models.py` | `test_series_tts_config_still_roundtrips` 中 `payload["narrator"] == {"voice": "Elias", "speed": 1.08}` |

这两处不是新断言，而是 v3.2 / v3.3 契约随默认值同步——不更新就会假失败。

## 四、验收与测试覆盖

`backend/tests/test_patch_v455_narrator_and_inline_pause_fix.py`（4 条）：

| 用例 | 断言要点 |
| :--- | :--- |
| `test_minimax_narrator_blocks_instruction_emotion_inference` | provider 直测（`httpx.MockTransport` 抓请求体）：传 `infer_emotion_from_instruction=False` 时 `"emotion" not in voice_setting`，失败消息为「旁白不得被 instruction 关键词反推情绪（会暗中下发 fluent）」；**对照块**用默认值重跑，`captured[0]["voice_setting"]["emotion"] == "fluent"`——这条对照是本补丁的鉴别力证明：它证明补丁并非删掉了映射，而是给了旁白关掉它的开关 |
| `test_s5_narrator_passes_no_instruction_emotion_to_minimax_and_busts_cache` | 旁白：`plan.infer_emotion_from_instruction is False`、`plan.instruction == NARRATOR_INSTRUCTION`（原值保留）、`plan.fingerprint["infer_emotion_from_instruction"] is False`、`acoustic_synth_kwargs(...)["infer_emotion_from_instruction"] is False`；角色句（`speaker_role="恩彗"`）：`is True`，且指纹与 kwargs 中都**不含**该键；`_PlainClient`（只有 `**kwargs`）：`plan` 字段仍为 `False`，但指纹与 kwargs 都不含该键 |
| `test_s5_locked_narrator_keeps_manual_pause_tags_but_strips_interjections` | 人工锁定旁白：`"<#0.2#>" in locked_plan.spoken`（「人工锁定的停顿标签必须保留」）、`"(sighs)" not in locked_plan.spoken`（「表演性语气词仍然要剥」）；未锁定旁白：`"<#0.2#>" not in unlocked_plan.spoken`（「未锁定的旁白不得带停顿标签」） |
| `test_inline_sfx_strips_surrounding_spaces_without_pauses` | 三段 `_synthesize_beat` 实跑（`requires_ffmpeg`）。① 紧贴写法：`len(client.calls) == 1`（「含句中音效的句子只合成一次（不切段拼接）」），`client.calls[0] == "道振随即起身，将牛皮信封丢进垃圾桶，说道："`；② 标签两侧带空格变体：`client2.calls[0]` 与 ① **完全相同**（证明空格被收敛而不是被保留）；③ 英文 `"Hello world"`：`client3.calls[0] == "Hello world"`（词间距保留） |

测试基础设施：`NARRATOR_INSTRUCTION` 常量即生产默认指令；`_MiniMaxLikeClient`（显式支持新关键字）、
`_PlainClient`（只有 `**kwargs`）、`_RecordingClient(_PlainClient)`（记录 `calls`）；
`_make_wav` 造无首尾静音正弦波；`_plan(client, beat)` 直调 `s5_tts._resolve_beat_synth_plan`。

反向验证（本补丁自带的「鉴别力」设计）：模块 A 的对照块（默认值仍映射 `fluent`）、
模块 B 的未锁定对照（`<#0.2#>` 必须消失）、模块 C 的中英双语对照（中文收敛 / 英文保留），
三处都保证了「删掉实现即失败」，而不是断言恒真。

## 五、兼容性与回滚

**兼容性**

- `MiniMaxTTS.synthesize` 新参数默认 `True` → 非 S5 调用方（单句试听、脚本直调）请求体零变化。
- Qwen / Edge / 测试替身的 `synthesize` 带 `**kwargs` 也能正常收下参数，但 S5 **不会**给它们下发
  （`_explicit_synthesize_params` 排除 `VAR_KEYWORD`），行为与 v4.54 一致。
- 角色句指纹零变化，缓存命中率不受影响；旁白指纹新增 `infer_emotion_from_instruction: False`
  只在 provider 显式支持时写入 → 老旁白缓存（曾按 fluent 合成）自动失效重配。
- 语速默认值变更影响**新建**配置与未显式设置语速的作品；已保存 `series_config.yaml` 中
  显式写了 `speed: 1.18` 的作品保持 1.18（配置层不做迁移，属预期：用户显式值优先）。
- `narration_text`（字幕）剥离规则未变，字幕不会出现停顿标签。
- `INLINE_SFX_TAG_PATTERN` 仍导出并被落点计算使用，模块 C 只改送音文本。

**回滚**

1. 整体回滚：`git revert b0fa9d1`（含 v32/v33 两处旧断言的还原，测试自动回到 1.18）。
2. 只回滚模块 A：`_resolve_beat_synth_plan` 中 `infer_emotion_from_instruction = not _is_narrator`
   改为 `True`；指纹块因 `not True` 不成立而自动不再写入（无需删代码）。
3. 只回滚模块 B 语速：把 4 处 `1.08` 改回 `1.18`，并同步 v32/v33 两处断言。
4. 只回滚模块 C：`_synthesize_beat_with_inline_sfx` 中把 `_strip_inline_sfx_for_tts(plan.spoken)`
   改回 `INLINE_SFX_TAG_PATTERN.sub("", plan.spoken).strip()`；新正则与新函数保留不删（无副作用）。

**已知限制**

- 本补丁没有改 prompt，也没有改旁白指令文案：模型若在 `instruction` 之外写出带情绪的描述，
  仍需走 provider 显式 `emotion` 通道。
- 1.08 是听感取值，不是由测试推导出的最优值；测试只锁「默认值是 1.08」这一事实。
- 模块 C 只处理横向空白；若上游在 `[sfx:]` 两侧引入换行，仍由 `.strip()` 与引擎侧处理。
