# PATCH v4.56 —— 跨话记忆防污染护栏 + 4B 后置记忆归纳 + 快照全层同步

- 基线提交：`b0fa9d1`（PATCH v4.55：旁白屏蔽隐式 fluent 情绪 + 逗号停顿恢复 + `[sfx:]` 残余空白收敛）
- 变更规模：19 个文件改动 +2486/−137；新增 3 个文件（`backend/src/core/memory_audit.py` 322 行、`backend/prompts/memory_induce.md` 101 行、`backend/tests/test_patch_v456_memory_integrity_and_audit.py` 874 行 / 30 个测试方法、参数化后 46 条）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v456_memory_integrity_and_audit.py`、`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile`、`cd backend && /opt/homebrew/bin/ruff check src tests`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

管线跑几十话之后，`story_bible.json` 出现四类污染，且互相放大：

| 症状 | 根因 |
| :--- | :--- |
| 「女主」「私家侦探」「崔刑警」被当成别名，两个角色被合并成一个 | 别名合并只做去重与长度过滤，没有泛称 / 职业头衔拦截；跨实体（与主名毫无汉字交集）的称呼也能并进去 |
| 女性角色忽然长出胡须，或男性角色被写成「少女」 | `_merge_characters` 更新时无条件覆写 `gender` 与 `visual_traits`，无性别互斥检查 |
| 回忆格里的「年轻警察」覆盖当前时间线的同名角色 | 记忆更新不看时空类型——`PanelVisionInfo` 根本没有时间线字段 |
| 第 N 话的记忆写回了未来话次才揭晓的伏笔已回收状态 | `update_memory` 按整份文档全层覆盖，`episodes_index` / `plot_threads` / `arc_summaries` 全跟着最后一话走 |

另一半是**归纳时机**：v4.51 的记忆五字段（`hook_title` / `episode_digest` / `character_updates` /
`new_plot_threads` / `resolved_thread_ids`）在 4A 写故事稿**之前**就归纳完了，于是「新角色在 4B 才开口」
「某条线在 4B 才回收」这些事实永远进不了记忆。

本补丁的立场：**定稿是唯一事实源**。4B 之后补一次归纳，并把「人格 / 性别 / 外貌 / 时空 / 伏笔」
五个维度的护栏做成可测的确定性代码，再用一个零 LLM 体检器把问题暴露到审核台。

## 二、七条铁律

1. **性别互斥不可跨越**：`male` / `female` 明确冲突一律拒绝覆写，`unknown` 才可被安全补全。
2. **泛称不进别名、不进 `characters_present`**：`is_generic_alias_candidate` 是唯一收口点。
3. **乔装描述不进 `visual_traits`**：伪装 / 易容 / 蒙面只属于 `current_status`。
4. **时空类型「更具体者胜」**：`flashback > dream > present > unknown`。
5. **归纳失败无感回退**：抛异常或结构不合法 → 用 4A 早期概览继续，绝不中断 Stage 4。
6. **确定性收口恒执行**：`reconcile_episode_memory_with_script` 在 `induce_memory=False` 时也跑。
7. **体检只报告不阻断**：`memory_audit.json` 落盘但不影响出稿，`auto_fixed` 仅预留。

## 三、实现细节

### Part 1 —— 时空类型字段贯通（`core/schemas.py` +5，`core/normalize.py` +13）

`PanelVisionInfo` 新增 `timeline_type: Literal["present", "flashback", "dream", "unknown"] = "present"`
（供 Stage 4 打 `[回忆/闪回]` / `[梦境]` 标签；旧 `vision.json` 无该字段按 `"present"`）。

`normalize.py` 新增 `TIMELINE_TYPES: tuple[str, ...] = ("present", "flashback", "dream", "unknown")`，
`normalize_panel_payload` 末尾：

```python
timeline_type = normalize_enum(payload.get("timeline_type"), TIMELINE_TYPES, "present")
if timeline_type == "present" and coerce_bool(payload.get("is_flashback")):
    timeline_type = "flashback"
```

并把 `"timeline_type": timeline_type` 加入返回 dict。兼容分支只在 `present` 上生效，
模型显式给出 `dream` 时不会被布尔字段反盖。

### Part 2 —— 角色性别标签（`core/memory.py` +165，`core/schemas.py`）

`CharacterReference` 新增**末位默认字段** `gender: str = "unknown"`（位置参数构造全兼容），`line` 改为
`f"{self.name}[{gender_tag(self.gender)}]{alias_text}：{self.visual_traits}"`。

`memory.py` 新增与识图层同口径的映射：

```python
GENDER_TAG = {"male": "男", "female": "女", "unknown": "性别未知"}

def gender_tag(gender: str | None) -> str:
    return GENDER_TAG.get(str(gender or "").strip().lower(), GENDER_TAG["unknown"])
```

脏值 / `None` / 未知字符串一律收敛成「性别未知」。`Stage4Context.prompt_block()` 的角色行同步带标签。

### Part 3 —— 泛称别名拦截（`core/character_unify.py` +123）

`__all__` 增 `"is_generic_alias_candidate"`、`"DISGUISE_MARKERS"`；`_DESCRIPTIVE_MARKERS` 增 `"女子"`；新增常量：

```python
_GENERIC_OCCUPATION_TITLES: frozenset[str]   # 侦探/私家侦探/刑警/警官/警察/医生/律师/老师/学长/社长/委托人/嫌犯/犯人/
                                             # 掌门/长老/弟子/外门弟子/内门弟子/修士/师兄/师姐/将军/太监/侍卫/殿下/大人/
                                             # 骑士/法师/勇者/魔王/祭司
_OCCUPATION_TITLE_SUFFIXES = ("长老", "弟子", "夫人", "探", "警", "师", "长", "官", "员", "者", "生")
_GENERIC_MODIFIER_PREFIXES = ("年轻", "年老", "神秘", "陌生", "黑衣", "白衣", "蒙面", "前", "小")
_TITLE_MODIFIER_CHARS = frozenset("老小前男女大新旧")
_TRANSIENT_MARKERS = ("伪装", "假扮", "乔装", "易容", "蒙面", "未知", "路人", "画外", "神秘", "陌生")
DISGUISE_MARKERS = ("伪装", "假扮", "乔装", "易容", "蒙面", "临时")
```

`is_generic_alias_candidate(text, *, owner_name="")` 四层：

| 层 | 条件 | 例子 |
| :--- | :--- | :--- |
| 0（豁免） | `_is_surname_title` 命中且非 cross_entity：以称谓 / 职业头衔结尾，去后缀恰剩 1 个**非修饰**单字 | `金秘书`、`林长老` 放行 |
| 1 | 命中 `_GENERIC_ROLE_NAMES` / `_DESCRIPTIVE_MARKERS` / `_RELATION_MARKERS` / `_TRANSIENT_MARKERS` | `私家侦探`、`神秘女子` 拦截 |
| 2 | 裸职业头衔，或「`_GENERIC_MODIFIER_PREFIXES` + 头衔」 | `年轻警察` 拦截 |
| 3 | `cross_entity`（双方 ≥2 字、无公共汉字、非同音变体）且以 `_OCCUPATION_TITLE_SUFFIXES` 结尾 | `崔刑警`（owner 道振）拦截 |

豁免层意义：`金秘书` 去「秘书」剩 `金`（单姓 + 称谓是专属叫法），`私家侦探` 去「侦探」剩两字 → 落不到豁免分支。

### Part 4 —— 合并护栏（`core/memory.py`）

`StoryBibleManager._merge_characters` 四项新护栏：

- **(a) 性别冲突即拒绝匹配**：闭包 `_find(update: CharacterProfile)` 在两条匹配路径（别名 / 主名命中、
  同音变体兜底）都加 `if _gender_conflicts(character.gender, update.gender): continue`。
  `_gender_conflicts` 只在**双方都是 `male`/`female` 且不等**时返回 `True`，任一侧 `unknown` 不算冲突。
- **(b) 别名交集必须含非泛称**：`shared` 全是泛称（两边都叫「主角」）不再构成合并依据。
- **(c) 同名更新的字段级守卫**：冲突时 `logger.warning("角色性别冲突，拒绝覆写 gender/visual_traits：%s existing=%s incoming=%s", ...)`
  并跳过 `gender` / `visual_traits` 覆写，其余字段（`current_status` 等）照常更新；无冲突时
  `existing.gender == "unknown"` 且新值明确则安全补全。
- **(d) 新建档净化**：`profile.aliases = _clean_aliases(...)`、`profile.visual_traits = _strip_disguise_clauses(...)`。

配套纯函数：

| 函数 | 行为 |
| :--- | :--- |
| `_strip_disguise_clauses(text)` | 按 `_TRAIT_SPLIT_RE = re.compile(r"[，,/、；;]")` 切句，丢掉含 `DISGUISE_MARKERS` 的分句，再用「，」重连 |
| `_merge_visual_traits(existing, incoming)` | 新空 → 留旧；旧空 → 接剥离后的新；新含乔装词或剥离后丢失旧锚点 → 留旧；旧是新值子串或锚点齐全 → 接受新 |
| `_clean_aliases(aliases, *, owner_name)` | 去空、去自身主名、`is_generic_alias_candidate` 拦截、保序去重 |

`_ANCHOR_MARKERS` = 黑发/棕发/银发/白发/金发/红发/紫发/蓝发、卷发/长发/短发、橙眼/蓝眼/绿眼/紫眼/灰眼/金眼/红眼/异瞳、
疤/痣/胎记/酒窝，`_merge_visual_traits` 靠它判断「新描述是否把旧锚点整个丢了」。别名合并在无冲突路径改为
`[*existing.aliases, *update.aliases]`（按需追加 `update.name`）后统一过 `_clean_aliases`——**合并结果也受泛称拦截**。

### Part 5 —— 识图层（`stages/s3_vision.py` +49/−4）

- `_GENDER_TAG = {"male": "男", "female": "女", "unknown": "性别未知"}`（与 `memory.gender_tag` 同口径）。
- `format_character_block` 角色行 `f"- {name}[{tag}]{alias_text}：{traits}{status_text}"`，
  `gender` 取 `str(getattr(character, "gender", "unknown") or "unknown").lower()`，旧对象回退 `[性别未知]`。
- `_merge_tile_payloads` 新增时间线合并：

```python
_TIMELINE_PRIORITY = {"unknown": 0, "present": 1, "dream": 2, "flashback": 3}
...
merged["timeline_type"] = max(timeline_candidates, key=lambda v: _TIMELINE_PRIORITY.get(v, 0))
```

候选来自 `raw_timeline in TIMELINE_TYPES` 或 `payload.get("is_flashback")`：同一格被多块 tile 重复识图时「最具体」者胜出。

### Part 6 —— 剧本层（`stages/s4_scriptwriter.py` +323/−6）

**6.1 常量**：`INDUCE_PROMPT_FILENAME = "memory_induce.md"`、`MEMORY_AUDIT_FILENAME = "memory_audit.json"`。

**6.2 prompt 侧**：`format_panel_list` 追加时空标签（`flashback` → `[回忆/闪回]`、`dream` → `[梦境]`，读
`getattr(panel, "timeline_type", "present")`）；`_is_generic_speaker_name` 在既有
`_GENERIC_SPEAKER_NAME_MARKERS` 之后收口到 `return is_generic_alias_candidate(text)`。

**6.3 `reconcile_episode_memory_with_script`（零 LLM、纯函数）**

```python
def reconcile_episode_memory_with_script(
    script: NarrationScript,
    *,
    canonicalizer: CharacterNameCanonicalizer | None = None,
    existing_characters: Sequence[CharacterProfile] = (),
    vision: VisionWindowOutput | None = None,
) -> NarrationScript:
```

`model_copy(deep=True)` 后四步：① `characters_present` 去重归一既有登记，再按定稿逐句补
`_beat_field(beat, "speaker_role")`（非空、非泛称、归一后仍非泛称才追加，去重保序）；
② `character_updates` 的 `aliases` 过 `is_generic_alias_candidate(alias, owner_name=profile.name)`，
`gender == "unknown"` 用 `_speaker_gender_for_role` 回填，空 `visual_traits` 用
`extract_character_visual_traits` 补全；③ 复用既有 `collect_missing_characters_from_script(...)` 幂等补录；
④ 返回新对象，不写盘、不改入参。

**6.4 4B 后置记忆归纳**

辅助：`_canonicalize_role_name(name, canonicalizer)`（异常按原名）；`_format_final_beats_brief(beats)` →
`[{beat_id} | {role}({gender}) | {panel_text}] {narration}`；`_format_vision_brief(vision)` →
`{panel_id} [{timeline_type}] {scene_summary}` + 缩进对白（`vision is None` 返回「（无视觉信息）」）。

`_coerce_induced_memory` 判废：非 dict，或既无 `episode_digest`(dict) 又无 `character_updates`(list) → `None`。
通过则逐字段回退：`hook_title` 非空才覆盖；`episode_digest` 的
`one_line_hook` / `summary` / `keywords` / `characters_present` 按类型分别接受；`character_updates` 只留 dict 项；
`new_plot_threads`、`resolved_thread_ids` 同法；`episode_no` 强制沿用 base（话号不许模型改）。

```python
async def synthesize_episode_memory_from_script(
    client: LLMClient | None, *, model: str, context: Stage4Context,
    beats: Sequence[dict[str, Any]], vision: VisionWindowOutput | None,
    episode_id: str, series_title: str, overview: dict[str, Any], story_text: str = "",
) -> dict[str, Any]:
```

- `client is None` 或 `model` 空 → `return overview`；
- `render_prompt(load_prompt_template(INDUCE_PROMPT_FILENAME), {...})`，占位符：`SERIES_TITLE`、`EPISODE_NO`、
  `EPISODE_ID`、`MEMORY`（`context.prompt_block()`）、`STORY_TEXT`、`FINAL_BEATS`、`VISION_BRIEF`、`INITIAL_OVERVIEW`；
- `run_with_model_fallback(..., label="Stage 4 后置记忆归纳")`，`temperature=0.3`、
  `max_tokens=OVERVIEW_MAX_TOKENS`、`**_NO_THINKING_KWARGS`；
- 异常 → `logger.warning("后置记忆归纳调用失败，回退早期概览：%s", exc)` → `return overview`；
  结构不合法 → `logger.warning("后置记忆归纳返回结构不合法，回退早期概览：%s", str(data)[:200])` → `return overview`。

**6.5 `write_episode_script(..., induce_memory: bool = True)` 接线顺序**

```
4B beats → route_anonymous_speaker_beats（v4.45）
  → [induce_memory] synthesize_episode_memory_from_script（五键 if induced.get(key) is not None: payload[key] = induced[key]）
  → normalize_script_payload → NarrationScript.model_validate → _apply_focus_hints
  → collect_missing_characters_from_script（v4.48/4.49）→ reconcile_episode_memory_with_script（无条件）
  → tts_text 全收口为 None（v4.50 铁律）
```

`story_model or model` 决定归纳用哪个模型；`story_text` 来自 `render_story_markdown(story_draft, ...)`。

**6.6 `run_stage4` 落盘与体检**

```python
save_model(script, target_dir / SCRIPT_FILENAME); (target_dir / READABLE_FILENAME).write_text(render_readable_script(...))
audit_report = audit_episode_memory(script, base_bible=base, vision=vision); save_model(audit_report, target_dir / MEMORY_AUDIT_FILENAME)
arc = await _archive_arc(memory, script, compressor=arc_compressor); memory.apply_episode_result(script, base=base, arc_summary=arc)
```

`run_stage4(..., induce_memory: bool = True)` 只做透传，CLI 侧可关掉归纳。

### Part 7 —— 体检器（`core/memory_audit.py`，新增 322 行）

模块 docstring：「零 LLM、零网络、纯函数」；只报告不修改，`auto_fixed` 预留给上层 reconcile 标记已自动纠正项。

```python
class MemoryAuditIssue(BaseModel):
    code: str; severity: str; message: str; target: str = ""; suggestion: str = ""; auto_fixed: bool = False
class MemoryAuditReport(BaseModel):
    episode_no: int; passed: bool; error_count: int; warning_count: int; issues: list[MemoryAuditIssue]
```

`audit_episode_memory(script, *, base_bible=None, vision=None)` 五项检查：

| code | severity | 判据 |
| :--- | :--- | :--- |
| `gender_conflict` | error | ① `character_updates` 与基线角色性别互斥；② 同一具名说话人在本话出现两种性别；③ 性别与 `visual_traits` 的异性显式词冲突（`_GENDER_VISUAL_CONFLICTS`：male 命中「少女/女子/长发女/女主/女孩」，female 命中「男子/少年/男主/男孩/胡须」） |
| `generic_alias_pollution` | warning | 别名被 `is_generic_alias_candidate` 拦下 |
| `visual_trait_drift` | warning | ① `visual_traits` 含 `DISGUISE_MARKERS`；② 发色 / 瞳色锚点漂移（`base_hits and new_hits and not set(new_hits) >= set(base_hits)`） |
| `speaker_digest_alignment` | warning | ① 具名说话人未登记进 `characters_present`；② 「幽灵角色」：登记了却在分句 / 摘要 / 识图全文都找不到 |
| `digest_coverage_and_timeline_check` | warning | ① 出现 `count >= 2` 次的具名说话人在摘要只字未提；② 识图含 flashback 格但摘要无 `_FLASHBACK_ANCHORS`（回忆/闪回/过去/当年/年幼/少年/幼年/年轻时） |

收尾 `passed = error_count == 0`（有 warning 仍通过）。辅助：`_is_named_speaker(role)`（非空且非泛称）、
`_base_character(base_bible, name)`（主名或别名命中）、`_vision_text_pool(vision)`。

### Part 8 —— Web API（`web/server.py` +478/−8）

**8.1 请求模型**：`MemoryUpdateRequest` 新增 `episodes_index: list[dict] | None` 与别名 `recent_digests: list[dict] | None`
（后者优先取 `episodes_index`）；新模型 `MemoryRefreshRequest`（`use_llm: bool = True`、`apply_to_bible: bool = True`）。

**8.2 `_sync_bible_snapshots` 四个开关**

```python
def _sync_bible_snapshots(
    ..., sync_characters: bool = True, sync_episodes_index: bool = False,
    sync_plot_threads: bool = False, sync_arc_summaries: bool = False,
) -> ...
```

角色层逻辑原样包进 `if sync_characters:`（既有调用方零变化）；`sync_episodes_index` 只同步 `d.episode_no <= ep_no` 的详摘；
`sync_plot_threads` 跳过 `introduced_ep > ep_no`，`status == "resolved" and (resolved_ep or 0) > ep_no` 时改回
`status="open", resolved_ep=None`（防剧透：未来才回收的伏笔在本话快照里必须仍未回收）；`sync_arc_summaries` 只取 `arc.ep_range[1] <= ep_no`。

**8.3 `update_memory` = 按层脏标记 + 一次同步**：新增 4 个 `*_changed` 标志，删掉原先 `if payload.sync_snapshots:`
就地同步整份文档的旧块，改为结尾一次 `_sync_bible_snapshots(..., sync_characters=characters_changed,
sync_episodes_index=digests_changed, sync_plot_threads=threads_changed, sync_arc_summaries=arcs_changed)`。分集详摘新增三种 400：`f"第 {index + 1} 条分集详摘格式不正确：{exc}"`、
`f"分集详摘的 episode_no 必须 >= 1，收到 {digest.episode_no}"`、`f"分集详摘存在重复话次：{digest.episode_no}"`；
通过后 `bible.episodes_index = sorted(digests, key=lambda item: item.episode_no)`。

**8.4 `POST /api/episodes/{episode_id}/memory/refresh`**：404 为 `f"找不到话次 {episode_id}"` /
`"该话还没有 Stage 4 剧本，无法刷新记忆"`。流程：读 `script.json` → `_load_episode_vision` →
`resolve_base_bible` / `build_stage4_context`；`use_llm` 时用 `BailianClient(config=app.state.config)` +
`config.models.script` 构造 `overview_fallback`（五键来自当前剧本）调归纳，`if induced is overview_fallback: induced = None`
（靠对象同一性识别「无实质改写」）；有结果则五键 + 原 `beats` 走 `normalize_script_payload` →
`NarrationScript.model_validate` 并回填 `episode_id` / `episode_no`；**无条件**跑
`reconcile_episode_memory_with_script`；逐 beat `beat.tts_text = None`（同 v4.50 铁律）；`audit_episode_memory`
→ 落 `script.json` / `script_readable.md` / `memory_audit.json`；`apply_to_bible` 时
`manager.apply_episode_result(script, base=base)`（与 `run_stage4` 同一落库入口）；返回
`{"episode_id", "script", "story_bible", "memory_audit"}`。

**8.5 `GET /api/episodes/{episode_id}/memory-audit`**：报告存在 → `load_model(MemoryAuditReport, audit_path)`
原样返回；否则剧本存在就即时计算返回，剧本也没有 → 404 `"该话还没有 Stage 4 剧本，无体检报告"`。

### Part 9 —— Prompt 层

**新增 `backend/prompts/memory_induce.md`（101 行）**，标题「定稿后置记忆归纳（Stage 4B 收尾 / qwen-plus）」：

- **最高原则：定稿优先**——`FINAL_BEATS` / `VISION_BRIEF` 为准；未出场角色不得进 `characters_present`；严禁脑补未来剧情；
- **输入**：`{{MEMORY}}` 基线、`{{STORY_TEXT}}` 4A 故事稿、`{{FINAL_BEATS}}`（格式
  `[beat_id | speaker_role(speaker_gender) | target_panel_ids] narration_text`）、`{{VISION_BRIEF}}`、
  `{{INITIAL_OVERVIEW}}`（仅参考与回退）；
- **规约**：`hook_title` 8~16 字；`summary` 80~200 字且带 flashback / dream 必须点明「回忆中 / 多年前 / 梦里」并区分代际；
  `keywords` 3~8；`characters_present` 只填实际出场的**具名**角色（泛称龙套不填）；`character_updates` 给出建档两类规则与
  `aliases` / `visual_traits` / `gender` 三条硬约束；`new_plot_threads` 一律 `status="open"`；`resolved_thread_ids` 必须来自
  基线未回收伏笔；末尾 JSON schema 含 `episode_no` / `first_seen_ep` / `last_seen_ep`。

既有 prompt 修订：

| 文件 | 关键改动 |
| :--- | :--- |
| `script_overview.md` | `aliases` 泛称硬约束；`visual_traits` 只写固有锚点（伪装 / 易容写进 `current_status`）；`gender` 必须与 `[男]/[女]` 一致否则填 `unknown`；新增第 7 条时空与代际规则（带 `[回忆/闪回]` / `[梦境]` 的摘要必须点明「回忆中 / 多年前 / 梦里」，回忆中未知人物用「年幼的男孩」「年轻警察」等代际占位，不得塞进 `characters_present`） |
| `story_draft.md` | 真名去标识（`恩彗`→`主角A`，`道玄`/`继母`/`道振`→`角色A`/`角色B`/`角色C`/`角色`）；新增「铁律五：性别标记互斥与回忆线身份」（`[男]` 用「他」、`[女]` 用「她」，严禁跨性别安台词；回忆先点明时间线并用「年轻时的角色A」等代际称谓；名单外人物用「未知黑发男子」「陌生长发女子」占位） |
| `vision_extract.md` / `vision_extract_batch.md` | JSON 样例加 `"timeline_type": "present"` 并解释四枚举；去真名（`女主恩彗`→`主角`，反例去掉 `05:53` 与「（继母）」）；新增「硬约束八：性别互斥与严禁跨性别张冠李戴」「硬约束九：闪回 / 回忆格的人物代际区分」 |

## 四、验收与测试覆盖

`backend/tests/test_patch_v456_memory_integrity_and_audit.py`：30 个 `def test_`、参数化后 46 条、全离线。
类：`TestModuleAGenderAndTimeline`、`TestModuleCGenericGuardAndMerge`、`TestModuleBReconcileAndSynthesize`、
`TestModuleEAudit`、`TestModuleDSnapshotSyncAPI`、`TestModuleBRefreshAPI`；`_FakeLLM`；
fixture `api_workspace`（tmp 建源码 → `s0_catalog.import_local_catalog` → `CatalogRegistry.register` →
`TestClient(create_app(config, runner=JobRunner(config, tts_factory=lambda: None)))`）。

| 模块 / 用例 | 断言要点 |
| :--- | :--- |
| A · `gender_tag` | `"male"→"男"`、`"female"→"女"`、`"unknown"→"性别未知"`；`None` 与 `"weird"` 都收敛成「性别未知」 |
| A · `CharacterReference.line` | `"恩彗[女]（别名：小彗）：浅灰长发"`；`CharacterReference("道振", (), "黑发", "", "male").line.startswith("道振[男]")`；旧位置参数构造出 `gender == "unknown"` 且 `line == "路人[性别未知]：黑西装"` |
| A · 块 / 行 / prompt / 时空 | `format_character_block(...) == "- 道振[男]（别名：南道振）：黑发"`、旧对象得 `"前辈[性别未知]"`；`_format_character(profile/ref)` 分别为 `"- 恩彗[女]（别名：小彗）：浅灰长发"` / `"- 道振[男]：黑发"`；`banned` 词表遍历两个 vision prompt 全不出现，且含 `"timeline_type"`、`"性别"`、`"互斥"`；`normalize_panel_payload({}, panel_id="p")["timeline_type"] == "present"`（另三种输入归一）；`_merge_tile_payloads` 三组优先级 + 「无时空字段时 `"timeline_type" not in merged`」；`format_panel_list` 含 `[回忆/闪回]` / `[梦境]`，present 行不含 |
| C · 泛称拦截 | 放行 `("金秘书","") ("林长老","") ("小林","林墨") ("墨哥","林墨") ("阿白","小白") ("道振","南道振")`；拦截 `("私家侦探","") ("神秘女子","") ("年轻警察","") ("崔刑警","道振")`；`_is_generic_speaker_name("私家侦探"/"神秘女子") is True`、`("金秘书"/"林长老") is False` |
| C · 合并护栏 | `merged.gender == "male"`、`merged.visual_traits == "黑发"`、`merged.current_status == "新状态"`、`merged.aliases == ["南道振"]`；新建档剥离乔装后 `created.visual_traits == ""`；增量外貌 `merged.visual_traits == "浅灰长发，红瞳"`；未知性别补全 `... if c.name == "金秘书").gender == "female"` |
| B · reconcile / 归纳 | `fixed.episode_digest.characters_present == ["恩彗", "崔太守"]`、`en_hui.aliases == ["小彗"]`、`en_hui.gender == "female"`、兜底补录含 `崔太守`；纯函数性（原 script 不变）；无 client 时 `asyncio.run(run()) is overview`；良好 LLM 覆盖概览（`result["hook_title"] == "新钩子"`、`characters_present == ["恩彗", "崔太守"]`）；坏 JSON 回退 overview |
| E · 体检 | `test_audit_flags_all_five_codes`：`passed is False`、`error_count >= 1 and warning_count >= 1`、`codes` 集合相等、`("gender_conflict", "error") in severities`；`test_audit_clean_script_passes`：`passed is True`、`error_count == 0 and warning_count == 0` |
| D · 更新接口 | 分集详摘三种 400；PUT 全量后 live `recent_digests` 为 `[1,2,3]`，而 `snap1.episodes_index == [1]`、`t1.status == "open" and t1.resolved_ep is None`、`all(t.thread_id != "t2" ...)`、`snap1.arc_summaries == []`，`snap2` 为 `[1,2]` / `{"t1","t2"}` / `len == 1`；`recent_digests` 别名生效得 `[1]`，与 `episodes_index` 同传时后者优先得 `[1,2]` |
| B API · refresh | 200；`"崔太守" in present and "恩彗" in present`；`en_hui["aliases"] == ["小彗"] and gender == "female"`；`data["memory_audit"]["episode_no"] == 1`；磁盘 `characters_present` 含崔太守、`all(beat.tts_text is None for beat in on_disk.beats)`；`script_readable.md` 与 `memory_audit.json` 存在；live 记忆体 `>= {"恩彗","崔太守"}` |
| B API · 404 / 读穿 | `test_refresh_unknown_episode_404`；`test_memory_audit_endpoint_readthrough_and_compute`：200 且 `episode_no == 1`；删报告后即时计算仍 200 且含 `"passed"`；删剧本后 404 |

**既有测试同步**

| 文件 | 改动 |
| :--- | :--- |
| `backend/tests/test_memory.py` | `assert character.aliases.count("主角") == 1` → `assert "主角" not in character.aliases` + `assert "登塔者" not in character.aliases`（描述性称呼→正式名的**合并**契约不变，泛称 / 身份词不再进 `aliases`） |
| `backend/tests/test_patch_v419_context_and_scenes.py`、`test_patch_v451_sync_and_throughput.py`、`test_s4_scriptwriter.py` | 各加 `autouse` fixture `_disable_v456_memory_induction`：把 `s4_scriptwriter.synthesize_episode_memory_from_script` 换成「返回 overview」的零 HTTP 桩，保住既有 `call_count` 断言 |
| `backend/tests/test_schemas.py` | `FIELD_LOCKS` 中 `PanelVisionInfo` 字段元组追加 `"timeline_type"`（默认值锁定） |

## 五、兼容性与回滚

**兼容性**

- `timeline_type` 默认 `"present"`、`gender` 默认 `"unknown"`：旧 `vision.json` 与旧 dataclass 位置参数构造全部照旧；
  `test_schemas.py` 的 `FIELD_LOCKS` 把默认值锁进契约。`CharacterReference.gender` 是**末位默认参数**，既有四参数调用不受影响。
- `_merge_characters` 新护栏只在「性别明确冲突」或「新描述含乔装词 / 丢锚点」时生效，正常更新（含 `unknown` 补全）不变。
- `_sync_bible_snapshots` 默认 `sync_characters=True`、其余 `False` → v4.26 既有调用方一个字节不变。
- `write_episode_script(..., induce_memory=True)` 是**行为变更**：Stage 4 每次出稿多一次 LLM 调用；成本敏感场景显式传
  `induce_memory=False`，此时确定性收口仍执行（铁律 6）。refresh 端点会清空全部 `tts_text`（v4.50 铁律）。
- `GET memory-audit` 在读穿路径即时计算且不落盘，不做隐式写。

**回滚**

1. 整体回滚：`git revert ef53b6f`（19 文件一次回退，测试与 prompt 同步还原）。
2. 只关归纳（保护栏）：`write_episode_script(..., induce_memory=False)` 或 CLI 不传该开关——最省事的降级路径。
3. 只关体检落盘：删 `run_stage4` / refresh 里的 `save_model(audit_report, ...)` 两行；`GET memory-audit` 仍即时计算。
4. 只回滚快照同步：`_sync_bible_snapshots(...)` 只保留 `sync_characters=...`、其余三个置 `False`（回到 v4.55 的「只同步角色层」）；
   只回滚泛称拦截：`is_generic_alias_candidate` 第 2、3 层短路成 `return False`（第 1 层保留），仍拦 `主角 / 女主`。

**已知限制**

- 体检判据全是词表 + 启发式（`_GENDER_VISUAL_CONFLICTS`、`_ANCHOR_MARKERS`、`_FLASHBACK_ANCHORS`），会有漏报与误报：它是审核台提示，不是门禁。
- `_coerce_induced_memory` 只做**结构**兜底，不校验内容正确性（内容问题由体检器的 warning 暴露）；refresh 端点未传 `canonicalizer`，与 `write_episode_script` 的 `final_canonicalizer` 路径不完全等价。
- 时空类型依赖识图模型如实标注；模型把闪回格判成 `present` 时护栏无从生效。
