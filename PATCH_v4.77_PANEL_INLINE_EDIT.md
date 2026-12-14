# PATCH v4.77 —— 逐格检视器内联编辑：描述 / 出镜人物 / 对白归属

> 前置：v4.76（逐格检视器 + 气泡原文留存）。本补丁只扩展**一格之内的内容编辑**，
> 编排结构（切幕 / 换序 / 拆分 / 删除）仍然只在编排卡片上动。

## 一、用户诉求

> 「检视器里要能改描述、角色和角色对应的对白，而且改描述时需要给我便捷选择角色的
> 功能，方便我把画面中的人物标记为某个已经确定的角色。」

补充口径（用户明确指定）：

> 「我希望是例如金发西装男子，我在后面加括号进行标记，这样既标记了角色也不会改
> 当前描述，例如改成 `金发西装男子（白昌宇）`。这样标记对于后面的制作是否有帮助？」

## 二、为什么「描述（真名）」这种标注有用（不是纯装饰）

老话次的画面描述里写的是**描述性称呼**（「金发西装男子」「长发黑衣少女」），
从来不含确定角色名。核定下来有两处下游真的读它：

1. **Stage 4 撰稿 Prompt 逐格吃摘要原文**
   `s4_scriptwriter.format_panel_list()`（`src/stages/s4_scriptwriter.py:964`）把
   `- p_005：[时空]摘要 对白：… 音效：…` 整行喂给写稿模型。摘要里没有真名，
   旁白就只能跟着写「金发男」，与角色档案、配音音色（S5 按 beat 的
   `speaker_role` 分配）对不上。

2. **`s4_memory_sync` 用「名字是否出现在摘要里」判定在场**
   `src/stages/s4_parts/s4_memory_sync.py:362`：
   `row["panel_id"] in target_panel_ids or role_name in speakers or role_name in row["scene_summary"]`
   —— 名字写进摘要，这一格才会被算作「该角色在场」；随后 `role_name not in clause`
   又决定一句外貌描述能不能归给这个角色（防把 A 的外貌锚点记到同框的 B 头上）。
   所以标注同时改善**跨话记忆的在场集合**与**外貌锚点归属**。

因此标注写成 `金发西装男子（白昌宇）` 而不是直接把称呼替换成名字：保留描述性称呼
（`长什么样` 的线索）的同时补上确定名字（`是谁` 的事实），两边都不丢。

## 三、设计取舍

| 决定 | 理由 |
| :--- | :--- |
| 标注采用「原描述（角色名）」，不替换 | 替换会丢掉外貌线索；`_VISUAL_TRAIT_KEYWORDS` 那套锚点提取要的就是这些描写 |
| 新增 `PanelVisionInfo.characters`（可选，默认空） | 「这一格出镜的是谁」需要结构化落盘：检视器角色区、S4 `[出镜：…]` 标签都读它；没有对白的画面格（如 p_005）本来一条说话人记录都没有 |
| **视觉 Prompt 不产出 `characters`** | 老话次不必重跑 S3（用户既有决策），新字段只由人工标记产生 |
| `characters` 不做繁简转换 | 放的是作品角色档案里的主名，动了就和档案对不上 |
| S4 只在有标记时打 `[出镜：A、B]` | 没有标记时撰稿片段与 v4.76 **逐字一致**，旧话次行为零变化 |
| 编辑态停用全部翻格/标记快捷键 | 逐格核对的手感是「手指一直在键盘上」，编辑时按空格会误标已核对 |
| 有未保存改动时禁止翻格 | 草稿只存在弹窗内存里，翻走就没了；先保存或显式放弃 |

## 四、实现清单

### 后端

- `core/schemas.py`：`PanelVisionInfo` 末尾追加
  `characters: list[str] = Field(default_factory=list)`（可选、向后兼容）。
- `core/normalize.py`：新增 `_normalize_characters()`，吃
  `characters` / `characters_present` / `visible_characters` 三个别名，
  去空去重保序、不排序不转简体。
- `web/schemas.py`：`PanelFlagRequest` 加 `characters: list[str] | None`
  （不传 = 保持原值，传空数组 = 显式清空）；`_VisionPayload` 加 `characters`
  ——**这个读取模型少一个字段，`vision.json` 里写了也会静默变空**（v4.76 踩过）。
- `web/routes/storyboard.py`：`flag_panel` 支持写 `characters`（`_clean_characters`
  规范化），并把 `characters` 带进响应；无 `vision.json` 的提前标记通道
  `_flag_panel_without_vision` 明确 400 拒绝（提示语加上「出镜人物」）。
- `web/server.py`：`_storyboard_payload` 的 `panels_index` 下发 `characters`。
- `stages/s4_scriptwriter.py`：`format_panel_list()` 在分镜 ID 后、摘要前插入
  `[出镜：A、B]`（简体化、跳过空名；无标记不插）。

### 前端

- `types/studio.ts`：`StoryboardPanelInfo.characters?`、
  `PanelVisionUpdatePayload.characters?`、`PanelVisionUpdateResponse.characters?`。
- `components/PanelInspectorModal.tsx`：
  - 顶栏 `编辑 / 保存 / 放弃`，`⌘/Ctrl+Enter` 保存、`Esc` 放弃（有改动时二次确认）；
  - **画面描述**变 textarea；选中一段文字 → 按钮变成
    「标记「金发西装男子」为角色」→ 角色选择器 → 就地替换成
    `金发西装男子（白昌宇）`，并把该角色加进出镜人物；没选中则退化为「插入角色名」；
  - **角色**：出镜人物 chips（可删、可「标记出镜人物」），候选来自作品角色档案
    （主名/别名可搜，显示「性别 · 外貌锚点」），档案里没有的名字允许直接输入；
  - **对白**：逐句改说话人（带角色档案 datalist）、译文、原文；原文单独一行靛蓝色，
    提醒「字幕与配音只读译文」；
  - 选中片段的追踪改用 document 级 `selectionchange`：受控 textarea 的
    `onSelect` 实测并不可靠（键盘框选后 React 收不到），这是核心交互，不能靠它。
- `components/StoryboardEditor.tsx`：
  - 新增 `savePanelInline`，把弹窗保存接到同一个 `PATCH` 并并入本地覆盖表；
  - **修掉 v4.58 遗留的字段丢失**：`panelIndex` 合并纠偏响应时原来只展开
    `patched`，会把这一格的 `width/height/sfx_list/timeline_type/non_story_type`
    整片抹掉（检视器的大图长宽比与各类角标都读这些字段），改为
    `{ ...original, ...patched, … }`。

## 五、兼容性与影响面

- 旧 `vision.json` 没有 `characters`：按空列表处理，界面显示「这一格还没有标记人物」；
- 旧话次没有原文：对白原文行显示「原文未采集（重跑 Stage 3 后才有）」，可直接手填；
- S4 撰稿 Prompt：只有人工标记过的格才多出 `[出镜：…]`，其余逐字不变
  （用例 `test_stage4_prompt_unchanged_without_characters` 锁死）；
- 手工保存一格的描述/人物/对白会清掉该格的 `vision_warnings`（与编排卡片同口径）；
- **重跑 Stage 3 仍会先删整个 `vision.json` 再重写**，手改的描述与人物一并丢失；
- 描述里补的真名会参与 S3 后置的外貌/性别冲突核查，但那是 S3 重跑时才重算的，
  不影响本次保存。

## 六、验证

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v477_panel_inline_edit.py     # 13 passed
.venv/bin/python -m pytest -n auto -m "not slow"                         # 2295 passed
.venv/bin/python -m pytest -n auto --dist loadfile                       # 2338 passed (38.4s)
/opt/homebrew/bin/ruff check src tests                                   # All checks passed
npx tsc --noEmit && npm run build                                        # clean / built in ~236ms
```

浏览器实测（1280×720，`localhost:3000` → `nv_812381` EP.002）：

1. p_005 点卡片 → 「编辑」→ 键盘框选 `金发西装男子` → 按钮变
   「标记「金发西装男子」为角色」→ 选择器列出 `李泰琳（泰琳）女 · 黑色长直发…` /
   `白昌宇 男 · 黑色短发，褐色眼瞳` / `泰琳奶奶 女 · 白发盘髻…` → 选白昌宇；
2. 描述区变成 `警局大厅内，金发西装男子（白昌宇）一边看手机一边走下台阶…`，
   角色区出现 `白昌宇 男 · 黑色短发，褐色眼瞳`；
3. 「保存」→ 提示「已保存：出镜人物会带进 Stage 4 撰稿」，`vision.json` 里
   `scene_summary` 带括号真名、`characters: ["白昌宇"]`、`vision_warnings: []`；
4. 翻到 p_007 → 「编辑」→ 第 1 句说话人改 `白昌宇`、原文填 `여보세요.` →
   `⌘+Enter` 保存成功，落盘保留 `focus_region / is_action_beat / timeline_type`
   等未编辑字段；
5. 实测完已用备份把 `vision.json` 还原（测试痕迹不留在工作区数据里）。

## 七、已知限制

- 弹窗内不能新增/删除对白句子（只能在已有句子上改）——增删仍走编排卡片的
  「改认人/摘要」；
- 描述里的「（真名）」是纯文本，不会反向同步角色档案的别名表；
- 角色选择器的候选只来自作品已登记角色档案，新名字可以填但不会自动建档。
