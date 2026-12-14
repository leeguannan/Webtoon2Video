# PATCH v4.79 —— 纯字卡「本格旁白」：人工给 AI 认为「不讲」的格子补旁白

## 一、现象

> 「例如这一个镜头，AI 在处理时认为没有旁白的内容，但是我要增加。目前页面是不让我进行编辑的。」

用户指的格子是 `nv_812381/ep_002` 的 `p_013`——一张白底黑字的寻人启事特写。
Stage 4 有一条写死的契约（v3.2 Patch 12）：**纯字卡不进画面池**。理由很实在：
白底黑字的系统弹窗一旦被选进候选池，就会被念成 PPT 朗读。

但这条契约把「人工想给这一格补一句话」的路也一起堵死了。旁白不是分镜数据，
它属于 `04_script/script.json` 里的 **beat**；而纯字卡**连一条 beat 都没有**。
逐格检视器（v4.77）能改的只有识图数据——描述、出镜人物、对白——没有旁白的落点。
于是用户看到的界面就是「这一格不让我编辑」。

## 二、两次决策（用户确认）

| 问题 | 用户口径 | 落进代码的形态 |
| :--- | :--- | :--- |
| 只标记没写字时怎么办？ | **两种都要**：人工写了就用原话，只标记就让 AI 按上下文补 | `text` 非空 → 原样注入；`text == ""` → 小模型补一句 |
| 这一格要不要出现在成片里？ | **要** | 注入的 beat `target_panel_ids=[该格]`，S6 按 beat 的画面算时间轴 |

第二点决定了这不是「往旁白里塞一句话」那么简单：一条 beat 的画面就是它出镜的画面，
所以补旁白天然让这一格**重新进入成片**。v3.2 的契约守的是「模型不要自己挑纯字卡」，
而人工点名要讲的那一格，属于**确定的意图**——它不需要模型同意。

## 三、落盘：独立 sidecar，不塞 vision.json

新增 `backend/src/core/panel_narration.py`，文件在**话次根目录**：

```
workspace/<series>/episodes/ep_002/panel_narration.json
```

```json
{
  "version": 1,
  "panel_count": 1,
  "panels": {
    "p_013": {"text": "墙上贴着一张寻人启事，照片上的女高中生叫李秀贞。", "at": "2026-12-14T01:00:00+00:00"},
    "p_020": {"text": "", "at": "2026-12-14T01:01:00+00:00"}
  }
}
```

为什么独立成文件，而不是塞进 `03_vision/vision.json` 的 PATCH：

* 它是**人的意图**，不属于任何阶段的产物。重跑 Stage 3 会整片覆写 `03_vision/`，
  人工敲的那句话不该被一次重跑清空（同 `panel_review_marks.json` 的思路）；
* 反过来，`DELETE` 掉标注就等于「这一格按 AI 判断走」，语义干净。

读写口径（`load_panel_narration` / `save_panel_narration` / `clear_panel_narration`）：

* 返回 `{panel_id: text}`，**空串 = 只标记要讲**，与「没有这个键」严格区分；
* 文件不存在 / JSON 坏 / 结构不对 → 一律返回空字典，**不抛错**（坏 sidecar 不该让 S4 写不出剧本）；
* 兼容 `{panel_id: "文本"}` 的平铺写法与 `{panel_id: {text: …}}`；
* 全部撤销后**删文件**，不留一个 `panels: {}` 的空壳；
* 写盘走 `core.io_utils.write_json_atomic`。

## 四、Stage 4 注入（`stages/s4_parts/s4_panel_narration.py`）

调用点在 `s4_scriptwriter.write_episode_script` 里，位置是刻意选的：
**在 `sanitize_script_pronouns` / `_write_pronoun_report` 之后、`tts_text=None` 收口循环之前**。
即人工原话不会被 v4.78 的代词收口改写（人写的就是人要的），也不会把 `tts_text` 带进定稿
（v4.50 铁律：S4 产出的剧本一律不预填 `tts_text`）。

逐格处理，`mode` 有三种：

| mode | 条件 | 动作 |
| :--- | :--- | :--- |
| `replace` | **恰好一条** beat 的画面只有这一格 | 直接换 `narration_text`，避免同一格被讲两遍 |
| `insert` | 其余情况（纯字卡：没有任何 beat；或这一格挂着**多条**独占 beat） | 按分镜序号插一条新 beat，带 `scene_id` |
| `skip` | 没有可用文本（标记了但补写失败 / 不足 2 字） | 这一格原样不动 |

`replace` 限定「恰好一条」是**真实数据逼出来的**：`wt_3924/ep_003` 的 `p_021` 挂着
`b21`（讲 `p_020+p_021`）和 `b22/b23/b24`（三条独占，各一句台词）。初版实现取
`next(...)` 直接换正文，等于把 b22 那句台词**静默吞掉**——收紧后同一份数据变成
`insert`，原有四句一字不动，人工那句作为第五条加在这一格上。

细节：

* **插入位置按画面序号**：`_insert_position` 找「第一条画面排在本格之后的 beat」，
  插在它前面；找不到就追加到末尾。序号来自 `vision.panels` 的原始顺序，不是 beat 的书写顺序。
* **插入后统一重编号** `b1..bN`：新增句子会让下标整体错位，必须与拆拍产物同口径
  重编号（Patch v4.39 契约）。只有真插入过才重编号。
* **120 字截断**：`ScriptBeat.narration_text` 的既有上限就是一条解说句的长度，
  超长截断并 `logger.warning`，人工在检视器里仍看得到自己写的全文。
* **`tts_text=None`**：与其它 beat 一致，送音文本只由 Stage 4B / 人工写入。
* **只标记没写字的格子**（`uncovered_marked_panels`：`text` 为空且**尚无任何 beat 覆盖**）
  交给 `generate_marked_narrations` —— **一次**模型调用覆盖全部待补格子（通常 1~5 格），
  产出 `{panel_id: text}`。人工自己写的永远优先，模型只填空格子。
* **失败一律降级**：模板读不到、模型抖动、JSON 不合法 → 打日志返回 `{}`，注入按 `skip` 走。
  补写是锦上添花，不能因为它让整话剧本写不出来。

补充 Prompt 是 `backend/prompts/panel_narration.md`，契约与既定铁律一致：
`{"narrations": {"p_013": "…"}}`、**18~40 字口语**（v4.66）、**人物一律点名**（v4.78）、
只讲这一格看得见的东西（不剧透后话）。

## 五、HTTP 契约

`backend/src/web/schemas.py` 新增 `PanelNarrationRequest{text}`；`web/routes/storyboard.py` 新增两个端点：

```bash
# 写入 / 更新（空串 = 只标记「这一格要讲」）
PUT /api/episodes/{episode_id}/panels/{panel_id}/narration   {"text": "墙上贴着一张寻人启事。"}

# 撤销标注（回到按 AI 判断）
DELETE /api/episodes/{episode_id}/panels/{panel_id}/narration
```

两者都返回 `{panel_id, text, marked_count}`。`PUT` 会校验该 `panel_id` 确实存在于
`03_vision/` 的分镜里，否则 **404**——避免在错的话次里静默写出一份没人读的标注。

`web/server.py` 的 `panels_index` 组装处**只在标注过时**追加 `manual_narration` 键：

* `""`（只标记要讲）与「**没有这个键**」（没标注）是两种不同的意图，不能混；
* 这一点踩过坑：初版对未标注的格子也下发 `""`，界面便把每一格都当成「已标记要讲」。
  用例断言相应写成 `"manual_narration" not in …`。

## 六、前端

`src/components/PanelInspectorModal.tsx` 新增「本格旁白」区块（在「出镜人物」之后、「音效」之前）：

* **只读态**：三种回显——没标注（纯字卡还多一句「AI 判定为纯字卡 / 非剧情页：默认不配旁白，也不进画面池」）、
  已标记要讲（绿色「已标记：这一格要讲，话由 AI 补」）、人工原话（正文原样）；
* **编辑态**：`textarea` + 实时状态提示（`未标注（S4 按 AI 判断）` / `将原样用作这一格的旁白，并强制这一格出镜` /
  `已标记：这一格要讲，话由 AI 补`）+「撤销标注」按钮（草稿置 `null`，保存时才真删）；
* 右上角提示随格子性质变：纯字卡是「AI 判定这格不讲，写一句就会强制它出镜」，
  其余是「留空交给 AI，写了就按你的原话配音」；
* `narrationDraft` 参与 `dirty` 判定与 `⌘/Ctrl+Enter` 保存，与描述 / 出镜人物 / 对白同一次保存提交。

`StoryboardEditor.tsx` 持 `narrationOverrides` 本地覆盖（保存后立刻回显，不等整页重拉），
切话次 / `load()` 时清空。`src/api/studioApi.ts` 加 `setPanelNarration` / `clearPanelNarration`，
`src/types/studio.ts` 加 `manual_narration?: string` 与 `PanelNarrationResponse`。

### 同批：描述区「插入角色名」自动补括号

用户的第二个要求：

> 「在描述中增加角色名称的时候，我希望自动帮我增加（），及我要选择李泰琳这个角色到描述时，自动帮我增加成：（李泰琳）」

`markCharacterInSummary` 的口径补齐为两条入口、产物一致：

* **选中了片段** → `片段（真名）`（v4.77 的行为，保留描述性称呼「金发西装男子（白昌宇）」）；
* **没有选中** → 直接插入 `（真名）`，按钮文案改「插入（角色名）」，tooltip 同步。

实测：在 `p_013` 描述里选李泰琳，文本变成「（李泰琳）墙上张贴的一张寻人启事特写…」。

### 本轮顺手修掉的两个前端 bug

1. `beginEdit` 的 `useCallback` 依赖漏了 `info?.manual_narration`：进编辑态读到的是保存前的
   旧 `info`，刚存好的旁白显示成「未标注」；
2. `load()` 与切话次 effect 没清 `narrationOverrides`：换一话后仍显示上一话的旁白。

## 七、兼容性

* **没有新增必填字段**：`panel_narration.json` 不存在时 S4 行为与 v4.78 逐字一致（`_inject_panel_narrations` 直接返回 `[]`）；
* `panels_index` 的 `manual_narration` 是**条件键**，老前端忽略未知键不受影响；
* 三个注入符号从 `stages/s4_scriptwriter` 门面重导出（`from stages.s4_parts.s4_panel_narration import … as …`），
  旧 `from stages.s4_scriptwriter import …` 与 `monkeypatch.setattr(s4_scriptwriter, …)` 用法继续有效；
  `web/server.py` 只额外重导出 `PanelNarrationRequest`（与其它请求体同处声明），并直接 `import load_panel_narration` 组装 `panels_index`；
* 纯字卡契约（v3.2 Patch 12）**没有被推翻**：画面池仍然不收纯字卡，变化只发生在「人工点名要讲」时；
* 侧车不参与任何阶段产物校验，删掉它等于这次补丁从未发生。

## 八、验证

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v479_panel_narration.py   # 22 passed
.venv/bin/python -m pytest -n auto -m "not slow"                      # 2347 passed (19.5s)
.venv/bin/python -m pytest -n auto --dist loadfile                    # 2390 passed (53.2s)
/opt/homebrew/bin/ruff check src tests                                # All checks passed
cd .. && npx tsc --noEmit && npm run build                            # 均通过
```

`test_patch_v479_panel_narration.py`（22 条）覆盖：sidecar 读写 / 空表删文件 / 坏文件降级 /
平铺写法兼容、`replace` 与 `insert` 两种模式、按画面序号插入、插入后 `b1..bN` 重编号、
120 字截断、不足 2 字 skip、一格多条独占 beat 时只插入不覆盖、人工文本优先于 AI 补写、`uncovered_marked_panels` 只挑空格子、
小模型补写的成功 / 失败降级 / 数组写法兼容、S4 入口在无标注时零副作用、
两个端点的 200 / 404 与空串语义、`panels_index` 的条件键、Prompt 契约（点名 / 口语 / JSON 形状）。

浏览器实测（`nv_812381/ep_002`）：`p_013` 显示纯字卡提示 → 写入并保存 → `panel_narration.json`
落盘 `{"p_013": {"text": "…"}}`、`panels_index` 回显正确 → 描述区选角色得到「（李泰琳）…」。
测试数据事后用 `DELETE` 撤销，工作区的 `panel_narration.json` 已删除、恢复未标注状态。

另外在**真实话次**上离线试跑过注入（进程内，不落盘，跑完即清理 sidecar）：

```
wt_3924/ep_003  p_021  原覆盖 beat: b21(两格) / b22 / b23 / b24
              -> insert，101 -> 102 条，原有四句全在，人工那句作为第五条
wt_3924/ep_001  p_021  原无 beat -> insert，121 -> 122 条
只标记不写字且该格已有 beat -> skip，uncovered 为空
```

这一步抓到的正是上面那条 `replace` 覆盖 bug，收紧后同一份数据不再丢句。

## 九、已知限制

* **「只标记、不写字」在一格已经被 beat 讲过时是 no-op**：`uncovered_marked_panels` 只挑
  「没有任何 beat 覆盖」的格子，已经讲过的格子本来就在讲，没有内容需要补——因此不会有
  第二句话冒出来。这个行为是对的，但它意味着「留空交给 AI」只对 **AI 判定不讲的格子**
  （纯字卡 / 非剧情页）真正有补写效果；界面上那一句提示对已被讲过的格子会显得乐观。
* 注入只发生在 **Stage 4 定稿时**；已定稿的老话次不会自动回补，需重跑 S4（会覆盖人工改过的解说）；
* 一格只能标注一条人工旁白；它在剧本里总会成为**这一格的一条 beat**——
  该格没有 beat 或有多条独占 beat 时走 `insert`（与原有句子并存，一起念）；
  只有「恰好一条且只讲这一格」时才走 `replace`（覆盖模型原句）；
* 补写走的是一次小模型调用、只看这一格的画面摘要与台词，跨格的前后文只能靠 Prompt 的克制来兜；
* 超 120 字截断是硬上限（`ScriptBeat` 的既有约束），不在这次补丁里放宽；
* 插入时会把**整话** `beat_id` 统一重编号成 `b1..bN`（与拆拍产物同口径）。这一步在 S5 之前完成，
  S5 按新 id 命名与合成音频、S6 按 beat 取音频，所以不会出现「音频对不上句子」；
  反过来，旧产物里 `script.json` 的 id 本来就不连续（实测 `wt_3924/ep_003` 是 `b1, b3, b5 …`），
  重编号等于把它们拉直——这是 v4.39 口径的延续，不是新引入的行为。

## 十、回滚边界

删掉 `panel_narration.json` 即回到补丁前行为；代码层回滚只需移除 `_inject_panel_narrations`
调用点与两个端点，前端「本格旁白」区块随之失效（保存动作由 `onSaveNarration` 驱动，缺省时不提交）。
