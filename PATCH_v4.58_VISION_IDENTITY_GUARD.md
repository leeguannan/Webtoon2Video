# PATCH v4.58 —— Stage 3 识图外貌一票否决 + 性别/出场核查护栏 + 分幕格级快捷纠偏

- 基线提交：`992d065`（PATCH_v4.57.1 v4.57 审校热修），本补丁 = `34e0704`（v4.58 主补丁）+ `4bed89e`（v4.58 缺陷修复）
- 变更规模：主补丁 `34e0704` 14 files changed, 2066 insertions(+), 59 deletions(-)；修复 `4bed89e` 3 files changed, 86 insertions(+), 11 deletions(-)；两份合计 **+2152 / −70**
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v458_vision_identity_guard.py tests/test_schemas.py` + `cd backend && /opt/homebrew/bin/ruff check src tests` + `npx tsc --noEmit` + `npm run build`

---

## 一、为什么做这个补丁

v4.56 已经给识图 Prompt 加了「性别硬标签 + 跨性别互斥」，v4.57 又给记忆加了人工闸门。
但真实跑片里仍有一类稳定复发的错认，两道路护栏都挡不住：

| 现象 | 模型内部发生了什么 | 后果 |
| :--- | :--- | :--- |
| 熟人常去的咖啡馆里出现一个**短发黑衣路人** | 参考名单里写着「恩彗[女]；当前状态：正在侦探社调查某人」 | 模型先按剧情关系猜「恩彗在场」，再把路人认成恩彗 |
| 同一格里「恩彗与一名黑衣男子并肩」 | 画面里只提到一个女性硬标签，模型把男子台词一起算给恩彗 | 男性台词长到女性角色头上 |
| 档案「浅灰长发」的角色，画面明写「短发女子」 | 性别标签对得上（都是女），v4.56 的互斥规则不触发 | 发型完全不符也照样填本名 |
| 某格的说话人在本格画面里根本没出现 | 模型靠邻格/剧情惯性补名字 | 错误名字进入 Stage 4 剧本 + Stage 5 音色路由 |

根因有三条，本补丁逐条处理：

1. **参考名单带剧情状态**。`format_character_block()` 把 `current_status`（「正在某地与某人调查某事」）塞进 Prompt，
   模型读到剧情关系就先入为主，于是「先猜熟人，再找画面证据」。→ 识图时**剥离剧情状态**，只给性别硬标签、别名与固有外貌。
2. **Prompt 缺少最高优先级铁律**。v4.56 的互斥规则埋在「硬约束八」里，位置偏后且只约束口头对白。→ 在两个 vision Prompt 顶部
   加「识人铁律 · 视觉一票否决制」，并明确规定「性别 + 发型 + 气泡尾巴/视线」三条同时成立才允许填本名。
3. **模型输出没有确定性兜底**。Prompt 再严也拦不住概率性幻觉。→ 新增零 LLM、零网络的
   `audit_and_guard_vision_panels()`，落盘前做四项确定性核查，对高置信度冲突**直接降级说话人**并写 `vision_warnings`。

同时补上前端的能力缺口：v4.58 之前，发现某格认错人只能整话重跑 S3（成本高、还可能再错一次），
或直接去改 `vision.json`。本补丁给出**三级纠偏入口**：单格内联改（幕卡片里）、本幕批量替换（幕头行内条）、
视觉抽检页就地改（审核台），落盘后本地状态即时合并，不用整页刷新。

---

## 二、铁律 / 设计约束

1. **先看画面，再核名单**。识图请求体里不允许出现 `current_status`——剧情状态是「按关系猜人」的诱因；`s3b_scenes` 等其他调用方保持原行为（`include_status=True`）。
2. **外貌或性别任一不符，一律不填本名**。三条同时成立才允许填名单本名：气泡尾巴 / 视线指向 + 性别一致 + 发型（外貌锚点）一致。
3. **宁缺毋滥，用外貌占位**。不确定就写「短发黑衣男子」「长发女子」「未知角色」，禁止硬猜。
4. **核查零 LLM**。`audit_and_guard_vision_panels()` 是纯确定性正则 + 词表，不联网、不再调模型，可离线跑、可单测。
5. **不改写画面描述**。命中冲突时只**降级说话人**并追加 `vision_warnings`，`scene_summary` 原文一个字都不动——正则篡改会毁掉句子可读性，也会让前端纠偏时看不懂原意。
6. **只降级高置信度冲突**。检测 1/2/3 才降级为「未知角色」；检测 4（说话人未出场）只软告警，避免误杀合法画外音。

---

## 三、实现细节

### Part 1 —— 识图 Prompt 剥离剧情状态（`backend/src/stages/s3_vision.py`）

`format_character_block(characters, *, include_status: bool = True)` 新增开关。`include_status=False` 时：

```python
traits_text = traits or "（外貌待补充，严禁仅凭剧情或场景硬猜该角色）"
lines.append(f"- {name}[{tag}]{alias_text}：{traits_text}")
```

即：只留 `[男]` / `[女]` / `[性别未知]` 硬标签 + 别名 + 固有外貌；外貌为空时明确要求模型自行用外貌占位。
`s3b_scenes` 等既有调用方保持默认 `include_status=True`，行为不变。

三个识图入口全部改为传 `include_status=False`：`_analyze_tall_panel`、`analyze_panel`、`_analyze_panel_batch`
（高长格、单格、批量三条路径必须一致，否则批量模式又会带剧情状态进 Prompt）。

### Part 2 —— 两个 vision Prompt 的「识人铁律 · 视觉一票否决制」

`backend/prompts/vision_extract.md` 与 `backend/prompts/vision_extract_batch.md` 顶部的说话人说明被整段替换为最高优先级铁律：

> **【识人铁律 · 视觉一票否决制（最高优先级）】**
>
> 1. **先看画面，再核名单**：先独立看清画格里每个人物的**性别、发型（长发/短发/发色）、衣着**，再去核对上面的参考名单。
> 2. **外貌或性别任一不符，严禁填名单本名**：即使画面发生在熟人常去场所、或对话提到了熟人正在调查的线索，
>    **只要画面人物的性别、发型（如长发 vs 短发）或基础外貌与名单某角色不符，一律视为未登录新人物，绝对禁止硬猜成熟人名字**！
> 3. **宁缺毋滥，用外貌占位**：无法与名单明确吻合的新人物，无论是在 `dialogues[].speaker_guess`（含 `角色(内心独白)`）
>    还是 `scene_summary` 主语中，一律使用**外貌占位描述**（例如「短发黑衣男子」「长发女子」「未知角色」）；纯旁白/叙述框填「旁白」。
>
> 参考名单里只有**性别硬标签**与**固有外貌**（Patch v4.58 已移除剧情状态）——名单不再告诉你「谁正在哪调查谁」，请只凭画面认人。

「硬约束八」同步强化（两份 Prompt 一致）：

- 性别互斥**不仅约束口头对白 `speaker_guess`，同样约束 `角色(内心独白)` 与 `scene_summary` 里出现的人物姓名**；
- 把原来那条「证据共同指向才填本名」升级为可执行的**三条件合取**：气泡尾巴 / 视线指向 + 性别一致 + 发型/外貌锚点一致，
  任一条不成立一律走外貌占位或「未知角色」；
- 原「只有当画面证据…才填写该角色本名」一句被删（与新的三条件重复且更弱）。

### Part 3 —— 数据结构：`vision_warnings` 全链路透传

- `backend/src/core/schemas.py`：`PanelVisionInfo` 新增

  ```python
  #: Patch v4.58：Stage 3 后置核查告警（性别/外貌冲突、未出场说话人等），
  #: 旧 vision.json 缺省时为空列表。
  vision_warnings: list[str] = Field(default_factory=list)
  ```

- `backend/src/core/normalize.py`：`normalize_panel_payload()` 返回值追加
  `"vision_warnings": coerce_str_list(payload.get("vision_warnings"))`——模型/历史数据里的同名字段也会被收敛成字符串列表。
- `backend/src/stages/s4_scriptwriter.py`：`format_panel_list()` 在每个分镜行末追加
  `f"[⚠️识图存疑：{'；'.join(warnings[:2])}]"`（只取前 2 条，避免 Prompt 膨胀）。旧 `vision.json` 没有该字段时
  `getattr(panel, "vision_warnings", ())` 回落空列表，不打标签——保证旧产物渲染结果逐字不变。
- server 侧三处下发：`WorkspaceView.episode_item` 的 `panels[]`、`GET /api/episodes/{id}/storyboard` 的 `panels_index[]`
  （新增 `"vision_warnings": list(getattr(panel, "vision_warnings", ()) or ())`）、`_VisionPayload`（补充 `timeline_type` 与 `vision_warnings` 两个字段）。

### Part 4 —— 确定性核查器 `audit_and_guard_vision_panels()`（+407 行）

签名与语义：

```python
audit_and_guard_vision_panels(
    panels: list[PanelVisionInfo],
    characters: Any = (),
    *,
    auto_downgrade: bool = True,
) -> list[PanelVisionInfo]
```

`run_stage3()` 在 `protect_dramatic_panels(output.panels)` 之后、落盘之前调用一次：

```python
# Patch v4.58：落盘前做一次确定性核查——性别/发长与档案冲突、说话人未出场
# 的格子会被降级为「未知角色」并写入 vision_warnings……
audit_and_guard_vision_panels(output.panels, characters)
```

#### 4.1 词表与工具函数

| 名称 | 内容 / 职责 |
| :--- | :--- |
| `_MALE_VISUAL_CUES` | `男子` `男人` `男性` `少年` `男孩` `男生` `大叔` `老伯` `壮汉` `黑衣男` `短发男` `西装男` |
| `_FEMALE_VISUAL_CUES` | `女子` `女人` `女性` `少女` `女孩` `女生` `阿姨` `老妇` `长发女` `黑衣女` `短发女` |
| `_REMOTE_SPEECH_MARKERS` | `画外` `门外` `电话` `手机里`——命中即跳过单句 / 单格性别互斥（人不在画面里，判性别必误杀） |
| `_HAIR_CHANGE_MARKERS` | `剪发` `假发` `乔装`——命中即跳过发长冲突判定 |
| `_CLAUSE_SPLIT_RE` | `[。．.!?！？；;，,、\n]`，把 `scene_summary` 切成短句 |
| `_SPEAKER_SUFFIXES` | `(内心独白)` `（内心独白）` `(回忆)` `（回忆）`——`_base_speaker_name()` 剥后缀取主名 |
| `_detect_hair_length()` | 档案外貌只含「长发」→ `long`；只含「短发」→ `short`；两者都有或都没有 → `unknown` |
| `_build_character_index()` | 「角色名 / 全部别名 → 档案」索引，条目含 `canonical_name`、`aliases`、`gender`、`hair_length`、`names` |
| `_unique_entries()` | 索引去重（同一角色只留一条，按首次出现顺序） |
| `_visible_genders()` | 该格画面上**可见**的性别：视觉词 + 摘要里出现的已登记角色名，两者都要计入 |
| `_cue_attaches_to_name()` | 高置信度归属判定：视觉词必须在名前紧邻（≤1 字符间隔）或名后 ≤3 字符且中间不含「一名 / 一个 / 某个 / 另 / 位」 |

`_MALE_VISUAL_CUES` 的注释写死了边界：**严禁收录 `哥` / `姐` / `弟弟` / `妹妹` 等称谓词**——各题材里女性称男性为「哥」是常态，
拿称谓判性别会大面积误杀。

#### 4.2 四项检测

**检测 1：短句内性别互斥（高置信度，降级）**
逐短句判定；在该短句**只提到一位已知角色**且视觉词**直接修饰**该角色名时，若档案性别与视觉词性别相反 → 标记冲突，
写入 `f"画面描述「{clause}」含异性视觉特征，与「{name}」[女/男] 冲突"`。

**检测 2：单格唯一可见人物性别与台词归属互斥（高置信度，降级）**
当该格画面**明确只出现一种性别**（`male_visible != female_visible`）且无画外音标记时，逐条对白反查说话人档案；
若说话人性别与可见性别相反 → 冲突，写入
`f"本格可见人物均为{男性/女性}，但台词却归属「{name}」[男/女]，疑似错认"`。
逃生阀：摘要里若还出现**另一位同性别已知角色**，说明画面里确有该性别在场，不降级（男女同框不误杀）。

**检测 3：非闪回格发长冲突（高置信度，降级）**
`timeline_type != "flashback"` 时执行；短句含「长发 / 短发」且只提到一位已知角色、档案发长已知且相反 → 冲突，
写入 `f"画面描述「{clause}」发型与「{name}」档案外貌冲突"`。回忆格跳过（人物年轻时代发型本就不同）。

**检测 4：说话人未在本格及前后邻格出现（软告警，不降级）**
按非空格序列（跳过 `is_transition_blank`）滑动：说话人名字既不在本格摘要、也不在前后邻格的摘要/对白里 →
写入 `f"说话人「{name}」未在本格及前后相邻格画面描述中出现，请核对是否误认或画外音"`。

#### 4.3 安全降级与去重

冲突角色集合命中时（`auto_downgrade=True`），遍历所有格的对白：

```python
if original.endswith("(内心独白)") or original.endswith("（内心独白）"):
    downgraded = "未知角色(内心独白)"
else:
    downgraded = "未知角色"
```

并追加 `f"已将冲突说话人「{original}」安全降级为「{downgraded}」待人工复核"`。最后按格去重保序（`seen` + `unique`）。
`scene_summary` 全程不改写。

### Part 5 —— server：`PATCH panels` 扩展 + `POST vision/replace-speaker`

- 新增 `_write_json_atomic(path, data)`：先写 `*.tmp` 再 `os.replace`。`vision.json` 会被前端直接回写，
  中途失败留下半截文件会让整话视觉结果不可用。
- `PanelDialoguePatch`：`speaker_guess`、`text`、`emotion`（`Literal["calm","happy","angry","sad","shocked","whisper","tense"] = "calm"`）。
- `PanelFlagRequest` 由「只有一个 `is_transition_blank`」扩展为五个可选字段：

  ```python
  is_transition_blank: bool | None = None
  scene_summary: str | None = None
  dialogues: list[PanelDialoguePatch] | None = None
  clear_warnings: bool = False
  ```

  `PATCH /api/episodes/{ep_id}/panels/{panel_id}` 的行为：给什么改什么；`scene_summary` 与每句 `text` / `speaker_guess`
  都过 `to_simplified_chinese()`，空文本对白被丢弃；`clear_warnings or edited` → `panel["vision_warnings"] = []`
  （人工刚亲手校对过的格子不再挂存疑）。响应从原来的 `{panel_id, is_transition_blank}` 扩展为
  `{panel_id, is_transition_blank, scene_summary, dialogues, vision_warnings}`，供前端就地合并。
- 新增 `VisionReplaceSpeakerRequest`：`from_name`（`min_length=1`）、`to_name`（`min_length=1`）、
  `panel_ids: list[str] = []`、`replace_in_summary: bool = True`。
- 新增 `POST /api/episodes/{ep_id}/vision/replace-speaker`：

  | 规则 | 实现 |
  | :--- | :--- |
  | 定位 | 话次不存在 404；`03_vision/vision.json` 不存在 → 404「该话还没有 Stage 3 视觉结果」 |
  | 入参校验 | 空名 → 400「原错认名与替换名都不能为空」；同名 → 400「原错认名与替换名不能相同」 |
  | 作用域 | `panel_ids` 为空 = 整话；非空 = 只处理指定格（例如当前幕） |
  | 对白替换 | 精确相等替换；`X(内心独白)` / `X（内心独白）` / `X(回忆)` / `X（回忆）` 后缀随主名一起替换 |
  | 摘要替换 | `replace_in_summary` 且 `len(from_name) >= 2`（单字名替换噪音太大，直接跳过）时 `str.replace` 全量替换 |
  | 副作用 | 有改动的格 `vision_warnings = []`（人工纠偏过）；只有 `updated_panels` 非空才落盘 |
  | 响应 | `{episode_id, updated_panels[], replaced_dialogues, replaced_summaries}` |

### Part 6 —— 前端：三级纠偏入口与「识图存疑」角标

- **`src/types/studio.ts`（+31）**：`PanelItem` 加 `timeline_type?` 与 `vision_warnings?`；`StoryboardPanelInfo` 加 `vision_warnings?`；
  新增 `PanelVisionUpdatePayload`、`PanelVisionUpdateResponse`（`panel_id` / `is_transition_blank` / `scene_summary` / `dialogues` / `vision_warnings`）、
  `ReplaceVisionSpeakerResponse`（含 `updated_panels` / `replaced_dialogues` / `replaced_summaries`）。
- **`src/App.tsx`（+102）**：新增两个 handler。
  `handleUpdatePanelVision(episodeId, panelId, payload)` → `PATCH`，成功后用 `patchEpisode` 只把该格的
  `scene_summary` / `dialogues` / `vision_warnings` / `is_transition_blank` 合进本地 `episode.panels`（不整页刷新），
  toast「已保存分镜 ${panelId} 识图修正」；
  `handleReplaceVisionSpeaker(episodeId, fromName, toName, panelIds, replaceInSummary)` → `POST`，
  按 `updated_panels` 建 `Map` 批量合并，toast「已替换 N 条对白、M 处画面描述」。两者失败都走 `reportError`。
- **`src/components/StoryboardEditor.tsx`（+467）**：
  - 工具函数 `SPEAKER_SUFFIX_RE = /\s*[（(](内心独白|回忆)[）)]\s*$/`、`baseSpeakerName()`、
    `collectSceneSpeakerNames(scene, panelIndex)`（汇总本幕对白说话人主名，去后缀去重，作为批量纠偏的「原错认名」候选）；
  - 幕卡片内的**单格内联纠偏**：`editingPanelId` 同一时刻只展开一格（`w-44` → `w-[22rem]`），
    编辑画面摘要 textarea + 逐条对白的「说话人 / 台词」，保存时调 `onUpdatePanelVision(panelId, {scene_summary, dialogues, clear_warnings: true})`；
    非编辑态给「改认人/摘要」按钮（有告警时按钮变琥珀色）；
  - 说话人候选用 `<datalist id="v458-speaker-candidates">`：作品已知角色 + `未知角色` + `旁白`；
  - 幕头的**本幕批量纠偏**：「批量纠偏角色」按钮展开行内条（原错认名 / 替换为 / 「同时替换本幕画面描述中的该名字」复选框 /
    「应用到本幕」），提交 `onReplaceVisionSpeaker(from, to, scene.panel_ids, bulkReplaceSummary)`，
    成功后提示「已替换 N 条对白、M 处画面描述」；原错认名与替换名任一为空或相同则本地拦下并提示；
  - **「识图存疑」角标**：`warnings.length > 0` 时缩略图角上出现琥珀角标（`title` 为全部告警拼接），卡片下方再列 `warnings.join('；')`；
  - **本地覆盖表**：`visionPatches: Record<string, StoryboardPanelInfo>` + `applyVisionPatches`，
    把纠偏结果合进 `panelIndex`（`{...base, ...visionPatches}`），并回调 `onVisionPanelsPatched` 通知父级。
- **`src/components/EpisodeStudioView.tsx`（+175）**：视觉抽检 Tab 增「该格识图就地编辑」——
  `visionEditOpen` 展开后编辑 `visionDraftSummary` 与 `visionDraftDialogues`（说话人带 `datalist id="v458-audit-speakers"`），
  保存调 `onUpdatePanelVision(..., {clear_warnings: true})`；`useEffect` 在切换 `activePanel` 时同步草稿并收起编辑框；
  分镜列表项加琥珀提示「识图存疑 N 条」，详情区加逐条告警卡。
- **`src/components/PanelZoomModal.tsx`（+11）**：放大看图的右栏顶部加只读的「识图存疑」告警块（不改表单，只提示用户去审核台改）。

---

## 四、v4.58 缺陷修复（`4bed89e`）

主补丁上线后暴露三个问题，独立成一次修复提交（3 files, +86/−11）。

### 4.1 纠偏后缩略图丢失 / 跨话次残留（`StoryboardEditor.tsx`）

- **缩略图变空白**：`replace-speaker` 与 `PATCH panels` 只回摘要 / 对白 / 告警，**不带 `image_url`**；
  而 `applyVisionPatches` 原来写 `image_url: base?.image_url ?? ''`，覆盖表一旦建立，缩略图就被空串盖掉。
  修复：`const originalImageUrl = data?.panels_index?.[upd.panel_id]?.image_url ?? base?.image_url ?? '';`，
  并在 `panelIndex` 合并时兜底——覆盖项若没有 `image_url`，用 `base[panelId]?.image_url` 补回，绝不用空串盖原图。
- **跨话次残留**：`visionPatches` 状态原声明在 `load()` 之后，切话次时旧话次的纠偏结果会串到新话次。
  修复：状态声明上移到 `load()` 之前；`load()` 拿到新 storyboard 后 `setVisionPatches({})`；
  `useEffect`（切话次触发）里**先**清空再 `void load()`——覆盖「加载失败」场景。

### 4.2 角标重叠（`StoryboardEditor.tsx`）

「识图存疑」角标原在 `absolute top-1.5 right-1.5`，与右上角的「移除」按钮重叠，两者都点不准。
修复：移到左上角序号下方 `absolute top-7 left-1.5`，序号（`top-1.5 left-1.5`）与角标、移除按钮三者互不遮挡。

### 4.3 别名漏检（`s3_vision.py`）

检测 1 原来只拿 `entry["canonical_name"]` 去做 `_cue_attaches_to_name()`。当摘要里写的是**别名**时
（如「电脑前的短发男子小彗惊呼」，档案主名是「角色甲」，别名「小彗」），视觉词归属根本判不到，冲突被漏掉。

修复：

```python
cues = _MALE_VISUAL_CUES + _FEMALE_VISUAL_CUES
if not any(
    name and name in clause and _cue_attaches_to_name(clause, name, cues)
    for name in entry["names"]
):
    continue
```

主名与全部别名一起判定；命中任一即继续走冲突判定。配套单测 `test_alias_with_opposite_visual_cue_also_downgrades`
断言别名写法下对白被降级为 `["未知角色", "未知角色(内心独白)"]`，且 `scene_summary` 原文（`短发男子小彗`）不被改写。

---

## 五、验收与测试覆盖

新增 `backend/tests/test_patch_v458_vision_identity_guard.py`（719 行，**27 条**用例；`34e0704` 时 26 条，`4bed89e` 补 1 条）；
另 `backend/tests/test_schemas.py` 的合法 payload 清单追加 `vision_warnings`（默认空列表，验证向后兼容）。

| 测试类 | 用例 | 覆盖点 |
| :--- | :--- | :--- |
| `TestModuleAS3StatusStripped`（4） | `test_include_status_false_drops_current_status` / `test_include_status_true_keeps_legacy_behaviour` / `test_blank_traits_gets_anti_guess_placeholder` / `test_default_signature_is_backward_compatible` | 剥离 `current_status`、保留性别硬标签与外貌、外貌为空时的占位反猜提示、默认签名不变 |
| `TestModuleAClauseGenderConflict`（3） | `test_male_visual_cue_on_female_character_downgrades` / `test_scene_summary_is_not_rewritten` / `test_alias_with_opposite_visual_cue_also_downgrades` | 检测 1 降级、`scene_summary` 不被正则改写、别名同样能检出（修复项） |
| `TestModuleASingleVisibleGender`（2） | `test_only_male_visible_but_female_speaker_downgrades` / `test_mixed_gender_frame_is_not_downgraded` | 检测 2 降级；男女同框不误杀 |
| `TestModuleAHairConflict`（3） | `test_long_hair_archive_vs_short_hair_text_conflicts` / `test_flashback_panel_skips_hair_check` / `test_hairstyle_change_marker_skips_hair_check` | 检测 3 降级；回忆格与「剪发/假发/乔装」跳过 |
| `TestModuleAAbsentSpeaker`（3） | `test_absent_speaker_only_soft_warning` / `test_speaker_present_in_neighbour_panel_is_fine` / `test_remote_speech_marker_skips_gender_check` | 检测 4 只告警不降级；邻格出现即放过；画外音跳过性别判定 |
| `TestModuleAAuditRobustness`（3） | `test_empty_inputs_are_noop` / `test_auto_downgrade_false_only_warns` / `test_transition_blank_panel_is_skipped` | 空输入直通；`auto_downgrade=False` 只写告警；过渡空格跳过 |
| `TestModuleAS4PanelListRendering`（2） | `test_warnings_rendered_as_marker` / `test_old_panel_without_warnings_is_unchanged` | S4 分镜行出现 `[⚠️识图存疑：…]`；旧面板无该字段时渲染逐字不变 |
| `TestModuleARequestBodyHasNoStoryState`（2） | `test_single_panel_request_has_no_current_status` / `test_batch_request_has_no_current_status` | 单格与批量两条路径的请求体都不含 `正在侦探社调查某人` / `当前状态`，但含 `角色甲`、`[女]`、`浅灰长发`、`一票否决` |
| `TestModuleAWebApiContract`（5） | `test_patch_panel_updates_summary_and_dialogues` / `test_patch_panel_blank_flag_behavior_unchanged` / `test_replace_speaker_scoped_to_panel_ids` / `test_replace_speaker_rejects_same_name` / `test_storyboard_and_series_expose_warnings` | PATCH 写摘要与对白并清告警、`is_transition_blank` 旧行为不变、替换作用域限定 `panel_ids`、同名 400、storyboard `panels_index` 与 series 详情都下发 `vision_warnings` 与 `timeline_type` |

关键断言摘录：

- `test_replace_speaker_scoped_to_panel_ids`：`assert payload["replaced_dialogues"] == 2`、`replaced_summaries == 1`；
  独白后缀随主名替换（`道振(内心独白)`）；`first["vision_warnings"] == []`；幕外 `panel_001` 之外的格
  `dialogues[0]["speaker_guess"] == "恩彗"` 且 `vision_warnings` 仍为非空（作用域外未被清告警）。
- `test_storyboard_and_series_expose_warnings`：`index["panel_001"]["vision_warnings"]` 非空，series 详情 `panels[0]["timeline_type"] == "present"`。
- `test_scene_summary_is_not_rewritten`：降级后 `assert "短发男子角色甲" in result[0].scene_summary`。

静态与前端检查：

```bash
cd backend && .venv/bin/python -m pytest tests/test_patch_v458_vision_identity_guard.py
cd backend && /opt/homebrew/bin/ruff check src tests
npx tsc --noEmit && npm run build
```

---

## 六、兼容性与回滚

**向后兼容**

- 旧 `vision.json` 无 `vision_warnings` / `timeline_type` 字段：`PanelVisionInfo` 分别给 `default_factory=list` 与 `"present"`，
  `_VisionPayload` 同样带默认值；`format_panel_list()` 用 `getattr(..., ())` 回落，旧产物渲染逐字不变（`test_old_panel_without_warnings_is_unchanged` 守住）。
- `PATCH /panels/{panel_id}` 的 `is_transition_blank` 由 `bool` 改为 `bool | None`：旧调用方只传该字段，行为完全不变
  （`test_patch_panel_blank_flag_behavior_unchanged`）。
- `format_character_block()` 新参数是 keyword-only 且默认 `True`，所有旧调用方（含 `s3b_scenes`）语义不变。
- 核查器全部是确定性判定，无网络依赖；`auto_downgrade=False` 可退回「只告警不改数据」的观察模式。

**回滚路径**

1. 只关降级不改代码：`audit_and_guard_vision_panels(..., auto_downgrade=False)`（在 `run_stage3` 调用点改一行）——
   保留告警与前端纠偏入口，但不再自动改说话人；
2. 整体回退：`git revert 4bed89e 34e0704`。回退后 `vision_warnings` 字段不再出现，前端 `?.vision_warnings` 全是可选链，
   仍可正常加载旧接口数据；
3. 单话纠偏兜底：即使降级判错，用户在幕卡片里点「改认人/摘要」或「批量纠偏角色」即可原地修正——
   `PATCH` / `replace-speaker` 都不触发任何重跑，只改 `vision.json`。

**已知限制**

- 词表是「画面上看得见的性别特征词」白名单，覆盖不到「银发老者」这类无性别指向的描述——
  这类格子靠 Prompt 铁律而非确定性核查兜底；
- 检测 2 只在「画面明确只出现一种性别」时生效，男女同框格一律放过（有意为之，避免整话同框戏被大面积降级）；
- `replace-speaker` 的摘要替换要求 `len(from_name) >= 2`，单字角色名不会改画面描述，需要人工逐格处理；
- 纠偏只改 `03_vision/vision.json`，不会自动重跑下游：已出稿的 S4 剧本与已配音的 S5 需要用户显式重跑对应阶段。
