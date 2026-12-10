# PATCH v4.68 —— 旁白禁「换个句式提前转述」（跨题材通用）

- 基线提交：`ed994cd`（`PATCH v4.67 单话「AI 发布文案」生成与导出`）
- 涉及范围：`backend/prompts/story_draft.md`、`backend/prompts/script_story_draft.md`、`backend/prompts/script_narrate.md`、`backend/src/stages/s4_parts/s4_memory_sync.py`、`backend/src/stages/s4_scriptwriter.py`、`backend/tests/test_patch_v468_no_spoiler_paraphrase.py`
- 验收命令：

      cd backend && /opt/homebrew/bin/ruff check src tests
      cd backend && .venv/bin/python -m pytest tests/test_patch_v468_no_spoiler_paraphrase.py
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

v4.65 把「引导句」的判定写死在一个载体上：**总结动词 + 冒号**。
模型很快学会了绕开它——实测分镜里出现下面两种写法，观众听到的台词仍然被提前讲了一遍：

| 模型改写 | 紧接的台词 | 观众听到的 |
| :--- | :--- | :--- |
| `角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。` | `“你可以……先离开这里吗……”` | 旁白用**句号陈述句**把诉求说完，台词再演一遍 |
| `角色A请求对方先离开，低声说：` | `“能先离开吗？”` | 剧透子句 + **逗号** + 中性开口词，冒号判据被绕过 |

关键在第二列：**冒号只是载体**。只要旁白把后面那句台词的意图、诉求、立场或结论
提前说破——无论用冒号、句号还是逗号接过来——观众都已经被剧透一遍，台词沦为复述。

v4.65 的提示词也一并失效：它列的是「道歉道 / 反驳他 / 拒绝道」这类成语式言说动词，
模型改用 `请求` / `催促` / `叮嘱` / `挽留` 这些**交际意图动词**，就不在黑名单里。

本补丁把规则从「句式」改成「语义」：**只要说破了台词语义，就是剧透**。

---

## 二、两层防线

| 防线 | 位置 | 性质 |
| :--- | :--- | :--- |
| **源头约束** | 三份全局 Prompt 补【禁止换个句式提前转述】 | 软约束，覆盖 4A 故事草稿与 4B 逐格解说 |
| **确定性兜底** | `sanitize_spoiler_dialogue_paraphrases()` | 硬拦截，高置信度，零误伤 |

### 2.1 与 v4.65 的分工

两条链路**并列存在、先后执行**，不互相替代：

| 链路 | 管什么 | 触发形态 |
| :--- | :--- | :--- |
| v4.65 `sanitize_spoiler_dialogue_leads` | 冒号收尾的**总结动词引导** | `角色A道歉道：` → `角色A说道：` |
| **v4.68** `sanitize_spoiler_dialogue_paraphrases` | 句尾的**转述从句** + 冒号前的**嵌套剧透** | `……请求对方先离开。` → 只留动作 |

v4.65 判的是「这条 Beat 的结尾是不是总结动词 + 冒号」；v4.68 判的是
「这条 Beat 的**句尾小句**里，有没有一段在转述下一句台词」。判据不同，所以并存。

v4.68 的**动词词表与 v4.65 共用一份**：新增词并入 `_SPOILER_LEAD_VERBS`，
v4.65 的冒号兜底自动吃到新词（`角色A催促道：` → `角色A说道：`），不存在两套词表漂移。

### 2.2 为什么改的是语义而不是加句式

如果继续按句式枚举（冒号一种、句号一种、逗号一种），模型总能找到第四种。
而「这段文字与下一句台词在讲同一件事」是可以机械判定的——
本补丁用**实词 n-gram 重合** + **总结动词后带从句**两个信号去判定语义转述，
句式从此不再是逃逸口。

### 2.3 为什么单列「同格画面」硬规则

实测还有一类特殊情形：旁白 Beat 与紧随其后的对话 Beat **共享同一格画面**
（`target_panel_ids` 有重叠）。同一格的气泡说了什么，旁白又用自己的话讲一遍，
观众会听到同一句话讲两遍——比句号/冒号句式更闷。这条写进了 `script_narrate.md`。

---

## 三、源头：三份全局提示词

### 3.1 `backend/prompts/story_draft.md`（Stage 4A 故事草稿）

新增【铁律一点九五：禁「换个句式提前转述」】：

- 核心原则：旁白只写「画面上看得见的动作、神态、声音状态或环境」，**绝不许**
  把紧接台词的意图 / 诉求 / 立场 / 结论提前写出来；冒号引导只是载体之一，
  换个句式同样违规。
- **三种句式一律禁止**：①冒号引导（`角色A道歉道：`）；②句号陈述句
  （`角色A……请求对方先离开。`）；③剧透前置 + 逗号接中性引导
  （`角色B冷笑一声嘲讽对方不自量力，开口说道：`）。
- 通用反例 / 正例（角色名一律占位）。
- 高频漏网动词清单（提示词内列 22 个代表词；代码词表另扩到 35 个同义变体，见 4.2）。
- **自检**：「把后面那句台词去掉，这句旁白还成立吗？如果这句旁白已经让观众知道
  台词的结论，就是剧透，必须删掉结论部分。」

### 3.2 `backend/prompts/script_story_draft.md`（故事反写）

在 v4.65 段落后追加子条，明确「**只要句子里把台词的意图 / 诉求 / 结论说破了，
无论用什么句式，同样违规**——不是只有冒号引导才算，句号陈述句、逗号接中性开口词
都算」，并给正反例与同一份高频漏网动词清单。

### 3.3 `backend/prompts/script_narrate.md`（Stage 4B 逐格解说）

新增【铁律二点八二：禁「换个句式提前转述」】+ **同格画面硬规则**：

> 当旁白 Beat 与紧随其后的对话 Beat 共享同一格画面（`target_panel_ids` 有重叠）时，
> 旁白**绝不允许**转述该格气泡里的台词语义，只准交代画面动作与眼神。

同时保留 v4.65 的既有契约（中性开口词 / `道歉道` 反例 / `反驳` 反例），未被覆盖删除。

### 3.4 为什么不改 `calibrate.md`

Stage 4B 的 AI 校正环节有铁律：**只调语气与断句，禁改 `narration_text` 的语义**。
在那里塞禁剧透规则，等于诱导模型在校正阶段重写旁白，破坏「字幕与读音双文本分离」
和「校正不改变叙述内容」两条既有约束。禁剧透只属于产出阶段，不属于校正阶段。

---

## 四、确定性兜底：`sanitize_spoiler_dialogue_paraphrases`

位置：`backend/src/stages/s4_parts/s4_memory_sync.py:1844`。

### 4.1 触发条件（三条全满足）

1. 本 Beat 的 `speaker_role` 属于旁白（`_NARRATOR_ROLES`：`narrator` / `旁白` / `解说`）；
2. **紧邻的下一条 Beat 是角色引号台词**（`_is_character_dialogue_beat`）；
3. 句尾小句命中高置信剧透尾巴（`_spoiler_tail_start` ≥ 0）。

第 2 条本身就是最强的语义信号：这条旁白**就是**在引导下一句台词。

### 4.2 词表：`_SPOILER_PARAPHRASE_EXTRA_VERBS`（`s4_memory_sync.py:1025`）

按语义分组，跨言情 / 悬疑 / 动作 / 校园 / 古风 / 玄幻通用，**不含任何单部作品
或特定角色的特判**：

| 分组 | 词 |
| :--- | :--- |
| 请求 / 吩咐 | 请求 / 要求 / 催促 / 叮嘱 / 嘱咐 / 拜托 / 挽留 |
| 劝告 / 指责 | 劝说 / 劝告 / 指责 / 责备 / 责怪 / 斥责 / 训斥 / 怒斥 |
| 提醒 / 求援 | 提醒 / 求救 / 求助 |
| 情感 / 告别 / 承诺 | 表白 / 告白 / 告别 / 道别 / 夸奖 / 称赞 / 发誓 / 起誓 / 保证 |
| 探询 / 态度 | 询问 / 打听 / 反问 / 抗议 / 提议 / 建议 / 嘲笑 / 感叹 |

在 `s4_memory_sync.py:1157` 并入主表：

```python
_SPOILER_LEAD_VERBS = _SPOILER_LEAD_VERBS + _SPOILER_PARAPHRASE_EXTRA_VERBS
```

**刻意不收**：`说` / `道` / `问` / `答` / `喊` / `叫` 这类中性开口词，
以及 `低声问` / `沉声答` 这类「怎么说的」语气描写。

### 4.3 高置信判定：`_spoiler_rest_is_high_confidence`（`:1608`）

只认两类，宁可漏也不误伤：

- **条件 B（结构性）**：总结动词后直接带代词宾语 + ≥2 字谓语 / 祈使从句
  （`请求对方先离开` / `警告他别靠近`）；或直接带 `说/道/称/表示/自己` + 从句
  （`道歉说自己不是故意的`）；代词后紧跟「的 + 名词」是无剧透的名词短语，放过。
- **条件 A（语义性）**：尾巴与下一条台词存在 **≥2 字实词 n-gram 重合**
  （`_content_ngrams`，`:1582`；`_shares_content_with_line`，`:1601`）。
  先剔除代词与虚词（`_SPOILER_PARAPHRASE_STOP_TOKENS`）再取 2~6 字 n-gram，
  避免「他 / 她 / 的 / 了」这类高频字造成假阳性。

### 4.4 零误伤护栏（全部经实测踩坑后加入）

| 护栏 | 位置 | 挡住的误伤 |
| :--- | :--- | :--- |
| 动词前一字为 `的/地/得` 视为名词用法 | `:1653` | `他拒绝了对方的提议。` |
| 小句级否定 / 未果词表 | `_SPOILER_PARAPHRASE_CLAUSE_NEGATIONS` | `话到嘴边没说出口` / `欲言又止` / `没人相信` |
| 动词前 4 字窗口否定 | `_SPOILER_PARAPHRASE_NEGATIONS` | `本想解释` / `不敢表白` / `不愿挽留` |
| 带 `了/过` 且无从句则放过 | `:1661` | `少年沉默了很久，终于承认了自己的失败。` |
| 后一条非旁白 / 非引号 / 不存在 | `:1890` | 末条 Beat、纯动作段 |
| 本 Beat 非旁白 | `:1892` | 角色自己的台词 |

### 4.5 裁剪与收口

- 句号 / 感叹号收尾：切掉最后一个陈述小句里的剧透尾巴，用
  `_close_spoiler_paraphrase_prefix`（`:1748`）收口。
- 冒号收尾：小句本身是中性引导时，往前回看最多 2 小句，删掉命中剧透的那一小句，
  再拼回中性开口词（`_is_neutral_lead_clause`，`:1674`）。

**介词短语必须一起吞**（`:1813-1818`）：`女孩红着脸向他表白` 的 `向他` 是动词状语，
只删动词会剩下 `女孩红着脸向他` 这种半截话。复用 v4.65 的
`_trim_preposition_object`（`:1233`）。

**中性开口词按前缀形态三态收口**（`_classify_lead_prefix`，`:1732`）：

| 前缀形态 | 收口 | 例 |
| :--- | :--- | :--- |
| `empty` / `dangling`（整句都在转述 / 悬在状语） | 补 `开口道：` | `她向对方请求先离开。` → `她开口道：` |
| `subject`（只有主语、无谓语） | 主语 + `开口道：` | `角色A请求对方先离开。` → `角色A开口道：` |
| 其余（有画面动作） | 保留动作 + 中性开口词 | `女孩红着脸向他表白，轻声说：` → `女孩红着脸，轻声说：` |

`subject` 的判据是 `_is_subject_only`（`:1725`）：长度 ≤5 且**不含**
`_SUBJECT_ONLY_PREDICATE_MARKERS`（`:1686`，着 / 了 / 过 / 把 / 被 / 让 / 给 / 在 /
说 / 看 / 想 / 要 / 会 / 能 / 来 / 去 / 走 / 站 / 坐 / 躺 / 低 / 抬 / 转 / 回 / 拿 /
放 / 抓 / 拉 / 推 / 开 / 关 / 笑 / 哭 / 叹）。**刻意不含「她 / 他」**——那只是主语。

> 判据必须看「整段前缀」是否只有主语。`队长按住伤口，回头` 末尾的 `回头` 也很短，
> 但它前面已有动作描写，补开口词会念成「回头开口道」。

### 4.6 不触碰的字段

只改 `narration_text`。**不动** `speaker_role` / `speaker_gender` /
`target_panel_ids` / `motion` / `pause_after_ms` / `tts_text`；Beat 数量与顺序不变；
入参不被就地改写（返回浅拷贝的新列表）。

`tts_text` 保持 `None` 交给下游 TTS 生成——本补丁绝不碰送音文本，
「字幕与读音双文本分离」铁律不受影响。

### 4.7 明确不处理的写法

- **整段神态 / 语气描写吃掉了剧透但没留下动作前缀**：收口成 `开口道：`，
  会丢掉一点画面感。这是取舍——宁可少一点画面感，也不留病句。
- **后一条不是引号台词的旁白**：不做任何裁剪（无法证明它在转述台词）。
- **角色自己的台词**：不属于旁白链路。

---

## 五、链路接入

`backend/src/stages/s4_scriptwriter.py` 两处对话链路各插入一次，位置在 v4.65 之后、
v4.66 之前：

```
split_mixed_quote_beats
  → deduplicate_adjacent_beats
  → apply_dialogue_turn_state_machine
  → apply_dialogue_speaker_inheritance
  → sanitize_spoiler_dialogue_leads        # v4.65 冒号总结动词
  → sanitize_spoiler_dialogue_paraphrases # ← v4.68 转述从句 / 嵌套剧透
  → sanitize_telegraphic_leads             # v4.66 电报引导口径
  → 重编号 → _order_beats_by_scene → validate_beat_alignment → validate_tts_text_no_pinyin
```

- 主流程：`s4_scriptwriter.py:2344`
- 补写分支：`s4_scriptwriter.py:2515`（「整幕重讲」走同一条链路）

门面重导出两处（`import ... as` 契约，`from stages.s4_scriptwriter import
sanitize_spoiler_dialogue_paraphrases` 继续可用）：`s4_scriptwriter.py:143`、`:299`。

`_FACADE_EXPORTS` 同步登记，活引用（非别名快照），`monkeypatch` 仍然生效。

---

## 六、测试（`backend/tests/test_patch_v468_no_spoiler_paraphrase.py`，100 条）

全部使用 `角色A` / `角色B` / `少年` / `女孩` / `队长` / `老者` / `长老` 这类泛化占位，
覆盖言情 / 悬疑 / 动作 / 校园 / 古风 / 玄幻六类题材，不绑定任何单部作品。

| 分组 | 覆盖 |
| :--- | :--- |
| 一、句号转述裁剪 | 8 条跨题材句式 + 用户复现原句精确收敛 |
| 二、优雅收口 | 悬在状语 → 中性开口词；整句转述 → `开口道：`；介词宾语整句 |
| 三、冒号前嵌套剧透 | 5 条嵌套子句删除 + 中性引导句原样保留 |
| 四、新词表 | 22 个代表新词逐个验证（词表实际 35 个）+ v4.65 冒号兜底吃新词（含不在词表的 `撒娇` 原样） |
| 五、零误伤 | 14 条纯叙事（否定 / 未果 / 名词用法 / 物理动作）+ v4.65 **5 条基线逐条复验** + 无后续 / 后续非台词 / 非旁白 / 空输入 |
| 六、字段契约 | 只改 `narration_text`、`tts_text` 为 `None`、入参不被就地改写、行数顺序稳定 |
| 七、链路协同 | v4.65 → v4.68 串联、**幂等**、不二次改动 v4.65 / v4.66 的输出 |
| 八、接线与门面 | 主流程与补写分支的调用顺序断言（leads < paraphrases < telegraphic）、门面活引用 |
| 九、提示词契约 | 三份 Prompt 都有句号句式禁令 / 泛化占位 / 新词清单 / 无单部作品专有名 / v4.65 契约未删；`calibrate.md` 仍未被改动 |

---

## 七、验收（真实输出）

```
cd backend && /opt/homebrew/bin/ruff check src tests
→ All checks passed!

cd backend && .venv/bin/python -m pytest tests/test_patch_v468_no_spoiler_paraphrase.py
→ 100 passed

cd backend && .venv/bin/python -m pytest \
    tests/test_patch_v468_no_spoiler_paraphrase.py \
    tests/test_patch_v465_no_spoiler_lead.py \
    tests/test_patch_v466_colloquial_narration.py
→ 347 passed in 0.20s
```

专项清洗的真实输出（直接调用 `_strip_spoiler_paraphrase`）：

| 输入旁白 | 后续台词 | 输出 |
| :--- | :--- | :--- |
| `角色A已经窜到墙边抱着脑袋，背对着所有人请求对方先离开。` | `“你可以……先离开这里吗……”` | `角色A已经窜到墙边抱着脑袋，背对着所有人。` |
| `角色A请求对方先离开，低声说：` | `“能先离开吗？”` | `角色A低声说：` |
| `角色B冷笑一声嘲讽对方不自量力，开口说道：` | `“就凭你也配？”` | `角色B冷笑一声，开口说道：` |
| `女孩红着脸向他表白，轻声说：` | `“我喜欢你。”` | `女孩红着脸，轻声说：` |
| `长老拍了拍他的肩，叮嘱他路上小心，缓缓说道：` | `“路上小心。”` | `长老拍了拍他的肩，缓缓说道：` |
| `她向对方请求先离开。` | `“先离开吧。”` | `她开口道：` |
| `他拒绝了对方的提议。` | `“我知道了。”` | **原样**（名词用法） |
| `少年沉默了很久，终于承认了自己的失败。` | `“我知道了。”` | **原样**（完成态叙事） |
| `他本想解释，却话到嘴边没说出口。` | `“你听我说。”` | **原样**（未果） |
| `她向他道了歉。` | `“对不起。”` | **原样**（v4.65 基线） |

---

## 八、实测记录

### 8.1 补丁专项

```
$ cd backend && .venv/bin/python -m pytest tests/test_patch_v468_no_spoiler_paraphrase.py
100 passed
```

### 8.2 相关既有套件（v4.65 / v4.66 专项）

```
$ cd backend && .venv/bin/python -m pytest \
    tests/test_patch_v468_no_spoiler_paraphrase.py \
    tests/test_patch_v465_no_spoiler_lead.py \
    tests/test_patch_v466_colloquial_narration.py
347 passed in 0.20s
```

### 8.3 全量快档（`slow` 42 条除外）

```
$ cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
2117 passed in 16.16s
```

基线 2017 → 2117 条，净增 100 条，与新增文件 100 条逐一对应。
本补丁**只新增一个测试文件、未改动任何既有用例**，新文件无 `slow` 标记。

### 8.4 全量并发（含 `slow` 42 条）

```
$ cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
2159 passed in 32.82s
```

基线 2059 → 2159 条，净增 100，与 8.3 增量一致，`slow` 档仍为 42 条不变。

### 8.5 前端

```
$ npx tsc --noEmit
（无输出，退出码 0）

$ npm run build
✓ built in 222ms
dist/assets/index-C04oodd_.js   683.99 kB │ gzip: 187.31 kB
```

本补丁未改动 `src/` 下任何文件，前端两项为「零影响确认」。

---

## 九、兼容性与回滚

不新增配置项、不改变既有函数签名、不改变落盘契约（`NarrationScript` 字段集不变）。
唯一的行为变化是：**v4.65 漏放的转述型旁白，现在会被裁剪/收口**。

| 回滚粒度 | 操作 | 影响 |
| :--- | :--- | :--- |
| 只停兜底 | 注释 `s4_scriptwriter.py:2344` / `:2515` 两行调用 | 提示词规则仍在，仅失去确定性拦截；专项「一 / 二 / 三 / 六 / 七 / 八」组会红 |
| 只停提示词 | 回退三份 `prompts/*.md` | 兜底仍在；第九组 Prompt 契约测试会红 |
| 只回退词表 | 从 `:1157` 那行去掉 `+ _SPOILER_PARAPHRASE_EXTRA_VERBS` | 句号/冒号两条链路同时失去新词；第四组会红，且 v4.65 冒号兜底一并退化 |
| 全量回退 | 代码 + 提示词一起回退，并删除 `test_patch_v468_no_spoiler_paraphrase.py` | 少这个文件会 import 失败 |

与 v4.65 / v4.66 的关系：**三条链路互不替代、先后执行**。
回滚 v4.65 或 v4.66 不会让 v4.68 失效，反之亦然。
