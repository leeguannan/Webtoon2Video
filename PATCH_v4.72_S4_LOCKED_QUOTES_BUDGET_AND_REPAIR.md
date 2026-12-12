# PATCH v4.72 —— S4 必保台词预算分配 + 长幕子分段 + 多轮补写复检

> 触发案例：《唯一的希望》第 18 话。S3 有大量必须保留的对白，S4 只挑走一部分；
> 清理 `04_script/` 重跑 S4 后结果几乎不变。

## 一、排查结论（根因）

只读排查确认**不是**「清理未清彻底」也不是「前端漏保存」：

1. **单幕体量超限，预算却被全话均分**。`ep_018` 的 `sc_001` 有 67 格分镜、
   103 条 `locked_quotes`，但旧实现把整话 `(35, 88)` 条预算按幕数
   `_split_budget()` 均分，`sc_001` 只拿到约 `12~30` 条 —— 67 格 103 句被
   塞进 30 条解说，模型只能挑一小部分念。
2. **覆盖不足的定向补写只跑一轮，补完不复检**。`validate_storyboard_coverage`
   在整条链路里只有一处调用（补写循环之前），补写完成后不再校验，于是
   「补了但没补全」静默通过。
3. **补写反馈是整幕全量**。一次把该幕 103 句（2207 字）拼成单条 feedback，
   模型拣十几句回答，多数仍漏。
4. **必保原话命中判定过松**。旧实现只看前 6 字是否出现在旁白里，长句极易
   因顺带撞词被判「已念到」。

## 二、改动

### 1. 按幕权重 + 必保台词数分配预算（不再均分）

- `backend/src/stages/s4_parts/s4_storyboard_scope.py`
  新增 `allocate_scene_beat_budgets(active_scenes, scene_windows)`：
  - 基础密度：`base_low = max(3, round(panel_count * 0.55))`、
    `base_high = max(base_low + 3, round(panel_count * 1.15))`；
  - 台词托底：`quote_count > 0` 时 `scene_low = max(base_low, quote_count)`、
    `scene_high = max(base_high, round(quote_count * 1.35) + 4)`。
  - 67 格 + 103 句 → `103~143 条`；6 格 + 4 句 → `4~9 条`。
- `backend/src/stages/s4_scriptwriter.py` 主流程改用
  `allocate_scene_beat_budgets(...)` 替换 `_split_budget(episode_budget, len(chapter_plan))`。
- `compute_story_word_budget(active_scene_count, valid_panel_count)` 改为按有效分镜
  抬高字数区间：`low = max(600, scenes*130, round(panels*10))`、
  `high = max(1000, low+300, min(3200, max(scenes*210, round(panels*22))))`。
  `(1,3)=(600,1000)`、`(5,15)=(650,1050)`、`(8,75)=(1040,1680)` 保持原值；
  `(3,84)` 从 `600~1000` 抬到 `840~1848`。

### 2. 长幕 / 多必保台词幕自动子分段

- `CHAPTER_MAX_PANELS == 120` **不变**。
- 新增 `split_scene_for_4b(scene, window, panel_map)`：单幕 `len(window) > 25`
  或 `len(scene.locked_quotes) > 18` 时按分镜顺序切成约 18 格的子段。
- 每个子段只拿到**归属自己分镜**的 `locked_quotes`（`locate_quote_panels()` 按
  `panel_map[pid].dialogues` 规范化文本比对）；归属不到任何单格的手录台词
  托底进最后一个子段，绝不静默丢弃。
- 子段的 `beat_budget` 按自身分镜数与台词数独立计算。

### 3. 精准缺失检出 + 分批补写 + 多轮复检

- `s4_storyboard_scope.py` 新增 `find_missing_locked_quotes(beats, scene)`；
  匹配规则（`_quote_spoken()`）：
  - 长度 `<= 8`：必须完整出现在该幕旁白拼接里；
  - 长度 `> 8`：整句包含，或「头 8 字 + 尾 6 字」双锚点同时命中。
  - 只靠前 6 字撞车不再算通过。
- `s4_scriptwriter.py` 覆盖补写改为 `COVERAGE_MAX_RETRIES = 2` 轮，每轮：
  - 只补 `find_missing_locked_quotes` 返回的**真正缺失**台词；
  - 超过 15 条按 `_split_pending_quotes()` 分批，每批用
    `_quote_batch_window()` 取对应分镜窗口与独立预算；
  - 每轮结束后重跑整条后处理链，并**再次调用 `validate_storyboard_coverage`**；
  - 跑满轮数仍有缺失时，在 stderr 打印剩余条数与具体句子（不静默吞掉）。
- 新增 `_merge_scene_beats()` 做增量合并：多轮补写不能沿用「整幕重讲」的
  `_splice_scene_beats()`，否则第 2 轮会把第 1 轮补好的句子抹掉。合并时只剔除
  「与新句重复」和「没念到任何必保台词」的残句。

## 三、兼容性

保持不变（有断言锁定）：

- `s4_scriptwriter.CHAPTER_MAX_PANELS == 120`；
- `s4_scriptwriter._split_budget("5~11 条", 2) == ["2~6 条", "2~6 条"]`；
- `compute_episode_beat_budget(1, 1) == (35, 55)`、`(0, 0) == (35, 55)`；
- 定向补写反馈仍含关键词 `上一稿漏掉了本幕必保台词`。

## 四、验证

- 新增 `backend/tests/test_patch_v472_locked_quotes_budget_and_repair.py`（11 条）：
  预算按幕缩放、小幕不被稀释、字数区间兼容、长幕子分段归属、长句双锚点、
  端到端「首轮只补一半 → 复检触发第 2 轮 → 补齐」、补不齐时的剩余条数日志。
- `tests/test_s4_scriptwriter.py` + `tests/test_patch_v40_patch19_storyboard.py` +
  `tests/test_patch_v466_colloquial_narration.py` 共 158 条全绿。
- 后端全量 `pytest -n auto --dist loadfile` 全绿；`ruff check src tests` 通过。

## 六、补充：S4 清理时记忆回滚 + 记忆卡自动刷新

### 问题

点「清理重置 S4」只删了 `04_script/` 与 `bible_snapshots/ep_00K.json`，
`story_bible.json` 里第 K 话写入的详摘、新建角色、本话新埋伏笔、
以及「本话勾选回收」的旧伏笔解决状态都还在。于是：

- 重跑第 K 话时，第 K 话上一轮勾掉回收的旧伏笔仍显示为已解决，记忆确认卡的
  「可勾选回收」列表永久少一条；
- 缺 `ep_{K-1}` 快照时 `_filtered_live()` 只按 `introduced_ep` 过滤，同一个坑更深；
- 记忆确认卡挂着旧数据不刷新，看起来像「清理没生效」。

### 改动

1. **`StoryBibleManager._filtered_live`**：对 `introduced_ep < episode_no` 且
   `status == "resolved"`、`resolved_ep >= episode_no` 的伏笔，裁剪副本里强制还原
   `status="open"` / `resolved_ep=None`（与快照裁剪口径一致）。
2. **新增 `StoryBibleManager.rollback_episode(episode_no) -> bool`**：

   | 字段 | 回滚动作 |
   | :--- | :--- |
   | `episodes_index` | 移除 `episode_no == K` 的详摘 |
   | `snapshots_ep_nos` | 移除 `K` |
   | `arc_summaries` | 移除 `ep_range[1] == K` 的本话归档 |
   | `plot_threads` | 移除 `introduced_ep == K` 的新伏笔；`resolved_ep == K` 的旧伏笔还原 `open` |
   | `characters` | 移除 `first_seen_ep == K` 且 `last_seen_ep <= K` 的本话新角色；`last_seen_ep == K` 的已有角色优先从 `ep_{K-1}` 快照恢复 `aliases` / `visual_traits` / `current_status` / `last_seen_ep` / `gender`，无快照则退回 `max(first_seen_ep, K-1)` |

   `story_bible.json` 不存在时直接返回 `False`，绝不创建空文件；无任何变更也返回
   `False`，避免无谓重写。
3. **`ManifestManager.reset_from_stage`**：清理到 `s4_scriptwriter` 时，
   若 `story_bible.json` 存在，调用 `rollback_episode(episode_no)`。
   从 S5~S7 起清不动记忆（S4 产物还在）。`core/memory.py` 不反向依赖
   `core/manifest.py`，因此 `manifest.py` 内部按需局部导入 `StoryBibleManager`，无循环依赖。
4. **`GET /api/episodes/{id}/memory-draft`**：`open_threads` 改用
   `manager.resolve_base_bible(episode_no)[0].plot_threads` 过滤 `open`，
   与本话撰写口径（快照优先 / live 兜底）完全一致；本话新埋和未来话次的伏笔不再混进候选。
5. **前端**：`MemoryConfirmCard` 新增可选 `refreshKey`，值变化即重新 `load()`；
   `EpisodeStudioView` 传入
   `${episode_id}:${memory_status}:${beats.length}:${S4 阶段状态}`，
   同话「清理重置 S4」或「重跑 S4」完成后卡片自动同步最新后端产物。

### 验证

- 新增 `backend/tests/test_patch_v472_memory_rollback_and_refresh.py`（8 条）：
  两话埋点后 `reset_from_stage(2, "s4_scriptwriter")` 撤掉伏笔 B 与角色 C、伏笔 A 回到
  `open`/`resolved_ep is None`、`ep_002.json` 被删且快照登记移除；从 S5 起清不动记忆；
  无 `ep_001.json` 时 `_filtered_live(2)` 仍能还原 A；第 2 话已回收的伏笔在第 3 话基线
  仍是 `resolved`；`memory-draft` 的 `open_threads` 只含第 1 话遗留伏笔。
- 定向回归 `test_memory.py` / `test_manifest.py` / `test_patch_v456_*` /
  `test_patch_v457_*` / `test_patch_v41_cascade_reset.py` /
  `test_patch_v411_archive_cleanup.py` 共 149 条全绿。
- 后端全量 2251 条全绿（含新增 20 条）；`ruff check src tests` 通过；
  `npx tsc --noEmit` 与 `npm run build` 通过。

### 补充修改文件

| 文件 | 改动 |
| :--- | :--- |
| `backend/src/core/memory.py` | `_thread_before_episode` 辅助、`_filtered_live` 伏笔还原、新增 `rollback_episode` |
| `backend/src/core/manifest.py` | `reset_from_stage` 清理 S4 时局部导入并回滚记忆体 |
| `backend/src/web/routes/memory.py` | `memory-draft` 的 `open_threads` 改用本话基线 |
| `src/components/MemoryConfirmCard.tsx` | 新增 `refreshKey` prop，变化时重新拉取 |
| `src/components/EpisodeStudioView.tsx` | 传入由话次 / 记忆状态 / 剧本条数 / S4 状态组成的 `refreshKey` |
| `backend/tests/test_patch_v472_memory_rollback_and_refresh.py` | 新增 8 条 |

## 五、修改文件

| 文件 | 改动 |
| :--- | :--- |
| `backend/src/stages/s4_parts/s4_storyboard_scope.py` | 新增 `find_missing_locked_quotes` / `allocate_scene_beat_budgets` / `locate_quote_panels` / `split_scene_for_4b` / `_merge_scene_beats` 与锚点匹配常量 |
| `backend/src/stages/s4_scriptwriter.py` | 预算分配改按幕、长幕子分段、多轮分批补写复检、剩余缺失日志、`compute_story_word_budget` 抬高 |
| `backend/tests/test_patch_v472_locked_quotes_budget_and_repair.py` | 新增 |
| `PATCH_v4.72_S4_LOCKED_QUOTES_BUDGET_AND_REPAIR.md` | 本文件 |
