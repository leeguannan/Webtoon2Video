# PATCH v4.47 —— AI 校正模型配置 + MiniMax 全参数表现力 + AI 导演联动校正

- 基线提交：`92ef062`（PATCH v4.46）
- 变更规模：9 个 commit，累计 20 个文件 +5372 / −40（`e9a9500` 20 文件 +3671/−34、`cefe833` 1 文件 +38/−10、`4bf52ca` 5 文件 +297/−26、`b3074c4` 8 文件 +223/−96、`db8b232` 8 文件 +501/−19、`5b6e3b4` 1 文件 +13/−3、`2b8f340` 6 文件 +560/−174、`4495ba9` 3 文件 +377/−24、`4672eef` 2 文件 +46/−8）
- 验收命令：`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile` · `cd backend && /opt/homebrew/bin/ruff check src tests` · `npx tsc --noEmit` · `npm run build`

---

## 一、为什么做这个补丁

v4.46 的剧本已经能自动分配说话人、留白与音效，但**表演层是一刀切的**：

| 症状 | 根因 | v4.47 的修法 |
| :--- | :--- | :--- |
| 所有对白一个调子，愤怒与耳语听起来一样 | MiniMax 的 `emotion` / `sound_effects` / `pitch` / `intensity` 参数从未被调用 | `tts_minimax.synthesize` 开放全参数，S5 逐 Beat 下发，进指纹参与缓存 |
| 每句话的情绪要靠人工逐句填，20 分钟一话填不完 | 没有「AI 读上下文后给表演建议」的环节 | 新增 Stage 4B AI 校正（`s4b_calibrator`），六通道建议 + 硬闸门写回 |
| 校正模型只能跟着剧本模型走，想用更便宜的模型做不到 | 配置项里没有独立校正模型 | `models.calibrator` + `/api/config` 选项 + 前端下拉，留空回退剧本模型 |
| 多音字要整句改写才能念对 | 拼音标注只能走「汉字替换」 | `pronunciation_dict.tone` 原生拼音调，送音文本零改写 |
| 运镜全靠随机，校正想指定「推近」也只能靠概率 | `apply_auto_motions` 只认状态机自动推导 | 接受 `preferred_motions` 与 `locked_motion_ids`，人工锁定优先 |
| 校正中途看不出进度，20 分钟长话像卡死 | 接口是同步长请求，前端无反馈 | 分幕进度上报 + 居中遮罩（v4.47c+d） |

---

## 二、铁律

1. **字幕正文零改写**：校正只写 `emotion` / `tts_sound_effect` / `tts_intensity` / `tts_pitch` / `tts_text` / `sfx` / `pause_after_ms` / `motion`，`narration_text` 一个字符都不许变（`_apply_tts_text_proposal` 校验正文逐字一致，不一致整条拒绝）。
2. **人工锁定最高优先**：`manual_locks` 内的字段 AI 不得改写，记入 `skipped_locked` 并在前端回显。
3. **送音文本只加标签**：AI 只能在 `tts_text` 里插入 8 个语气标签与 `<#0.3#>`~`<#0.8#>` 停顿标签，禁止句首句尾、禁止连续堆叠。
4. **运镜必须过状态机闸门**：AI 给的 `motion` 仍要过 `apply_auto_motions` 的三条铁律，非法值（含 `pan_up` / `pan_down`）一律退回。
5. **旁白不是角色**（v4.47e 起）：旁白句不配置情绪与声场，AI 给了也丢弃。
6. **校正不动媒体**：校正只写 `04_script/`，不触发 S5/S6；重跑由人在前端显式确认。

---

## 三、实现细节

### commit 索引

| 版本 | commit | 主题 | 规模 |
| :--- | :--- | :--- | :--- |
| v4.47 | `e9a9500` | AI 校正模型配置 + MiniMax 全参数表现力 + AI 导演联动校正 | 20 文件 +3671/−34 |
| v4.47 补漏 | `cefe833` | 送音文本的人工锁定补全 + 校准结果条前置 | 1 文件 +38/−10 |
| v4.47b | `4bf52ca` | 校正器 Code Review 五项定向修复 | 5 文件 +297/−26 |
| v4.47c | `b3074c4` | AI 校正改默认人工触发（可选开关）+ 校正前自动落盘 | 8 文件 +223/−96 |
| v4.47c+d | `db8b232` | 校正分幕进度遮罩 + beats 表现力字段回显 + 情绪口径放宽 | 8 文件 +501/−19 |
| v4.47c+d 微修 | `5b6e3b4` | 校正进度轮询竞态兜底，杜绝滞后回包重弹遮罩 | 1 文件 +13/−3 |
| v4.47e | `2b8f340` | 旁白去情绪/声场 + 分句三分类判定 + 声场力度联动 | 6 文件 +560/−174 |
| v4.47f | `4495ba9` | 对话暂停收敛（稀疏句中停顿 + 留白克制护栏） | 3 文件 +377/−24 |
| v4.47f 修复 | `4672eef` | `pause_after_ms` 跨幕下限抬升导致的未赋值错误 | 2 文件 +46/−8 |

### Part 1 · v4.47（`e9a9500`）—— 校正器主体

新增 `backend/src/stages/s4b_calibrator.py`（本 commit 主体，v4.47 累计 +1180 行，最终 1549 行）与提示词 `backend/prompts/calibrate.md`（134 行）。

**六通道顺序**（模块文档明写）：`emotion` → `voice_effect` → `tts_text` → `sfx` → `pause_after_ms` → `motion`。模型只提建议，写回全部走安全收敛。

关键常量：`CALIBRATION_FIELDS`（6 项）、`CALIBRATE_PROMPT_FILENAME = "calibrate.md"`、`ALLOWED_INTERJECTIONS`（8 个：`(sighs)(chuckle)(gasps)(inhale)(breath)(emm)(snorts)(pant)`）、`PAUSE_TAG_MIN_SECONDS = 0.3` / `PAUSE_TAG_MAX_SECONDS = 0.8`、`SFX_TARGET_MIN = 4` / `SFX_TARGET_MAX = 9`、`PAUSE_MIN_MS = 0` / `PAUSE_MAX_MS = 2000`、`PAUSE_CROSS_PANEL_FLOOR_MS = 400`、`PAUSE_CROSS_SCENE_FLOOR_MS = 1150`、`EMOTION_WHITELIST` / `VOICE_EFFECT_WHITELIST`（各自绑 `MINIMAX_STABLE_EMOTIONS` / `MINIMAX_SOUND_EFFECTS`）、`SFX_CATALOG_LIMIT = 40`。

关键函数：

- `_apply_tts_text_patch(original, proposal)`：只接受 `{"insert": [{"after": "锚点", "tag": "(sighs)"}]}` 形式，逐条校验「锚点必须命中」「标签在白名单」「不落句首句尾」「不与已有标签相邻堆叠」，只把通过的插进去。
- `_apply_tts_text_proposal(original, proposal, *, sfx_locked)`：字符串形式时要求「去掉标签后正文逐字一致」，否则整条拒绝；`sfx_locked` 时保留原 `[sfx:key]`。
- `build_calibration_batches(beats, *, context_before=2, context_after=2)`：按 `scene_id` 连续分组，每批带前后各 2 句上下文（上下文句只用于理解，不允许指定字段）。
- `render_calibration_prompt(batch, *, beats, scenes, style_profile, sfx_catalog, fields, panel_metas, assets_dir)`：渲染 `{{FIELDS}}` / `{{SCENE_INFO}}` / `{{STYLE_PROFILE}}` / `{{SFX_CATALOG}}` / `{{BEATS}}`。
- `_request_batch`：`temperature=0.2`、`max_tokens=4000`、`enable_thinking=False`，外层 `run_with_model_fallback(model, _call, label="Stage 4B AI 校正")`。
- `apply_calibration_decisions(beats, decisions, *, fields=None, respect_locks=True, panel_metas=None, scenes=None, style_profile=None, sfx_catalog=None, assets_dir=None)`：**纯函数**，返回 `CalibrationReport`；音效 key 不在曲库时用 `sfx_fallback_key` 兜底；`motion` 交给 `apply_auto_motions`，人工锁定走 `locked_motion_ids`。
- `calibrate_episode_script(...)`：串行跑批次，单批异常 `continue` 并打 `[s4b_calibrator] 告警：第 N 批校正失败（…），跳过该批`——一批模型抽风不让整话白跑。

**数据契约**（`backend/src/core/schemas.py`）：`MINIMAX_STABLE_EMOTIONS` 8 值（happy / sad / angry / fearful / disgusted / surprised / calm / fluent，注释明确「严禁 whisper」）；`MINIMAX_SOUND_EFFECTS` 4 值（lofi_telephone / spacious_echo / auditorium_echo / robotic）；`MANUAL_LOCK_FIELDS` 6 项；`ScriptBeat` 新增 `emotion`、`emotion_source`（`auto|llm|manual`）、`tts_sound_effect`、`tts_intensity`（−100~100）、`tts_pitch`（−12~12）、`manual_locks`；`_normalize_emotion` 把非法值收敛为 `None` 而不是抛错（旧剧本里的脏数据不能卡死整话）；`_dedupe_manual_locks` 去重保序。

**MiniMax 全参数**（`backend/src/providers/tts_minimax.py`）：`synthesize(..., emotion, sound_effect, intensity, pitch, pronunciation_tones, text_normalization=True)`。三个坑点：

- 情绪必须写进 `voice_setting.emotion`，顶层 `payload["emotion"]` 会被服务端忽略（本补丁删掉了旧的顶层写法）；
- 音量与音色改走 `voice_modify`，且**只在需要时写入**（`intensity == 0` 不写，避免把服务端默认值覆盖成 0）；
- 拼音走 `pronunciation_dict = {"tone": [...]}`，`_EMOTION_RULES` 追加 `(("流畅", "生动", "轻快"), "fluent")`。

### Part 2 · v4.47（`e9a9500`）—— S5 逐 Beat 表演注入

`backend/src/stages/s5_tts.py`：

- `normalize_pinyin_tone_value(value)` 把 `yín háng` / `yin2hang2` 等归一成 `(yin2)(hang2)`；`split_pronunciation_overrides` 把旧式汉字替换与新式拼音调拆成两族；`collect_pronunciation_tones(spoken, overrides)` 产出 `银行/(yin2)(hang2)` 形式，按 key 长度降序且只下发正文真正命中的词条。
- `_BeatSynthPlan` 新增 5 个字段；`_normalize_beat_emotion/sound_effect/intensity/pitch` 把 `0` 视为「不干预」。**关键**：只有非空值才写进 fingerprint，老工程指纹一字节不变，缓存命中率与 v4.46 完全一致。
- `acoustic_synth_kwargs(client, plan)` 用 `inspect.signature(client.synthesize)` 过滤参数——Qwen / Edge / FakeClient 不支持这些参数就一个都不传，不会 `TypeError`。

### Part 3 · v4.47（`e9a9500`）—— 运镜接受 AI 偏好

`backend/src/stages/s4_scriptwriter.py`：`MOTION_AUTO_ALLOWED`（static / zoom_in / zoom_out / pan_left / pan_right / shake，**不含** `pan_up` / `pan_down`）；`_motion_preference_allowed(candidate, *, same_panel, prev_motion, motion_streak, shake_streak, max_shake_streak, max_dynamic_streak)`；`apply_auto_motions(..., preferred_motions=None, locked_motion_ids=None)`：人工锁定的 Beat 保留原 motion **且参与相邻推导**，锁定项不参与「规则 E 换向」。

### Part 4 · v4.47（`e9a9500`）—— 配置、接口、流水线与前端

- `backend/src/core/config.py`：`models.calibrator: str = ""`、`AppConfig.auto_calibrate_after_s4: bool = True`（v4.47c 改 False）、`resolve_calibrator_model(config)` 留空回退 `models.script`。
- `backend/src/web/server.py`：`CALIBRATOR_MODEL_OPTIONS`（qwen4-max / qwen3.8-max / qwen3.7-plus / qwen-plus / deepseek-v4.1-flash-1017）；`CalibrateRequest(fields=None, respect_locks=True, model=None)`；`PRESERVED_BEAT_FIELDS` 与 `NULLABLE_BEAT_FIELDS` 各追加表现力字段（后者含 `emotion` / `tts_sound_effect` / `tts_intensity` / `tts_pitch`，`_merge_script_beats` 里 `emotion is None` 时把 `emotion_source` 改回 `"auto"`）；`POST /api/episodes/{episode_id}/calibrate`（404「该话还没有 Stage 4 剧本」/ 503「AI 校正模型不可用：…」/ 400「AI 校正产出非法剧本：…」，写 `script.json` + `script_readable.md`，不动 S5/S6）；`GET/PUT /api/config` 增加 `calibratorModel` 读回与持久化（`is not None` 判断，空串表示「跟随剧本模型」）。
- `backend/src/web/job_runner.py`：`_auto_calibrate(state, series_dir, episode, llm_client)`，S4 后 `try/except` 包住，日志「[Stage 4B+] AI 校正完成：{n} 句被调整（音效 +{m}）」；失败「[Stage 4B+] AI 校正失败（已保留原剧本）：{exc}」。
- 前端：`EpisodeStudioView.tsx` 新增 `EMOTION_OPTIONS` / `VOICE_EFFECT_OPTIONS` / `MANUAL_LOCK_LABELS` / `CALIBRATION_FIELD_OPTIONS` 与表现力编辑区（`performanceOpen` 默认「有值或已锁定」才展开，`emotionSourceLabel` 回显 已锁定 / AI / 自动，`lockBeatFields` 逐字段上锁）；「AI 一键校正」面板（字段多选 + 「尊重人工锁定」开关）；`handleRunCalibrate` 遇未保存草稿先拦：「本地还有未保存的解说稿改动，请先保存后再执行 AI 一键校正（校正按后端已落盘的剧本改写，会覆盖未保存内容）。」；新建 `PanelZoomModal.tsx`（分镜放大对照）；`ConfigDictView.tsx` 增加「AI 校正模型」下拉；`studioApi.calibrateEpisode`；`types/studio.ts` 加 `CalibrationField` / `CalibrateReport` 与表现力字段。

提示词口径（`calibrate.md`，以下为 v4.47 全部 commit 收敛后的最终口径；情绪放宽发生在 v4.47c+d，暂停与送音收紧发生在 v4.47f，见 Part 8 / Part 11）：8 情绪「凡带情绪倾向 / 语气起伏 / 对话交锋 / 氛围铺垫都要给，稳重铺垫用 calm、轻快推进用 fluent，纯机械衔接才留空」；`voice_effect` 可带 `{"effect": "...", "intensity": -20}`；`tts_text` 只用 8 个语气标签 + `<#0.3#>`~`<#0.8#>`，整话 0~5 处、单句最多 1 处；`sfx` 全话 4~9 个且必须给 `anchor`；`pause_after_ms` 基准 150~250 / 跨格 400 / 跨幕 1150；`motion` 6 值禁竖扫。

### Part 5 · v4.47 补漏（`cefe833`）

只改 `EpisodeStudioView.tsx`（38/−10）：批量替换改过 `tts_text` 的句子**自动给 `tts_text` 上锁**（AI 校正不再覆盖人工措辞）；手动插停顿标签的三处入口（语气标签 / 锚点插入 / 句中铺底）都调 `lockBeatFields(beat.beat_id, ['tts_text'])`；校准结果条从消息流末尾**前移到最前**（最多同时显示 2 条），并加按钮「立即从 S6 重跑成片（0 TTS 费用）」→ `handleStageRerunClick('s6_timeline')`。

### Part 6 · v4.47b（`4bf52ca`）—— Code Review 五项定向修复

1. `backend/src/core/normalize.py` 新增 `optional_clamped_int(value, *, low, high) -> int | None`（None / 空串 / 布尔 / 不可解析 → None），`tts_intensity` / `tts_pitch` 改用它——此前 `coerce_int` 默认 0 导致 `0 != null`，前端把所有 Beat 的表演面板都默认展开了。
2. `render_calibration_prompt` 新增 `panel_metas` 参数并用 `_index_panel_metas` 归一，`is_wide` 现在反映真实宽高比，不再永远 False。
3. `sfx_catalog=None` 时回退 `get_effective_sfx_catalog(assets_dir)`，不再喂空曲库给模型。
4. `tts_text` 为空时以 `narration_text` 为基准做插入（结果只写回 `tts_text`）；`sfx` 允许 `position == 0`（句首音效，S5 支持），原来 `position < 0` 的过滤错杀了它。
5. 情绪被改写的分句记入 `emotion_updated_ids`，不再保留旧运镜偏好，交 `apply_auto_motions` 按新情绪重推。

### Part 7 · v4.47c（`b3074c4`）—— 默认人工触发 + 校正前自动落盘

- `auto_calibrate_after_s4` 默认 `True → False`：S4 出稿保持纯净，人改完再手动触发；配置接口 `autoCalibrateAfterS4` 可回显与持久化，前端 `App.tsx` 默认关闭。
- 前端 `runCalibrationRequest`：本地有未保存草稿时**先自动落盘再无感继续校正**；保存失败则中止并提示「保存失败：后端拒绝了这次保存，已中止 AI 校正，草稿仍保留在本地。」
- 校正返回后按 `field_counts` 判断后续动作：`timelineTouched`（pause_after_ms / motion / sfx）→ 需重跑 S6；`voiceTouched`（emotion / voice_effect / tts_text）→ 需重跑 S5。结果提示明确写出「情绪 / 声场 / 送音的改动要重跑 Stage 5；停顿 / 运镜 / 音效要重跑 Stage 6 时间轴」。

### Part 8 · v4.47c+d（`db8b232`）—— 分幕进度遮罩 + 字段回显 + 情绪口径放宽

- `calibrate_episode_script` 新增 `on_progress` 回调，事件 `{"batch_index": 1 基, "total_batches", "scene_id", "done": bool}`，每批开始与 `finally` 各发一次（失败批也推进），回调自身异常只打告警。
- `server.py`：`app.state.calibrate_progress` 维护 `running / finished / batch_index / total_batches / scene_id / scene_title / done / error / updated_at`，POST 异常先标 `error` 再抛；新增 `GET /api/episodes/{episode_id}/calibrate/progress`（无记录返回空进度 200，不 404）；`beats()` 回传 6 个表现力字段 + `manual_locks` + `sfx_position` + `sfx_suggestions`。
- 前端：`fetchCalibrateProgress` 500ms 轮询，`z-[60]` 居中遮罩「正在校正第 X/Y 幕 · 幕标题」+ 百分比，盖全页禁编辑；`PanelZoomModal` 同步展示情绪/声场/力度/音高的回显。
- `calibrate.md` 情绪口径放宽（见 Part 4），铁律 4 从「一切克制」改为「声场、留白、运镜仍要克制，情绪按口径正常给」。

### Part 9 · v4.47c+d 微修（`5b6e3b4`）—— 轮询竞态兜底

13 行改动：弹遮罩时 `setCalibratePanelOpen(false)`；轮询闭包加局部 `pollCancelled`，`.then` 里 `if (!pollCancelled) setCalibrateProgress(...)`；`finally` 先置 `pollCancelled = true` 再 `clearInterval`；遮罩渲染条件从 `calibrateProgress &&` 改为 `calibrateBusy && calibrateProgress &&`——**杜绝请求结束后滞后的回包把遮罩重新弹出来**。

### Part 10 · v4.47e（`2b8f340`）—— 旁白去情绪/声场 + 分句三分类

- `s4b_calibrator.py`：`_NARRATOR_ROLES = frozenset({"", "narrator", "旁白", "解说", "讲解者"})`、`is_narrator_role`、`classify_beat_speech_kind(beat)` 三分类（旁白类 → `narrator`；非旁白且 `narration_text` 含引号 → `dialogue`；其余 → `flashback_or_thought`），提示词里每个 Beat 多带一个 `speech_kind`；`apply_calibration_decisions` 的旁白分支丢弃 AI 给的 emotion / voice_effect，字段开放且未锁定时把历史残留清回 `None`（情绪连 `emotion_source` 回 `"auto"`），锁定则记 `skipped_locked`；tts_text / sfx / pause / motion 四通道对旁白照常生效。
- `s5_tts.py`：`_NARRATOR_ROLES` 补「讲解者」，`_resolve_beat_synth_plan` 对旁白强制 `emotion = sound_effect = intensity = None`（`tts_pitch` 不拦、不进指纹）。
- 前端：`NARRATOR_ROLE_NAMES` 同口径；旁白句隐藏情绪/声场/力度控件并提示「旁白仅作客观叙述，不配置情绪与声场」（音高仍可调）；切回旁白时清 `emotion / emotion_source / tts_sound_effect / tts_intensity` 并从 `manual_locks` 摘掉 emotion 与 voice_effect（保留 tts_pitch）；声场选回「正常」时连力度一起清空；批量批改说话人与弹窗切换走同一套清理。
- `calibrate.md` 新增「分句三分类」小节，铁律 5 改为「narrator 不给 emotion 与 voice_effect，句中停顿仍可给」。

### Part 11 · v4.47f（`4495ba9`）—— 对话暂停收敛与留白克制

新增常量：`PAUSE_TAG_MAX_PER_BEAT = 1`、`PAUSE_TAG_EPISODE_MAX = 5`、`PAUSE_TAG_MIN_CORE_LEN = 10`、`_HEAVY_PAUSE_PUNCT = frozenset("…—。！？；!?")`、`HEAVY_PAUSE_AFTER_MS = 700`、`MAX_HEAVY_PAUSE_PER_SCENE = 2`。

- `_is_pause_tag`、`_masked_core`（标签换等长空格，保证偏移不漂）、`_core_len_without_tags`、`_near_heavy_punct(masked, index)`、`class _PauseTagBudget`（`take()` 扣配额）。
- `_apply_tts_text_patch` / `_apply_tts_text_proposal` 接受 `budget`：AI **新增**的 `<#...#>` 四道拦截——正文不足 10 字、单句已加 1 个、紧邻强标点、整话配额耗尽；只丢这一条，同句的语气标签不受影响；已有停顿标签原样保留。
- `apply_calibration_decisions` 的 `pause_after_ms` 重锤防扎堆：同幕还有下一句且上一句刚被拉长 → 丢弃；本幕已满 2 处 → 丢弃。
- `calibrate.md` 重写 `pause_after_ms` 段「85%~90% 留空、重锤 750~1150 每幕最多 1~2、紧迫 60~120」，与 tts_text 的稀缺口径呼应。

### Part 12 · v4.47f 修复（`4672eef`）—— 跨幕下限抬升的 `UnboundLocalError`

`pause_after_ms` 里 AI 建议值改名 `suggested`，与抬升后的 `value` 拆开；`scene_heavy = heavy_pause_by_scene.get(scene_id, 0)` 改为**无条件先取值**——旧写法只在「建议 ≥ 700」分支赋值，当跨幕下限把 500ms 抬到 1150ms 时进入第二个分支就抛 `UnboundLocalError`。只有 `suggested >= HEAVY_PAUSE_AFTER_MS` 才计入该幕配额与紧邻标记。

---

## 四、验收与测试覆盖

测试文件 `backend/tests/test_patch_v447_emotion_and_calibrator.py`（1663 行，57 例），按 commit 分组：

**v4.47（`e9a9500`，30 例）**
- MiniMax 参数：`test_minimax_emotion_goes_into_voice_setting_not_top_level`、`test_minimax_rejects_whisper_and_unknown_emotion`、`test_minimax_writes_voice_modify_only_when_needed`、`test_minimax_writes_pitch_and_text_normalization`、`test_minimax_writes_pronunciation_dict_tone`。
- 拼音：`test_tone_value_normalization`、`test_tone_overrides_keep_han_characters_and_only_matching_entries`、`test_plain_han_replacement_still_works`、`test_split_pronunciation_overrides_separates_two_families`。
- 指纹与 provider 兼容：`test_default_beat_keeps_legacy_fingerprint`、`test_emotion_change_only_invalidates_its_own_beat`、`test_emotion_instruction_does_not_change_fingerprint`、`test_acoustic_kwargs_skipped_for_providers_without_support`、`test_acoustic_kwargs_filter_empty_values`、`test_pinyin_tones_reach_plan_and_fingerprint`。
- 校正闸门：`test_calibration_never_touches_narration_text`、`test_calibration_respects_manual_locks`、`test_calibration_respects_sfx_pause_and_motion_locks`、`test_calibration_sfx_lock_keeps_existing_inline_sfx`、`test_calibration_ignores_unknown_emotion_and_effect`、`test_calibration_rejects_tts_text_body_rewrite`、`test_calibration_rejects_illegal_motion_via_auto_motions`、`test_calibration_clamps_pause_into_range`、`test_calibration_limits_sfx_density`、`test_calibration_batches_group_by_scene`、`test_calibrate_episode_script_uses_model_and_survives_bad_batch`。
- 配置与接口：`test_resolve_calibrator_model_falls_back_to_script_model`、`test_config_payload_exposes_calibrator_options`、`test_put_config_persists_calibrator_model`、`test_calibrate_endpoint_writes_script_and_returns_report`。

**v4.47b（`4bf52ca`，5 例）**：`test_calibration_falls_back_to_narration_when_tts_text_empty`、`test_render_prompt_uses_real_panel_metas_and_default_sfx_catalog`、`test_calibrate_episode_script_forwards_panel_metas_to_prompt`、`test_emotion_change_allows_motion_rederivation`、`test_normalize_script_payload_keeps_optional_performance_fields_none`。

**v4.47c（`b3074c4`，2 例）**：`test_auto_calibrate_after_s4_defaults_to_off`、`test_config_api_persists_auto_calibrate_switch`。

**v4.47c+d（`db8b232`，3 例）**：`test_studio_beats_payload_keeps_performance_fields`、`test_calibrate_on_progress_emits_start_and_done_per_batch`、`test_calibrate_progress_endpoint_empty_then_finished`。

**v4.47e（`2b8f340`，7 例）**：`test_is_narrator_role_aliases`、`test_classify_beat_speech_kind_three_ways`、`test_render_prompt_contains_speech_kind`、`test_calibration_drops_emotion_and_effect_for_narrator`、`test_calibration_clears_legacy_residue_for_narrator`、`test_narrator_keeps_tts_sfx_pause_motion_channels`、`test_s5_plan_forces_none_for_narrator_performance`。

**v4.47f（`4495ba9` / `4672eef`，5 例）**：`test_short_line_rejects_new_pause_tag`、`test_heavy_punctuation_blocks_adjacent_pause_tag`、`test_pause_tag_budget_is_capped_per_beat_and_per_episode`、`test_heavy_pause_after_is_capped_per_scene`、`test_pause_after_across_scene_floor_is_safe`（b1 建议 500ms → 抬到 `PAUSE_CROSS_SCENE_FLOOR_MS == 1150`，`field_counts["pause_after_ms"] == 1`）。

**夹具与兼容**：测试夹具 `FakeTTS` / `MiniMaxLikeTTS` / `FakeLLM`；`test_patch_v34_minimax_tts.py`（13 行）、`test_patch_v444_*.py`（5 行）、`test_schemas.py`（12 行）随契约同步。

**交付验证**：`pytest -n auto --dist loadfile` 全绿；`ruff check src tests` → All checks passed；`npx tsc --noEmit` 零错误；`npm run build` 通过。

---

## 五、兼容性与回滚

**兼容性**

- 老剧本：新增字段全部可选，`emotion` 非法值收敛为 `None`、`tts_intensity` / `tts_pitch` 用 `optional_clamped_int`（缺省 `None` 而不是 `0`），旧 `script.json` 读回不报错。
- 缓存：只有非空表现力字段进 TTS 指纹，v4.46 及更早工程的缓存命中率不变；改一句的情绪只失效该句。
- Provider：`acoustic_synth_kwargs` 按签名过滤，Qwen / Edge / FakeTTS 零改动即可跑。
- 前端：表演面板默认折叠（仅「有值或已锁定」展开），不改既有操作路径；`auto_calibrate_after_s4` 默认关闭后，S4 完成不再自动改稿。
- 接口：`POST /api/episodes/{id}/calibrate` 新增，老客户端不受影响；`GET /api/config` 多返回两个键。

**回滚**

```bash
git revert 4672eef 4495ba9 2b8f340 5b6e3b4 db8b232 b3074c4 4bf52ca cefe833 e9a9500 --no-commit
```

按需局部回滚：

- 只要「关掉自动校正」：`auto_calibrate_after_s4` 已默认关闭，无需回滚。
- 只要「关掉旁白净化」：`s5_tts._resolve_beat_synth_plan` 里的旁白强制 `None` 分支单独去掉即可，校正器的丢弃逻辑可独立保留。
- 只要「松开停顿收敛」：把 `PAUSE_TAG_EPISODE_MAX` 调到 999 并停用 `_PauseTagBudget` 传参；`pause_after_ms` 的每幕 2 处上限需一并去掉 `MAX_HEAVY_PAUSE_PER_SCENE`。
- 回滚后必须重跑一次 S5（表演参数变了）与 S6（停顿时长变了），只重跑 S7 会留下旧音轨。

**已知限制**

- 校正按「幕」串行跑，20 分钟长话仍是分钟级等待；进度遮罩只解决体感，不减少耗时。
- `classify_beat_speech_kind` 只看 `narration_text` 里有没有引号，旁白中引用角色原话会被误判成 `dialogue`。
- 旁白与内心独白共用 `_NARRATOR_ROLES` 之外的同一套情绪白名单，独白能挂情绪、旁白不能，但两者的 `speaker_role` 都可能为空串，靠 S4 写入规范名区分。
- 停顿配额是整话级硬上限（5 个），极长话（>30 分钟）会显得过于稀疏。
