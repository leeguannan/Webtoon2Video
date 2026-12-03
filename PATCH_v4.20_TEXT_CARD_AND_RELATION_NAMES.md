# PATCH v4.20 —— 纯文字卡不进成片与分镜页，关系称谓不再被角色名归一改写

- 基线提交：`c19f90f`（v4.19 之后）
- 变更规模：7 个文件，+806 / −8；后端 `backend/src/stages/s3_vision.py`、`s3b_scenes.py`、`s4_scriptwriter.py`、`s6_timeline.py`、`backend/src/core/character_unify.py`、`backend/src/web/server.py`，新增测试 `backend/tests/test_patch_v420_text_card_and_relation_names.py`（577 行）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v420_text_card_and_relation_names.py`

---

## 一、为什么做这个补丁

本补丁修两个实测反馈的 bug，一个是成片多帧，一个是改字幕不生效。

### 现象一：成片里 b9 与 b10 之间多出一帧画面

那一帧不是画格，是 **690×55 的粉色章节标题文字条（p_007）**。完整链路是这样的：

1. Stage 2 的 `is_thin_decoration_strip` 没有把它判成装饰条；
2. Stage 3 的模型也没有标它是纯字卡（它确实"有 3 个字以上的台词"——标题文字）；
3. `protect_dramatic_panels` 的护栏逻辑是「有 ≥3 字台词就当作高潮格救回」，
   于是它被当成高潮格保护下来，`non_story_type` 还是 `none`；
4. Stage 4 把它当候选分镜挂到了 b9 上；
5. Stage 6 把 b9 的时长拆成两帧——标题条于是夹在 b9 与 b10 中间。

问题的根子是：**「有台词」不等于「有戏」。** 标题条上的字是画中字，不是角色说的。
旧护栏只看台词长度与说话人是否为空，没有区分「角色对白」和「排版文字」。

### 现象二：改字幕后保存、刷新仍是原文

用户把某句字幕改成「真没想到我会亲眼看见我未来的丈夫被告白的场面。」，
保存后刷新还是原样。原因不在保存链路，而在 `character_unify`：

角色「道振」的别名表里有一条「丈夫」。角色名归一在正文层把用户新写的「丈夫」
替换回「道振」，正好与原文逐字相同，于是「改了」等于「没改」。

**「丈夫」「妻子」「爸爸」「妈妈」这类词是关系 / 身份泛称，不是角色名的拼写变体。**
归一化把它们当错别字改掉，是语义错误。

| 场景 | v4.19 行为 | v4.20 行为 |
| :--- | :--- | :--- |
| 粉色章节标题条（690×55） | 进入成片 / 分镜页 | `is_text_only_card` 判定为纯字卡，各阶段剔除 |
| 深黑火光高潮格 | 保护 | 仍然保护（`_has_dramatic_evidence` 豁免） |
| 白底气泡中的角色对白 | 正常 | 正常（气泡判据豁免） |
| 整话全是文字卡 | 无格可用 | 退回未过滤口径，避免「零画面」 |
| 用户写「我未来的丈夫」 | 被改回「道振」，保存无效果 | 正文保留「丈夫」，仅角色位归一 |
| 同音变体「恩慧」 | 归一为「恩彗」 | 不变（v4.16 语义保留） |

---

## 二、铁律

1. **按内容判定，不按文件名 / 目录 / 尺寸判定。** 是否纯文字卡由 `scene_summary` 的
   语义证据决定，不看 `non_story_type` 标记（模型漏标时兜底才有意义）。
2. **宁漏勿错杀。** 只要存在「人物、气泡、戏剧证据」任一条，就必须判为非文字卡；
   误杀一张真画格的代价远大于漏掉一张标题条。
3. **关系词不改写正文。** 关系 / 身份泛称永远不进 `text_rules`；角色位归一与同音变体归一不受影响。
4. **人工编排永不被剥。** `strip_text_cards_from_storyboard` 遇到 `source == "human"` 必须原样返回。
5. **剔除只做内存态。** 不覆写磁盘上的 `storyboard.json` / `vision.json`。
6. **Stage 6 必须有独立兜底。** 不能假设上游脚本是新版；旧脚本里残留的文字卡引用要在时间轴阶段挡住。

---

## 三、实现细节

### Part 1：纯文字卡的内容判据（`backend/src/stages/s3_vision.py`）

新增五组关键词常量，全部作用在 `scene_summary` 上：

| 常量 | 作用 | 代表词 |
| :--- | :--- | :--- |
| `_TEXT_CARD_SUMMARY_KEYWORDS` | 命中才算「可能是文字卡」 | 文字、标题、字幕、标语、文本、标识、字样、问句、行字 |
| `_TEXT_CARD_EXPLICIT_MARKERS` | 模型已经明说是字卡 | 纯文字、文字卡片、文字卡、纯字卡、整幅都是文字、只有文字、满屏文字、标题条、字幕条 |
| `_TEXT_CARD_SPEECH_BALLOON_MARKERS` | 是气泡就不是字卡 | 气泡、带尾巴、椭圆形、圆形对话、尖角尾巴 |
| `_TEXT_CARD_BOX_MARKERS` | 矩形文字框（判字卡的正面证据） | 矩形框、矩形文字框、文字框、文本框、框内 |
| `_NO_SPEECH_BALLOON_MARKERS` | 明确排除气泡 | 无气泡、没有气泡、不含气泡、无对话框、无对白框 |
| `_FLAT_BACKGROUND_MARKERS` | 纯色 / 空背景证据 | 纯黑背景、纯白背景、粉色背景、白底、黑底、纯色背景、单色背景 |
| `_TEXT_CARD_EMPTY_MARKERS` | 无人无景证据 | 无任何人物、没有任何人物、无角色、无动作、无背景细节、无任何背景 |

另有 `_TEXT_CARD_SPEAKERS`（`旁白`、`字幕`、`文字`、`标题`、`文案`、`画面`、
`画面文字`、`旁白文字`、`说明`、`说明文字`、`narration`、`narrator`、`caption`、`subtitle`、`text`）。

```python
def is_on_screen_text_speaker(speaker_guess: str) -> bool:
    # lower 后命中集合，或包含「字幕 / 文字 / 标题 / 文案 / 旁白」
```

```python
def is_text_only_card(panel: PanelVisionInfo) -> bool:
    # 只看 panel.scene_summary
```

判定顺序（任一提前返回，注释里写明这是「按优先级短路」）：

1. 命中 `_TEXT_CARD_EXPLICIT_MARKERS` → `True`（模型已经说明是字卡）；
2. 未命中 `_TEXT_CARD_SUMMARY_KEYWORDS` → `False`（摘要里根本没提文字）；
3. 有对话气泡、且没有明说「无气泡」→ `False`（有戏）；
4. `_has_dramatic_evidence(summary)` 为真 → `False`（深黑火光、强冲突等）；
5. **任一台词的说话人不是画中字**（`is_on_screen_text_speaker` 为假）→ `False`；
6. 命中 flat background / empty / box 任一证据 → `True`；
7. 兜底 `False`。

`protect_dramatic_panels` 里，在 banner 类型判断之后新增一段：

```python
if is_text_only_card(panel):
    panel.is_pure_text_card = True
    protected.append(panel)
    continue
```

注意：它是被**记录**进 `protected`（以便下游知道它被判为字卡），但**不再走**「有效台词 → 高潮格救回」
的分支。有效台词的判据里同时还加了「说话人不是画面上的字」这一条。

### Part 2：分镜编排剔除（`backend/src/stages/s3b_scenes.py`）

- `_is_usable_panel(panel, *, include_text_cards=False)` 新增：
  `if not include_text_cards and is_text_only_card(panel): return False`。
- `auto_build_storyboard` 先算 `include_text_cards = not any(_is_usable_panel(panel) for panel in all_panels)`——
  **整话全是文字卡时退回未过滤口径**，避免产出零幕分镜。
- 新增：

```python
def strip_text_cards_from_storyboard(storyboard: EpisodeStoryboard, vision) -> EpisodeStoryboard:
```

`source == "human"` 原样返回；否则逐幕剔除 text card 面板，某幕剔空则置 `enabled=False`；
**只改内存对象**，不落盘。

- `load_or_build_storyboard` / `resolve_or_build_storyboard` 的非 reset 分支返回前统一套一层
  `strip_text_cards_from_storyboard(existing, vision)`。

### Part 3：Stage 4 候选池（`backend/src/stages/s4_scriptwriter.py`）

`exclude_pure_text_cards` 的保留条件追加 `and not is_text_only_card(panel)`；
原有的 `return kept or list(panels)` 兜底不变——候选池被清空时仍返回全部，避免无图可用。

### Part 4：Stage 6 时间轴兜底（`backend/src/stages/s6_timeline.py`）

新增：

```python
def text_card_panel_ids(series_dir: Path, episode_no: int) -> set[str]:
```

实现上是读 `vision_path_for(...)` → `load_model(VisionWindowOutput, path)`，
异常时返回空集；对每个面板调 `s3_vision.is_text_only_card` 收集 id。

`build_timeline_from_workspace` 在 panels 加载后调用它，剔除这些面板并往 stderr 打印：

```
[s6_timeline] 剔除纯文字卡面板：['p_007', ...]
```

代码注释说明：旧脚本里残留的引用会**回退上一张画面**（那一拍不再拆两帧），
所以即便 Stage 4 的脚本是 v4.19 及更早产出的，成片也不会再多出那一帧。

### Part 5：关系称谓不进正文归一（`backend/src/core/character_unify.py`）

新增 `_RELATION_MARKERS` 元组，覆盖：丈夫、妻子、老公、老婆、先生、夫人、太太、小姐、
爸爸、妈妈、父亲、母亲、哥哥、姐姐、弟弟、妹妹、儿子、女儿、岳父、岳母、公公、婆婆、
儿媳、女婿、嫂子、姑妈、姑父、姨妈、姨父、舅舅、舅妈、叔叔、婶婶、伯伯、伯母、姑姑、婶母、
师父、师母、徒弟、师兄、师姐、学弟、学妹、未婚夫、未婚妻、前夫、前妻、恋人、情侣、对象、
邻居、同事、同学、老师、医生、护士、律师、店长、老板、警察、司机、服务员、快递员、教练、
队友、经纪人、秘书、助理、管家、仆人、侍卫。

`build_character_canonicalizer` 在生成正文替换规则时追加一条跳过：

```python
if any(marker in variant for marker in _RELATION_MARKERS):
    continue
```

- `role_map`（角色位归一，`canonicalize_role`）**不变**——「丈夫」仍然可以映射到「道振」，
  但只发生在 speaker / 角色字段，不发生在正文。
- 同音变体归一（v4.16 的「恩慧」→「恩彗」）**不受影响**，因为它走的是另一条规则生成路径。

### Part 6：`web/server.py`

GET `/storyboard` 的 auto 分支在 `auto_build_storyboard` 落盘后追加一行内存态清洗：

```python
storyboard = s3b_scenes.strip_text_cards_from_storyboard(storyboard, vision)
```

保证前端分镜页看到的就是剔除后的结果，与成片一致。

---

## 四、验收与测试覆盖

测试文件：`backend/tests/test_patch_v420_text_card_and_relation_names.py`（577 行）。

commit message 记录的验收：`pytest -n auto --dist loadfile` **919 passed**；
`ruff check src tests` 通过；`npx tsc --noEmit` 与 `npm run build` 通过；
新增 20 条回归测试，对旧代码跑 **15 failed / 5 passed**。

按判定层 / 编排层 / 归一层 / API 层分组列出用例：

**内容判据**

| 用例 | 断言 |
| :--- | :--- |
| `test_flat_title_strip_is_text_only_card` | `is_text_only_card(panel) is True` |
| `test_speech_bubble_panel_is_not_text_only_card` | `is False` |
| `test_dark_climax_panel_is_not_text_only_card` | `is False`（深黑火光格不被误伤） |
| `test_character_quote_card_is_not_text_only_card` | `is False` |
| `test_illustration_with_caption_box_is_not_text_only_card` | `is False` |
| `test_regular_scene_panel_is_not_text_only_card` | `is False` |
| `test_on_screen_text_speaker_recognises_narration` | 「旁白」「字幕」为 True；「道振」「恩彗(内心独白)」为 False |

**护栏**

| 用例 | 断言 |
| :--- | :--- |
| `test_protect_dramatic_does_not_rescue_text_only_card` | `len(protected) == 1`；`is_pure_text_card is True`；`is_transition_blank is False`；`non_story_type == "none"` |
| `test_protect_dramatic_still_rescues_dark_climax_panel` | 深黑格：`is_transition_blank is False`、`is_pure_text_card is False`、`non_story_type == "none"` |

**编排与剔除**

| 用例 | 断言 |
| :--- | :--- |
| `test_auto_storyboard_excludes_text_only_cards` | 使用面板集合中 `"p_007" not in used`、`"p_001" in used` |
| `test_strip_text_cards_from_storyboard_keeps_human_edits` | `stripped.scenes[0].panel_ids == ["p_001", "p_007"]`（human 未被剥），且 `stripped is human`（同一对象） |
| `test_strip_text_cards_from_storyboard_removes_auto_cards` | auto 分镜剔除后 `panel_ids == ["p_001"]` |
| `test_stage4_candidate_pool_drops_content_detected_text_cards` | 候选池只剩 `["p_001"]`（`p_007` 被剔除） |
| `test_stage4_candidate_pool_keeps_everything_when_all_are_cards` | 全为字卡时返回 `["p_007"]`（兜底生效） |

**关系称谓与 API**

| 用例 | 断言 |
| :--- | :--- |
| `test_relation_alias_is_not_rewritten_in_body_text` | `canonicalize_text(text) == text`；`canonicalize_text("南道振走进病房") == "道振走进病房"`；`("丈夫", "道振") not in canonicalizer.text_rules` |
| `test_relation_alias_still_mapped_in_role_slot` | `canonicalize_role("丈夫") == "道振"`、`canonicalize_role("道振") == "道振"` |
| `test_homophone_variant_still_unified_after_relation_fix` | `canonicalize_role("恩慧") == "恩彗"`；`canonicalize_text("恩慧推门而入") == "恩彗推门而入"` |
| `test_put_script_keeps_relation_word` | PUT 返回 200；`saved.beats[0].narration_text == "真没想到我会亲眼看见我未来的丈夫被告白的场面。"` |
| `test_put_script_keeps_person_name_variant_by_default` | PUT 200；`narration_text == "南道振走进病房。"`、`speaker_role == "道振"`，并断言返回体里有变体告警（Patch v4.23 语义） |
| `test_put_script_unifies_person_name_variant_when_requested` | 显式要求时 `narration_text == "道振走进病房。"`、`speaker_role == "道振"` |
| `test_stage6_never_renders_text_card_panel` | 时间轴使用面板中 `"p_002" not in used_panels`；`beat_id == "b9"` 只对应 1 帧（不再拆两帧） |

完整验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v420_text_card_and_relation_names.py
.venv/bin/python -m pytest -n auto --dist loadfile
cd .. && npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
```

---

## 五、兼容性与回滚

### 兼容性

- **数据结构不改 schema**：`is_pure_text_card` 是既有的 `PanelVisionInfo` 字段
  （默认 `False`，v3.1 起就有），v4.20 只是让 `protect_dramatic_panels` 在命中内容判据时
  主动置 `True`；旧 `vision.json` 反序列化行为不变。
- **磁盘产物不被改写**：剔除全部是内存态，`vision.json` / `storyboard.json` 保持上游写入的内容；
  恢复旧行为只需 revert 代码，不需要迁移数据。
- **人工编排安全**：`source == "human"` 的分镜在任何路径下都不被剥、不被覆写。
- **整话全是字卡的极端输入**：`auto_build_storyboard` 会退回未过滤口径，
  不会出现「零可用格 → 抛异常」。
- **对既有产物的影响**：含标题条的老话次，重新跑 Stage 6 就会少那一帧；
  前端分镜页上此前显示的纯字卡幕会消失（这是期望行为）。

### 回滚

`git revert f730898`。

回滚后：

1. 纯文字卡会重新进入成片，b9/b10 之间那帧标题条会回来；
2. 「丈夫」这类关系词会再次被角色名归一改写，改字幕的反馈 bug 复现；
3. 已落盘的 `storyboard.json` 无需迁移，但前端分镜页会出现「文字卡幕」；
   如果不想看到它，回滚后需要人工编辑该话分镜。
