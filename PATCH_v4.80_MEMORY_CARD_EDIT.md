# PATCH v4.80 —— 记忆确认卡：角色能打字了，本话伏笔能增删了

一张卡片，两处人工反馈：

> 「为什么我在增加角色的时候输入不了文字呢？」
> 「s4后展示的伏笔推进中，我是否可以做删除和增加？有很多ai理解是错误的。」

## 一、角色输入框只能进一个字

### 现象与根因

角色行（`MemoryConfirmCard.tsx`）的 React key 是用**角色名**拼的：

```tsx
<div key={`${character.name}-${index}`} …>
```

输入框的 `value` 绑的是 `character.name`，于是每打一个字 key 就变一次。React 认为
「旧行没了、来了一行新的」，把整行输入框卸载重建——新输入框没有焦点，后续字符全打在
空处。表现就是「增加角色时输入不了文字」。

浏览器实测（修复前）：

```
在新增角色名框里逐字输入「测试角色」→ 值只剩「测」，document.activeElement 变成 BODY
```

这个坑对**改已有角色的名字**同样成立（`金部长` 改成 `金部长XYZ`，同样只进一个字符）。

### 修复

key 只跟「行」走，不跟内容走：给每行发一个稳定的本地 key（`ch_0`、`ch_1`…），
随水合 / 新增 / 删除同步维护。

```tsx
const characterKeySeq = useRef(0);
const makeCharacterKey = useCallback(() => `ch_${characterKeySeq.current++}`, []);
const [characterKeys, setCharacterKeys] = useState<string[]>([]);
…
<div key={characterKeys[index] ?? `fallback-${index}`} …>
```

修复后实测：

| 场景 | 结果 |
| :--- | :--- |
| 新增角色，逐字输入「测试角色」 | 值 = `测试角色`，焦点仍在输入框 |
| 已有角色「金部长」→「金部长XYZ」 | 值 = `金部长XYZ`，焦点仍在输入框 |

全仓扫过其它 `key=` 写法，只有这一处把可变文本拼进了 key。`MemoryView`（跨话记忆库）
的角色行是 `key={ch.name}` + `draft` 编辑态，编辑期间 `ch.name` 不变，不受影响。

## 二、本话新增伏笔：从「只能改」到「能增能删」

### 原来能做什么

「伏笔推进」里只有标题 / 描述两个输入框（`updateThread`），列表删不掉也加不进；
下面「勾选在本话解决的开放伏笔」只能勾。

### 为什么放开是安全的

确认入库走 `apply_draft_to_script` + `StoryBibleManager._merge_threads`，草稿里的
`new_plot_threads` 就是**全量待入库列表**：

* 从数组里删掉一条 → 这条不写进 `story_bible.json`（`_merge_threads` 只遍历传进来的列表）；
* 往数组里加一条 → `existing is None` 走 append，`introduced_ep <= 0` 会自动补成当前话。

### 加进来的一条怎么拿 id

`thread_id` 是 `_merge_threads` 的身份键，前端自己编号会出事：

* 留空 → 写不进库，也就无从追加；
* 自己编 `tN` → 撞上库里既有 `tN` 时，`_merge_threads` 命中 `existing is not None`
  分支，会把**别人那条伏笔**的标题描述就地改掉。

所以统一由后端分配「用过的号之后的第一个空闲 `tN`」：
`core/memory_draft.allocate_thread_ids`（保留集 = 基线快照 ∪ live 记忆体）。

**保留集必须是两者并集**，这是真实数据逼出来的：`wt_3924/ep_003` 已入库过，
它的伏笔 `t8/t9/t10` 在 live 记忆体里、却不在基线快照 `snapshot:ep_002` 里。
只按基线分配时，删掉 `t10` 再新增一条，人工那条拿到了 `t10`——一旦确认入库就会
把库里那条「金牙为何一口断定来电是警察」改写成人工伏笔。改成并集后同一份数据
分配到 `t11`。

标题为空的行视为半填空行，直接丢弃（界面上先拦下：`第 N 条「新增伏笔」还没填标题`）。

### 界面

* 「伏笔推进」标题右侧加「+ 新增伏笔」，空列表文案改成「本话无新增伏笔（AI 认定的都删掉了…）」；
* 每行右侧一个红色删除按钮（`title="AI 理解错了？删掉就不会写进记忆库"`）；
* 已入库（`status === 'confirmed'`）时多一行琥珀色说明：**这里删掉的伏笔仍在记忆库里，
  删只是不再重复提交**——已入库的那条属于「跨话记忆库」的数据，不在本次范围里。

### 边界（重要）

* 本话**还没确认入库**（`pending`）：删掉的伏笔就真的不会进库，这是这次要解决的问题；
* 本话**已经入库**：伏笔已经在 `story_bible.json` 里，卡片里删只是「不再重复提交」，
  不会把它从记忆库摘掉——要清库得改「跨话记忆库与伏笔」（本次不做）。

## 三、改动清单

| 关注点 | 文件 |
| :--- | :--- |
| 角色行稳定 key | `src/components/MemoryConfirmCard.tsx` |
| 伏笔增删 UI + 标题校验 + 已入库提示 | 同上 |
| 暂存后水合（拿到后端分配的 id） | 同上（`runAction` 的 save 分支改调 `hydrate`） |
| id 分配 | `backend/src/core/memory_draft.py::allocate_thread_ids` |
| 接到草稿合入 | `backend/src/web/server.py::_apply_memory_draft_edits`（新增 `reserved_thread_ids`） |
| 保留集（基线 ∪ live） | `backend/src/web/routes/memory.py::_reserved_thread_ids`，PUT 与 confirm 两处 |
| 用例 | `backend/tests/test_patch_v480_memory_card_edit.py`（12 条） |

## 四、兼容性

* **无新增必填字段**：`new_plot_threads` 本来就是 `list[dict]`，老前端的请求形状不变；
* `_apply_memory_draft_edits` 新增的 `reserved_thread_ids` 是带默认值的关键字参数，
  旧调用方（测试、脚本）不用改；
* 人工给过的 `thread_id` 原样保留，只有空 id 才分配；
* 前端只加了按钮与一处提示，原有改标题 / 改描述 / 勾选解决的行为一字未动。

## 五、验证

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v480_memory_card_edit.py   # 12 passed
.venv/bin/python -m pytest -n auto -m "not slow"                       # 2359 passed (18.5s)
.venv/bin/python -m pytest -n auto --dist loadfile                     # 2402 passed (35.1s)
/opt/homebrew/bin/ruff check src tests                                 # All checks passed
cd .. && npx tsc --noEmit && npm run build                             # 均通过
```

用例覆盖：空 id 分配下一个空闲号、跳过被占号（含已解决的历史伏笔）、人工 id 保留且不与
新号冲突、空标题行丢弃、无伏笔时不分配、草稿删除 / 新增 / 不改，以及三条端点用例：
新增拿到 `tN`、删掉后草稿里没有它、**live 记忆体里的号也要避开**。

浏览器实测（`wt_3924/ep_003`，卡片展开在「伏笔推进」）：

```
删掉「金牙为何一口断定来电是警察」→ 行数 3 → 2
点「+ 新增伏笔」→ 逐字输入标题 → 焦点不丢、值完整
点「暂存复检」→ 提示「草稿已暂存，体检已按最新编辑重算」
落盘 memory_draft.json：t8 / t9 + 人工那条 = t11；被删的 t10 不在草稿里
```

实测数据事后从备份还原（`status=confirmed`、仍是原来的 t8/t9/t10），没有留在工作区。

## 六、已知限制

* 已入库话次的伏笔不能在卡片里真正删除（见「边界」）；
* 新增伏笔只能挂到「当前话」（`introduced_ep` 取本话），不支持补录历史话；
* 分配 id 只看基线 ∪ live 两处的 id，若外部工具手改过 `story_bible.json` 用了非 `tN`
  形式的 id，仍按 `tN` 递增，不会冲突但编号可能不连续；
* 暂存后的水合会以服务端草稿为准刷新卡片内容（提交瞬间正在输入的改动会被覆盖，属预期）。
