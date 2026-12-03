# PATCH v4.57 —— 单话记忆确认卡 + 跨话推进闸门

- 基线提交：`ef53b6f`（PATCH_v4.56 跨话记忆防污染护栏 + 4B 后置记忆归纳 + 快照全层同步），本补丁 = `ee81ec4`（v4.57 主补丁）+ `992d065`（v4.57.1 审校热修）
- 变更规模：主补丁 `ee81ec4` 16 files changed, 2608 insertions(+), 11 deletions(-)；热修 `992d065` 7 files changed, 247 insertions(+), 25 deletions(-)；两份合计 **+2855 / −36**
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v457_memory_confirm_and_gate.py tests/test_patch_v456_memory_integrity_and_audit.py tests/test_patch_v31_hygiene.py` + `npx tsc --noEmit` + `npm run build` + `cd backend && /opt/homebrew/bin/ruff check src tests`

---

## 一、为什么做这个补丁

v4.56 把「记忆归纳」从人工操作改成了 S4 出稿后的自动动作，并配了一份确定性体检报告（`memory_audit.json`）。
但 v4.56 的自动归纳是**出稿即入库**：`story_bible.json` 与 `bible_snapshots/ep_XXX.json` 在 Stage 4 落盘的同时就被写满。
体检只负责「事后告警」，它拦不住任何东西。于是出现了一条稳定的污染链：

| 环节 | v4.56 的行为 | 后果 |
| :--- | :--- | :--- |
| S4 出稿 | `memory.apply_episode_result()` 直接写全局记忆体 | 识图错认的角色名 / 性别进入 `story_bible.characters` |
| 快照 | `bible_snapshots/ep_002.json` 同步落盘 | 错误基线被固化，后续话次都以它为「已知设定」 |
| 下一话 S3 | 参考名单来自 live 记忆体 | 错误的性别标签 / 别名 / 当前状态被塞进识图 Prompt，错认被放大 |
| 人工发现 | 审核台只能看 `memory_audit.json` 的告警 | 此时下游话次往往已按错误记忆出稿，回滚成本高 |

本补丁的核心动作是把「出稿」与「入库」拆成两个时刻：S4 只产出**待确认草稿**（`memory_draft.json`），
人工在审核台的记忆确认卡里过一遍（改认人、改出场、改钩子、补线程），确认后才写 `story_bible.json`；
未确认的上一话会**硬拦截**下一话的 S3/S4，把污染链在源头掐断。

---

## 二、铁律 / 设计约束

1. **出稿 ≠ 入库**。开启门禁（默认）时，`run_stage4(commit_memory=False)` 只写 `memory_draft.json`（`status="pending"`），绝不触碰 `story_bible.json` 与 `bible_snapshots/ep_K.json`。
2. **未确认不推进**。上一话记忆仍为 `pending`（或正在跑、状态未定）时，下一话的 `s3_vision` / `s4_scriptwriter` 一律拦截；S1/S2/S5+ 不受影响——它们不读记忆体。
3. **单一写入点**。`story_bible.json` 只由「确认入库」写（`POST /memory/confirm`，或 `memory/refresh` 显式 `apply_to_bible=true`）；暂存草稿（`PUT /memory-draft`）只写 `memory_draft.json` + `memory_audit.json`。
4. **默认值兼容旧行为**。`require_memory_confirmation` 在 CLI 与既有离线测试里不影响 `run_stage4` 的默认签名（`commit_memory=True`）；关掉开关即完整回到 v4.56 的全自动链路。
5. **人工改过的文本不许被静默覆盖**。热修 v4.57.1 追加：确认入库与重新归纳都**原样保留**已有 `beat.tts_text`（Stage 5 之后它承载音效标签 / 多音字 / AI 校正结果）。

---

## 三、实现细节

### Part 1 —— 新增 `backend/src/core/memory_draft.py`（+222）

单话记忆草稿的模型、读写、哈希与状态解析全部收敛到这一个模块，server 与 s4 都只依赖它的公开函数。

```python
MEMORY_DRAFT_FILENAME = "memory_draft.json"
_HASH_BEAT_FIELDS = ("beat_id", "speaker_role", "speaker_gender", "narration_text")
```

- `class EpisodeMemoryDraft(BaseModel)` 字段：`episode_id`、`episode_no`、`status`（`"pending"` / `"confirmed"`）、
  `hook_title`、`episode_digest`、`character_updates`、`new_plot_threads`、`resolved_thread_ids`、
  `base_source`、`script_hash`、`updated_at`、`confirmed_at`、`confirmed_by`（`""` / `"human"` / `"auto"` / `"legacy"`）。
- `compute_script_memory_hash(script) -> str`：只哈希 `episode_id` + beats 的四个关键字段 + 五类记忆字段，
  `json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(",", ":"))` 后取 `sha256` 前 16 位。
  `tts_text` / 时间戳不参与——送音层改动不该让草稿变「过期」。
- `draft_path_for(series_dir, episode_no)` → `episodes/ep_{no:03d}/04_script/memory_draft.json`（草稿与 `script.json` 同目录，重跑 S4 时一并清理）。
- `build_draft_from_script(script, *, status, base_source, confirmed_by, confirmed_at)`：深拷贝记忆字段建草稿。
- `load_memory_draft()`：文件缺失或损坏一律返回 `None`，不抛异常（坏档不能阻断整话）。
- `save_memory_draft()`：刷新 `updated_at` 后落盘。
- `apply_draft_to_script(script, draft)`：只覆盖五个记忆字段，**beats 原样保留**，并强制 `digest.episode_no = draft.episode_no`（防人工改错话次号），返回新对象。
- `resolve_episode_memory_status(series_dir, episode_no) -> tuple[status, draft | None]` 四级判定：
  1. 草稿存在 → 按草稿 `status`（`pending` 优先于历史快照）；
  2. 否则有 `bible_snapshots/ep_K.json` 或 manifest 标记 archived → `confirmed`（`draft=None`，即 legacy）；
  3. 否则有 `04_script/script.json` → `pending`（孤儿剧本，v4.57 之前的历史话次靠这条兜底）；
  4. 都没有 → `none`。
- 内部 `_manifest_archived()` 直接读 `manifest.json` 的 `archived` 字段，避免 `core.manifest` ↔ `web` 循环导入。

### Part 2 —— S4 双路径出稿 + 配置开关 + 清理清单

`backend/src/core/config.py`：

```python
#: Patch v4.57：跨话推进前是否要求人工确认上一话记忆。
require_memory_confirmation: bool = True
```

`backend/src/core/manifest.py`：S4 产物清理清单追加 `"memory_draft.json"`、`"memory_audit.json"`——
重跑 S1~S4 时与 `script.json` / `ep_XXX` 快照同步清理，不留过期草稿。

`backend/src/stages/s4_scriptwriter.py`：

- 新增 `async build_arc_for_confirmed_script(manager, script, *, arc_compressor) -> ArcSummary | None`，
  内部就是 `await _archive_arc(manager, script, compressor=arc_compressor)`；供确认入库时补跑满 N 话篇章压缩
  （门禁模式下 S4 出稿时跳过了这一步）。
- `run_stage4(..., induce_memory=True, commit_memory: bool = True)`，审计落盘后分两支：

| 分支 | 触发 | 动作 |
| :--- | :--- | :--- |
| `commit_memory=True` | CLI / 关闭门禁 / 既有测试 | `_archive_arc` → `memory.apply_episode_result()` → 落 `status="confirmed", confirmed_by="auto"` 草稿。与 v4.56 完全一致 |
| `commit_memory=False` | Web 端开启门禁 | 只 `build_draft_from_script(status="pending")` + `save_memory_draft`；**不碰** `story_bible.json` / 快照；stderr 打印「[Stage 4] 本话记忆已暂存为待确认草稿，请在审核台确认入库后再推进下一话」 |

### Part 3 —— 跨话推进闸门（`backend/src/web/job_runner.py`，+135）

```python
class MemoryGateError(JobError):
    def __init__(self, message, *, blocking_episode_no, blocking_episode_id, blocking_status): ...
```

`EpisodeState` 新增 `blocked_by_episode_no: int | None`，随 `as_dict()` 下发给前端（目录页红标的数据源）。

`JobRunner.check_memory_gate(*, series_id, episode_no, start_index, end_index) -> None` 的放行条件依次为：

1. `require_memory_confirmation` 为假 → 放行（恢复全自动）；
2. `episode_no <= 1` → 放行（第一话没有上一话）；
3. `[start_index, end_index]` 与 `{s3_vision, s4_scriptwriter}` 无交集 → 放行（`start_index > s4_index or end_index < s3_index`）；
4. catalog / 上一话条目缺失 → 放行（孤儿话次与单话调试不被误拦）；
5. 上一话 `resolve_episode_memory_status == "pending"` → **拦截**（情况 A：磁盘上就是待确认草稿）；
6. 上一话仍在 `queued` / `running` 且不是 `confirmed` → **拦截**（情况 B：同批次内 `[1, 2]` 连续下发，ep_2 不能抢在 ep_1 确认前跑 S3）；
7. 否则放行。

拦截文案：「第 {prev_no} 话记忆尚待人工确认，请先在审核台确认第 {prev_no} 话记忆后再推进第 {episode_no} 话」。

两个拦截点：

- **submit 入口**：先按 `mode` 折算出 `gate_start` / `gate_end`（`storyboard_prep` / `phase1_only` / 全链路各一套），
  抛错则**不创建后台任务**，直接返回 409；
- **执行循环**：阶段推进到 `s3_vision` / `s4_scriptwriter` 之前再做一次动态检查。
  批量提交 `[1, 2]` 时 ep_2 可以先把 S1/S2 跑完，在 S3 前停下并标记 `blocked_by_episode_no`。

执行循环新增 `except MemoryGateError`：`state.status = "failed"`、`state.error = str(exc)`、
`state.blocked_by_episode_no = exc.blocking_episode_no`，日志打「[闸门拦截] ...」。

S4 落盘时：`require_confirm = bool(getattr(self.config, "require_memory_confirmation", True))`，
透传 `commit_memory=not require_confirm`，并在门禁开启时打一行日志说明「本话只写草稿」。

### Part 4 —— server 三个记忆端点 + 409 闸门响应（`backend/src/web/server.py`，+446）

**请求模型**

- `MemoryDraftUpdateRequest`：`hook_title` / `episode_digest` / `character_updates` / `new_plot_threads` / `resolved_thread_ids`，全可选；
- `MemoryConfirmRequest(MemoryDraftUpdateRequest)`：追加 `force_ignore_errors: bool = False`；
- `_apply_memory_draft_edits(draft, payload, *, episode_no)` 纯函数：只覆盖请求里给出的字段，`digest.episode_no` 强钉本话，`resolved_thread_ids` 去空串。

**既有端点的语义调整**

- `MemoryRefreshRequest.apply_to_bible` 默认值由 `True` 改为 `False`——「重新归纳」默认只刷新草稿，不绕过门禁直接写库；
- `_sync_bible_snapshots(..., min_ep_no: int = 1)`：`ep_no < min_ep_no` 的快照跳过，只在确认第 K 话时**正向级联** `>= K+1` 的快照，不再回头改写已归档的历史快照；
- `WorkspaceView.episode_item` 追加 `memory_status`、`memory_audit_summary`（`passed` / `error_count` / `warning_count`，无报告为 `null`）、`blocked_by_episode_no`。

**`GET /api/episodes/{id}/memory-draft`**

- 找不到话次 → 404；该话还没有 `script.json` → 404「该话还没有 Stage 4 剧本，无记忆草稿」；
- 草稿缺失时按 `script.json` 即时构建（不落盘）；历史已入库（有快照）时 `status="confirmed", confirmed_by="legacy"`；
- 响应：`memory_status` / `draft` / `script_modified_since_draft`（`compute_script_memory_hash(script) != draft.script_hash`）/ `memory_audit`（有 `memory_audit.json` 读文件，否则现算）/ `open_threads`（`status == "open"` 的伏笔）/ `next_episode_id`（有下一话才给 `{series_id}_ep_{next_no:03d}`）。

**`PUT /api/episodes/{id}/memory-draft`**

- 只写 `memory_draft.json` + `memory_audit.json`，**不动** `script.json` / `story_bible.json` / 快照；
- 已确认的草稿被改动即退回 `status="pending"`，清空 `confirmed_by` / `confirmed_at`（改动后必须重新确认）；
- 体检基于 `apply_draft_to_script(script, draft)` 生成的临时剧本重算，保证「草稿编辑 → 体检」一致。

**`POST /api/episodes/{id}/memory/confirm`**

1. 合入请求里的编辑 → `apply_draft_to_script` → `audit_episode_memory`；
2. `error_count > 0` 且未 `force_ignore_errors` → **422**：

   ```json
   {"detail": {"code": "MEMORY_AUDIT_ERRORS",
               "message": "本话记忆体检存在 N 个阻断性错误，请先修正或勾选「忽略错误强制入库」",
               "memory_audit": { ... }}}
   ```

3. 通过则依次写 `script.json`、`script_readable.md`（`render_readable_script(merged_script, base_source=source)`）、`memory_audit.json`；
4. 用 `BailianClient` + `build_arc_compressor` 现场造压缩器（构造失败则 `compressor=None` 并打降级日志，不阻断入库），
   `await build_arc_for_confirmed_script(...)`；
5. `manager.apply_episode_result(merged_script, base=base, arc_summary=arc)` 写 live 记忆体；
6. `_sync_bible_snapshots(..., min_ep_no=episode_no + 1)` 正向级联后续快照；
7. 落 `status="confirmed", confirmed_by="human"` 草稿，响应 `draft` / `memory_audit` / `story_bible` / `episode`。

**`memory/refresh` 的门禁语义**：`apply_to_bible=True` 视为一次人工确认（`apply_episode_result` + `confirmed/human` 草稿 + 快照级联）；`False` 只落 `pending` 草稿。响应追加 `memory_draft`。

**409 闸门**：`submit_batch` 与 `POST /api/episodes/{id}/rerun` 均 `try/except MemoryGateError` → HTTP 409：

```json
{"detail": {"code": "MEMORY_CONFIRMATION_REQUIRED", "message": "...",
            "blocking_episode_id": "...", "blocking_episode_no": 1, "blocking_status": "pending"}}
```

**配置**：`ConfigUpdateRequest.requireMemoryConfirmation`（`None` 表示不改）写入 `require_memory_confirmation`；`_config_payload` 回显 `requireMemoryConfirmation`。

### Part 5 —— 前端：确认卡 / 目录徽标 / 待确认队列 / 409 自动跳转

- **`src/api/studioApi.ts`（+103）**：新增 `class MemoryRequestError extends Error { readonly status: number; readonly detail: unknown }`
  与 `requestMemory<T>()`（失败时优先取 `detail.message`），以及四个调用：
  `fetchEpisodeMemoryDraft`、`saveEpisodeMemoryDraft`（PUT）、`refreshEpisodeMemory`（默认 `apply_to_bible: false`）、`confirmEpisodeMemory`。
- **`src/types/studio.ts`（+78）**：`EpisodeItem` 加 `memory_status?` / `memory_audit_summary?` / `blocked_by_episode_no?`；
  新增 `MemoryStatus`、`MemoryAuditIssue`、`MemoryAuditReport`、`MemoryAuditSummary`、`EpisodeMemoryDraft`、
  `EpisodeMemoryDraftResponse`、`EpisodeMemoryDraftUpdate`、`MemoryConfirmPayload`；`StudioConfig` 加 `requireMemoryConfirmation?`。
- **`src/components/MemoryConfirmCard.tsx`（新，+574）**：
  - `AuditBanner` 三态：红（`errorCount > 0`，逐条列 error）/ 琥珀（仅 warning）/ 翠绿「体检通过，记忆可确认入库」；
  - 折叠两态：确认卡标题行常驻，主体可折叠；
  - 可编辑字段：`hookTitle`、`oneLineHook`、`summary`、`keywordsText`、`presentText`、角色列表（增 / 删 / 改，含 `current_status`）、
    `newThreads`（新增伏笔）、`resolvedIds`（勾选本话回收的伏笔）；
  - 三个动作 `runAction('refresh' | 'save' | 'confirm')`：重新归纳（`use_llm: true, apply_to_bible: false`）、暂存并复检、确认入库；
  - 捕获 422 时取 `detail.memory_audit.issues` 当页展示，提示「体检仍有错误，已拦下入库；可修正后复检，或在下方选择强制入库」，
    并弹出二次确认条：「体检错误仍存在。强制入库会把当前记忆写入 story_bible 与快照，并放行下一话闸门，确认要继续吗？」；
  - `script_modified_since_draft` 为真时提示「剧本已改动」，`next_episode_id` 提供「下一话」快捷跳转。
- **`src/App.tsx`（+77）**：`FALLBACK_CONFIG.requireMemoryConfirmation: true`；新增 `class ApiError extends Error { status, detail }`
  并改 `apiFetch` 抛它（普通调用仍只读 `err.message`，旧契约不变）；`handleMemoryGateError(err)` 识别 409 +
  `code === 'MEMORY_CONFIRMATION_REQUIRED'` → `setActiveEpisodeId(blocking_episode_id)` + `setNavView('studio')` + toast；
  批量下发与重跑失败分支改为 `if (!handleMemoryGateError(err)) reportError(...)`。
- **`src/components/EpisodeStudioView.tsx`（+13）**：审核台顶部挂 `<MemoryConfirmCard episodeId onCommitted onNavigateNext />`。
- **`src/components/CatalogView.tsx`（+43）**：`renderMemoryBadge(ep)` 三态——被拦截红标「闸门拦截 · 待第 N 话确认」、
  `pending` 琥珀按钮「记忆待确认」（点击 `onOpenEpisode` 直跳审核台）、`confirmed` 翠绿「记忆已入库」。
- **`src/components/ConfigDictView.tsx`（+18）**：配置页新增复选框「跨话推进前人工确认单话记忆」，默认勾选，说明文案写明「关闭则恢复全自动入库」。
- **`src/components/MemoryView.tsx`（+69）**：记忆库顶部新增「待确认记忆队列（N 话）」琥珀区块，
  成员 = `memory_status === 'pending' || blocked_by_episode_no != null`，按话次升序，每条给「去确认」入口。

## 四、v4.57.1 审校热修（`992d065`）

### 4.1 后端：确认入库 / 重新归纳都保留 `tts_text`

问题：`memory/confirm` 与 `memory/refresh` 里都有一句 `for beat in script.beats: beat.tts_text = None`。
v4.56 时代这么做是为了让重跑 S5 重新生成送音文本；但 Stage 5 之后 `tts_text` 已经是**人工锁定的成品**
（音效标签 / 多音字 / AI 校正结果），清空等于把人工调整静默丢掉，重跑 S5 会退回字幕原句。

修复：两处循环整体删除，改为原样保留（`backend/src/web/server.py`，两处注释分别写明「确认入库时**原样保留**已有 `beat.tts_text`」）。

### 4.2 前端：未出稿话次不挂确认卡

`EpisodeStudioView` 的确认卡改成条件挂载，只有满足其一才渲染：

```tsx
episode.beats.length > 0 ||
episode.memory_status === 'pending' ||
episode.memory_status === 'confirmed'
```

未出 S4 剧本的话次既不发 `GET /memory-draft` 请求，也不显示一个空的红框。

### 4.3 前端：折叠默认态与徽标同步

- `hydrate()` 里补 `setCollapsed(next.memory_status === 'confirmed' && (next.memory_audit?.error_count ?? 0) === 0)`：
  已确认且体检 0 错 → 默认折叠；待确认或体检有错 → 默认展开。
- 「暂存」分支的 `setData` 额外写 `memory_status: resp.draft.status`：已确认的草稿被改动会退回 `pending`，状态徽标必须跟着走；
  同时调用 `onCommitted?.()` 刷新目录页徽标。

### 4.4 记忆库 Layer 2 分集详摘支持内联修订

`MemoryView` 新增 `onSaveDigests?: (digests: EpisodeDigest[]) => void` 与本地草稿类型：

```ts
interface DigestDraft { oneLineHook: string; summary: string; present: string; keywords: string; }
```

每条详摘右侧给「编辑」按钮（`aria-label={`编辑第 ${d.episode_no} 话详摘`}`），展开四个输入项：
一句话钩子 / 本话梗概（textarea）/ 出场角色（顿号、逗号分隔）/ 关键词（同上）。
保存时用 `splitAliases()` 把分隔文本还原成数组，整表经 `App.onSaveDigests` 走
`PUT /api/series/{id}/memory` 的 `{ episodes_index, sync_snapshots: true }` 写回，并按话快照同步。

---

## 五、验收与测试覆盖

新增 `backend/tests/test_patch_v457_memory_confirm_and_gate.py`（797 行，**26 条**用例；`ee81ec4` 时 25 条，`992d065` 补 1 条）：
另有 `backend/tests/test_patch_v456_memory_integrity_and_audit.py` 增补 1 条并改写 1 条断言、`backend/tests/test_patch_v31_hygiene.py` 增补 2 行替身。

| 测试类 | 用例 | 覆盖点 |
| :--- | :--- | :--- |
| `TestMemoryDraftCore`（6） | `test_status_none_when_no_artifacts` / `test_status_pending_for_orphan_script` / `test_status_confirmed_legacy_via_snapshot` / `test_pending_draft_takes_precedence_over_snapshot` / `test_hash_stable_and_detects_change` / `test_apply_draft_keeps_beats_and_pins_episode_no` | 四级状态判定、草稿优先于快照、哈希稳定性、`apply_draft_to_script` 不动 beats 且强钉 `episode_no` |
| `TestMemoryDraftAPI`（5） | `test_get_builds_pending_draft_and_flags_stale_script` / `test_get_marks_legacy_confirmed` / `test_get_unknown_episode_404` / `test_put_preserves_edits_recomputes_audit_without_touching_script` / `test_put_confirmed_draft_reverts_to_pending` | GET 即时构建与 `script_modified_since_draft`、legacy 判定、PUT 只写草稿且已确认被改动后退回 pending |
| `TestMemoryConfirmAPI`（5） | `test_confirm_clean_script_persists_all_layers` / `test_confirm_blocks_on_audit_error_422_then_force` / `test_confirm_cascades_forward_to_later_snapshot` / `test_confirm_without_script_404` / `test_confirm_preserves_existing_tts_text` | 五件套落盘（script / 可读稿 / 体检 / live / `ep_001` 快照）、422 `MEMORY_AUDIT_ERRORS` 不放行则不写静快照、正向级联、v4.57.1 的 tts_text 保留 |
| `TestMemoryGate`（8） | `test_gate_blocks_s3_s4_when_prev_pending` / `test_gate_allows_s1_s2_and_s5_plus` / `test_gate_allows_legacy_confirmed_and_first_episode` / `test_gate_blocked_when_prev_running_in_same_batch` / `test_gate_disabled_by_config_switch` / `test_rerun_api_returns_409_with_confirmation_code` / `test_rerun_api_allows_s1_s2_when_pending` / `test_gate_releases_after_confirmation` | 拦截 S3/S4、放行 S1/S2/S5+、legacy 与首话放行、同批次 running 拦截、开关关闭、409 `blocking_episode_no == 1`、确认后同一检查立即放行 |
| 模块级 async（2） | `test_stage4_commit_memory_false_skips_bible` / `test_stage4_commit_memory_true_default_applies` | 门禁模式不写 live 与快照、`last_seen_ep` 不被推进；默认路径落 `confirmed_by == "auto"` 且 live / 快照均入库 |

补充断言：

- `test_confirm_blocks_on_audit_error_422_then_force`：422 后 `assert not (snap_dir / "ep_002.json").is_file()`；`force_ignore_errors: True` 后 200 且快照出现。
- `test_confirm_preserves_existing_tts_text`（v4.57.1）：`assert persisted.beats[0].tts_text == "夜色笼罩整条街道。[sfx:slap]"`，且 `assert persisted.beats[1].tts_text is None`（不凭空补写）。
- `test_refresh_preserves_existing_tts_text`（v4.57.1，加在 v4.56 测试文件里）：重新归纳后 `beats[2].tts_text` 原样保留、`beats[:2]` 仍为 `None`。

前端与静态检查（本补丁要求）：

```bash
npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
```

---

## 六、兼容性与回滚

**向后兼容**

- 旧话次没有 `memory_draft.json`：`resolve_episode_memory_status` 依「有快照 → confirmed(legacy)」判定，
  已有产物不会突然变成待确认，也不会被闸门拦住；
- 旧 `vision.json` / 旧 `script.json` 无需迁移——新增字段全是可选或带默认值；
- CLI 与离线脚本：`run_stage4` 默认 `commit_memory=True`，行为与 v4.56 完全一致；
- 前端接口：`ApiError` 继承 `Error`，既有 `reportError(err.message)` 路径不受影响。

**回滚路径**

1. 局部回滚（推荐）：把配置项 `require_memory_confirmation` 置 false（配置页复选框 / `PUT /api/config`），
   即刻恢复到 v4.56 的「S4 出稿即入库」，无需回退代码——`memory_draft.py` 仍会写 `confirmed/auto` 草稿，只是不再阻塞；
2. 代码回滚：`git revert 992d065 ee81ec4`。注意 `manifest.py` 的清理清单会随之恢复为不含 `memory_draft.json`，
   回滚后残留的草稿文件不影响运行（`resolve_episode_memory_status` 只在有草稿时才参考它）；
3. 单话解卡：若某话因体检错误长期卡在 `pending`，可在确认卡里勾「忽略错误强制入库」（`force_ignore_errors: true`），
   或临时把 `apply_to_bible=true` 走 `memory/refresh` 完成一次确认。

**已知限制**

- 闸门只拦 S3/S4，不拦 S5~S7：门禁模式下 S5 配音 / S6 / S7 出片仍可继续，属于有意为之（它们不读记忆体）；
- 确认入库时若 `BailianClient` 不可用，篇章压缩（`build_arc_for_confirmed_script`）会降级跳过并打日志，
  此时该批次篇章摘要要等下一次自动归档补齐；
- 「正在运行」判定依赖内存态 `EpisodeState`，进程重启后同批次 running 状态丢失，闸门退化为只看磁盘状态。
