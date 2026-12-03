# PATCH v4.19 —— 识图上下文滑窗 + 语义切幕 + 故事与分镜严对齐

- 基线提交：`032e00b`（v4.18 之后）
- 变更规模：9 个文件，+1403 / −31；后端 `backend/src/stages/s3_vision.py`、`s3b_scenes.py`、`s4_scriptwriter.py`，提示词 `backend/prompts/{scene_split.md(新增 55 行),vision_extract.md,story_draft.md,script_narrate.md}`，前端 `src/components/ConfigDictView.tsx`，新增测试 `backend/tests/test_patch_v419_context_and_scenes.py`（802 行）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v419_context_and_scenes.py`

---

## 一、为什么做这个补丁

v4.18 之前，Stage 3 对每一格画面是**完全孤立**地理解的：一格一张图、一个问题、一份 JSON。
这在条漫这种强连续性载体上有三个结构性缺陷：

1. **说话人无法跨格认定。** 相邻两格是同一场对话，第二格只画了张嘴的侧脸，没有气泡尾巴指向，
   模型只能猜「旁白」或「未知」。上游 `speaker_guess` 一错，下游 `character_unify` 的对齐、
   配音选角、字幕归属全跟着错。
2. **动作因果被切断。** 「A 推开 B」和「B 倒地」是两格，但单格看不出先后，`scene_summary`
   会写成互不相关的事件，`story_draft` 再把这堆孤立事件串成故事的难度指数级上升。
3. **切幕是「按区间规则均分」，不是「按叙事语义」。** 旧 `auto_build_storyboard` 把可用格
   按固定算法切成若干幕，切点不落在真实的「地点切换 / 时间跳跃 / 闪回 / 冲突转换」上。
   结果就是分镜页里常见的「一半对话被劈成两幕」「回忆插叙和现实滑到一起」。

再叠加一层：4B 写稿时「第几章对应第几幕」是软的——`story_draft` 产出的章节数与幕数一旦不等，
`_pair_chapters_with_scenes` 用区间重叠去猜配对，很可能第 2 章的故事配到第 3 幕的分镜，
旁白讲的内容和画面完全错位。

本补丁针对性地补三块：

| 问题 | v4.18 行为 | v4.19 行为 |
| :--- | :--- | :--- |
| 说话人 / 动作跨格追踪 | 单格孤立理解 | 每格附带前一格 + 后一格参考图（640px 上下文滑窗），不增加 LLM 调用次数 |
| 过渡空页相邻 | 邻格直接取隔壁文件 | 跨过渡空页不串格，提示词明说「本格没有可用的邻格参考图」 |
| 切幕 | 按格数区间均分 | 由 `scene_split.md` 让模型按语义切，代码负责修补（丢编造 / 裁重叠 / 补漏格） |
| 章节与幕配对 | 区间重叠软配对 | 章节数 == 幕数时**逐幕一一对应**并钉死 `panel_hint_range` |
| 长条格 | 640px 宽、3200px 高上限 | 896px 宽、3840px 高上限（长条图文字可读性） |

---

## 二、铁律

1. **邻格只做参考，不许污染当前格。** `NEIGHBOR_RULE_TEXT` 必须出现在每个带邻格的提示词里：
   「仅用于追踪说话人延续与动作因果，禁止将邻格画面或台词写入当前格 JSON。」
2. **滑窗不增加成本。** 每格仍然只调用视觉模型一次；邻格只是同一条消息里多挂两张小图。
3. **过渡空页是硬边界。** 空镜（`blank_ids`）既不调模型，也不能被当成邻格参考；
   跨过空页去取「隔壁」会把两个不相干的场景缝在一起。
4. **模型输出必须被修补，不能被信任。** 语义切幕的 `panel_ids` 允许模型编造、漏格、重叠，
   代码必须修补；修不好就整体回退到规则切幕，绝不允许产出「有格没被任何一幕覆盖」的分镜。
5. **人工编排的数据一个字都不能动。** `source == "human"` 的 `storyboard.json` 在任何路径下
   （包括 `reset=True`）都不允许被重写，且不允许触发任何模型调用。
6. **章节数与幕数相等时，必须一一对应。** 不允许再走区间重叠配对，且必须把每一章的
   `panel_hint_range` 钉成对应幕的首格 / 末格。

---

## 三、实现细节

### Part 1：Stage 3 上下文滑窗（`backend/src/stages/s3_vision.py`）

新增常量：

```python
NEIGHBOR_MAX_EDGE = 640   # 邻格参考图长边；当前格主图仍 1280px
NEIGHBOR_RULE_TEXT = "仅用于追踪说话人延续与动作因果，禁止将邻格画面或台词写入当前格 JSON。"
```

新增辅助函数：

- `_last_sentence(text)`：按 `[。！？!?\n]+` 切分取最后一句，用于长条格分片的 `carry_summary`。
- `_neighbor_reference_label(kind, panel_id)`：生成「前一格参考图 · p_003」这种文字标注。
- `_neighbor_context_block(*, prev_panel_id="", next_panel_id="", extra="")`：渲染
  `{{NEIGHBOR_CONTEXT}}` 模板变量。两个邻格都没有时，兜底输出
  「本格没有可用的邻格参考图（相邻是过渡空页，或本格是话首/话尾）」——这句话让模型知道
  「这里是边界」，而不是以为「邻格内容为空」。
- `_neighbor_reference_parts(prev_image_path, next_image_path)`：为每个存在的邻格追加
  `ContentPart(type="text", text=标注)` + `ContentPart(type="image_url", image_url=640px data_url)`；
  单张读取失败则跳过该邻格，不中断整格分析。
- `_neighbor_paths(paths, blanks)`：为每格算出 `(prev_path, next_path)`，取前格时要求
  `ids[index-1] not in blanks`，取后格同理。**这是「不跨空页」的实现点。**

`analyze_panel` 签名扩为：

```python
async def analyze_panel(
    ...,
    prev_image_path: Path | None = None,
    next_image_path: Path | None = None,
) -> PanelVisionInfo:
```

消息拼装从「prompt + 当前主图」变为：

```python
content = [
    ContentPart(type="text", text=prompt),
    ContentPart(type="image_url", image_url=data_url),        # 当前格，1280px
    *_neighbor_reference_parts(prev_image_path, next_image_path),
]
```

`_analyze_tall_panel` 同步扩参：从第 2 片起，`extra` 里携带两样东西——
「上一片（同一格第 {tile.index} 片）末尾摘要」与「上一片最后一位说话人」；
每片完成后用 `carry_summary=_last_sentence(scene_summary)`、
`carry_speaker=dialogues[-1]["speaker_guess"]` 滚动更新。长条格内部因此也是滑窗的。

`extract_episode_vision` 接线：

```python
neighbors = _neighbor_paths(paths, blanks)
...
prev_path, next_path = neighbors.get(panel_id, (None, None))
return await analyze_panel(..., prev_image_path=prev_path, next_image_path=next_path)
```

`blanks` 里的面板仍然走「不调模型、直接占位」的早退分支（`is_transition_blank=True`、
`non_story_type="transition_blank"`），它们的邻格身份也不成立。

### Part 2：语义切幕（`backend/src/stages/s3b_scenes.py`）

提示词与常量：

- 新增 `SCENE_SPLIT_PROMPT_FILENAME = "scene_split.md"`。
- `MIN_SEMANTIC_SCENES = 3`、`MAX_SEMANTIC_SCENES = 10`——模型给的幕数越界即视为不可用。
- `_RECAP_CHARACTER_BLOCK`：把 Layer 1 角色名单注入整幕复核提示词，要求「一律使用上面的角色本名」
  「关键原话必须写明归属到具体角色名下（例：恩彗：“……”）」。
- `_recap_prompt(characters)`：`format_character_block` 为空时**返回原 `_RECAP_PROMPT` 一字不差**
  （保证没有角色名单时的提示词与 v4.18 完全一致）。

新增函数：

| 函数 | 职责 |
| :--- | :--- |
| `_usable_panel_sequence(vision)` | 取出可参与分幕的格（剔除过渡空页等） |
| `_format_digest_line(panel)` | 单行摘要：`- p_x \| 地点：… \| 摘要：… \| 对白：speaker：“text”` |
| `_build_panel_digest(vision)` | 拼出全话 digest；过渡空页渲染成 `──── 过渡空页（p_x）：这里是可能的场景分隔线 ────`，且不进入任何幕 |
| `_parse_scene_groups(content)` | 解析 `{"scenes":[{"title","location","panel_ids"}]}`，异常返回 `None` |
| `_repair_scene_groups(groups, ordered_ids)` | 见下 |

`_repair_scene_groups` 的修补规则（这是「不许模型产出脏数据」的核心）：

1. 丢掉编造的 panel_id（不在 `ordered_ids` 里）与重复 id；
2. 按每组的首个面板在 `ordered_ids` 中的位置排序；
3. 与前一组重叠的部分裁掉；
4. 被前一组完全覆盖的组整个丢弃；
5. 组与组之间的间隙并入后一组；
6. 话首 / 话尾漏掉的格并入首组 / 末组；
7. 修补后仍无法得到合法结果 → 返回 `None`。

```python
async def semantic_build_storyboard(
    client,
    *,
    episode_id: str,
    vision: VisionWindowOutput,
    model: str = "",
    template: ... = None,
) -> EpisodeStoryboard:
```

回退条件（任一命中即 `auto_build_storyboard(...)`）：`client is None`、`model` 为空、
没有可用格、模板缺失、调用抛异常、JSON 解析失败、`_repair_scene_groups` 返回 `None`、
幕数不在 `[MIN_SEMANTIC_SCENES, MAX_SEMANTIC_SCENES]`。所有回退分支都往 stderr 打印原因。

成功路径：每幕 `_build_scene(index, panel_ids, panels)`，`location` 取模型值，
`title = _scene_title(index, location)`，组装成
`EpisodeStoryboard(episode_id=..., source="auto", scenes=scenes)`，最后 `suggest_storyboard_bgm`。

整幕复核的带宽：`enrich_storyboard_with_vision(..., characters=())` 里，长条图宽度从 640 提到 **896**，
高度上限从 3200 提到 **3840**；`_RECAP_CHARACTER_BLOCK` 只在 `characters` 非空时拼入。

新增统一入口：

```python
async def resolve_or_build_storyboard(
    client, *, episode_id, vision, storyboard_path,
    model="", reset=False, template=None,
) -> EpisodeStoryboard:
```

判定顺序：磁盘上 `source == "human"` → **永不覆写**（连 `reset=True` 也不行）；
`reset=False` 且已有 auto 分镜 → 返回既有；否则 `semantic_build_storyboard(...)` 并落盘。

### Part 3：故事与分镜严对齐（`backend/src/stages/s4_scriptwriter.py`）

- `write_episode_script` / `run_stage4` 不再直接调 `load_or_build_storyboard`，
  而是 `await s3b_scenes.resolve_or_build_storyboard(client, episode_id=..., vision=...,
  storyboard_path=..., model=story_model or model, reset=reset_storyboard)`。
- `enrich_storyboard_with_vision` 的调用补上 `characters=getattr(context, "characters", ()) or ()`。
- 章幕配对改为：

```python
if len(chapters) == len(active_scenes):
    pairs = {index: index for index in range(len(chapters))}
    # 逐幕把 chapters[index].panel_hint_range 钉成
    # (scene.panel_ids[0], scene.panel_ids[-1])，用 model_copy(update=...)
else:
    pairs = _pair_chapters_with_scenes(chapters, active_scenes)   # 旧逻辑保留
```

`_pair_chapters_with_scenes`（区间重叠配对）只在章节数 ≠ 幕数时兜底，
测试 `test_pair_chapters_with_scenes_semantics_preserved` 钉住它的原有语义。

### Part 4：提示词（`backend/prompts/`）

- `vision_extract.md`：新增「## 邻格上下文」与 `{{NEIGHBOR_CONTEXT}}` 占位；
  `scene_summary` 改为「35~80 字，写清地点空间 + 主语 + 动作方向/对象 + 神态」；
  新增硬约束第七条：邻格只作参考，严禁写进本格 JSON。
- `story_draft.md`：强调第 i 章 = 第 i 幕、章节数必须等于幕数、
  `panel_hint_range` 取对应幕的首格 / 末格。
- `script_narrate.md`：新增「本稿只做三件事（忠实正文 / 精准顺序匹配 / 中文双引号拆句）」；
  `emotion_instruction` 改为可选省略字段（全话 0~6 处）；补充候选图精准匹配要求。
- `scene_split.md`（新增 55 行）：四类切幕依据——真实地点切换、时间跳跃、闪回回忆、冲突转换；
  明确禁止：连续对话硬切、按格数均分、把过渡空页算进幕、漏格或重复；
  输出格式钉死为 `{"scenes":[{"title","location","panel_ids"}]}`。

### Part 5：前端

`src/components/ConfigDictView.tsx` 视觉模型下拉新增 `deepseek-v4.1-flash-1017`
（百炼多模态，用于与 qwen 系列做识图对比测试）。纯选项增补，不改变默认值。

---

## 四、验收与测试覆盖

测试文件：`backend/tests/test_patch_v419_context_and_scenes.py`（802 行，13 个用例）。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_s3_neighbor_window_attaches_640px_neighbors` | 3 格共 3 次调用；p_001 消息里 2 张图、p_002 3 张图、p_003 2 张图；每格第 0 张是主图 `_MAIN_SIZE`、其余是 `_NEIGHBOR_SIZE`（640）；中间格提示词同时含「前一格」「后一格」与 `NEIGHBOR_RULE_TEXT` |
| `test_s3_blank_page_blocks_neighbor_reference` | 相邻是过渡空页时该格只有 1 张图，提示词含「没有可用的邻格参考图」且**不含** `NEIGHBOR_RULE_TEXT` |
| `test_s3_single_panel_keeps_single_call_and_single_image` | 单格场景：1 次调用、1 张图、输出 `["p_001"]` |
| `test_vision_prompt_template_has_neighbor_placeholder` | 模板内含 `{{NEIGHBOR_CONTEXT}}`、`"35~80 字"` 等必需占位符 |
| `test_semantic_build_storyboard_parses_and_repairs_ranges` | 3 幕、`source == "auto"`、拍平后恰好是 `p_001…p_008` 且不含 `p_009`；每幕 `enabled is True`、`title.startswith(f"第 {scene.scene_index} 幕")`；切幕提示词含面板 id 与「过渡空页」 |
| `test_semantic_build_storyboard_falls_back_to_auto_on_bad_output` | 模型返回脏 JSON 时回退，`source == "auto"`，幕区间来自规则切幕 |
| `test_semantic_build_storyboard_falls_back_when_ranges_unusable` | 修补失败（越界 / 全脏）时同样回退 |
| `test_resolve_or_build_storyboard_never_overwrites_human_edits` | `source == "human"`、标题保持「人工第一幕」、`client.calls == []`、`storyboard_path.read_bytes() == before`（文件字节不变） |
| `test_resolve_or_build_storyboard_keeps_existing_auto_board` | 已有 auto 分镜原样返回（`[["p_001","p_002"]]`），`client.calls == []` |
| `test_enrich_storyboard_uses_896_strip_and_character_names` | 1 次调用；长条图尺寸 `896 × ≤3840`；提示词含角色名「小白」与「角色本名」；`enriched.scenes[0].visual_recap` 被写回 |
| `test_enrich_storyboard_without_characters_keeps_base_prompt` | 无角色名单时提示词**不含**「角色本名」 |
| `test_stage4_locks_chapters_to_scenes_one_to_one` | 两幕各写一次 4B（`len(narrate_prompts) == 2`）；第一幕的章节段落只含 `_PROSE_ONE`、第二幕只含 `_PROSE_TWO` |
| `test_pair_chapters_with_scenes_semantics_preserved` | `_pair_chapters_with_scenes` 返回 `{0: 0, 1: 1}`（旧语义未被破坏） |

完整验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v419_context_and_scenes.py
.venv/bin/python -m pytest -n auto -m "not slow"
.venv/bin/python -m pytest -n auto --dist loadfile
cd .. && npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
```

---

## 五、兼容性与回滚

### 兼容性

- **日志与产物位置不变**：`storyboard.json`、`vision.json`、`audio_manifest.json` 路径与格式不变；
  新增的只有 `EpisodeStoryboard.source` 的取值分布（仍然只有 `human` / `auto`）。
- **可选参数全部带默认值**：`analyze_panel` / `_analyze_tall_panel` 的新参数默认 `None`，
  `enrich_storyboard_with_vision(characters=())` 默认空；旧的直接调用方（脚本、测试）不受影响。
- **无角色名单时提示词与 v4.18 字节一致**：`_recap_prompt(())` 返回原 `_RECAP_PROMPT`，
  这一条是 `test_enrich_storyboard_without_characters_keeps_base_prompt` 钉住的。
- **成本**：视觉模型调用次数不变（每格一次），但单次请求的图片数从 1 涨到最多 3，
  token 消耗上升；长条格整幕复核从 640 提到 896 也涨 token。
- **行为变化**：分镜页的幕数与幕边界会变——这是目的，不是回归。已有人工编排不受影响。

### 回滚

`git revert c19f90f`。

回滚后需要注意：

1. 已有 `storyboard.json` 保持原样，但新跑的一话会回到「按区间均分」的切幕，
   幕数与本次产出的分镜不一致；如果同一话已经按语义切幕出过片，回滚后重跑会出现分镜页跳变。
   需要保持一致性时，建议回滚前把该话 `storyboard.json` 手工标 `source: "human"`。
2. 邻格参考消失后，跨格说话人认定回到单格推断，`character_unify` 的告警会变多。
3. `_recap_prompt` 的角色名单注入失效，整幕复核可能重新出现「旁白无主」的句子。
