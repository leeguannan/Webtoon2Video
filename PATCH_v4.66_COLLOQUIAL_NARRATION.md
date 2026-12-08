# PATCH v4.66 —— Stage 4 旁白文风全面纠偏：所有题材都「说人话」（跨题材通用）

- 基线提交：`96cf096`（`PATCH v4.65: Stage 4 旁白引导句禁剧透(跨题材通用)`）
- 涉及范围：`backend/prompts/story_draft.md`、`backend/prompts/script_story_draft.md`、`backend/prompts/script_narrate.md`、`backend/prompts/styles/action_combat.md`、`backend/prompts/styles/drama_suspense.md`、`backend/src/stages/s4_parts/s4_memory_sync.py`、`backend/src/stages/s4_parts/s4_storyboard_scope.py`、`backend/src/stages/s4_scriptwriter.py`、`backend/tests/test_patch_v466_colloquial_narration.py`
- 验收命令：

      cd backend && /opt/homebrew/bin/ruff check src tests
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

Stage 4 产出的旁白里，反复出现三类「为了省字数而把句子压成电报」的写法：

| 类型 | 模型写出 | 问题 |
| :--- | :--- | :--- |
| 照抄分幕地点标签 | `黄昏巷弄。` / `深夜医院。` / `雨夜天台。` / `古刹后院。` | 整句只有名词，**没有谓语**；来源是 `scene_split.md` 定义的 4~12 字 `location` 标签被直接搬进旁白 |
| 半文言 / 电报式省略 | `只问一句:` / `仅答二字:` / 片刻后 / 良久 / 旋即 / 言罢 | 文言过渡词 + 把台词量提前数出来（"只问一句"本身还剧透"下一句很短"） |
| 四字名词堆砌 | `拳脚相交。` / `瞬息倒地。` / `刀光乍现。` | 四字文言压缩词，念出来像标题不像解说 |

这不是文风偏好问题，而是**听感失效**：旁白是要念出来给观众听的，
一句「黄昏巷弄」听的人根本拼不出「谁、在哪、什么时候、发生了什么」。
抖音竖屏解说靠的是主播絮絮叨叨把故事说圆，电报体直接把代入感打碎。

### 1.1 更根本的问题：提示词自己就在鼓励缩写

排查发现**不是模型自己跑偏，而是上游 Prompt 的措辞在系统性地把模型往缩写推**：

| 文件 | 旧措辞 | 为什么是诱因 |
| :--- | :--- | :--- |
| `script_story_draft.md:29` | `story_prose`「**读起来像小说梗概**」 | 明确要求写成梗概，模型当然省略主语谓语，只留事件骨架 |
| `story_draft.md` 铁律三 | 「篇幅收紧但言之有物」 | 只说了"收紧"，没说**收紧什么**；模型理解为"所有字都能砍"，连虚词一起砍 |
| `script_narrate.md:62` | 「每条解说句 **10~45 字**」 | 只给区间不说明取向，模型一律往 10 字下限挤，靠删虚词达标 |
| `action_combat.md:6/8` | 「**8~18 字，短促有力**」「8~18 字为主」 | 同上，且动作题材的"短"被误读成"压成四字词" |

所以本补丁的第一优先级不是加禁令，而是**把这些旧措辞逐条改写成正确的取向**。

---

## 二、三层防线与设计取舍

| 防线 | 位置 | 性质 |
| :--- | :--- | :--- |
| **源头措辞修正 + 口语铁律** | 五份 Prompt | 软约束，覆盖 4A 故事草稿、4B 逐格解说、两种风格片段 |
| **传入层声明** | `s4_storyboard_scope.py` | 在分幕表 / 幕指令里显式标注「地点仅作定位参考，禁止照抄」 |
| **确定性兜底 + 体检告警** | `s4_memory_sync.py` / `s4_scriptwriter.py` | 只对**已拆分引导 Beat** 收敛；其余碎片只打 `WARNING` |

### 2.1 为什么「照抄地点标签」必须在传入层解决，而不是只靠 Prompt

这是本补丁最关键的结构判断。`location` 的传入路径是：

```
prompts/scene_split.md:34   "location": "地点空间（4~12 字）"
        ↓
backend/src/stages/s3b_scenes.py:298-301
        f"第 {index} 幕 · {location}"   →  scene.title
        ↓
backend/src/stages/s4_parts/s4_storyboard_scope.py
        _storyboard_constraints_block()   → 幕表
        _scene_directives_block()         → 幕指令
        ↓
Stage 4A / 4B Prompt 正文
```

幕标题形如「第 1 幕 · 病房」，**本身就是「时间 / 地点」的现成骨架**。
把它放进上下文，等于给模型一个可以直接抄的开场白模板。
只在 Prompt 里写「禁止四字名词块」是不够的——模型看到 `第 1 幕 · 病房`，
会自然认为「这就是给旁白用的地点信息」。

因此在这两个 block 里各贴一条声明，**在信息出现的位置就地解除它的"可抄性"**：

```
（下列幕标题里的地点只是**分幕定位参考**，禁止直接照抄当解说句开头；
时间、地点要按口语说完整，例如「都已经到了深夜，医院的走廊里……」）
```

正例刻意选「都已经到了深夜，医院的走廊里……」——**用的是通用场景词**
（深夜 / 医院 / 走廊），不给任何单部作品的具体地名，否则等于又写死了一部作品。

### 2.2 为什么碎片只告警、不做确定性改写

把 `黄昏巷弄。` 改写成什么完整句子，**没有唯一正确答案**：

- `黄昏时分，小巷子里……`
- `天色暗下来的时候，小巷子那边……`
- `傍晚，巷子口……`

这取决于上下文（这一幕是开场、转折还是回忆）、人物状态、以及前后句的衔接。
确定性替换只能推出一个机械句式，**每一条碎片都被改成同一句话**，
反而制造了新的"AI 味"。而提示词层一旦生效，模型自己重写出来的句子是贴着上下文的。

所以这里的取舍是：**能 100% 确定正确写法的才动（引导 Beat 的开口词），
其余只体检不改写**。这也守住了用户的硬约束——不写死任何作品词表。

---

## 三、源头：五份 Prompt

### 3.1 新增【口语说人话】铁律（三份全局 Prompt 都要有）

`story_draft.md`（新增【铁律二点五】）、`script_story_draft.md`（`story_prose` 条目内）、
`script_narrate.md`（新增【铁律一点五】）三份都写全了四条约束 + 正反例：

1. **像真人讲故事一样「说人话」**：优先用日常口语词汇和完整句式，保留必要的口语
   时间词、方位词、量词和连接词（`……的时候` / `里面` / `当中` / `这时候` /
   `紧接着` / `开口` / `问到`）。念出来要像主播 / 朋友顺口在讲，而不是读大纲。
2. **严禁四字名词块与无谓语缩写开场**：时间、地点、环境必须说完整，严禁照抄
   `location` 短标签当旁白正文。反例 `黄昏巷弄。` → 正例 `黄昏时分，小巷子里……`。
3. **严禁半文言 / 电报式省略**：`只问一句:` / `仅答二字:` / 见状遂行 / 片刻后 /
   良久 / 旋即 / 言罢 / 须臾 / 俄顷 → 改成 `开口问到:` / `只回了一句:` /
   `看到这一幕，他立马……` / `过了一会儿` / `说完之后`。
4. **与 v4.65 禁剧透协同**：引导句既要不剧透台词结论，**也要口语顺畅**，
   不能为了避坑缩成 `只问一句:` 这种干瘪电报——两件事一起做到才算合格。

另在 `script_narrate.md` 补一条**短情绪句豁免**，明确划出边界：

> `门忽然开了。` / `他愣住了。` / `她没说话。` 这类**有主谓的**短句是正常的
> 节奏留白，照常写；被禁的是「没有谓语的四个名词」和「文言省略」。

这条豁免至关重要——它是后面代码层「零误伤」的同一口径。

### 3.2 逐条修正 4 处诱发缩写的旧措辞

| 文件 | 原文 | 改后 |
| :--- | :--- | :--- |
| `script_story_draft.md:29` | 读起来像**小说梗概** | **读起来像真人面对面用口语讲故事**（自然连贯，**不要写成压缩梗概或电报短句**） |
| `story_draft.md` 铁律三 | 篇幅收紧但言之有物 | 新增子条：**「收紧」收的是重复剧情与无意义废话，不是砍句子的零件**——删的是同一件事写三遍 / 静态摆设流水账 / 无依据脑补，**绝不是**把正常话里的虚词、量词、时间词、方位词砍掉压缩成书面缩写；字数不够不是砍虚词的理由 |
| `script_narrate.md` 语气与字数 | 每条解说句 10~45 字 | **10~45 字是宽裕的上限参考，不是要你往 10 字挤**；宁可多用三五个口语字把话说圆润，也绝不压缩成四字名词块或文言短语；**撞上限时正确做法是拆成两条 Beat**，而不是砍虚词硬塞 |
| `action_combat.md` 8~18 字 | 短促有力 / 短句优先 | 补充：**短促是指动作切换干脆、句子之间贴得紧**，不是压成四字名词块；每条解说**仍必须是完整顺口的口语主谓句**，宁可超几个字也不能读起来像标题 |

### 3.3 两份风格片段的补充

- `action_combat.md`：新增「短促 ≠ 压缩成文言词」，给出动作题材专属反例
  `拳脚相交。` / `瞬息倒地。` / `巷弄交锋。` / `刀光乍现。` / `一击必杀。`，
  以及判断标准「**这句话念出来，听的人能不能一遍听懂谁做了什么**」。
- `drama_suspense.md`：新增「留白是慢，不是省」，把"心理戏短句"和"电报体"
  区分开——短句留白指的是**节奏放慢、故意停顿**，不是省字；反例
  `欲言又止。` / `心中戚然。`；时间线过渡要求用大白话（`过了好一会儿` /
  `回到那天晚上`）而不是文言省略。

> **`drama_suspense.md` 的措辞冲突修正**：该文件开头原有「本片段**只复述本提示词
> 已有的铁律，不新增任何要求**」，与本次新增条目语义冲突（新增了具体要求）。
> 改写为「只复述本提示词已有的铁律（不引入新的叙事规则），**只把它们翻译成
> 口语化、可执行的具体要求**」——保持"不新增叙事规则"的原意不变，
> 同时允许补可执行的表述口径。

### 3.4 与既有测试的约束协同

改 Prompt 文案必须避开既有断言，本补丁已知的三处硬约束：

| 测试 | 约束 | 本补丁的处理 |
| :--- | :--- | :--- |
| `test_patch_v444_style_profiles_and_action_montage.py:193` | `drama_suspense.md` 不得含 `连招` / `蒙太奇` / `8~18 字` | 三个字面全部避开，剧情片段只讲留白与白话过渡 |
| 同上 `:298-304` | `action_combat.md` 必须含 `动作` / `合并`，且 `action != drama` | 保留原有两个词，新增内容不影响 |
| `test_patch_v450_filter_and_clean_s4_tts.py:375-386` | `script_narrate.md` 必须含 `Stage 4 一律不写 \`tts_text\`` 与 `Stage 4B`；`action_combat.md` 必须含 `sfx_suggestions` | 均未触动 |

---

## 四、传入层：`s4_storyboard_scope.py`

两处各插入一条声明，位置都是**紧贴地点信息**：

| 函数 | 位置 | 插入内容 |
| :--- | :--- | :--- |
| `_storyboard_constraints_block()` | 幕表表头（"章节数量与顺序必须与下表严格一一对应"）之后、逐个幕列举之前 | 地点只是分幕定位参考，禁止照抄当解说句开头 |
| `_scene_directives_block()` | `本幕标题：{title}` 之后、`必讲要点` / `必保原话` 之前 | 幕标题只作分幕地点参考，禁止照抄；时间地点要说完整 |

既有结构一条不改：`第 i 幕（{title}）` 的枚举格式、`【仅参考分镜】` 分支、
固定句「本幕关键动作与转折必须讲到」全部原样保留
（`test_patch_v466_colloquial_narration.py::TestStoryboardScopeDeclaresLocationIsReferenceOnly`
与 `test_patch_v436_storyboard_prep_and_context_split.py:224-237` 双向钉住）。

---

## 五、字数预算核查：不存在「压窄下限逼模型删词」

用户要求核对 `compute_story_word_budget()` 是否存在过分压窄的必要性。核查结论：**不存在，无需改动。**

`backend/src/stages/s4_scriptwriter.py:727-741` 的实现：

```python
scenes = max(1, int(active_scene_count))
low = max(600, scenes * 130)
high = min(STORY_WORD_HARD_MAX, max(1000, scenes * 210))   # STORY_WORD_HARD_MAX = 1700
if high < low:
    high = low
```

| 项 | 实测 | 判断 |
| :--- | :--- | :--- |
| 单话下限 | `max(600, …)` → 最少 600 字 | 宽裕，1 幕 600 字足够展开，不需要砍虚词 |
| 每幕额度 | 130 ~ 210 字 | 每幕叙事段落 130 字起，不存在"挤" |
| 上限 | 1700 字硬顶 | 与 `script_narrate.md` 的"撞上限拆 Beat"口径一致 |

`valid_panel_count` 入参当前未被使用（保留签名兼容），不影响本补丁。
测试 `TestWordBudgetIsNotSqueezed` 三条用例把「单幕下限 ≥ 600」「随幕数增长」
「high ≥ low 永不到挂」钉死。

---

## 六、确定性兜底与体检：`s4_memory_sync.py`

新增三组符号，全部**跨题材通用**（黑名单里没有任何作品专有名或作品专有地名）。

### 6.1 `sanitize_telegraphic_leads(beats) -> list[dict]`：唯一会改文本的函数

只处理**已经拆分好的引导 Beat**，触发条件比 v4.65 更严——四条**全满足**：

| # | 条件 | 代码依据 |
| :--- | :--- | :--- |
| 1 | `speaker_role` 属于旁白 | `role in _NARRATOR_ROLES` |
| 2 | `narration_text` **整句**命中电报引导黑名单 | `_TELEGRAPH_FRAGMENT_LEAD_RE.match()`（`^...$` 强锚定） |
| 3 | 紧接着的下一条是角色引号台词 | `_is_character_dialogue_beat(beats[index + 1])` |
| 4 | —— | —— |

黑名单只有 6 条，是**有限闭集**，全部整句匹配（`只问一句:` / `只问两句:` /
`只说一句:` / `只答一句:` / `只回一句:` / `仅答二字:`，中英文冒号都认）：

```python
_TELEGRAPH_FRAGMENT_LEAD_RE = re.compile(
    r"^(只问一句|只问两句|只说一句|只答一句|只回一句|仅答二字)[：:]$"
)
```

收敛映射：

| 原文 | 收敛为 |
| :--- | :--- |
| `只问一句:` / `只问两句:` | `开口问道:` |
| `只说一句:` | `开口说道:` |
| `只答一句:` / `仅答二字:` | `开口答道:` |
| `只回一句:` | `开口回道:` |
| 表外（防御性兜底） | `开口道:` |

**为什么只用 `^...$` 整句锚定**：`他只问一句:` 这种**带主语**的写法本身是合法的
口语引导，一旦用子串匹配就会被误伤（而且改完会丢掉主语，变成病句）。
测试 `test_substring_is_not_touched` / `test_lead_regex_is_anchored` 钉死这条边界。

只写 `narration_text`，`speaker_role` / `speaker_gender` / `pause_after_ms` /
`tts_text` / `beat_id` / `target_panel_ids` 一律原样带过；返回新列表（Beat 浅拷贝）。

### 6.2 `_is_telegraphic_fragment(text, locations=())`：只读体检判定

两条独立规则，都不改写：

1. **文言过渡词整句**：`body in _TELEGRAPH_CLASSICAL_CUES`
   （`片刻后` / `良久` / `旋即` / `言罢` / `须臾` / `俄顷` / `见状遂行` /
   `遂行` / `俄而`）。高置信、无歧义。
2. **照抄地点标签**：要求**同时**满足
   - `body` 以某个**真实传入的** `location` 结尾；
   - 该 `location` 是 2~12 字的**纯中文**标签（`_HAN_TEXT_RE`，英文标签直接跳过）；
   - 剩下的**前缀 ≤ 4 个汉字**（`_TELEGRAPH_LOCATION_PREFIX_MAX_CHARS`）；
   - 整句**不含任何口语标记**（`_TELEGRAPH_VERBAL_MARKERS`）。

口语标记表是零误伤的核心，覆盖了 `了 / 着 / 过 / 的 / 地 / 得 / 是 / 在 / 把 /
被 / 让 / 给 / 就 / 都 / 很 / 又 / 还 / 也 / 不 / 没 / 忽然 / 突然 / 一下 / 这 / 那 /
他 / 她 / 它 / 我 / 你 / 谁 / 来 / 去 / 走 / 说 / 看 / 想 / 要 / 会 / 能`。
表里每个字都必须是**名词块里几乎不会出现**的虚词或常用动词，
否则会把 `她没说话。` 这类正常短句误判成电报。

**地点必须由调用方传入，绝不凭空猜。** 没传 `locations` 时规则 2 整体失效，
只有文言词能命中——这是「不写死作品地名」在代码上的落实。

### 6.3 `flag_telegraphic_fragments(beats, *, locations=())`：只读体检出口

返回 `list[tuple[int, str]]`（下标 + 原文），**保证不改写任何 Beat**
（`test_never_mutates_beats` 用快照对比钉住）。

---

## 七、链路接入：`s4_scriptwriter.py`

### 7.1 新增两个 helper

| helper | 职责 |
| :--- | :--- |
| `_scene_location_labels(scenes)` | 收集当前分幕的真实地点：`scene.location` + 幕标题 `·` / `・` / `丨` / `|` 之后的尾段；无地点返回空列表 |
| `_warn_telegraphic_fragments(beats, scenes, attempt)` | 调 `flag_telegraphic_fragments` 体检，命中就打 `WARNING` 日志，**不阻断主流程**，返回命中列表便于测试 |

日志格式（不阻断、可 grep、带轮次）：

```
[stage4][v4.66] 第 1 轮检出 1 条口语电报碎片（地点标签照抄 / 文言过渡词），提示词需继续纠偏：#1 黄昏巷弄。
```

### 7.2 插入位置

两处对话链路（主流程 + 补写分支）各插入一次，**紧跟 v4.65 清洗之后**：

```
split_mixed_quote_beats            # 拆「旁白 + 引号台词」
  → deduplicate_adjacent_beats      # 相邻重复对白去重
  → apply_dialogue_turn_state_machine   # 话轮状态机（心理独白锁定）
  → apply_dialogue_speaker_inheritance  # 连续对白说话人继承
  → sanitize_spoiler_dialogue_leads     # v4.65 剧透引导清洗
  → sanitize_telegraphic_leads          # ← Patch v4.66 电报引导收敛
  → _warn_telegraphic_fragments         # ← Patch v4.66 碎片体检告警（不改写）
  → 重编号 → _order_beats_by_scene → validate_beat_alignment
```

- 主流程：`s4_scriptwriter.py:2339-2344`
- 补写分支：`s4_scriptwriter.py:2507-2512`（「整幕重讲」走同一条链路）

**为什么必须排在 v4.65 之后**：v4.65 会把「角色A道歉道:」收敛成
「角色A说道:」，本补丁的电报引导黑名单（`只问一句:` 这类**无主语**引导）
与之不重叠，串联不打架；反过来若先跑 v4.66，v4.65 的言说动词识别不会
看到被改写的文本以外的东西。测试 `TestChainedWithSpoilerPipeline` 双向验证。

门面重导出两处（`X as X` 契约）：`s4_scriptwriter.py:143-144`（import）与
`:298-299`（`_FACADE_EXPORTS`）。`from stages.s4_scriptwriter import
sanitize_telegraphic_leads` / `flag_telegraphic_fragments` 继续可用，
且是**活引用**（`test_facade_call_is_live` 验证，不是模块级别名快照）。

---

## 八、测试（`backend/tests/test_patch_v466_colloquial_narration.py`，109 条）

全部正反例使用**通用场景词**（巷子 / 医院 / 天台 / 寺庙 / 走廊），
不绑定任何单部作品；并显式断言五份 Prompt 不含 `道振` / `恩彗` / `道玄`。

| 分组 | 条数 | 覆盖 |
| :--- | :--- | :--- |
| 一、Prompt 规则落地 | 33 | 五份均带 v4.66 标记；三份全局 Prompt 有【口语说人话】标题、禁四字名词块、禁文言电报、禁照抄 location、正反例成对、要求保留口语零件 |
| 一（续）、诱发缩写措辞修正 | 7 | 不再说"像小说梗概"/改为"像真人面对面用口语讲故事"；铁律三澄清收紧含义；10~45 字改口径为上限参考、撞上限拆 Beat；8~18 字补充"短促"定义；留白≠省字；drama 避开动作术语；action 保留既有契约词 |
| 二、跨题材通用性 | 13 | 五份都不含单部作品专有名；示例用泛化占位 |
| 三、传入层声明 | 4 | 分幕表 / 幕指令都标注"仅作参考、禁止照抄"；`【仅参考分镜】` 分支保持；给出时间地点说完整的正例 |
| 四、字数预算 | 3 | 单幕下限 ≥ 600、随幕数增长、high ≥ low 永不到挂 |
| 五、碎片判定正反例 | 22 | 5 条地点标签照抄 + 6 条文言过渡词 = True；6 条正常口语 / 短情绪句 = False；无 locations 时规则 2 失效；超长句不命中；空输入安全；英文标签跳过 |
| 五（续）、`flag_telegraphic_fragments` | 4 | 返回下标+原文、**绝不修改 Beat**、干净输入返回空、非 dict 条目安全 |
| 五（续）、`sanitize_telegraphic_leads` | 20 | 7 条黑名单收敛（含半角冒号）、必须后跟台词、必须旁白角色、**子串不误伤**、5 条正常句子直通、字段全保留、空/退化输入、末条不越界 |
| 六、与 v4.65 串联 | 2 | 两步串联顺序正确；v4.65 的输出不被 v4.66 二次改动 |
| 七、主流程接线 | 5 | 地点标签收集（含 title 兜底）、`None` / 空安全、告警不抛异常且带 v4.66、干净时静默 |
| 八、门面导出 | 3 | 两个符号都是活引用，门面调用生效 |
| 九、正则边界 | 4 | 引导正则整句锚定、口语标记覆盖核心虚词、文言黑名单是通用词（≤4 字、纯中文） |

---

## 九、验收（真实输出）

```
$ cd backend && /opt/homebrew/bin/ruff check src tests
All checks passed!

$ cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
1996 passed in 20.16s

$ cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
2038 passed in 54.81s

$ npx tsc --noEmit
（无输出，退出码 0）

$ npm run build
dist/index.html                   1.35 kB │ gzip:   0.69 kB
dist/assets/index-DYkd94mG.css   54.20 kB │ gzip:   9.99 kB
dist/assets/index-Bql9n6s4.js   673.41 kB │ gzip: 184.46 kB
✓ built in 218ms
```

（`npm run build` 的 500 kB chunk 警告为既有提示，与改动前一致；
本次补丁未触碰 `src/`，产物哈希 `index-Bql9n6s4.js` 与改动前完全相同。）

| 口径 | 改前 | 改后 | 增量 |
| :--- | :--- | :--- | :--- |
| 快档（`not slow`） | 1887 | 1996 | +109 |
| 全量 | 1929 | 2038 | +109 |
| 测试文件数 | 94 | 95 | +1 |

（备注：改动后对 `drama_suspense.md` 开头措辞做了一次事实修正，
已针对该文件定向复跑 `test_patch_v444_style_profiles_and_action_montage.py` 与
本补丁专项，全绿，随后才做的上面这轮最终全量。）

前端两项为「零影响确认」：本补丁未改动 `src/` 下任何文件，
两条命令只是走一遍既有闸门。

---

## 十、兼容性与回滚

本补丁**不新增配置项**、不改变任何既有函数签名、不改变落盘契约
（`NarrationScript` / `Beat` 字段集不变），对既有 1929 条用例零影响。

| 回滚粒度 | 操作 | 影响 |
| :--- | :--- | :--- |
| 只停代码层 | 注释 `s4_scriptwriter.py` 两处 `sanitize_telegraphic_leads` / `_warn_telegraphic_fragments` 调用 | 提示词与传入层声明仍在，只是失去兜底与告警；专项测试第五~七组会红 |
| 只停传入层 | 回退 `s4_storyboard_scope.py` 两处声明 | 兜底与告警仍在；专项测试第三组会红 |
| 只停提示词 | 回退五份 `prompts/` 文件 | 兜底仍在；专项测试第一、二组会红 |
| 全量回退 | 三者一起回退 | 需同步删除 `test_patch_v466_colloquial_narration.py`，否则 import 失败 |

**已知边界**（明确不修，交给提示词层）：

1. `黄昏巷弄。` 这类碎片**不做确定性改写**——正确口语化写法取决于上下文，
   硬替换只会产出机械句式（见 2.2）；
2. 黑名单只收「无主语 + 数量式」的 6 条电报引导，`他只问一句:` 这类带主语的
   合法口语不收敛（整句锚定的必然取舍）；
3. 地点标签照抄的判定**只在调用方传入了真实 `location` 时生效**，
   分幕没有填地点时不猜、不报。
