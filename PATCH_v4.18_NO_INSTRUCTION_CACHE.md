# PATCH v4.18 —— 移除前端 TTS 情绪指令设置，Stage 5 缓存指纹剔除 instruction

- 基线提交：`a367e3e`（v4.17 之后）
- 变更规模：4 个文件，+333 / −56；`backend/src/stages/s5_tts.py` +20/−7、`src/components/EpisodeStudioView.tsx` +5/−25、`src/components/PanelZoomModal.tsx` +1/−24、新增测试 `backend/tests/test_patch_v418_no_instruction_cache.py` +307/−0（307 行）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v418_no_instruction_cache.py`

---

## 一、为什么做这个补丁

v4.16 把 Stage 5 的音频缓存做成「指纹 → 音频文件」的二级缓存（`_cache/index.json` + `audio_manifest.json`），
指纹由 `narration_text`、`tts_text`、`voice`、`speed_override`、`pipeline_version` 等字段拼成。
但当时的指纹里还混着 `emotion_instruction`（前端「Qwen TTS 情绪指令」输入框写入的每句演出指令）。

这条字段导致两类日常误伤：

1. **情绪指令是给人看的工作提示，不是配音参数。** 一句话从「平静叙述」改成「愤怒咆哮」，
   实际只是提醒 TTS 怎么演最后一句，配音角色、语速、文本都没变；但指纹变了，整话重跑时
   该句被判定为「新内容」，重新合成、重新裁剪、重新 `loudnorm`，整话音频时长与音色随之漂移。
2. **前端每改一次文本框就产生一次全量重配音。** `EpisodeStudioView` 的情绪指令是自由文本
   `textarea`，用户调一个字、撤一个字，都会让 Stage 5 认为「这一话的音频全废了」。

同时 v4.16 的写盘逻辑是「同名文件且字节长度相同则跳过写入」，这对整话重跑是安全的，
但对「单句重配」不成立——用户点单句重配、新音频恰好和旧音频字节数一样时，`_cache_store`
会误判为「已经写好」而跳过覆盖，下一轮整话重跑又读回旧声音。

所以本补丁做三件事：

- 前端**移除**情绪指令的编辑入口与预览展示（字段本身保留在数据模型里，保证旧草稿 PUT 兼容）；
- Stage 5 **把 `instruction` 从缓存指纹里剔除**，但 plan 里仍然原样透传给 TTS；
- 单句重配路径给 `_cache_store` 加 `overwrite` 开关，强制覆盖同名缓存。

| 维度 | v4.17 行为 | v4.18 行为 |
| :--- | :--- | :--- |
| 改情绪指令后整话重跑 | 该句重新合成（指纹变化） | 直接复用缓存（`reused++`） |
| 改台词 / 改语速 / 改角色 | 重新合成 | 重新合成（不变） |
| 单句重配后整话重跑 | 若字节长度相同，可能读回旧音频 | 单句重配无条件覆盖缓存 |
| 前端情绪指令输入框 | 表头 `Qwen TTS 情绪指令 (instruction)`、`textarea` | 已移除，改为「配音角色与语速」 |
| 成片预览右侧「TTS 情绪指令」行 | 展示 | 已移除 |
| 数据模型 `emotion_instruction` | 有 | 有（保留，兼容旧草稿） |

---

## 二、铁律

1. **字段保留、入口移除。** `emotion_instruction` 仍在 `ScriptBeat` 与前端类型里，仍在草稿可编辑字段集合中，
   API 契约不变；只是不再有输入控件、不再参与缓存判定。
2. **缓存只认「会产生不同声音」的字段。** `narration_text` / `tts_text` / `voice` / `speed_override` /
   `AUDIO_CACHE_PIPELINE_VERSION` 任一变化都必须重新合成，其余一律复用。
3. **单句重配必须能覆盖同名缓存。** 不能因为「目标文件已存在且大小一样」就把用户刚合成的声音丢掉。
4. **指纹版本号必须随语义变化升级。** 指纹构造变了就要 bump `AUDIO_CACHE_PIPELINE_VERSION`，
   否则老缓存会被新指纹误命中。
5. **真实合成路径必须有测试。** 不能只 mock `_resolve_beat_synth_plan`，必须走 FakeTTS 真跑 Stage 5 的落盘链路。

---

## 三、实现细节

### Part 1：Stage 5 缓存指纹剔除 instruction

`backend/src/stages/s5_tts.py`：

- `AUDIO_CACHE_PIPELINE_VERSION` 从 `"v4.16-trim-lufs16"` 升为 `"v4.18-trim-lufs16"`。
  指纹内容的语义变了，版本号必须一起 bump，否则 v4.16/v4.17 时代写下的缓存会被新指纹算到同一个 key 上。
- `_resolve_beat_synth_plan` 的指纹字典删掉了这一行：

```python
"instruction": str(getattr(beat, "emotion_instruction", "") or ""),
```

  函数的 docstring 同步把 `emotion_instruction` 列进「明确不纳入指纹」的字段清单，
  并写明：`plan.instruction` 仍然原样透传给 `client.synthesize(...)`，
  **剔除的只是缓存判定，不是配音时的演出提示**。

  也就是说：

```python
plan.instruction = beat.emotion_instruction   # 仍然传给 TTS
plan.fingerprint = {...}                      # 但不含 instruction
```

  情绪指令改了 → 指纹不变 → 命中缓存 → 复用旧音频；但下一次真的需要重新合成时（比如台词变了），
  新音频依然按最新的情绪指令去合成。

- 指纹字典中保留下来的字段（即「会改变声音、必须失效缓存」的字段，见函数 docstring）：
  `v`（合成链路版本）、`spoken_text`（最终送音文本，含多音字替换与标签）、`voice`（最终音色）、
  `speed` / `native_speed`（语速）、`tts_model` / `provider` / `sample_rate`（合成器身份）、
  `trim_silence`（是否裁静音与响度归一）。
  docstring 同时列出「明确不纳入」的完整清单：`emotion_instruction`、`beat_id`、
  `pause_after_ms`、`target_panel_ids`、`motion`、`focus_hint`、`sfx_cue`、`scene_id`。
  测试 `test_narration_change_still_invalidates_cache` 与
  `test_speed_override_change_still_invalidates_cache` 分别钉住了其中两条。

### Part 2：单句重配强制覆盖缓存

`_cache_store` 的签名扩为：

```python
def _cache_store(
    cache_dir: Path,
    synth_hash: str,
    source: Path,
    *,
    duration_ms: int,
    beat_id: str,
    overwrite: bool = False,          # Patch v4.18 新增
    inline_sfx: Sequence[InlineSfxOffset] | None = None,
) -> dict[str, Any] | None:
```

写盘条件由

```python
if not target.is_file() or target.stat().st_size != source.stat().st_size:
```

改为

```python
if overwrite or not target.is_file() or target.stat().st_size != source.stat().st_size:
```

`_synthesize_beat` 在调用时传入 `overwrite=not use_cache and write_cache`，
即：**本次走的是「绕过缓存」的单句重配路径**（`use_cache=False`）并且允许写盘时，
无条件覆盖同名缓存文件。

代码注释写明了动机：单句重配必须无条件覆盖同名缓存，否则重配音频与旧音频字节长度相同时，
整话重跑会变回旧声音。这条注释对应的就是在评审中发现的真实 bug。

### Part 3：前端移除情绪指令入口

`src/components/EpisodeStudioView.tsx`：

- 表头从 `<th className="py-3 px-3 min-w-[210px]">Qwen TTS 情绪指令 (instruction)</th>`
  改为 `<th className="py-3 px-3 min-w-[185px]">配音角色与语速</th>`。
- 删除情绪指令 `<textarea rows={2}` 输入块（其中绑定 `beat.emotion_instruction`）；
  保留 `{config.ttsModel}` 行、本句配音角色下拉与语速输入。
- 删除成片预览右侧的 `<dt>TTS 情绪指令</dt><dd>{currentVideoSegment.beat.emotion_instruction}</dd>`。
- 删除 `handleZoomEmotionChange` 回调，以及传给 `PanelZoomModal` 的 `onChangeEmotion` prop。

`src/components/PanelZoomModal.tsx`：

- Props 类型删掉 `onChangeEmotion`。
- 删除 `#zoom-emotion-input` 输入块（含它的 label 与 textarea）。
- 快捷键说明文字改为「修改字幕原文、配音角色、语速后……」，不再提情绪指令。

### Part 4：前端数据模型保留字段（兼容性关键）

grep 确认以下位置**未改动**，这是「旧草稿仍然能 PUT 成功」的前提：

| 位置 | 内容 |
| :--- | :--- |
| `src/types/studio.ts:158` | `emotion_instruction: string;` |
| `src/components/EpisodeStudioView.tsx:393` | 草稿可编辑字段集合中包含 `emotion_instruction` |
| `src/components/EpisodeStudioView.tsx:4246` | 新增句子的默认值 `'用自然平稳的漫评解说语气说出'` |
| `src/components/EpisodeStudioView.tsx:4301` | 复制句子时 `emotion_instruction: current.emotion_instruction` |
| `src/components/EpisodeStudioView.tsx:4544` | 保存前的字段比较逻辑仍读取该字段 |

结论：前端**只是不再提供编辑 UI**，不是把字段从 payload 里删掉。
老草稿带着任意 `emotion_instruction` 提交仍然会被后端接受，且不会触发任何重新合成。

---

## 四、验收与测试覆盖

测试文件：`backend/tests/test_patch_v418_no_instruction_cache.py`（307 行，6 个用例）。

测试用 `FakeTTS` 记录每一次 `synthesize` 的 `text` / `voice` / `instruction` / `speed`，
用 `_tone(seconds, freq)` 生成真实 WAV 字节（`_wav_bytes`），经 `_run_stage5` 真跑 Stage 5 的落盘链路。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_emotion_instruction_change_does_not_resynthesize` | 首轮 `len(first.calls) == 1`、`stats_first["synthesized"] == 1`、`reused == 0`，且 `first.calls[0]["instruction"] == "平静叙述"`（证明 instruction 确实传给了 TTS）；只改情绪指令后再跑：`len(second.calls) == 0`、`reused == 1`、`synthesized == 0` |
| `test_fingerprint_excludes_instruction_but_plan_keeps_it` | `plan is not None`；`"instruction" not in plan.fingerprint`；`plan.instruction == "愤怒咆哮"` |
| `test_narration_change_still_invalidates_cache` | 改台词后 `len(second.calls) == 1`，`second.calls[0]["text"]` 含「把伞收了进来」，`synthesized == 1`、`reused == 0` |
| `test_speed_override_change_still_invalidates_cache` | `speed_override=1.2` 后重新合成：`synthesized == 1`、`reused == 0` |
| `test_single_beat_resynthesize_overwrites_cache_with_same_size` | 首轮 440Hz、单句重配 880Hz；`len(new_audio) == len(old_audio)` 且 `new_audio != old_audio`（覆盖「同长度」这个边界）；随后整话重跑 `again.calls == []`、`reused == 1`、`synthesized == 0`，且 `_beat_audio_bytes(series_dir, "b1") == new_audio`（重配结果被真正保留） |
| `test_cache_index_and_manifest_stay_consistent` | `_cache/` 目录存在；`index["entries"]` 长度 1；`entry["duration_ms"] > 0`；`audio_manifest.json` 里该句 `duration_ms == entry["duration_ms"]` |

这组用例覆盖了三个方向：
「不该重配的不重配」（前两条）、「该重配的仍然重配」（中间两条）、
「单句重配不被静默丢弃」（后两条）。

完整验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v418_no_instruction_cache.py
.venv/bin/python -m pytest -n auto -m "not slow"
cd .. && npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
```

---

## 五、兼容性与回滚

### 兼容性

- **API 不变**：`emotion_instruction` 仍在 `ScriptBeat` 模型、仍在 PUT 载荷、仍有默认值。
  老草稿、老前端版本、脚本化调用都能继续工作。
- **缓存目录不兼容**：`AUDIO_CACHE_PIPELINE_VERSION` 从 `v4.16-trim-lufs16` 升到 `v4.18-trim-lufs16`，
  老缓存文件仍然在磁盘上（不会被删），但新指纹不会命中它们，首次运行会全量重新合成一遍。
  这是有意为之——指纹语义变了，不能假装老缓存有效。
- **音频字节级行为**：剔除 instruction 后，同一话反复重跑不再产生「音色随机漂移」，
  多次运行的 `duration_ms` 与音频字节在不再改动台词/语速/角色的前提下是稳定的。
- **前端行为**：用户失去「逐句调整演出指令」的能力，但「用自然平稳的漫评解说语气说出」这个默认值
  仍然随句子一起写入，草稿层不受影响。

### 回滚

本补丁可整体 revert：`git revert 032e00b`。

回滚后需要注意两点：

1. **缓存版本号会回退**。`AUDIO_CACHE_PIPELINE_VERSION` 回到 `v4.16-trim-lufs16` 后，
   用户可能命中 v4.16 时代的旧缓存（那些音频是在「instruction 参与指纹」的语义下生成的）。
   如果对音色一致性有要求，回滚后建议手工清空 `series/<id>/episode_XXX/audio/_cache/`。
2. **单句重配的「同长度覆盖」缺陷会回来**。回滚后，长度恰好相同的单句重配结果会被跳过写盘，
   整话重跑会读到旧声音。
3. 前端输入框会重新出现，用户能继续编辑情绪指令，但每次编辑都会触发整话重配——这正是本补丁要解决的问题。
