# PATCH v4.87 —— 归档话次的阶段级状态对齐（已完成话次终于能被折叠）

> **定位**：后端进度事实源的一处自相矛盾修复。改动只落在
> `backend/src/web/workspace_views.py::stage_progress` 与一个新增用例文件，
> 前端零改动（v4.86 的「8/8 才折叠」口径不变，用户已确认）。

## 一、现象

侧边栏「当前作品剧集快切」按 v4.86 的规则折叠已完成话次（所有阶段 `done` 才算完成）。
但《唯一的希望》**第一话明明已出片、已归档，却一直占着快切第一行不折叠**：

```
EP.001  第1話  已归档（仅留成片）  7/8      ← 卡在这里，其余话次都是 1/8
```

同一话次在「剧集目录与调度」里显示的却是「已完成 / 已归档 / 成片可看」，
在快切里却只有 `7/8`——**同一个事实在两个地方对不上**。

## 二、根因：v4.11 只修了一半

### 2.1 现场数据（`wt_5081` EP.001）

| 项 | 实测值 |
| :--- | :--- |
| 成片 | `workspace/wt_5081/episodes/ep_001/07_out/wt_5081_ep_001.mp4`（102593485 字节 / 322993 ms） |
| 话次级 | `status: "done"`、`archived: true`、`current_stage: "s7_renderer"`、`render_status.final_ready: true` |
| 阶段级 | `s2_segmenter` ~ `s7_renderer` 全 `done`，**`s1_crawler` = `pending`** |
| manifest | 只记 `s2` ~ `s7`（`created_at` 2026-11-16），**没有 `s1_crawler` 条目** |
| 过程目录 | `01_raw` ~ `06_plan` 已被归档清理清空（2026-11-20 13:20），仅 `07_out` 有内容 |

即：**这话是 2026-11 年手工从 S2 起步做的，manifest 里根本没有 S1 记录**。

### 2.2 两级状态各自的推断路径

* **阶段级**（`backend/src/web/workspace_views.py::stage_progress`）：
  ① manifest 有记录 → 用记录；② manifest 没记录 → 看磁盘产物
  （`backend/src/core/manifest.py:591 infer_stage_status`：有产物 ⇒ `done`）；
  S1 的产物判据是 `01_raw` 里有没有图片。归档清理把 `01_raw` 清空了，
  且 manifest 本就没记 S1 → 落回 `pending`。
* **话次级**（同文件 `episode_status`）：
  v4.11 在 `workspace_views.py:241-244` 留了兜底——
  「归档后过程目录已清空，`infer` 会把 S1~S6 判成 pending；只要成片还在，话次状态就保持 done」：
  ```python
  if archived and self._episode_video_path(...):
      status = "done"
  ```

**缺陷就在这里**：v4.11 把**话次级**兜成了 `done`，却没给**阶段级**做对称修正。
于是数据同时存在两个互相打架的真相：话次 `done` / 阶段 `7/8`。

### 2.3 为什么这会顶掉 v4.86 的折叠

v4.86 的折叠判据（用户已确认）是「`stages` 全 `done`（8/8）才算完成，
`queued`/`running` 永不隐藏」。前端三处进度数字都读同一份阶段级状态
（`src/App.tsx:2058`、`src/components/CatalogView.tsx:564`、
`src/components/studio/useStudioController.tsx:1239-1242`）。
阶段级差一个 `done`，快切就永远折叠不掉这一话。

### 2.4 全库量化（`/api/series`，533 话次）

| 形态 | 数量 |
| :--- | :--- |
| `idle`，S1~S7 全 pending（未开工） | 508 |
| `done`，八阶段全 done | 23（其中 archived 21 / final_ready 21） |
| `idle` 且 S4~S7 pending（未归档、真实半成品） | 2 |
| **话次 `done` 但阶段非全 done（不一致）** | **1（仅 `wt_5081` EP.001）** |

**只有一个实例，但它是用户每天最常看的那一话**——这类"孤例但显眼"的缺陷必须按类修，
不能只给这一个文件打补丁。

## 三、修复

### 3.1 口径：归档 + 成片还在 ⇒ 过程阶段视为已完成

在 `stage_progress` 里，把 v4.11 的**话次级**兜底**对称补到阶段级**：

```python
# Patch v4.87：归档话次的**阶段级**状态与话次级对齐。
archived_with_video = bool(manifest.archived) and bool(
    self._episode_video_path(series_id, episode_no, episode_dir)
)
...
if archived_with_video and status == "pending":
    # 过程产物已被归档清理清空，不能因为「目录空了」就断言这步没做。
    status = "done"
```

三条边界（都在用例里钉死）：

1. **只改 `pending`**：`failed` / `running` 是真实状态，一律不动；
2. **插在内存运行态（`state`）之前**：后台正在跑的话次仍由 `EpisodeState` 覆盖成 `running`，
   不会被归档兜底抢成 `done`；
3. **必须「归档 + 成片还在」两个条件同时成立**：
   未归档的半成品（有片但还在改）仍是 `pending`，不会假报完成。

### 3.2 为什么不改前端判据

「`8/8` 才折叠」是 v4.86 与用户确认过的口径，本次**保持不变**。
前端若改成「话次 done 就折叠」，会把「有片但仍在改」的半成品也藏掉——
那是真的丢信息。正确的做法是让后端别把「已归档且有成片」的话次说成 `7/8`。

### 3.3 Owner 归属

唯一改动点是后端进度事实源 `backend/src/web/workspace_views.py::stage_progress`。
前端三处消费方零改动 —— 它们读同一份数据，源修好了，三处自然一致。

## 四、验证

### 4.1 新增用例

`backend/tests/test_patch_v487_archived_stage_status.py`（7 条），全部按真实数据形态造档：

| # | 场景 | 断言 |
| :--- | :--- | :--- |
| 1 | 归档 + 有成片 + manifest 无 S1（**本次真实故障**） | `s1_crawler == "done"`，八阶段全 done（修复前红：`assert 'pending' == 'done'`） |
| 2 | 归档 + 有成片 + 某阶段 `failed` | `failed` 不被兜底改写 |
| 3 | 归档但**无成片** | 仍 `pending` |
| 4 | 未归档 + 有成片 | 仍 `pending` |
| 5 | 归档话次的**话次级** | 仍 `done`（v4.11 回归保护） |
| 6 | 未归档 + `01_raw` 有图 | S1 `done`（原有磁盘推断路径回归保护） |
| 7 | 全新话次 | 阶段全 `pending`、话次级 `idle` |

### 4.2 静态检查与全量用例

```bash
cd backend && .venv/bin/python -m pytest tests/test_patch_v487_archived_stage_status.py -q
# 7 passed

cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
# 2474 passed in 18.01s

cd backend && /opt/homebrew/bin/ruff check src tests
# All checks passed
```

### 4.3 真实数据复核（重启后端后）

* `wt_5081` EP.001：八个阶段**全 `done`**（`done` 计数 8/8），话次级 `status=done`、
  `archived=true`、`render_status.final_ready=true`；
* 全库再统计：**不一致话次数 0**（23 条 done 全部八阶段 done；508 条未开工 idle；
  2 条未归档半成品保持 S4~S7 pending，未被误标完成）。

### 4.4 真实浏览器回归（bsk + Chromium，真实工作区数据）

| 场景 | 实测结果 |
| :--- | :--- |
| 打开「唯一的希望 wt_5081 · 142 话」 | 快切首行 `EP.001 第1話 已归档（仅留成片） 8/8`（修复前是 `7/8`） |
| 点选 `EP.019`（当前选中话次） | **EP.001 从快切列表消失**（折叠生效），列表首行变为 `EP.019 第19話 4/8` |
| 标题行开关 | 「显示全部 (18)」＝ 已完成话次数（17 → 18，EP.001 计入） |
| 点「显示全部」 | EP.001 重新出现，仍显示 `8/8`；EP.002 / EP.003 同样 `8/8` |
| 再点「隐藏已完成」 | 回到折叠态，EP.001 收起，状态复原 |
| 行为说明 | 未点选话次时 `activeEpisode` 兜底到当前作品第一话，EP.001 仍豁免显示——这是 v4.86 既定设计（当前话次豁免），非缺陷 |

## 五、兼容性与回滚

* **不涉及前端**：无接口契约变更、无字段新增、无新增依赖、无新增配置项；
  `src/` 零改动（`npx tsc --noEmit` / `npm run build` 门禁仍需跑一遍存档）。
* **数据只读不改**：本补丁不写任何产物文件，只在**读**的时候按
  「归档 + 成片在」修正阶段级推断结果。
* **回滚**：还原 `backend/src/web/workspace_views.py` 的两处改动即可；
  `backend/tests/test_patch_v487_archived_stage_status.py` 与本补丁硬绑定（随回滚一并删除）。
* **已知遗留（不在本版范围）**：
  * 「已归档话次」与「已完成话次」在快切里是同一概念（都用 8/8 判），
    v4.86 文档里提过的「已归档话次折叠成单行摘要」仍未做；
  * 2 条未归档的半成品话次（`idle` + S4~S7 pending）状态正确但不会折叠——
    它们确实没完成，符合口径。
