# PATCH v4.65 —— 旁白引导句禁剧透（跨题材通用）

- 基线提交：`139aaed`（`PATCH v4.64 收口`）
- 涉及范围：`backend/prompts/story_draft.md`、`backend/prompts/script_story_draft.md`、`backend/prompts/script_narrate.md`、`backend/src/stages/s4_parts/s4_memory_sync.py`、`backend/src/stages/s4_scriptwriter.py`、`backend/tests/test_patch_v465_no_spoiler_lead.py`
- 验收命令：

      cd backend && /opt/homebrew/bin/ruff check src tests
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

Stage 4 产出的解说稿里，反复出现「引导句先把台词的意思说完，再让角色念台词」的写法：

| 模型写出 | 观众听到的 |
| :--- | :--- |
| `角色A道歉道：` `“对不起！”` | 旁白先说「他道歉了」，角色再说「对不起」——台词变成复述，悬念归零 |
| `角色B反驳他：` `“你说的不对！”` | 旁白直接判定了立场，角色再复述一遍立场 |
| `角色A向对方解释了事情的来龙去脉：` `“三年前……”` | 旁白把整段内情概括完，正片台词成了补注 |

这不是措辞风格问题，而是**叙事失效**：解说视频的张力来自「让角色自己演、观众自己判断」，
引导句一旦提前下结论，等于剧透紧随其后的那句话。

在 v4.65 之前，Stage 4 的全局提示词只有「严禁跨章剧透倒灌」（防的是**未来剧情**提前泄露），
完全没有覆盖「**同一句台词**被引导句提前总结」这一层。提示词缺位 → 模型自由发挥 →
下游没有任何确定性拦截。

---

## 二、两条防线与设计取舍

| 防线 | 位置 | 性质 |
| :--- | :--- | :--- |
| **源头约束** | 三份全局 Prompt 新增【旁白引导禁剧透原则】 | 软约束，覆盖 4A 故事草稿与 4B 逐格解说 |
| **确定性兜底** | `sanitize_spoiler_dialogue_leads()` | 硬拦截，高置信度，零误伤 |

### 2.1 为什么必须有代码层，而不是只改提示词

提示词只是概率性约束：模型在长上下文、多角色对白密集的段落里仍会回退到「总结式引导」。
而这类句式有一个非常好的性质——**它们是有限闭集**（「道歉道 / 反驳他 / 拒绝道」这类
成语式言说动词 + 冒号），可以用确定性规则高置信度识别。既然能确定性修正，就不该只靠提示词祈祷。

### 2.2 为什么清洗必须放在「说话人继承之后、顺位校验之前」

这是本补丁最关键的时序约束：

- **必须在拆分之后**：函数要看到拆分好的相邻 Beat，才能判断「紧跟其后的下一条是不是角色台词」。
  在 `split_mixed_quote_beats` 之前，引导句与台词还粘在同一条 Beat 里，无从判断。
- **必须在说话人继承之后**：`apply_dialogue_turn_state_machine` / `apply_dialogue_speaker_inheritance`
  依赖引导句的**言说动词**来推断说话人（「道振平静说道：」→ 道振）。
  如果先清洗成「道振说道：」，虽然结果一样，但清洗会改变引导句语义特征，
  等于让说话人推断依赖一个被改写的文本——风险不可控。清洗放在它之后，链路各司其职。
- **必须在顺位校验之前**：`validate_beat_alignment` 应当校验最终落盘文本，
  而不是一个随后又被改写的中间态。

### 2.3 为什么严格限定触发条件

这个函数改的是**字幕文本**（`narration_text`），误伤代价远高于漏放：

> 一条被错误改写的正常旁白，观众看到的是病句；一条没被清洗的剧透引导，只是少了一点悬念。

因此触发条件设成四条**全部满足**才动手，且第四条（后面紧跟角色台词）本身就是最强的语义信号：
这条旁白**就是**在引导下一句台词。

---

## 三、源头：三份全局提示词

### 3.1 `backend/prompts/story_draft.md`（Stage 4A 故事草稿）

在【铁律一点八：对白一律中文双引号】之后新增 **【铁律一点九：旁白引导禁剧透（Patch v4.65）】**：

- 引导句只允许写「**谁 + 此刻画面可见的动作 / 眼神 / 神态 / 语气状态 + 中性开口词**」；
- 严禁提前概括、总结、剧透紧随其后那句台词的意图、立场或结论；
- 按语义分类列出跨题材通用的禁止写法（情绪总结 / 立场总结 / 判断总结 / 施加总结 / 长尾句式）；
- 给出三种推荐写法：极简中性引导（快节奏）、动作神态 + 中性开口词（有画面感）、
  省略冗余引导（连续交锋对话）；
- 明确「**引导句只写表演，不写内容**」，并点明 `平静说道 / 低声说 / 冷笑一声 / 咬牙开口`
  这类神态语气描写不算剧透、照常可写。

这份提示词是 4A 的主干，产出直接作为 4B 逐格解说的输入，源头写对，下游压力最小。

### 3.2 `backend/prompts/script_story_draft.md`（故事反写）

在 `## 反写要求` 第 3 条 `story_prose` 之下追加对白引导要求：

> `story_prose` 里角色开口前的引导句，只写「谁 + 画面可见的动作 / 神态 / 语气 + 中性开口词」，
> 不许提前总结这句台词的意思。

并直接点名 `角色A道歉道：“……”` / `角色B反驳他：“……”` /
`角色A向对方解释了事情的来龙去脉：“……”` 三种具体禁止写法。

### 3.3 `backend/prompts/script_narrate.md`（Stage 4B 逐格解说）

在 **【铁律二点八：中文双引号 + 旁白与台词分家】** 内新增「旁白引导禁剧透」条目，
紧接在「旁白引导与角色原话要拆成两条 Beat」之后，给出禁止词表与允许示例，
并把收尾改成「系统会做确定性拆分兜底，**也会在拆分后清掉这类剧透引导**」——
与代码层行为对齐。

### 3.4 专有角色名的泛化（同批修正）

`script_narrate.md` 原有 4 处示例引用了某一部具体作品的角色名（`道振` / `恩彗`）：

| 行 | 原文 | 改后 |
| :--- | :--- | :--- |
| 89 | **优先填具体人物姓名**（如 `"恩彗"`、`"道振"`、`"继母"`） | （如 `"角色A"`、`"角色B"`、`"继母"`；示例为泛化占位，实际填本作登记的角色名） |
| 94 | 带「恩彗心想：……」 | 带「角色A心想：……」 |
| 100 | 第一条只写旁白引导（`"道振平静说道："`） | （`"角色A平静说道："`） |
| 108 | 引号引导词（如 `“道振平静说道：”`） | （如 `“角色A平静说道：”`） |

依据是 v4.56 已经确立的同一口径：**全局提示词不得绑定单部作品**（该补丁的
`test_story_prompts_debiased_and_rule_locked` 就在对 `story_draft.md` 做同样的禁用名断言）。
本补丁把这条约束扩展到本补丁触及的三份文件，并纳入下方契约测试。

> **未改动**：`backend/prompts/calibrate.md`。Stage 4B 校准层铁律 1 严禁改写 `narration_text`
> （字幕只读边界），本补丁的问题全部在 Stage 4 源头与 S4 清洗阶段解决，校准层保持只读。
> 测试 `test_calibrate_prompt_untouched_by_this_patch` 显式钉住这一点。

---

## 四、确定性兜底：`sanitize_spoiler_dialogue_leads`

实现位于 `backend/src/stages/s4_parts/s4_memory_sync.py`，与既有对话拆分链路同处一模块
（它要用到 `_NARRATOR_ROLES`、`_beat_field`、`_QUOTED_SPEECH_RE` 等同一套私有工具）。

### 4.1 触发条件（四条全满足）

| # | 条件 | 代码依据 |
| :--- | :--- | :--- |
| 1 | `speaker_role` 属于旁白 | `role in _NARRATOR_ROLES`（`narrator` / `旁白` / `解说`） |
| 2 | `narration_text` 以中文或半角冒号收尾 | `narration.rstrip().endswith(("：", ":"))` |
| 3 | 句尾命中总结型言说动词 | `_SPOILER_LEAD_RE.match(...)` |
| 4 | 紧随其后的下一条是角色台词 | `_is_character_dialogue_beat(beats[index + 1])` |

第 4 条要求「非旁白角色 **且** 正文含中文双引号」，两条都满足才算角色台词——
宁可漏清洗，也不误伤。

### 4.2 黑名单：`_SPOILER_LEAD_VERBS`（约 90 个词根，跨题材通用）

| 语义类别 | 词根 |
| :--- | :--- |
| 情绪 / 态度总结 | 道歉、认错、道谢、致谢、赔礼、赔罪、安慰、劝慰、安抚、宽慰、求饶、恳求、哀求、央求、祈求、乞求、抱怨、埋怨、吐槽 |
| 立场 / 结论总结 | 反驳、回怼、拒绝、婉拒、回绝、推辞、谢绝、答应、应允、同意、允诺、许诺、承诺、承认、坦白、招认、供认、辩解、申辩、解释、说明、澄清、交代 |
| 施加 / 判断总结 | 劝阻、威胁、恐吓、警告、警示、告诫、质问、追问、审问、盘问、逼问、命令、下令、吩咐、指示、嘲讽、讽刺、讥讽、挖苦、奚落、揭穿、揭露、戳穿、拆穿、挑衅、挑拨、试探、激将 |
| 信息传递 / 总结陈词 | 汇报、禀报、禀告、上报、通报、总结、宣布、宣告、宣称 |

**刻意不收**（写的是「怎么说的」而非「说了什么」，一律原样保留）：
`说 / 道 / 开口 / 问 / 答 / 喊 / 骂 / 笑 / 叹` 这类中性开口词，
以及 `平静说道 / 低声说 / 冷笑一声 / 咬牙开口` 这类神态语气描写。

### 4.3 正则结构

```
^(?P<body>.*?)(?P<verb>道歉|认错|…)(?P<pron2>他们|他|她|…)?了?(?P<speech>说道|道|说|…)?[：:]$
```

各组按长度降序排列（`他们` 优先于 `他`），保证最长匹配；`pron2`（动词后宾语）
与 `speech`（言说后缀）都是可选的，所以 `男子反驳他：` 这种不带后缀的写法也能命中。

### 4.4 介词对象短语：为什么不能交给正则

这是本补丁**最容易写错**的地方。若只删总结动词：

| 原文 | 只删动词（错误） | 正确 |
| :--- | :--- | :--- |
| `少年低头向她认错道：` | `少年低头向她道：` ← 残缺 | `少年低头说道：` |
| `他转身对众人解释道：` | `他转身对众人道：` ← 残缺 | `他转身说道：` |

「向她」「对众人」是依附于总结动词的介词对象短语，必须与动词一起吞掉。
但它**不能放进正则**，因为「介词」这两个字本身可能是名词的一部分：

- `对手挑衅道：` → 这里的「对」是「对手」的组成部分，不是介词；
- `同事解释道：` → 同理。

因此拆成两步：正则只负责「总结动词 + 宾语 + 后缀 + 冒号」，介词短语由
`_trim_preposition_object(body)` 二次判定，分两种情况：

| 情况 | 判定 | 处理 |
| :--- | :--- | :--- |
| 宾语是**代词**（`向她` / `对众人` / `朝对方`） | 代词不可能出现在名词内部，无歧义 | 无条件整段吞掉 → `少年低头说道：` |
| 宾语是**称谓名词**（`向母亲` / `对掌柜`） | 有歧义，需前置条件 | 仅当介词之前已是一句完整描写并以标点收尾时才吞；否则保留，收敛成 `女孩向母亲说道：`（合法中文，不是病句） |

### 4.5 无主语兜底

整句只有「介词 + 对象 + 总结动词」（`对众人解释道：`）时，吞掉介词短语后没有主语，
直接补「说道」会得到「说道：」这种半截话。此时退到能独立成句的
`_SPOILER_LEAD_BARE_TAIL = "开口道"`，输出 `开口道：`。

### 4.6 不触碰的字段

只写 `narration_text`。`speaker_role` / `speaker_gender` / `pause_after_ms` / `tts_text` /
`beat_id` / `target_panel_ids` 一律原样带过；返回新列表（Beat 为浅拷贝），入参不被就地改写。
Patch v4.50 规定 Stage 4 保持 `tts_text=None`，本函数不派生送音文本。

### 4.7 明确不处理的写法

`角色A向对方解释了事情的来龙去脉：“……”` 这类长尾句式：宾语是自由描写，
正则无法在不误伤的前提下覆盖（"解释了…的来龙去脉" 中间可以是任意短语）。
按设计交给提示词层禁止，代码层不硬凑。测试
`test_long_tail_sentence_left_to_prompt_layer` 显式钉住这个边界。

---

## 五、链路接入

`backend/src/stages/s4_scriptwriter.py` 两处对话链路各插入一次：

```
split_mixed_quote_beats            # 拆「旁白 + 引号台词」
  → deduplicate_adjacent_beats      # 相邻重复对白去重
  → apply_dialogue_turn_state_machine   # 话轮状态机（心理独白锁定）
  → apply_dialogue_speaker_inheritance  # 连续对白说话人继承
  → sanitize_spoiler_dialogue_leads     # ← Patch v4.65 剧透引导清洗
  → 重编号 → _order_beats_by_scene → validate_beat_alignment → validate_tts_text_no_pinyin
```

- 主流程：`s4_scriptwriter.py:2278`
- 补写分支：`s4_scriptwriter.py:2441`（「整幕重讲」走同一条链路，不能只修主路径）

门面重导出两处（`import ... as` 契约，`from stages.s4_scriptwriter import sanitize_spoiler_dialogue_leads`
继续可用）：`s4_scriptwriter.py:142`、`:295`。

`s4_memory_sync.py` 无 `__all__`，靠门面重导出即可满足测试与外部调用方。

---

## 六、测试（`backend/tests/test_patch_v465_no_spoiler_lead.py`，138 条）

全部使用**多题材、多角色名**样本（都市 / 古风 / 玄幻 / 悬疑 / 校园 / 喜剧），不绑定任何单部作品。

| 分组 | 覆盖 |
| :--- | :--- |
| 一、纯总结引导清洗 | 30 条具体句式 + 44 个黑名单词根逐个验证（防「词表写了但正则漏了」）+ 不带后缀 + 半角冒号 |
| 二、动作神态前缀保留 | 6 条前缀用例 + 不叠加「说道说道」 |
| 三、介词语法安全 | 5 条介词短语用例 + 病句守门（不得出现 `低头向她` / `转身对众人` / `朝对方`）+ 无主语兜底 |
| 四、零误伤保护 | 12 条神态语气引导 + 5 条不带冒号纯叙事（含「她向他道了歉。」）+ 后续非台词 + 最后一条 + 非旁白 + 无引号 + 长尾句式 + 空输入 |
| 五、字段契约 | 只改 `narration_text`、`tts_text` 保持 `None`、入参不被就地改写、行数顺序稳定 |
| 六、与既有链路串联 | 拆分→去重→状态机→继承→清洗 全程后，`speaker_role` / `speaker_gender` / `pause_after_ms` 无损；字幕结构（引号）完整 |
| 七、门面导出 | `s4_scriptwriter.sanitize_spoiler_dialogue_leads is ...`（活引用，非别名快照） |
| 八、提示词契约 | 三份 Prompt 都含规则与禁止词示例、都不含单部作品专有名、`calibrate.md` 未被改动 |
| 九、正则边界 | `答应` / `总结` / 宾语代词 / `了+宾语`、清洗幂等、helper 直通 |

---

## 七、验收（真实输出）

```
cd backend && /opt/homebrew/bin/ruff check src tests
→ All checks passed!

cd backend && .venv/bin/python -m pytest tests/test_patch_v465_no_spoiler_lead.py
→ 138 passed in 0.15s
```

补丁专项之外的**相关性回归**：

```
tests/test_patch_v32_quotes_and_split.py
tests/test_patch_v450_filter_and_clean_s4_tts.py
tests/test_patch_v456_memory_integrity_and_audit.py
tests/test_patch_v413_v414.py
→ 125 passed in 1.41s
```

## 八、实测记录

### 8.1 补丁专项

```
$ cd backend && .venv/bin/python -m pytest tests/test_patch_v465_no_spoiler_lead.py
138 passed in 0.15s
```

### 8.2 相关性既有套件（对话拆分 / 说话人继承 / Prompt 契约）

```
$ cd backend && .venv/bin/python -m pytest \
    tests/test_patch_v32_quotes_and_split.py \
    tests/test_patch_v450_filter_and_clean_s4_tts.py \
    tests/test_patch_v456_memory_integrity_and_audit.py \
    tests/test_patch_v413_v414.py
125 passed in 1.41s
```

### 8.3 全量快档（`slow` 42 条除外）

```
$ cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
1887 passed in 22.71s
```

**快档 1749 → 1887 条，净增 138 条**，与新增文件的 138 条用例逐一对应：
本补丁**只新增一个测试文件、未改动任何既有用例**，且新文件无一条带 `slow` 标记，
因此增量完全落在快档里。全量口径同期由 1791 变为 1791 + 138 = 1929 条（见 8.4）。

### 8.4 全量并发（含 `slow` 42 条）

```
$ cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
1929 passed in 67.25s (0:01:07)
```

1791 → 1929 条，净增 138，与 8.3 的增量一致，说明全量与快档的差异仍只有那 42 条 `slow`，
本补丁未把任何用例挤出或拉入 `slow` 档。

### 8.5 前端

```
$ npx tsc --noEmit
（无输出，退出码 0）

$ npm run build
vite v8.3.8 building for production...
✓ 1690 modules transformed.
dist/assets/index-Bql9n6s4.js   673.41 kB │ gzip: 184.46 kB
(!) Some chunks are larger than 500 kB after minification.
✓ built in 1.01s
```

本补丁未改动 `src/` 下任何文件，前端两项为「零影响确认」。

---

## 九、兼容性与回滚

本补丁**不新增配置项**、不改变任何既有函数签名、不改变落盘契约（`NarrationScript` 字段集不变），
对既有 1791 条用例零影响。回滚粒度：

| 回滚粒度 | 操作 | 影响 |
| :--- | :--- | :--- |
| 只停兜底 | 注释 `s4_scriptwriter.py:2278` / `:2441` 两行调用 | 提示词规则仍在，仅失去确定性拦截；138 条专项里「一 / 二 / 三 / 四 / 五 / 九」组会红 |
| 只停提示词 | 回退三份 `prompts/*.md` | 兜底仍在；第八组 Prompt 契约测试会红 |
| 全量回退 | 三者一起回退 | 需同步删除 `test_patch_v465_no_spoiler_lead.py`，否则 import 失败 |

**已知边界**（明确不修，交给提示词层）：

1. 长尾句式 `角色A向对方解释了事情的来龙去脉：“……”`——宾语自由描写，正则覆盖会误伤；
2. `他解释了她半天道：`——总结动词与言说后缀之间夹了时长副词，超出高置信度范围；
3. 称谓名词做介词宾语且前置无标点（`女孩向母亲道歉道：`）——收敛成
   `女孩向母亲说道：`，语法通顺但不是最简洁的形态。这是**为了不误吞「对手」「同事」
   这类名词**而做的取舍，不是缺陷。
