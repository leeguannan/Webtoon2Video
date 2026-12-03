# PATCH v4.2 / v4.3 —— 逐句音色与角色选择、审核台保存修复、MiniMax 限流防护

- 基线提交：`309b91b`（`cb30730` 的父提交）
- 变更规模：2 个提交、16 个文件、**+1569 / −138**（`git show --stat` 汇总；除总数外，下文按文件的数字是 stat 的「改动行数」，含增删）。其中 `cb30730`（feat(patch-v4.2/v4.3)）15 个文件 +1494/−111，`abcddaf`（fix(studio)）4 个文件 +75/−27；`job_runner.py` / `App.tsx` / `EpisodeStudioView.tsx` 三处被两个提交先后改动，文件并集 16 个
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v42_voice_override.py tests/test_patch_v43_tts_rate_limit.py -q`

---

## 一、为什么做这个补丁

Patch v4.1 之后的链路是「角色 → 音色」单向映射：一句话用哪个音色，只由 `speaker_role` + 性别兜底四级规则决定。审核台因此有三个硬伤，另外 Stage 5 还埋着一个限流地雷。

| 现象 | 根因（改动前） |
| :--- | :--- |
| 审校时想给某一句单独换音色（比如同一角色「心里话」要更低的声线），只能改 `speaker_role`，连带把说话人也改错 | `ScriptBeat` 没有任何「逐句音色」字段，四级解析是唯一出口 |
| 表格里改了台词/角色，切到别的分镜再回来改动消失；点保存也未必真落盘 | 草稿有 `draftBeats` 与 `pendingBeats` 两份数据源：`updateBeatField` 只写 state，`flushSave` 却用 `pendingRef` 快照；`onUpdateBeats` 的失败被吞，UI 无法感知 |
| 切到另一话次后，表格里还残留上一话未保存的草稿，一保存就把 A 话的内容写进 B 话 | `dirty` 是纯布尔值，不记录「脏的是哪一话」 |
| 表格改角色走一条规则、弹窗改角色走另一条规则，性别兜底经常对不上 | 两处各自拼 `speaker_role` / `speaker_gender` 补丁，弹窗漏了 `speaker_gender` |
| 一话 81 条 beat 全丢给 Stage 5，6 路并发连打 → MiniMax 返回 `base_resp.status_code=1002 rate limit exceeded(RPM)`，最终 **36 条 beat 没有音频**，成片若干句静默 | Stage 5 只有 `Semaphore(4)` 并发控制，没有节流、没有限流感知退避、没有失败补齐 |

本补丁一次解决四件事：**逐句音色覆盖（v4.2）**、**审核台保存与草稿隔离（v4.2 修复）**、**角色切换规则统一（v4.2 修复）**、**MiniMax 限流防护 + 失败补齐（v4.3）**。

## 二、铁律

1. **空值即老行为**：`voice_override` 为空串表示「按角色解析」，历史 `script.json` 不写这个键时行为与改动前 **100% 一致**。
2. **解析入口唯一**：对外只有 `resolve_beat_voice_assignment`；原来那套四级解析改名 `_resolve_beat_voice_assignment_base`，只允许被它和 `resolve_beat_voice_assignment_without_override` 调用。
3. **限流防护不改音频内容**：串行化、补齐轮、静音占位只决定「这一句有没有声音」，绝不移动字幕/时间轴；占位时长按字幕字数估算，宁可听感空一拍，也不让画面与字幕错位。
4. **保存必须可感知失败**：`onUpdateBeats` 必须返回 `boolean`，前端据此保留草稿并给内联提示，禁止「假装保存成功」。
5. **不引入新依赖**，全部改动在既有模块内完成。

---

## 三、实现细节

### Part 1 数据契约：`ScriptBeat.voice_override`

`backend/src/core/schemas.py`：

```python
class ScriptBeat(BaseModel):
    ...
    voice_override: str = ""   # 空串 = 按角色解析
```

配套两处 schema 契约同步（`backend/tests/test_schemas.py` 的 `FIELD_LOCKS` 追加字段锁），以及 `backend/src/web/server.py` 的两个白名单：

- `PRESERVED_BEAT_FIELDS` 加入 `"voice_override"` —— 保证 `PUT /script` 只改字幕时不会把这个字段写没；
- `WorkspaceView.beats()` 下发 `"voice_override": str(getattr(beat, "voice_override", "") or "")`。

### Part 2 后端：解析优先级（音色 > 角色 > 性别 > 默认）

`backend/src/stages/s5_tts.py` 新增包装层：

```python
def resolve_beat_voice_assignment(beat, ...) -> BeatVoiceAssignment:
    assignment = _resolve_beat_voice_assignment_base(beat, ...)
    override = (getattr(beat, "voice_override", "") or "").strip()
    if override:
        return BeatVoiceAssignment(
            spec=VoiceSpec(voice=override, speed=assignment.spec.speed),
            source="voice_override", label="指定音色",
            role=assignment.role, gender=assignment.gender,
        )
    return assignment
```

要点：

- **音色换、语速不换**：`speed` 沿用角色解析结果（角色配了 1.18 就仍是 1.18），避免「换了音色后忽然变快」；
- `source="voice_override"`、`label="指定音色"` 是审核台徽标的判据；
- 新增 `resolve_beat_voice_assignment_without_override(...)`：**忽略 override** 的同一套解析，专门给「改角色后会变成什么音色」的提示用（`role_voice`），保证提示与真实解析同源；
- 旧契约分支（`series_tts is None`，即只有 `voice_cast` 的老作品）同样生效：该分支内 `beat_voice = override or resolve_beat_voice(beat, ...)`。

### Part 3 后端：Stage 5 串行化 + 补齐轮 + 静音占位

`synthesize_episode(...)` 签名新增：

```python
synthesize_episode(..., concurrency=4, retry_rounds=1,
                   placeholder_on_failure=False, ffmpeg_bin, trim_silence, tts_model)
```

执行模型按三条策略分层：

| 场景 | 行为 |
| :--- | :--- |
| `client.serial_requests == True` 或 `concurrency <= 1` | 纯 `for` 循环逐条 `await synth_one(beat)`，异常装进 `results`，**绝不并发** |
| 常规 | 保留 `asyncio.Semaphore` + `gather` |
| 第一轮失败的 beat | 进入 `retry_rounds` 轮**串行**补合成（不再和正常 beat 抢并发） |

补齐轮的关键实现：

```python
metas: list[AudioClipMeta | None] = [...]          # 与 beats 同序
failed: list[tuple[int, ScriptBeat, list[_Issue]]] = ...
for round_index in range(max(0, int(retry_rounds))):
    ...  # 串行重合成，成功则写回 metas[index] 并记入 resolved_by_retry
# 救回的 beat：把 issue 里 stage == "synthesize" 的记录删掉（清除「已救回的假警报」）
final_metas = [m for m in metas if m is not None]
if not final_metas:
    raise TTSStageError(f"本话所有 beat 合成失败（共 {len(beats)} 条）：…")
```

`placeholder_on_failure=True` 时，对补齐后仍失败的 beat 调 `_write_silence_placeholder(...)`：

- 落盘 `beat_{safe_beat_id(beat.beat_id)}.wav`，`wave` 单声道 16bit **32000Hz** 全零帧；
- `duration_ms = max(400, int(len(text.strip()) / 4.5 * 1000))`（按送音文本字数估算，保证后续时间轴不缺拍）；
- 追加 issue：「合成失败且补齐未成功，已用静音占位（时间轴/字幕不错位）：…」；
- 写盘失败只 warning 并返回 `None`，不阻断整话。

另外 `synthesize_episode` 开跑前会删掉陈旧的 `AUDIO_ISSUES_FILENAME`（`OSError` 只 warning），避免上一轮的失败清单被当成本轮结果。`run_stage5` 与 `web/job_runner.py::_stage_tts` 都透传 `retry_rounds` / `placeholder_on_failure`。

### Part 4 后端：MiniMax 限流器（`backend/src/providers/tts_minimax.py`）

```python
RATE_LIMIT_CODE = 1002

class _RateLimiter:
    def __init__(self, rpm: int, *, min_rpm: int = 2, cooldown_s: float = 30.0): ...
    async def acquire(self) -> None:  ...   # asyncio.Lock 内排队到 _next_allowed / _cooldown_until
    def penalize(self) -> None:      ...    # _cooldown_until = now + cooldown_s；rpm = max(min_rpm, rpm // 2)
    def on_success(self) -> None:    ...    # 连续 10 次成功后 rpm += 1，直到 _max_rpm
```

`MiniMaxTTS`：

- 类属性 `serial_requests: bool = True` —— Stage 5 据此走串行分支；
- `__init__(..., rate_limit_rpm=20, rate_limit_min_rpm=5, rate_limit_cooldown_s=90.0, max_concurrency=1)`，内部 `_limiter` 与懒创建的 `_semaphore`（`_request_slot()`）；
- `synthesize` 在 `async with self._request_slot():` 内调用新方法 `_synthesize_with_retries(...)`：每次重试前 `await self._limiter.acquire()`；`code == 0` → `on_success()`；`code == 1002` → `penalize()` 并标记 `rate_limited=True`。

退避公式：

```python
delay = retry_backoff_s * (2 ** attempt)
delay += random.uniform(0, max(0.1, delay * 0.3))   # 抖动，避免多 worker 同时重试
if rate_limited:
    delay += self._limiter.cooldown_remaining
```

### Part 5 配置与依赖注入

`backend/config.example.yaml` + `backend/src/core/config.py`：

| 键 | 默认值 | 含义 |
| :--- | :--- | :--- |
| `api.minimax_rate_limit_rpm` | `20` | 单账号每分钟请求上限（实测 17~30 次/分钟就会触发 1002）；`0` = 不限流 |
| `api.minimax_max_concurrency` | `1` | 同时进行的 MiniMax 请求数，1 = 串行 |
| `tts.retry_failed_rounds` | `1` | 合成失败 beat 的额外串行补齐轮数 |
| `tts.silence_placeholder_on_failure` | `false` | 是否用静音占位兜底失败 beat（默认关闭，宁可报错） |

`create_tts_client()` 把 `rate_limit_rpm=config.api.minimax_rate_limit_rpm`、`max_concurrency=config.api.minimax_max_concurrency` 传进 `MiniMaxTTS`；`cli.py::_produce_media_from_scripts` 把两个 tts 配置传给 `synthesize_episode`。

### Part 6 Web API：`role_voice` 并列下发

`backend/src/web/server.py::_beat_voice_payload` 在 `assignment.source == "voice_override"` 时额外下发一个字段：

```python
payload["role_voice"] = {
    "voice": …, "speed": …, "source": …, "label": …, "role": …, "gender": …,
}
```

它的值来自 `resolve_beat_voice_assignment_without_override(...)` —— 也就是「如果这句不指定音色，会用什么」。前端据此提示「本句曾被强制指定音色，改角色后将按角色解析」。未指定音色的 beat 不带 `role_voice`，旧前端读不到也不受影响。

### Part 7 审核台（v4.2 主体：`src/components/EpisodeStudioView.tsx`，`git show --stat` 改动 363 行）

#### 7.1 单一草稿数据源

- 新增 `tableDirty` / `savingBeats` / `saveHint` / `voiceOptions` 四个 state，以及 `tableDirtyRef`、`draftBeatsRef`；
- `updateBeatField` 改为**先算新数组**再 `setDraftBeats`，并 `markTableDirty()`；
- `flushSave` 改读 `draftBeatsRef.current`（最新草稿），不再读 `pending` 快照；
- 增删句（`handleAddBeat` / `handleInsertBeat` / `handleDeleteBeat`）全部基于 `draftBeatsRef.current` 计算后 `markTableDirty()`。

#### 7.2 保存可失败、可提示、可拦截

```ts
handleSaveBeats(triggerFromStage5: boolean)
```

- 校验每条 `narration_text` 去空白后 ≥ 2 字，否则不请求后端，直接
  `setSaveHint('「{beat_id}」的字幕原文为空或不足 2 字，后端会拒收整批，请先补齐再保存。')`；
- `onUpdateBeats(...) === false` 时提示「保存失败：后端拒绝了这次保存，草稿仍保留在本地，请检查后重试。」；
- 成功后清 `tableDirtyRef` / `setTableDirty(false)`；
- `tableDirty` 为真时注册 `beforeunload` 拦截关页；
- UI 新增琥珀色「有未保存的改动」徽标（`AlertCircle`）、「保存解说稿」按钮（`FileText` / `Loader2`，`disabled={savingBeats}`）、原「保存并从 Stage 5 重跑配音」按钮（`RotateCcw`）、以及 `saveHint` 琥珀提示条。

#### 7.3 角色下拉与逐句音色

- 启动时 `GET /api/tts/voices`，合并 `data.voices` 与 `data.minimax_voices` 到 `voiceOptions`，失败静默降级；
- `roleOptionsFor(beat)` 生成下拉项：当前角色（旧槽位角色额外补「当前角色 X（旧槽位）」）、「不指定（按性别兜底）」、「讲解者（旁白）」、「male 通用男声」、「female 通用女声」、各 `roleNames`（未单独配置音色的角色标注「（未单独配置音色）」）；
- `beatVoiceInfo` 优先识别 override，返回 `label: '指定音色'`、`hint: '已逐句指定音色，改选角色可恢复按角色解析'`。

#### 7.4 弹窗（`src/components/PanelZoomModal.tsx`，改动 109 行）

props 扩为 `roleOptions` / `voiceInfo` / `voiceOptions` / `onChangeRole` / `onChangeEmotion`，新增：

- 「配音角色（speaker_role · 本句说话人）」select，`aria-label="本句配音角色"`，下方展示 `本句配音：{voiceInfo.label} · {voiceInfo.voice}`；
- `VoicePreviewButton`（试听 key `'zoomVoice'`）；
- 「情绪指令（emotion_instruction · 送音语气）」input，placeholder「例如：急切、颤抖地低语」；
- 底部文案改为「修改字幕原文、配音角色、情绪指令后…自动保存」。

弹窗内的改动统一走 `updateZoomBeat(beatId, key, value)`：同步写 `pendingRef` + `markTableDirty()` + `setSaveStatus('dirty')` + 提示「切换分镜或关闭弹窗时自动保存」。

### Part 8 `abcddaf`：草稿隔离、角色规则统一、调度微瑕

| 文件 | 修改 |
| :--- | :--- |
| `src/App.tsx` | `<EpisodeStudioView key={activeEpisode.episode_id} …>` —— 换话次强制重挂载，state 不串台 |
| `EpisodeStudioView.tsx` | 新增 `tableDirtyEpisodeRef`：`markTableDirty` 时写入 `episode.episode_id`；回填 effect 用 `const dirtyBelongsHere = dirty && tableDirtyEpisodeRef.current === episode.episode_id` 判断，只有 `(!pending || pending.episodeId !== …) && !dirtyBelongsHere` 时才用 `episode.beats` 覆盖草稿；脏数据不属于本话时清 `tableDirty` / `saveHint` / `resetTarget` / ref |
| 同上 | 新增 `speakerRolePatch(beat, nextRole)`：`{ speaker_role: nextRole, speaker_gender: nextRole ? genderForRole(nextRole) : 'unknown' }`，若该句有 `voice_override` 则附 `voice_override: ''`（改角色 = 回到按角色解析）；表格行内 select 与 `handleZoomRoleChange` 都改走它，逐 key 调 `updateBeatField` / `updateZoomBeat` |
| `StoryboardEditor.tsx` | 提交任务后只 `setJobNotice(...)`，删掉重复的 `setNotice(...)`（原来会弹两条绿色提示） |
| `backend/src/web/job_runner.py` | 开跑前 `reset_stage = "s1_crawler" if from_stage == "s0_catalog" else from_stage`，用它调 `ManifestManager.reset_from_stage(...)`。原因：`ManifestManager` 只认 S1~S7，从 S0 点重跑时 `ValueError` 被吞，下游旧产物没清 → 重跑吃到旧数据 |

---

## 四、验收与测试覆盖

### 4.1 `backend/tests/test_patch_v42_voice_override.py`（8 项）

fixture 用 `SeriesTTSConfig(narrator=VoiceSpec("Chinese (Mandarin)_Radio_Host", 1.2), default_male=…, default_female=…, character_voices={"恩彗": VoiceSpec("Chinese (Mandarin)_Warm_Girl", 1.18)})`。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_voice_override_wins_over_role_assignment` | `source == 'voice_override'`、`label == '指定音色'`、`voice` 为指定值、`speed` 仍为角色的 `1.18`、`role == '恩彗'` |
| `test_empty_voice_override_keeps_role_assignment` | 空串走角色：`source == 'character'`、`label == '角色专属 · 恩彗'` |
| `test_resolve_beat_voice_spec_follows_voice_override` | `resolve_beat_voice_spec` 这条老入口同样吃 override |
| `test_legacy_branch_also_honors_voice_override` | `series_tts=None`（只有 `voice_cast`）时 override 依然生效 |
| `test_beats_expose_voice_override` | `WorkspaceView.beats()` 下发字段 |
| `test_beats_expose_role_voice_beside_override` | override 存在时同时下发 `role_voice` |
| `test_resolve_beat_voice_assignment_without_override_ignores_override` | 忽略 override，返回角色解析结果 |
| `test_merge_script_beats_preserves_voice_override` | 合并/重写剧本时不丢字段 |

### 4.2 `backend/tests/test_patch_v43_tts_rate_limit.py`（13 项）

文件头记录了真实事故：MiniMax `t2a_v2` 单账号 rpm 上限，超限返回 `base_resp.status_code=1002 rate limit exceeded(RPM)`；Stage 5 原来 6 路并发连打 81 条 → 36 条 beat 无音频。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_rate_limiter_penalize_halves_rpm_and_sets_cooldown` | 20 → 10 → 5，连续 penalize 到底线 `2` |
| `test_rate_limiter_recovers_after_penalty` | 冷却结束后恢复发包 |
| `test_rate_limiter_disabled_rpm_never_sleeps` | `rpm=0` 永不 sleep |
| `test_minimax_rate_limited_code_triggers_penalty_and_longer_backoff` | `1002` 触发 penalize + 额外冷却退避 |
| `test_minimax_success_resets_rate_limiter_streak` | 成功清零连击 |
| `test_stage5_retries_failed_beats_serially` | 3 beat、前 2 条各失败 2 次 → 最终 3 条 meta、`calls == 5`、issues 里没有假失败、b1/b2 被救回 |
| `test_stage5_uses_silence_placeholder_when_retry_also_fails` | 占位 WAV 单声道 32000Hz，issue 含「静音占位」 |
| `test_stage5_without_retry_round_skips_retry_but_keeps_placeholder` | `retry_rounds=0` → `calls == 1`，占位仍生效 |
| `test_stage5_placeholder_is_opt_in` | 默认不开占位 → 全失败抛 `TTSStageError` |
| `test_minimax_serialises_concurrent_requests` | 4 个并发调用实测 `max_live == 1` |
| `test_stage5_serializes_when_provider_requests_it` | `serial_requests=True` 时压过 `concurrency=6`，`max_live == 1` 且顺序严格 |
| `test_config_defaults_expose_rate_limit_and_retry` | `ApiConfig().minimax_rate_limit_rpm == 20`、`TTSConfig().retry_failed_rounds == 1`、`silence_placeholder_on_failure is False` |
| `test_create_tts_client_wires_rate_limit_into_minimax` | 配置 15 → `client._limiter.rpm == 15` |

### 4.3 前端验收

```bash
npx tsc --noEmit
npm run build
```

人工回归四点：改台词 → 切分镜 → 回来改动仍在 → 保存按钮可用且落盘；A 话有未保存改动时切到 B 话，B 话表格不显示 A 话内容；表格与弹窗改同一角色，`speaker_gender` 兜底一致；给某句指定音色后表格显示「指定音色」，改角色后回到角色音色。

---

## 五、兼容性与回滚

**兼容性**

- 老 `script.json` 无 `voice_override` → pydantic 默认 `""` → 走角色解析，输出与改动前一致；
- 老 `manifest` / `audio_manifest` 不受影响；静音占位是**显式开关**，默认关闭；
- `role_voice` 是**附加字段**，旧前端忽略；`PRESERVED_BEAT_FIELDS` 只增不减；
- `serial_requests = True` 让 Stage 5 默认退化为串行：81 条 beat 的合成耗时上升，但这是「有限流时的正确行为」；把 `api.minimax_rate_limit_rpm` 设为 `0` 且 `max_concurrency` 调大即可回到并发语义。

**回滚**

- 代码回滚：`git revert abcddaf cb30730`（顺序相反提交）；
- 只回滚限流：把 `api.minimax_rate_limit_rpm: 0`、`api.minimax_max_concurrency: 6`、`tts.retry_failed_rounds: 0`，行为等于 v4.2 之前（但仍保留 `voice_override` 能力）；
- 已生成带静音占位的 `05_audio` 产物需要重跑 S5 才会被真实音频替换，回滚不会自动修复历史产物。
