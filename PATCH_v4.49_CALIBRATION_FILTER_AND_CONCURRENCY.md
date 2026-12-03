# PATCH v4.49 —— 审核台校正筛选高亮 + 新角色外貌提取 + S5 前试听 + AI 校正并发

- 基线提交：`81c987f`（PATCH v4.48：旁白去语气词与句中停顿 + 跨话记忆库自动记录新角色）
- 变更规模：10 个文件改动 +1621/−135；新增 `backend/tests/test_patch_v449_studio_and_concurrency.py`（595 行），前端 4 文件
- 验收命令：`cd backend && pytest -n auto --dist loadfile`、`cd backend && ruff check src tests`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

v4.48 做完「旁白去语气词」与「跨话记忆库自动记录新角色」之后，审核台到送音之间还横着四道坎。新角色能自动登记了，但登记进去只有名字、没有长相——这是 v4.48 留下的第一条尾巴。这四道坎都不是"功能缺失"，而是**已有的东西差最后一公里**：

| # | 痛点 | 表现 | 根因 |
| :-- | :--- | :--- | :--- |
| ① | AI 校正改了什么，肉眼找不到 | 跑完 Stage 4B，300 条里改了 20 条，审核台不给任何标记；只能逐句比对 | 前端只有 `report.updated_beats` 返回值，没有落成筛选档位与行级样式 |
| ② | 新角色没有外貌，后续识图认错人 | 第 2 话冒出「金秘书」，登记进档案时 `visual_traits` 是空串；第 5 话再出场，识图模型把她和路人混为一人 | 新角色档案只从剧本名字收集，从不回读识图摘要 |
| ③ | 想听一句效果，必须整话跑完 Stage 5 | 配音导演只想调某一句的语气，得等全话 TTS + 混音 | 试听依赖 `audio_manifest.json`，而它只在 S5 完整跑完后才存在 |
| ④ | AI 校正按批串行，慢 | 12 幕 = 12 次 LLM 往返串行叠加，中途一次限流就拖住全话 | 分批循环是 `for` + `await`，没有任何并发窗口 |

这四条修完之后，审核台的循环才闭合：**改 → 看得到改了什么 → 立刻听到改后效果 → 不满意再改**，而第二步和第三步原本是完全断开的。

## 二、铁律

1. **校正结果必须按 `batch.index` 升序汇总，配额消费顺序与串行完全一致。** 并发只允许改变"谁先跑完"，绝不允许改变"谁的决策先写进剧本"。实现上 `batch_results` 按批号归位后再 `for index in range(len(batches)): decisions.extend(batch_results[index])`，汇总顺序由批号决定，与 `gather` 的完成顺序无关。
2. **进度上报的 `batch_index` 严格单调递增，永不回退。** 并发下"第 3 批完成"可能早于"第 2 批完成"上报，若照实上报进度条会倒退。协议改为「开跑前报一次 `batch_index=0` 的总批数，之后每批完成才 +1」，前端进度条只增不减。
3. **试听绝不改动磁盘上的 `script.json`。** 试听可以覆盖参数（`beat_override` / `overrides` / `voice`），但这些覆盖只活在请求内存里；HTTP 层必须保证 `script_path.read_bytes()` 前后一致。
4. **试听产物必须落在 S5 的同一份 `_cache/` 里。** 试听不是一次性玩具——合成结果直接进 `05_audio/_cache/`，之后整话跑 S5 时命中同一份缓存，不重复计费。
5. **外貌抽取零额外 LLM 成本，且同框绝不串人。** 全部是确定性正则 + 句界切分，不新增任何模型调用；同一格里出现两个具名角色时，任何含他人名的短句一律跳过。

## 三、实现细节

### 3.1 Part 1 —— AI 校正并发提速（`s4b_calibrator.py`）

**有界并发常量。** 新增 `CALIBRATE_MAX_CONCURRENCY = 3`，注释写明设计意图：墙钟时间压到约 `批数 / 上限`，同时用信号量挡限流。

**分批从串行改并发。** `calibrate_episode_script(...)` 新增形参 `max_concurrency: int = CALIBRATE_MAX_CONCURRENCY`，批循环改为 `asyncio.gather` + `asyncio.Semaphore`：

```python
effective_concurrency = max(1, min(int(max_concurrency), 6))
```

上限硬钳到 6，防止调用方传一个离谱值把上游打爆。

**保序汇总。** 每个批的结果写进 `batch_results: list[list[dict]]` 的对应槽位，汇总阶段：

```python
for index in range(len(batches)):
    decisions.extend(batch_results[index])
```

**模型名取最后一个非空值。** 并发下 `used_models` 可能乱序返回，`used_model = next((item for item in reversed(used_models) if item), model)` 取最近一次真实使用的模型，与串行语义等价。

**空批特判。** `if not batches:` 时直接 `apply_calibration_decisions(beats, [], ...)` 并置 `report.batches = 0` 返回，不建信号量、不发任何进度。

**进度协议改造（铁律 2 的落点）。** 开跑前发一次：

```python
{"batch_index": 0, "total_batches": N, "scene_id": batches[0].scene_id, "done": False}
```

之后每批在 `finally` 里 `completed_count += 1` 再发 `{"batch_index": completed_count, "total_batches": N, "scene_id": batch.scene_id, "done": True}`。放在 `finally` 里是刻意为之：**失败批也必须发 done**，否则前端进度条永远差一格。

**单批异常降级。** 某批抛异常时打印「第 {i} 批校正失败（…），跳过该批」，但不中断整话，也不阻断后续批的进度推进。

### 3.2 Part 2 —— 新角色外貌特征抽取（`s4_scriptwriter.py`）

**特征词表。** 新增模块级 `_VISUAL_TRAIT_KEYWORDS`，覆盖发色/发型/瞳色/面部标记/饰品/服装/体型/年龄七类硬特征（`黑发|白发|金发|…|少年|少女|老者|壮汉`）。只认硬特征，不认「神情冷静」这类主观描写——后者写在档案里对识图没有任何约束力。

**颜色前缀校验。** `_TRAIT_COLOR_PREFIX = re.compile(r"^(?:[浅深])?[银白黑红蓝绿紫金灰棕黄米墨]色?$")`，只有「颜色前缀 + 特征词」的组合才被收为短语（`浅灰长发`、`黑色西装`），避免把「穿着讲究」这类空话抽出来。

**识图行归一。** `_vision_panel_rows(vision) -> list[dict]` 把 `VisionWindowOutput | Mapping | None` 统一成 `{"panel_id", "scene_summary", "dialogues"}`；对白说话人字段 `speaker_guess` 与 `speaker` 都认，兼容历史产出。

**句级抽取。** `_trait_phrases(clause) -> list[str]` 只保留命中外貌关键词、且前缀通过颜色校验的短语。

**主函数 `extract_character_visual_traits(name, beats, *, vision=None, max_chars=80) -> str`** —— 纯函数、零 LLM：

1. 收集 `speaker_role == name` 的 beat 的 `target_panel_ids`；
2. 关联识图分镜：命中 id、对白说话人命中、或摘要提到该角色名；
3. 按 `[。．.!?！？；;，,、\n]` 切句，只留命中外貌关键词的短句；
4. **防串人第一重**：同一格存在其他具名角色时，含他人名的短句直接跳过；
5. **防串人第二重**：短句里没出现 `role_name` 时，要求本格唯一具名说话人就是他，否则不收；
6. 短语去重后拼成 `，` 分隔串，`len(...) <= max_chars`，超长按整句边界截断（不切半个短语）。

**接线。** `collect_missing_characters_from_script(...)` 新增 `vision` 形参，新角色 `visual_traits=extract_character_visual_traits(name, beats, vision=vision)`（原来是空串）；`write_episode_script` 调用处传 `vision=vision`。

### 3.3 Part 3 —— 新角色外貌回填与增量补空（`web/server.py`）

回填路由 `POST /api/series/{id}/memory/backfill-characters` 原来只补「档案里完全没有的角色」，现在多了一档「已登记但外貌为空」：

- 每话 `vision = _load_episode_vision(path.parents[1])` 后传给抽取函数；
- `present_names` = 各 beat 的 `speaker_role` ∪ `script.episode_digest.characters_present`；
- 遍历 `live.characters`，对 `visual_traits` 为空且本话出场的角色调 `extract_character_visual_traits` 写回，记入 `filled_traits`；
- 保存条件从 `if added` 放宽为 `if added or filled_traits or not manager.story_bible_path.is_file()`；
- 响应体新增 `"filled_visual_traits": filled_traits`。

### 3.4 Part 4 —— Stage 5 之前的单句即时试听（`s5_tts.py` + `web/server.py`）

**缓存目录可注入。** `_synthesize_beat(...)` 新增 `cache_dir_override: Path | None = None`：

```python
cache_dir = cache_dir_override or _cache_dir(audio_dir)
```

缺省行为 100% 不变——这是整个 Part 保持向后兼容的关键。

**新函数 `audition_single_beat(...) -> tuple[Path, int, bool]`** 返回 `(音频文件, 时长毫秒, 是否命中缓存)`。形参含 `beat_override` / `overrides` / `voice` / `default_voice` / `voice_cast` / `series_tts` / `characters` / `ffmpeg_bin` / `trim_silence` / `tts_model`。行为要点：

- **不要求 `audio_manifest.json`**（痛点③的直接解）；
- 不写 `beat_*.wav`、不写 `audio_manifest.json`、不碰 `script.json`（铁律 3）；
- 先查 `_cache_lookup(cache_dir, plan.synth_hash)`，命中直接返回 `(cache_path, cached_duration, True)`；
- 未命中则在 `tempfile.TemporaryDirectory(prefix="w2v_audition_")` 里以 `use_cache=False, write_cache=True, cache_dir_override=cache_dir` 合成，再 `_flush_cache_index`（铁律 4）；
- 用 `resolve_dialogue_speaker_inheritance` 按整话剧本重算说话人继承，保证试听声线与整话 S5 一致；
- 极端兜底：把音频复制成 `cache_dir / f".preview_{safe_beat_id(beat_id)}{suffix}"`，先写 `.tmp` 再 `os.replace` 原子落盘；
- 错误文案：`缺少 Stage 4 剧本文件：{path}` / `剧本里找不到 beat：{beat_id}` / `送音文本为空，无法试听` / `单句试听失败（{beat_id}）：{detail}`；
- `__all__` 增加 `audition_single_beat`。

### 3.5 Part 5 —— 审核台交互（前端）

**`studioApi.ts` 新增 `auditionBeatTts(episodeId, beatId, beat?)`**：POST 试听接口，body `{beat: beat ?? null}`，把响应转成 `URL.createObjectURL(blob)`，返回 `{blobUrl, durationMs: Number(X-W2V-Duration-Ms), cacheHit: X-W2V-Cache-Hit === '1'}`，非 2xx 抛后端 `detail`。

**`EpisodeStudioView.tsx`：**

- `ScriptFilterKey` 新增 `'ai_calibrated'`（标签「AI 已校正」）；
- 新增 `TTS_AFFECTING_FIELDS`（`narration_text` / `tts_text` / `speaker_role` / `voice_override` / `speed_override` / `emotion` / `tts_sound_effect` / `tts_intensity` / `tts_pitch`），用于判断"这句有没有未保存的配音改动"；
- `BeatRow` 新增 `aiCalibrated` / `auditionBusyBeatId` 两个 props，命中行 `bg-violet-50/35 border-l-2 border-l-violet-400` + 紫色「AI 校正」徽标（`bg-violet-100 text-violet-700`）；
- 状态 `aiCalibratedBeatIds: Set<string>`（切话次清空）、`auditionBusyBeatId`、`previewBlobUrlRef`；
- **双判据**：`isBeatAiCalibrated = aiCalibratedBeatIds.has(id) || beat.emotion_source === 'llm'`。前者是本次会话刚校正的，后者是持久化在剧本里的。
- 校正返回后 `setAiCalibratedBeatIds(new Set(report.updated_beats ?? []))`；
- `releasePreviewBlobUrl()` 在组件卸载与播放结束时 `URL.revokeObjectURL`，防内存泄漏；
- `beatHasPendingTtsChange(beatId)` 逐字段比较草稿与已存值；
- `runBeatAudition`：先停旧音源、设新 blob、`audio.onended` 释放 URL；命中缓存提示「命中 S5 缓存，未重复计费」，失败提示「试听失败：{msg}；已退回提示音」；
- `handlePreviewAudio` 分支：正在播 → 停；有真实音频且无未保存配音改动 → 走 `/api/episodes/{id}/audio/{beatId}?t=` 快路径；否则 → `runBeatAudition`；
- 「只看 AI 改动的 N 句」按钮（`bg-violet-50 border-violet-200`）切到 `ai_calibrated` 档并自动展开命中幕；
- 试听按钮忙碌态 `Loader2` + 「合成中…」。

**`MemoryView.tsx`：** `visual_traits` 为空时显示「待补外貌」琥珀徽标 + 文案「建议补充发色/服饰，防止后续识图认错人」+「去补写」按钮。

**`PanelZoomModal.tsx`：** 新增 `auditionBusyBeatId` prop，试听按钮标题改「即时试听当前情绪 / 声场 / 送音效果」，说明「共享 S5 缓存，不重复计费；成品会直接进 Stage 5 复用」，忙碌时禁用并显示「合成中…」。

### 3.6 试听接口契约

`POST /api/episodes/{episode_id}/beats/{beat_id}/audition` → `FileResponse`：

| 条件 | 状态码 | detail |
| :--- | :-- | :--- |
| 话次不存在 | 404 | `找不到话次：{episode_id}` |
| 该话 `status in {"queued","running"}` | 409 | `该话正在后台执行任务，请等待完成后再试听` |
| 已归档（`archived`） | 400 | `该话已清理过程文件（仅留成片），无法试听，请先从 Stage 1 重跑` |
| 无 Stage 4 剧本 | 400 | `该话还没有 Stage 4 剧本，请先运行撰稿` |
| 请求体 `beat.beat_id` 与路径不一致 | 400 | `请求体 beat.beat_id 与路径 beat_id 不一致` |
| 剧本里没有这句 | 404 | `剧本里找不到该句：{beat_id}` |
| `narration_text` 去空白 < 2 字 | 400 | `字幕原文去空白后至少需要 2 个字` |
| 合成失败（`TTSStageError`） | 400 | 原始信息 |

草稿合并用 `{**old_beat.model_dump(mode="json"), **incoming}` 再 `_merge_script_beats` + `_to_simplified_beat`；配置加载与 `JobRunner._stage_tts` 同源（`merge_pronunciation_overrides` / `merge_voice_cast` / `merge_series_tts` / `load_bible_characters`），保证试听与正式出片用同一套声线配置。响应头 `Cache-Control: no-store`、`X-W2V-Cache-Hit: 1|0`、`X-W2V-Duration-Ms`，`content_disposition_type="inline"`。

**进度单调保护（铁律 2 的服务端兜底）。** `_on_calibration_progress` 增加：

```python
batch_index = max(prev_idx, incoming_idx)
total_batches = max(prev_total, incoming_total)
```

`scene_id` / `scene_title` 为空时保留旧值。

## 四、验收与测试覆盖

新增 `backend/tests/test_patch_v449_studio_and_concurrency.py`（595 行，**10 例**），三组验收线，全离线（假合成器 + 假 LLM + `TestClient`，不触网、不消耗额度）。

**1. 新角色外貌抽取**

- `test_extract_visual_traits_picks_hard_features`：`"银色长发" in traits`、`"黑色风衣" in traits`、`"神情冷静" not in traits`、`len(traits) <= 80`。
- `test_extract_visual_traits_does_not_mix_characters`：两人同框时 `"白色西装" in traits` 且 `"红色外套" not in traits`（铁律 5）。
- `test_collect_missing_characters_carries_visual_traits`：`[p.name for p in profiles] == ["金秘书"]`、`"银色长发" in profiles[0].visual_traits`、`first_seen_ep == 2`。
- `test_backfill_fills_blank_visual_traits`：HTTP 200、`"金秘书" in payload["filled_visual_traits"]`、档案 `"银色长发" in profile.visual_traits`。

**2. S5 之前的单句试听**

- `test_audition_works_without_stage5_and_second_call_hits_cache`：`path.is_file()`、`duration_ms > 0`、`cache_hit is False`、`len(client.calls) == 1`；同时 `not list(audio_dir.glob("beat_*.wav"))`、`not (audio_dir / "audio_manifest.json").exists()`（铁律 3 的磁盘侧）。第二次 `cache_hit2 is True`、`path2 == path`、`duration_ms2 == duration_ms`、`len(client.calls) == 1`（假合成器**调用次数不增加**）。
- `test_stage5_reuses_audition_cache`：随后整话 S5 `stats.get("reused", 0) >= 1`、`len(client.calls) == calls_after_audition`（铁律 4）。
- `test_audition_endpoint_returns_wav_without_touching_script`：200、`content-type` 以 `audio/` 开头、有 `X-W2V-Duration-Ms`、`script_path.read_bytes() == before`。

**3. AI 校正并发**

- `test_calibration_progress_is_monotonic_and_decisions_keep_batch_order`：`llm.max_in_flight <= 3`（信号量生效）、`llm.finish_order[0] != "s1"`（确实乱序完成）、`indexes == sorted(indexes)`、`indexes == [0, 1, 2, 3]`、`[item["beat_id"] for item in captured] == ["b1", "b2", "b3"]`（铁律 1 + 2）。
- `test_calibration_concurrency_result_matches_serial`：`report.updated_beats == ["b1", "b2", "b3"]`、`parallel == serial`、`parallel_report.field_counts == serial_report.field_counts` —— 并发结果与串行逐字段等价。
- `test_calibration_skips_failed_batch_and_progress_still_completes`：单批失败后 `["b1", "b3"]`、`report.updated_beats == ["b1", "b3"]`、`len(done_events) == 3`、`indexes == sorted(indexes)`、`max(indexes) == 3`（失败批也不卡进度）。

**既有测试同步：** `backend/tests/test_patch_v447_emotion_and_calibrator.py::test_calibrate_on_progress_emits_start_and_done_per_batch` 由「每批开始 + 完成共 4 条事件」改为「开始 1 条（`batch_index=0`）+ 每批完成各 1 条（共 3 条）」，并新增 `done_events` 长度 2、`scene_id` 集合 `{"s1","s2"}`、`indexes == [0, 1, 2]` 三条单调断言。旧断言与新协议直接冲突，属于**协议变更导致的必然改写**，而非放松。

## 五、兼容性与回滚

**后端兼容性**

- `calibrate_episode_script` 的 `max_concurrency` 有默认值 `CALIBRATE_MAX_CONCURRENCY = 3`，所有既有调用点无需改动即获得并发；传 `max_concurrency=1` 可退回完全串行的墙钟行为（进度协议仍是新版，只是并发度为 1）。
- `audition_single_beat` 是**新增**函数，`_synthesize_beat` 的 `cache_dir_override` 默认为 `None` 时走 `_cache_dir(audio_dir)`，与原实现逐字节等价。
- `extract_character_visual_traits` 是新增纯函数，`collect_missing_characters_from_script` 的 `vision` 形参有默认值 `None`，不传时不抽外貌（旧行为）。
- 试听接口与 `BeatAuditionRequest` 均为新增，无既有路由语义变更。
- backfill 响应新增 `filled_visual_traits` 字段，属**纯增字段**，老前端忽略即可。

**前端兼容性**

- `ScriptFilterKey` 追加 `'ai_calibrated'`，既有档位 key 不变；`BeatRow` 新增 props 均为可选语义（不传即不渲染紫色样式）。
- `handlePreviewAudio` 保留原有 `/api/episodes/{id}/audio/{beatId}` 快路径作为首选，仅在有未保存配音改动或尚无音频时改走试听接口。
- 新增的颜色类（`violet-*` / `amber-*`）沿用 Tailwind 既有色板，不引入新依赖。

**回滚方式**

1. 并发回滚：`calibrate_episode_script(..., max_concurrency=1)` 或把 `CALIBRATE_MAX_CONCURRENCY` 改回 1。注意**进度协议是 v4.49 的新契约**，前端已按 `batch_index=0` 起手、单调递增解析；只回滚并发而不回滚进度协议是安全的，反过来则会让进度条卡住。
2. 试听回滚：前端删掉 `runBeatAudition` 分支即可退回旧行为，后端留着 `audition_single_beat` 不影响任何既有链路（它不写 `beat_*.wav`、不动 manifest）。
3. 外貌回滚：`collect_missing_characters_from_script` 不传 `vision` 即恢复 v4.48 语义；已写入档案的 `visual_traits` 是普通字段，可在审核台手工清空。
4. 整体回滚到 `81c987f` 需同时回滚 3 个后端模块、`web/server.py`、4 个前端文件与新增测试文件；因为 `test_patch_v447` 的进度断言已被改写，回滚代码时必须一并回滚该测试，否则会红。
