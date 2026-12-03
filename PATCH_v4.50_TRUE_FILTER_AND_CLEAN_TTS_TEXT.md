# PATCH v4.50 —— 审核台筛选真过滤 + Stage 4 送音文本清空

- 基线提交：`cc46c68`（PATCH v4.49：校正筛选高亮 + 外貌提取 + 试听 + 校正并发）
- 变更规模：11 个文件改动 +709/−115；新增 `backend/tests/test_patch_v450_filter_and_clean_s4_tts.py`（373 行），同步改 3 个既有测试文件，prompt 3 个
- 验收命令：`cd backend && pytest -n auto --dist loadfile`、`cd backend && ruff check src tests`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

v4.49 把审核台闭环做通了「改 → 看得到 → 听得到」。这一版处理的是闭环**上游**的两个遗留问题，外加一个前端静默失效。

| # | 痛点 | 表现 | 根因 |
| :-- | :--- | :--- | :--- |
| ① | Stage 4 抢了 Stage 4B 的活 | 剧本落盘时 `tts_text` 已被填好，4B 校正再改一遍，两处逻辑互相覆盖；模型偶尔把拼音、`<#x#>`、`[sfx:key]` 直接写进送音文本 | Stage 4 prompt 与代码都在"预填"送音文本，职责边界错位 |
| ② | 跳过 4B 直跑 S5，引号被念出来 | 剧本里写着 `“别怕，有我在。”`，TTS 合成出来是带停顿的引号句读 | 送音阶段没有剥对白外层引号的兜底 |
| ③ | 审核台点「字数异常」，表格一动不动 | 计数从 300 变 18，但表格还是 300 行 | 筛选命中集合 `matched` 只喂给了计数，没有接进渲染链路 |

① 的本质是**职责错配**：送音文本是"给模型的提示"，不是"给合成器的输入"。Stage 4 只管写干净的字幕原文；送音文本的唯一合法写入方是 Stage 4B「AI 一键校正」与审核台人工编辑。② 是 ① 的连带损失——以前靠 Stage 4 预填时顺手把引号处理掉，一旦 Stage 4 不填，就必须在发送侧补兜底。③ 是典型的**静默失效**：界面给了反馈（计数变了），但主内容没变，用户会以为功能坏了。

## 二、铁律

1. **Stage 4 出口的 `tts_text` 必须无条件为 `None`。** 不信模型、不信 prompt，在 `write_episode_script` 返回前做一次全量收口：`for beat in script.beats: beat.tts_text = None`。任何中间路径（蒙太奇合并、对白拆分）都不得写入送音文本。
2. **字幕与送音双文本永久分离。** 送音阶段对 `tts_text` 的一切变换（剥引号、撤拼音、注入 `<#x#>`）都**只读** `narration_text`，绝不回写。
3. **对白外层引号的剥除只发生在送音侧。** `narration_text` 里的 `“”` `「」` `""` 一律原样保留——字幕要显示引号，合成器不该念引号。
4. **校正只允许改送音正文，不允许改旁白正文。** 唯一例外是脱敏字同音词替换（`混X` → `混蛋`），且该替换只改一个字、长度必须相同、`narration_text` 一个字都不动。
5. **筛选命中集合必须真正参与表格渲染。** 前端不允许出现"只有计数走了筛选、行渲染没走筛选"的中间态；过滤后无命中必须给出可一键恢复的空态。

## 三、实现细节

### 3.1 Part 1 —— Stage 4 全面清空 `tts_text`（`s4_scriptwriter.py`）

改造点分散在三个函数，方向一致：**把"写"改成"不写"**。

**`compress_scene_montage()`：** 两处 `merged.tts_text = ...` 赋值（确定性兜底一处、LLM 改写后一处）全部改为 `= None`。同时删除死代码 `_derive_tts_text(inner, original_tts)` —— 它唯一的作用就是给这里造送音文本，现在没有调用方了。

**`split_mixed_quote_beats()`：** 三处 `tts_text` 写入（纯引号对白、引导句 narrator、对白子句）全部改为 `None`，并删掉随之无用的 `original_tts_text` 变量。拆分后的对白子句只保留干净的 `narration_text`。

**`write_episode_script()` 出口强收口（铁律 1 的落点）：**

```python
for beat in script.beats:
    beat.tts_text = None
```

即使模型违反 prompt 硬写了送音文本、即使某条支路漏改，落盘的剧本也 100% 干净。这一层是**防御性兜底而非主逻辑**，主逻辑在 prompt 层。

### 3.2 Part 2 —— 送音阶段兜底剥引号（`s5_tts.py`）

```python
_SPOKEN_QUOTE_TRANS = str.maketrans("", "", "“”「」\"")
```

`build_spoken_text()` 返回前追加：

```python
spoken = spoken.translate(_SPOKEN_QUOTE_TRANS).strip() or spoken
```

四个点值得注意：

- 覆盖四种引号形态：直角引号 `“”`、日式 `「」`、直引号 `"`、以及半角 `"`（`str.maketrans` 第三参数字符串里两种都列了）；
- 只在**送音字符串**上做，`narration_text` 全程只读（铁律 2、3）；
- 末尾 `.strip()` 清掉剥引号后残留的首尾空白；
- `or spoken` 是防呆：万一整句就是一对引号，剥完变空串，退回原串而不是送一个空句给合成器。

对 `[sfx:door_open]` 这类行内标签必须原样保留（见测试 4），说明剥引号是**精确字符集**而非"剥括号内容"。

### 3.3 Part 3 —— prompt 层同步改口径（3 个文件）

代码收口之后，prompt 若不改，模型仍会白写一通 `tts_text`（浪费 token，也让 4B 看到脏输入）。

**`backend/prompts/script_narrate.md`：**

- JSON 结构示例里 `"tts_text": null`；
- 【铁律三】整段重写为「Stage 4 一律不写 `tts_text`」——送音文本（语气词标签、`<#x#>`、`[sfx:key]`、脱敏字改写）交给 Stage 4B 或审核台人工；
- 明确 `narration_text` 必须干净：无英文括号标签、无 `[sfx:...]`、无拼音；脱敏字 `混X` / `靠X` **原样保留**（真值由 4B 补）；
- 补一句「送音阶段会自动剥掉对白外层引号」，避免模型自行去引号导致字幕丢标点；
- 铁律二点九 / 三之一 / 三之一之二 / 三之一之三 统一改为「本阶段不写标签，写 `sfx_suggestions`」，并给出「全话 4~8 处」的量级建议。

**`backend/prompts/styles/action_combat.md`：** 动作音效改为在 `sfx_suggestions` 里给建议（`whoosh` / `punch` / `sword_clash` / `boom_hit`），并明写「**Stage 4 一律不填 `tts_text`**」。

**`backend/prompts/calibrate.md`：** 新增脱敏字铁律（`混X` / `靠X` → 「混蛋」「靠北」，只换那一个字，`narration_text` 不动）；旁白段加「唯一例外是脱敏字同音词替换（见铁律 7）」；新增第 7 条「脱敏字同音词替换是唯一允许改写送音正文的场景」。

### 3.4 Part 4 —— 校正侧的脱敏字放行（`s4b_calibrator.py`）

铁律 4 在代码里的落点。原来 `_apply_tts_text_proposal` 对 `orig_core != prop_core` 一律拒绝（防模型借校正之名改写正文），现在开一道**极窄**的口子：

- `_MASKED_PLACEHOLDER_CHARS = ("X", "x")`；`_is_cjk_char(char)` 判 `\u4e00`~`\u9fff`；
- `_only_masked_placeholders_differ(original, proposal) -> bool`：长度必须相同；逐字比较，唯一允许的差异是 `X/x → 汉字`，且该位置**前一个字符必须是汉字**；必须至少改了一处。三条同时满足才放行。
- `_apply_narrator_masked_replacement(original, proposal) -> str | None`：仅接受 str，且不得新增标签（`prop_tags` 非空即拒）；只走占位符替换。
- `_apply_tts_text_proposal` 的拒绝分支改为：先判 `_only_masked_placeholders_differ`，不通过才拒绝。
- `apply_calibration_decisions` 的旁白分支新增：`if "tts_text" in raw_fields:` 时以 `cleaned or narration_text` 为基准调 `_apply_narrator_masked_replacement`，通过则写回并 `report.field_counts["tts_text"] += 1`。

这套校验的严格程度值得单独说：长度相同 + 只能 X→汉字 + 前字必须汉字 + 不得带标签，四条叠起来，模型能动的空间就是"把那个 X 换成它猜的那个字"，改不了任何一个别的字符。这是"放行"与"防改写"之间的最小可行切口。

### 3.5 Part 5 —— 审核台筛选真过滤（`EpisodeStudioView.tsx`）

痛点是 ③：`scriptFilterState.matched` 已经算出来了，但表格渲染走的是另一条数据。修法是**把筛选逻辑抽成纯函数，然后让渲染层复用同一份**。

**抽出共用纯函数：**

- `isBeatMatchingFilter(beat, key)`：`all` 恒真 / `length` = `charLen < 8 || charLen > 30` / `multi_panel` = `target_panel_ids.length > 1` / `custom_tts` = 有 `tts_text` 或 `matchedRules` / `voice_tuned` / `ai_calibrated`；
- `isBeatMatchingQuery(beat, query)`：命中 `beat_id` / `narration_text` / `speaker_role` / `target_panel_ids` 拼串的小写包含。

**新增派生状态：**

- `isFilteringBeats = scriptFilter !== 'all' || query`；
- `visibleSceneGroups`：过滤态下每幕只留 `scriptFilterState.matched.has(beat.beat_id)` 的行，并把空幕 `.filter(group => group.beats.length > 0)` 剔掉。

**渲染改用 `visibleSceneGroups`** —— 这一行是 ③ 的真正修复。原来计数用它、渲染不用它，现在是同一个数据源。
**交互补齐：**

- `handleSelectScriptFilter(key)` 切档时自动展开命中幕；
- 空态卡片「当前筛选「X」…暂无匹配的分镜头」+「显示全部分镜」按钮（同时重置 `filter` 与 `query`）；
- 幕头在过滤态显示 `命中 N 句` 而非 `N 句`，让"这幕被过滤掉了多少"一眼可见；
- `handleExpandAll` 改用 `visibleSceneGroups`，避免展开全部分组把过滤掉的行也展开。

### 3.6 送音链路全景（改完之后）

一条 beat 从剧本到合成器，文本变换只发生在两侧，中间不交叉：

```
Stage 4 产出              Stage 4B（可选）             Stage 5 合成
──────────────            ─────────────────           ─────────────
narration_text  ──┬──→   只读，禁止改写     ──→       字幕 / 时间轴
（带引号、带混X）  │
                  └──→   写 tts_text         ──┐
                          （脱敏字替换）        │
tts_text = None ───────────────────────────────┴──→  build_spoken_text()
  (强制为 None)                                        ├ 有 tts_text 用它
                                                       ├ 否则用 narration_text
                                                       └ 统一剥 “”「」""
                                                          ↓
                                                       TTS 合成
```

关键点：**Stage 4 不产出送音文本 → 送音侧必须有兜底路径**。`build_spoken_text` 的既有分支是「`tts_text` 非空、且不是字幕原句的子串、且剥标签后字数 `>= len(narration_body) * TTS_FRAGMENT_RATIO` 时才用它，否则回退字幕原句」，所以绝大多数句子现在走"回退字幕原句"这条路。因此剥引号必须挂在 `spoken` 定稿之后、`apply_pronunciation` 之前：

```python
spoken = spoken.translate(_SPOKEN_QUOTE_TRANS).strip() or spoken
return apply_pronunciation(spoken, overrides)
```

放在 `apply_pronunciation` **之前**，意味着发音词典看到的永远是剥掉引号后的干净正文，词典词条不会被引号切碎。

### 3.7 变更清单

| 文件 | 改动点 |
| :--- | :--- |
| `backend/prompts/script_narrate.md` | JSON 示例 `tts_text: null`；【铁律三】整段重写；`narration_text` 清洁度四条；音效改走 `sfx_suggestions` |
| `backend/prompts/calibrate.md` | 脱敏字铁律 + 旁白例外 + 新增第 7 条 |
| `backend/prompts/styles/action_combat.md` | 动作音效改 `sfx_suggestions`（`whoosh`/`punch`/`sword_clash`/`boom_hit`） |
| `backend/src/stages/s4_scriptwriter.py` | `compress_scene_montage` 两处、`split_mixed_quote_beats` 三处写 `None`；删 `_derive_tts_text`；`write_episode_script` 出口收口 |
| `backend/src/stages/s4b_calibrator.py` | `_MASKED_PLACEHOLDER_CHARS`、`_is_cjk_char`、`_only_masked_placeholders_differ`、`_apply_narrator_masked_replacement`；`_apply_tts_text_proposal` 分支改写；旁白 `tts_text` 入口 |
| `backend/src/stages/s5_tts.py` | `_SPOKEN_QUOTE_TRANS`；`build_spoken_text` 返回前 translate |
| `src/components/EpisodeStudioView.tsx` | `isBeatMatchingFilter` / `isBeatMatchingQuery` / `isFilteringBeats` / `visibleSceneGroups` / `handleSelectScriptFilter`；渲染与空态 |

## 四、验收与测试覆盖

新增 `backend/tests/test_patch_v450_filter_and_clean_s4_tts.py`（373 行，**8 例**），全部离线（`respx` 拦 HTTP + 假 LLM）。

**1. Stage 4 出口契约（铁律 1）**

- `test_stage4_output_never_carries_tts_text`：模型违规写了含拼音、含引号对白的送音文本，落盘后 `all(beat.tts_text is None for beat in script.beats)`、raw JSON 每条的 `tts_text` 也是 `None`；同时 `any("“别怕，有我在。”" in text for text in texts)` —— 字幕侧的引号**必须保留**（铁律 3 的另一半）。
- `test_stage4_split_quotes_leaves_tts_text_empty`：对白拆分后仍全 `None`，且 `any("别怕" in beat.narration_text ...)` 证明字幕正文没丢。

**2. 送音侧剥引号（铁律 2、3）**

- `test_build_spoken_text_strips_dialogue_quotes`：`"“别怕，有我在。”"`、`"「别怕，有我在。」"`、`'"别怕，有我在。"'` 三种引号形态都返回 `"别怕，有我在。"`；`tts_text` 本身带引号时同样剥除。
- `test_build_spoken_text_keeps_inline_sfx_tags`：`spoken == "他推开门[sfx:door_open]走进屋里"` —— 行内音效标签不被误删。

**3. 校正侧放行与拒绝（铁律 4）**

- `test_calibration_still_writes_tts_text`：`"混蛋" in updated[0]["tts_text"]`、`"混X" not in updated[0]["tts_text"]`、`"[sfx:boom_hit]" in updated[0]["tts_text"]`、`updated[0]["narration_text"] == "他指使那个混X的！"`（**字幕一个字都没动**）、`report.sfx_inserted == 1`。
- `test_calibration_rejects_other_body_rewrites`：模型想顺手改写别的字时 `updated[0].get("tts_text") is None` —— 越界提案被整条丢弃，不是部分采纳。

**4. 前端接线与 prompt 口径（铁律 5）**

- `test_studio_view_wires_filter_into_table_rendering`（源码级断言）：`EpisodeStudioView.tsx` 中必须出现 `"visibleSceneGroups"`、`"scriptFilterState.matched.has(beat.beat_id)"`、`"handleSelectScriptFilter"`、`"暂无匹配的分镜头"`、`"显示全部分镜"`、`"draftBeatsRef.current"`。这是**回归护栏**：谁把渲染改回 `sceneGroups`，计数与表格就会重新脱钩，这条测试立刻红。
- `test_stage4_prompt_forbids_writing_tts_text`（读 prompt 文件）：`script_narrate.md` 含 `"Stage 4 一律不写 \`tts_text\`"` 与 `"Stage 4B"`；`action_combat.md` 含 `"sfx_suggestions"`。

**既有测试同步（3 个文件，均为契约变更带来的必然改写）**

- `backend/tests/test_patch_v32_quotes_and_split.py`：新增 `_script_beat(beat)` 辅助（把拆分结果的裸 dict 转成 `ScriptBeat`，因为 `build_spoken_text` 只吃模型对象）；`dialogue["tts_text"]` 断言从 `== "别怕，有我在。"` 改为 `is None`，并新增 `s5_tts.build_spoken_text(...) == "别怕，有我在。"` 证明"不预填也照样念对"；另一处 `beats[0]["tts_text"]` 同样由具体字符串改为 `is None` + 送音侧断言。
- `backend/tests/test_s4_scriptwriter.py`：拼音用例的文档串改写为「Stage 4 不再预填，拼音只可能由 4B 或人工写入」；断言从「`tts_text is not None` 且不含 `hùn`/`xiǎo`、含「银行」」改为 `all(beat.tts_text is None ...)` + `raw["beats"][1]["tts_text"] is None`。旧断言测的是"兜底剥离拼音"，新断言测的是"不该有拼音输入"——不是放松，是换了一层防线。
- `backend/tests/test_s5_tts.py`：`build_spoken_text(fragment, {})` 的期望值从 `narration`（原文）改为 `spoken`（原文剥掉对白引号后的版本），两处（带与不带注音覆盖）同步改。

## 五、兼容性与回滚

**数据兼容性**

- 已落盘的历史剧本里 `tts_text` 可能非空（v4.49 及更早产出）。本补丁**不迁移、不清洗**既有 `script.json`：S5 照常读 `tts_text`，只是有值时不再被 Stage 4 预填覆盖。历史话次重跑 Stage 4 才会变成全 `None`。
- 送音侧剥引号对历史剧本同样生效（`build_spoken_text` 是运行时变换），所以老剧本里带引号的送音文本也会被修正——这是**行为变更**，预期内的改善，但会让"同一句话的合成哈希变化"，导致首次重跑命中不到旧缓存。
- `report.field_counts["tts_text"]` 新增计数入口（旁白脱敏字替换），前端若按固定字段枚举展示需要容错；未枚举则无影响。

**接口兼容性**

- 无新增/删除路由，无请求体字段变更。所有改动都在既有函数内部与 prompt 文本里。
- `build_spoken_text` 签名不变，行为对"含引号输入"变化；对"无引号输入"逐字符等价。

**前端兼容性**

- 筛选档位 key 不变，`visibleSceneGroups` 是新增派生态，`sceneGroups` 仍保留原有语义（全量分组）。空态卡片与「显示全部分镜」只在新条件（`isFilteringBeats && 无命中`）下出现。

**回滚方式**

1. 最小回滚：`write_episode_script` 末尾那段 `beat.tts_text = None` 是唯一强收口点，删掉它即可让 Stage 4 重新预填（但 prompt 仍写着"不写"，模型行为会不一致，不推荐）。
2. 送音回滚：删掉 `build_spoken_text` 里那行 `translate` 即可退回 v4.49 的引号行为。
3. 前端回滚：把表格渲染的 `visibleSceneGroups` 改回 `sceneGroups` 会精确复现痛点 ③；`test_studio_view_wires_filter_into_table_rendering` 会因此红，回滚时需一并回滚该测试。
4. 整体回滚到 `cc46c68` 需同时回滚 `s4_scriptwriter.py` / `s4b_calibrator.py` / `s5_tts.py`、3 个 prompt、`EpisodeStudioView.tsx`，以及 3 个被同步改写的既有测试文件——**这 3 个测试是硬绑定，只回滚代码不回滚测试必红**。
