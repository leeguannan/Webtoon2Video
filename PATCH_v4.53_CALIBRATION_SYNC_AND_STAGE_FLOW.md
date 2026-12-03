# PATCH v4.53 —— AI 校正送音显示与写入修复 + S5/S6 单步重跑与 S7 正片/草稿全链路

- 基线提交：`2d22349`（PATCH v4.52：低画质快速审片草稿出片 + 一键转正式高清出片）
- 变更规模：9 个文件改动 +1198/−94；新增 1 个文件（`backend/tests/test_patch_v453_tts_display_and_stage_flow.py`，480 行 / 15 条用例）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v453_tts_display_and_stage_flow.py`、`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile`、`cd backend && /opt/homebrew/bin/ruff check src tests`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

四个独立但同源的伤口，全部发生在「AI 校正 → 人工审核 → 重跑某一步」这条最短路径上：

| 现象 | 根因（v4.52 的实际行为） | 后果 |
| :--- | :--- | :--- |
| 校正报告说「送音改动 3 句」，可审核台一行字都看不见 | 折叠态只显示字幕摘要；`ScriptBeatRow` 以 `beat_id` 作 React key，校正原地写回 `tts_text` 不触发重挂载 | 人工无法确认校正到底写了什么，等于盲审 |
| 同一句里既有 `(sighs)` 又有 `[sfx:boom_hit]` 时，音效整条丢失 | 通道 3 先插语气词把锚点「推开门」切成交叉标签；通道 4 只用 `text.find(anchor)` 定位，找不到就整句 `return None` | 一个合法音效被另一条合法改动连坐 |
| 模型把 `[sfx:key]` 直接写进 `tts_text` → 整句被拒绝，连同时的正确语气词一起丢 | `_apply_tts_text_patch` 见到音效标签就整句放弃 | 送音改动全灭 |
| 单批模型调用失败，界面只有一句「校正完成」 | `_run_batch` 异常只写 stderr，`CalibrationReport` 无失败字段 | 3 幕里失败 2 幕，用户以为全成功 |

另一侧是重跑语义的混乱：S5/S6 卡片上的按钮实际按 `mode` 一路往下跑，点「重跑 S5」会顺带重跑 S6/S7；
S7 的入口分散在「出片」「草稿」多套流程里，既没有「我只要这一步」的能力，也没有「缺什么产物才报错」的可读提示。

本补丁的取舍是：**后端的重跑边界由显式终点 `to_stage` 表达，前端的按钮语义直接映射到具体的 `(from_stage, to_stage, quality)` 三元组**，
不新增抽象层，也不改既有的 `mode` 分支。

## 二、五条铁律

1. **`narration_text` / `tts_text` 双文本分离不可合并**：校正与人工只写 `tts_text`，字幕文本不动。
2. **`[sfx:key]` 永不进 TTS 引擎**：标签在送音前剥掉，音效只作时间轴独立事件。
3. **`to_stage` 缺省时零回退**：不传 `to_stage` 的调用（老前端、CLI、既有测试）走原 `mode` 分支，执行阶段序列与 v4.52 完全一致。
4. **只有真的覆盖了 S6 才清「停顿已更新」提示**：`rerunRebuildsTimeline(fromStage, toStage)` 是唯一判据，不允许按按钮名字拍脑袋清标记。
5. **测试全离线**：假 LLM + `TestClient` + 源码字符串断言，不触网、不消耗额度。

## 三、实现细节

### Part 1 —— 校正器写入修复（`backend/src/stages/s4b_calibrator.py`，+217）

**1.1 报告暴露失败批次**

```python
#: Patch v4.53：失败批次数（以前单批失败只写 stderr，界面完全看不见）。
failed_batches: int = 0
#: Patch v4.53：失败批次的原因摘要（最多保留 5 条）。
batch_errors: list[str] = field(default_factory=list)
```

`to_dict()` 同步输出 `"failed_batches": int(...)` 与 `"batch_errors": list(...)`。
`calibrate_episode_script` 在 `_run_batch` 抛异常时累加计数，并把
`f"第 {batch.index + 1} 幕（{batch.scene_id or '未命名'}）：{type(exc).__name__}: {exc}"`
写进 `batch_errors`（`len(batch_errors) < 5` 才追加），收尾时写回 report。

**1.2 两个新的定位原语**

| 函数 | 契约 |
| :--- | :--- |
| `_tags_touching(text, index) -> list[str]` | 列出插入点前后紧挨着的标签：前 32 字符后向匹配 + 后 32 字符前向匹配。用于区分「音效 vs 音效」（真堆叠）与「音效 vs 语气词/停顿」（合法共存） |
| `_find_anchor_insert_pos(text, anchor) -> int` | 先 `text.find(anchor)`；失败则用 `_strip_tags(text)` 得纯正文与标签位移表，在纯正文里找锚点，再按 `for tag_offset, tag in tags: if tag_offset <= core_pos: shift += len(tag)` 映射回带标签偏移；`-1` 表示锚点确实不存在 |

`_find_anchor_insert_pos` 正是为了通道 3 先把 `(sighs)` 插进「推开门」中间之后，通道 4 的音效锚点仍能定位。

**1.3 音效标签不再连坐整句**

`_apply_tts_text_patch(...)` 新增三个入参：

```python
def _apply_tts_text_patch(
    ..., sfx_locked: bool = False,
    sfx_catalog_keys: set[str] | None = None,
    sfx_remaining: int | None = None,
) -> ...
```

遇到 `_is_inline_sfx(tag)` 时不再整句 `return None`：

- `key` 不在曲库 / 已锁 / 本话额度用尽 → `continue`（只丢这一条）；
- 锚点找不到、句首句尾、仅当**两个音效标签相邻**（`any(_is_inline_sfx(t) for t in _tags_touching(...))`）→ 丢该条；
- 其余情况照常插入并计数。

配套新增 `_inline_sfx_key(tag)`（`_INLINE_SFX_RE.fullmatch` 取 `group(1).lower()`）与 `_inline_sfx_keys(text)`。

**1.4 模型直接把音效写进 `tts_text`**

`_apply_tts_text_proposal(...)` 新增 `sfx_catalog_keys` / `sfx_remaining` 并透传；字符串分支新增保留逻辑：
`seen_inline` 去重、`inline_offsets` 同位去重、额度递减；非音效标签照常保留。
合并时按 `prop_tags` 原始顺序重建 `final_tags`，同位叠加检查中「任一侧是音效」直接跳过。

**1.5 计数回填**

`apply_calibration_decisions` 调用处传
`sfx_catalog_keys=catalog_keys, sfx_remaining=max(0, SFX_TARGET_MAX - report.sfx_inserted)`；
写入后统计 `_inline_sfx_keys` 差集，累加 `report.sfx_inserted` 与 `report.field_counts["sfx"]`；
通道 4 的插入位置改用 `position = _find_anchor_insert_pos(text, anchor)`（允许 `position == 0`）。

### Part 2 —— 校正提示词补「脱敏字替换的写法」（`backend/prompts/calibrate.md`，+17）

模型曾把「只做同音词替换」也写成 `{"insert": [...]}` 结构，导致整条 `tts_text` 被拒。新增小节：

- 仅做同音词替换 → `"tts_text"` 直接写完整字符串，示例 `"tts_text": "他指使那个混蛋的！"`；
- 只有插入语气词 / 停顿标签时才用 `{"insert": [{"after": "...", "tag": "..."}]}`；
- 两种写法不混用。

### Part 3 —— 重跑边界：`to_stage` 与前置产物校验（`backend/src/web/job_runner.py`，+126）

**3.1 提交期校验**

`submit_episode(..., to_stage: str | None = None)`：

```python
if to_stage is not None:
    if to_stage not in STAGE_IDS:
        raise JobError(f"未知终点阶段：{to_stage}")
    if STAGE_IDS.index(from_stage) > STAGE_IDS.index(to_stage):
        raise JobError(f"终点阶段不能早于起点阶段：{from_stage} → {to_stage}")
```

日志改为 `f"{from_stage} → {to_stage}"` 并透传到 `_run_episode(..., to_stage=to_stage)`。

**3.2 执行期收敛**

`_run_episode(..., to_stage=None)` 中，`if to_stage is not None:` 直接取 `end_index = STAGE_IDS.index(to_stage)`
并 log「本轮只跑到 X（单步 / 区间重跑）」；否则原 `storyboard_prep` / `phase1_only` / `full_video` 分支逐字保留。

**3.3 缺产物说明缺哪一步**

```python
@staticmethod
def _require_stage_artifact(series_dir, episode_no, stage, message) -> None:
    rules = {"s5_tts": ("05_audio", "audio_manifest.json"),
             "s6_timeline": ("06_plan", "timeline.json")}
    path = series_dir / "episodes" / f"ep_{int(episode_no):03d}" / dir_name / filename
    if not path.is_file():
        raise JobError(message)
```

- S6 前：`"Stage 5 尚未完成（缺少音频清单），请先执行 S5 或直接点击 S7 出片"`
- S7 前：`"Stage 6 尚未完成（缺少时间轴计划），请先执行 S6 或直接点击 S7 出片"`

### Part 4 —— API 契约（`backend/src/web/server.py`，+20）

`RerunRequest` 与 `ScriptUpdateRequest` 都新增 `to_stage: str | None = None`。
rerun 端点做两层 400：

```python
detail=f"to_stage 不合法：{payload.to_stage}"
detail="to_stage 不能早于 from_stage：{from_stage} → {to_stage}"
```

两处调用都透传 `to_stage=payload.to_stage`。

### Part 5 —— 前端契约（`src/`，+411）

**5.1 类型与调用链（`src/types/studio.ts`、`src/App.tsx`）**

- 新增 `RerunFromStageHandler = (episodeId, stageId, quality?: RenderQuality, toStage?: StageId) => Promise<void> | void`。
- `CalibrateReport` 增可选 `failed_batches?: number` / `batch_errors?: string[]`。
- `rerunEpisode(episodeId, fromStage, mode, quality?, toStage?)`，请求体 `...(toStage ? { to_stage: toStage } : {})`，toast 追加 `` · 跑到 ${toStage} ``。
- `handleRerunFromStage(episodeId, stageId, quality?, toStage?)`：
  `effectiveToStage = toStage ?? (stageId === 's7_renderer' ? 's7_renderer' : undefined)`，mode 改为 `if (effectiveToStage || idx >= 5) mode = 'full_video'`。

**5.2 送音文本三态可见（`src/components/EpisodeStudioView.tsx`）**

| 状态 | 条件 | 显示 |
| :--- | :--- | :--- |
| 已改送音 | `hasCustomTts = !!(beat.tts_text ?? '').trim()` | 「已改送音 · 「…」」（emerald）；命中词典时追加「· 词典 x→y · 送音「…」」 |
| 仅词典改写 | 无 `tts_text` 但有词典命中 | 原蓝色摘要 |
| 未改 | 两者皆无 | 「同字幕（未改送音）」 |

`beat_id` 作 key 不重挂载的问题由
`prevHasCustomTtsRef = useRef(hasCustomTts)` + `useEffect` 在 `false → true` 跳变时 `setTtsExpanded(true)` 解决。
textarea 的 `value={beat.tts_text ?? ''}`。

**5.3 阶段卡片按钮语义**

| 卡片 | 按钮文字 | 调用 |
| :--- | :--- | :--- |
| S5 | `重跑此步` | `handleStageRerunClick('s5_tts', undefined, 's5_tts')` |
| S6 | `重跑此步` | `handleStageRerunClick('s6_timeline', undefined, 's6_timeline')` |
| S7 | `生成正片 (1080p)` | `handleStageRerunClick('s5_tts', undefined, 's7_renderer')` |
| S7 | `生成草稿 (540p)` | `handleStageRerunClick('s5_tts', 'draft', 's7_renderer')` |

S7 两个按钮都完整执行 S5 → S6 → S7（复用 `_tts_cache` / `_seg_cache`）。其它阶段保留「从此步重跑」。
重跑横幅文案用 `STAGE_NUM_CN[pendingRerunChoice.stageId]`，终点不同时追加 `` 到 ${STAGE_NUM_CN[toStage]} ``。

**5.4 停顿标记清理**

```ts
function rerunRebuildsTimeline(fromStage: StageId, toStage?: StageId): boolean {
  const fromIndex = STAGE_SEQUENCE.indexOf(fromStage)
  const endIndex = toStage === undefined ? STAGE_SEQUENCE.length - 1 : STAGE_SEQUENCE.indexOf(toStage)
  const timelineIndex = STAGE_SEQUENCE.indexOf('s6_timeline')
  return fromIndex <= timelineIndex && endIndex >= timelineIndex
}
```

`s7_renderer` 触发且 `needsTimelineRebuild` 时自动改从 `s6_timeline` 起跑，提示「检测到句间停顿已更新，已自动先保存并从 Stage 6 开始重跑以确保停顿生效」。
`resolveDraftOutStart()`：送音相关改动或 S5 未完成 → `s5_tts`；需重建时间轴或 S6 未完成 → `s6_timeline`；否则 `s7_renderer`。

**5.5 校正结果提示**

`setCalibrateFailures(failedBatches > 0 ? {count, errors} : null)`；
`writeDetail = "送音文本改动 X 句，句中音效 Y 个，停顿/运镜改动 Z 句（停顿 a / 运镜 b）"`；
notice/summary 追加 `⚠ 有 N 幕校正失败：<首条原因>` 与「另有 N 条失败原因，请人工复核」；
失败告警 push 在成功摘要之前（结果条最多显示 2 条）。

## 四、验收与测试覆盖

`backend/tests/test_patch_v453_tts_display_and_stage_flow.py`（15 条，全离线：假 LLM + `TestClient` + 源码断言）：

| 用例 | 断言要点 |
| :--- | :--- |
| `test_sfx_still_inserted_when_tag_split_the_anchor` | 通道 3 插 `{"after": "推", "tag": "(sighs)"}` 后，通道 4 的 `boom_hit` 仍写入；`report.sfx_inserted == 1` |
| `test_inline_sfx_written_into_tts_text_does_not_reject_whole_sentence` | 同锚点写 `(sighs)` + `[sfx:door_open]` 均落地 |
| `test_unknown_inline_sfx_in_tts_text_is_dropped_but_tags_survive` | 曲库外的 `no_such_key` 被丢，`(sighs)` 保留 |
| `test_calibration_report_exposes_failed_batches` | 默认 `failed_batches == 0`、`batch_errors == []`；赋值后原样序列化 |
| `test_failed_batch_is_counted_and_reason_kept` | 两幕 `_BoomLLM` 抛 `RuntimeError("boom")` → `failed_batches == 2`、原因含 `boom` |
| `test_rerun_endpoint_rejects_invalid_to_stage` | 非法终点、终点早于起点均 400 |
| `test_rerun_endpoint_forwards_to_stage` | monkeypatch `JobRunner.submit_episode` 收到 `to_stage="s5_tts"` |
| `test_submit_episode_rejects_to_stage_before_from_stage` | `JobError` 文案含「不能早于」「未知终点阶段」 |
| `test_to_stage_limits_executed_stages` | `s5→s5` ⇒ `["s5_tts"]`；`s6→s6` ⇒ `["s6_timeline"]`；`s5→s7`（`phase1_only`）⇒ 三步全跑 |
| `test_stage6_requires_stage5_artifact` | 缺 `05_audio/audio_manifest.json` 时报「Stage 5 尚未完成」，补文件后不抛 |
| `test_stage7_requires_stage6_artifact` | 缺 `06_plan/timeline.json` 时报「Stage 6 尚未完成」，补文件后不抛 |
| `test_stage_cards_use_new_button_names` | 源码含四个新按钮文案与四个 `handleStageRerunClick(...)` 调用串 |
| `test_tts_text_turns_into_visible_summary` | 源码含 `hasCustomTts`、`prevHasCustomTtsRef`、`setTtsExpanded(true)`、`已改送音`、`同字幕（未改送音）` |
| `test_app_forwards_to_stage_to_backend` | `src/App.tsx` 含 `to_stage: toStage` |
| `test_calibrate_prompt_documents_masked_replacement_output` | prompt 含「脱敏字替换的写法」与 `"tts_text": "他指使那个混蛋的！"` |

同步修改的旧测试：`backend/tests/test_patch_v452_draft_preview.py::test_rerun_endpoint_forwards_quality`——
`_fake_submit` 签名加 `to_stage=None` 并记入 seen（调度器新增关键字参数，必要适配）。

## 五、兼容性与回滚

**兼容性**

- 不传 `to_stage` 的调用（CLI、脚本、老前端）走原 `mode` 分支，阶段序列零变化。
- `CalibrationReport` 新增两字段有默认值，旧 JSON 反序列化不报错；前端两字段均为可选。
- `_apply_tts_text_patch` 新入参全部带默认值，旧直接调用方不受影响。
- `_tags_touching` 为新增函数，`_tag_touching`（单数）未删除。
- 音效额度仍由 `SFX_TARGET_MAX` 与锁定/曲库校验控制，插入规则只放宽「相邻标签」这一条。

**回滚**

1. 代码回滚：`git revert 80af193` 一次撤销（前后端 + prompt + 测试同提交）。
2. 只回滚前端：`src/App.tsx` / `src/components/EpisodeStudioView.tsx` / `src/types/studio.ts` 三文件还原，
   后端 `to_stage` 保留即可——缺省路径与 v4.52 等价，不会出现「前端不传、后端乱跑」。
3. 只回滚校正器：`s4b_calibrator.py` + `prompts/calibrate.md` 还原；报告字段消失后前端 `failed_batches`
   为 `undefined`，`failedBatches > 0` 判空不成立，告警条自然不出现。

**已知边界**

- 前端契约类用例是源码字符串断言，重构文案（如把「重跑此步」改成变量）会让它们变红；
  这是有意为之的防回归护栏，改文案必须同步改测试。
