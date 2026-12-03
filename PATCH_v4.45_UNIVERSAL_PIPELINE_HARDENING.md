# PATCH v4.45 —— 通用流水线加固（开放世界实体 + 视觉/语义双通道 + 话轮状态机 + S2 几何）

- 基线提交：`8d26d83`（PATCH v4.44）
- 变更规模：1 个 commit `7839b09`，11 个文件 +1322 / −32（后端 7 个、测试 3 个、前端 1 个）
- 验收命令：`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile` · `cd backend && /opt/homebrew/bin/ruff check src tests` · `npx tsc --noEmit` · `npm run build`

---

## 一、为什么做这个补丁

v4.44 之前，S2/S3/S3b/S4 里散落着一批**只对某部作品成立**的假设，一旦换作品或换话次就成片质量塌方：

| 症状 | 根因 | v4.45 的修法 |
| :--- | :--- | :--- |
| 新作品第一话就把「恩彗」「道振」之类的旧角色名往画格上套 | `_RECAP_PROMPT` 里写死了具体作品剧情举例（谁打谁 / 谁在火中倒下） | 提示词改为纯结构化因果提问，并引入匿名占位与开放世界归属规则 |
| 没有人物、但有爆炸喊话框的画格被当成「纯文字卡」整格丢掉 | `is_text_only_card` 只认「对话气泡」，不认「绘制载体」 | 新增 `_has_drawn_panel_carrier` 判据，喊话载体 / 绘制边框一律保留进视觉池 |
| 被剔除的字卡文字（「三年后」）彻底丢失，解说出现时间断层 | 视觉池与语义通道耦合在同一个 `panels` 列表里 | 新增「画外语义通道」，字卡文字按分镜序号挂到相邻有效分镜的上下文 |
| 「他心想：“我不该来。”」单句混写与两句拆分产出说话人完全不同 | 缺少跨 Beat 的话轮状态，心理独白会被上一句的说话人污染 | 新增 `apply_dialogue_turn_state_machine`（NARRATION / THOUGHT / SPEECH 三态） |
| 同一条分隔带被三路信号各报一次切点，切出 5~6 像素的薄片废格 | 切点直接 `sorted(set(cuts))`，没有按最小间距聚类 | `_cluster_cut_points` 一维聚类，同一条带只切一刀 |
| 闭合外框的矮格被 SFX 碎片合并逻辑吸收掉 | 合并只按高度判断，不认漫画闭合边框 | 传入整幅画布时，闭合外框块既不被吸收也不当合并目标 |

四条主线**都不针对任何单部作品或单话例句特化**，是面向全品类、全话次的系统性升级。

---

## 二、铁律

1. **平台噪声边界不动**：`copyright_notice` / `promo_banner` / 纯章节标题条既不进画面池、也不进语义通道；v4.20 的「粉色标题条必须剔除」契约 100% 保持。
2. **字幕与送音双文本不得合并**：话轮状态机只改 `speaker_role` / `speaker_gender` / 内部 `turn_state`，一个字都不碰 `narration_text` / `tts_text`。
3. **匿名绝不回退主角声线**：性别判不出的匿名说话人一律退回 `narrator` + `unknown`，宁可读成旁白，也不让路人抢主角的音色。
4. **向后兼容优先**：`apply_dialogue_speaker_inheritance` 保留公开签名；`merge_sfx_fragment_blocks(image=None)` 行为与 v4.44 完全一致。
5. **只改草稿、不动媒体链路**：本补丁不触碰 S5 合成、S6 时间轴、S7 渲染。

---

## 三、实现细节

### Part 1：开放世界实体识别（S3b / S4）

`backend/src/stages/s3b_scenes.py`：

- `_RECAP_PROMPT` 的因果提问改写为「（动作发起方、动作对象、状态或空间变化，以及最终定格的关键人物）？」——原来那句含具体人物名的举例被整段删除。
- `_RECAP_CHARACTER_BLOCK` 从封闭世界改为开放世界，四条归属规则：
  - 只有外貌 / 服装 / 连续上下文与 Layer 1 档案**明确吻合**时才用角色本名；
  - 外貌冲突、身份未揭晓、本话新出场的实体，改用匿名占位「未登记男性 / 未登记女性 / 神秘角色」；
  - 原话归属写「未知角色：……」；
  - 已登记角色的因果关系照常写清（不因匿名化而丢失叙事线）。
- 新增 `_RECAP_OPEN_WORLD_BLOCK`：无角色档案时注入同口径的三条规则；`_recap_prompt(characters=())` 在无档案时返回 `_RECAP_PROMPT + "\n\n" + _RECAP_OPEN_WORLD_BLOCK`。

`backend/src/stages/s4_scriptwriter.py` 的匿名路由：

- `_GENDER_BY_ROLE_SLOT` 补 `male_supporting` / `male_mature` / `female_supporting` / `female_antagonist`。
- `_ANONYMOUS_SPEAKER_MARKERS`（未登记 / 未注册 / 未识别 / 未确认 / 神秘角色 / 未知角色 / 匿名角色 / `unknown_role` / `anonymous`）。
- `_ANONYMOUS_ROLE_SLOTS = {"male": "male_supporting", "female": "female_supporting"}`。
- `is_anonymous_speaker_role(role)` / `_anonymous_role_gender(role)`（含「女」→ female，含「男」→ male）。
- `route_anonymous_speaker_beats(beats)`：按性别分发到通用配角槽位，性别判不出退回 `narrator` / `unknown`，`narrator` 原样不动。

配套槽位：`backend/src/stages/s5_tts.py` 的 `_SLOT_GENDER` 补 `male_supporting: male`、`female_supporting: female`；`backend/src/core/character_unify.py` 的 `_GENERIC_ROLE_NAMES` 补这两个槽位名（避免通用槽位被当成角色本名建档）。

### Part 2：视觉池与语义通道解耦（S3 / S4）

`backend/src/stages/s3_vision.py` 三组标记 + 一个新判据：

```python
_TEXT_CARD_SHOUT_CARRIER_MARKERS   # 爆炸框 / 锯齿框 / 喊叫框 / 呐喊框 / 放射线 / 冲击框 / 强调框 …
_TEXT_CARD_DRAWN_FRAME_MARKERS     # 分格线 / 分镜边框 / 画框 / 手绘边框 / 粗黑边框 / 闭合边框 …
_NO_DRAWN_FRAME_MARKERS            # 无边框 / 没有边框 / 无画框 / 无分格线 / 未绘制边框 / 无外框 …
def _has_drawn_panel_carrier(summary: str) -> bool
```

判定顺序：① 出现喊话载体 → `True`；② 未声明「无边框」且出现绘制边框 → `True`；③ 明说无气泡 → `False`；④ 否则看气泡标记。`is_text_only_card` 的第 3 步从「只认气泡」改成 `if _has_drawn_panel_carrier(summary): return False`。

`backend/src/stages/s4_scriptwriter.py` 的画外通道：

- `OFF_CAMERA_NOTE_HEADER` =「【画外转场/系统文字参考（已从画面剔除，请自然融入相邻镜头解说，严禁把其 panel_id 写入 target_panel_ids）】」。
- `_TEXT_CARD_CONTENT_MARKERS`（写着 / 写有 / 显示 / 内容为 / 文字为 / 文案为 / 上写）、`_OFF_CAMERA_TEXT_MAX_CHARS = 160`、`_PLATFORM_NOISE_TYPES = {"copyright_notice", "promo_banner"}`。
- `_text_card_text_content(panel)`：优先拼 `dialogues` 文本，否则从摘要的「写着」等标记之后截取。
- `collect_off_camera_text_notes(all_panels, ordered_panel_ids)`：跳过平台噪声；有效分镜设为锚点并把 pending 归位；字卡文字挂到 `last_anchor`，无锚点则 pending，最后兜底挂 `ordered[0]`。
- `_off_camera_notes_block(notes, panel_ids)`：生成「- 与 {panel_id} 相邻、已从画面剔除的文字：{text}」。

接线：`_write_narration_chapter(..., style_profile=None, off_camera_notes="")`，把 `scene_directives + "\n" + off_camera_notes` 拼进提示词；分片的两条递归路径都透传；`write_episode_script` 收集整话画外块追加到 4A 的 `storyboard_constraints`，每幕窗口单独传一份。**提示词显式禁止**把画外分镜的 `panel_id` 写回 `target_panel_ids`。

### Part 3：跨 Beat 话轮状态机（`backend/src/core/normalize.py`）

```python
TURN_STATE_NARRATION / TURN_STATE_THOUGHT / TURN_STATE_SPEECH
DIALOGUE_TURN_STATES
TURN_LEAD_ENDINGS = ("：", ":", "——")
SPEECH_LEAD_KEYWORDS   # 30 个说话动词：说道/说/开口/问道/问/答道/回答/回应/喊道/喊/叫道/叫/
                       # 吼道/吼/骂道/骂/低语/低声/喃喃/嘟囔/嘀咕/念道/笑道/冷笑/叹道/插嘴/补充/吩咐/命令/宣布
_TURN_NAME_STOP_HEADS  # 他她它我你咱众有两三旁白解说声音
_TURN_NAME_HEAD_RE = re.compile(r"^[\u4e00-\u9fff]{2,4}")
```

- `_turn_character_tables(characters)`：两遍 getattr 鸭子类型（不依赖 schemas），产出「姓名/别名 → 规范名」与「规范名 → 性别」。
- `_turn_speaker_from_lead(lead, alias_to_name)`：先匹配已登记本名 / 别名；否则取开头 2/3/4 字候选，且其后必须出现说话动词。
- `apply_dialogue_turn_state_machine(beats, *, characters=()) -> list[dict]`：
  - 上一条是 narrator、以 `TURN_LEAD_ENDINGS` 收尾、且 `is_psychological_lead` → 下一条**纯引号** beat 强制 `narrator` + `unknown` + `THOUGHT`，并清空 `prev_speaker`；
  - 显式开口引导（说话动词 + 明确角色名）→ 下一条未标角色的纯引号 beat 继承该角色并置 `SPEECH`；
  - `turn_state` 作为内部字段写回，`normalize_script_payload` 白名单不含它，**不落盘**。
- `resolve_dialogue_speaker_inheritance`：遇 `turn_state == thought` 时清零 `last_speaker` / `last_gender` / `last_panel_index` 后 `continue`——心理独白既不被上一句覆盖，也不污染后续对白。

S4 管道统一顺序：混排句拆分 → 相邻去重 → **话轮状态机（先锁心理）** → 说话人继承 → 匿名路由。主流程与补写流程都在 `deduplicate_adjacent_beats` 之后、`apply_dialogue_speaker_inheritance` 之前插入状态机调用，最后 `merged_beats = route_anonymous_speaker_beats(merged_beats)` 回写 `payload["beats"]`。这样「单句混写」与「两句拆分」产出完全一致。

### Part 4：S2 通用几何 / 形态学加固（`backend/src/stages/s2_segmenter.py`）

- `_cluster_cut_points(cuts: list[int], *, min_distance: int) -> list[int]`：去重排序后按「与上一元素差 < `cluster_gap`」聚组，组内取均值四舍五入。多路切缝信号（白带 / 单色带 / 暗色过渡带）对同一条分隔带各报一次时被收成一刀。`cut_atomic_blocks` 里的 `sorted(set(cuts))` 换成 `_cluster_cut_points(cuts, min_distance=gap)`。
- `merge_sfx_fragment_blocks(..., img_width, *, image=None, fragment_height_ratio=SFX_FRAGMENT_MAX_HEIGHT_RATIO, gap_ratio=..., max_height_ratio=...)`：
  - 内嵌 `_is_protected(block)` 用 `has_closed_border_frame(gray[top:bottom])` 判定；
  - 碎片段两端都跳过受保护块；`merged[-1]` 受保护时不并入；
  - 传入 `image` 时，合并后对每块跑 `_trim_uniform_edges(gray[top:bottom], margin=PANEL_WHITE_MARGIN_PX)` 并回填绝对坐标；
  - `image=None` 时行为与 v4.44 完全一致（legacy 合并路径）。
- `segment_episode` 的调用改为 `merge_sfx_fragment_blocks(blocks, img_width=canvas_width, image=canvas)`。

### Part 5：前端 Studio 全话批量审校栏（`src/components/EpisodeStudioView.tsx`）

「解说与多音字审核」Tab 顶部新增可折叠面板「全话批量核查与替换」（Wand2 图标）：

- `BULK_ROLE_UNMARKED = '__unmarked_speaker__'`；state：`bulkBarOpen` / `bulkFind` / `bulkReplace` / `bulkScope('narration'|'tts'|'both')` / `bulkRoleFrom` / `bulkRoleTo` / `bulkNotice`。
- `pronunciationHits`（useMemo）：按 `resolveSpokenText` 口径统计「命中 N 句 · M 条规则」，并提供「跳到第一处」。
- `applyBulkReplace`：字面量 `split/join`，作用域可选仅字幕 / 仅送音 / 两者，改完 `markTableDirty()`——字幕与送音严格分离。
- `applyBulkSpeaker`：按 `speaker_role` 匹配（「未标记」= 空串），改角色时同时清掉该句 `voice_override`。

只改草稿；保存与「从 S5 重跑配音」仍走原命令栏流程；未触碰 `SfxLibraryView`、行内 `[sfx:key]` 编辑器与 v4.44 的 Scene 级「压缩连招」。

### 改动文件清单（`7839b09`）

| 文件 | 规模 | 职责 |
| :--- | ---: | :--- |
| `backend/src/core/normalize.py` | +237 | 话轮状态机（三态常量 + 两个判定函数 + 状态机主函数） |
| `backend/src/stages/s4_scriptwriter.py` | +263 | 画外语义通道、匿名说话人路由、状态机接线 |
| `backend/src/stages/s2_segmenter.py` | +83 | 切点聚类、闭合外框块保护、边缘回填 |
| `backend/src/stages/s3_vision.py` | +50 | 绘制载体判据 `_has_drawn_panel_carrier` |
| `backend/src/stages/s3b_scenes.py` | +37 | 开放世界提示词与匿名占位规则 |
| `backend/src/stages/s5_tts.py` | +3 | 通用槽位性别映射 |
| `backend/src/core/character_unify.py` | +4 | 通用槽位名不建档 |
| `src/components/EpisodeStudioView.tsx` | +282 | 全话批量核查与替换栏 |
| `backend/tests/test_patch_v445_*.py` | +335 | 本次 16 例 |
| `backend/tests/test_patch_v438_sfx_library.py` / `test_patch_v442_sfx_explorer.py` | +60 | fixture 隔离补强 |

---

## 四、验收与测试覆盖

测试文件 `backend/tests/test_patch_v445_universal_pipeline_hardening.py`（335 行，16 例），四组契约：

**开放世界实体（3 例）**
- `test_recap_prompt_has_no_domain_specific_examples`：`s3b_scenes._recap_prompt()` 不含「恩彗 / 道振 / 谁打谁 / 谁抓住谁 / 谁在火中倒下 / 最后露脸的是谁」，含「动作发起方、动作对象、状态或空间变化」「不要臆测、也不要虚构人物姓名」。
- `test_recap_character_block_allows_anonymous_placeholders`：含「未登记男性 / 未登记女性 / 神秘角色 / 未知角色」「角色本名」，不含「一律使用」。
- `test_anonymous_speaker_never_falls_back_to_protagonist_voice`：未登记男性 → `male_supporting`/male，未登记女性 → `female_supporting`/female，未知角色 → `narrator`/unknown，`narrator` 不变。

**视觉 / 语义双通道（4 例）**
- `test_shout_carrier_panel_stays_in_visual_pool`：爆炸喊叫框 + 台词，`s3_vision.is_text_only_card` 判 `False`，`s3b_scenes._is_usable_panel` 判 `True`。
- `test_pink_chapter_title_strip_is_still_stripped`：粉色标题条仍 `True` / 不可用；`include_text_cards=True` 时才可用（v4.20 契约未破）。
- `test_off_camera_notes_carry_text_but_not_panel_id`：`collect_off_camera_text_notes` 返回 `{"p_010": ["三年后"]}`，`copyright_notice` 不进；`_off_camera_notes_block` 以 `OFF_CAMERA_NOTE_HEADER` 开头、含「严禁把其 panel_id 写入 target_panel_ids」；无窗口返回 `""`。
- `test_off_camera_notes_skip_text_cards_far_from_any_panel`：无有效分镜 → 空 dict / 空串。

**话轮状态机（4 例）**
- `test_psychological_lead_locks_thought_for_single_and_split_forms`：单句「他心想：“我不该来。”」经 `split_mixed_quote_beats` 与两句拆分后，`apply_dialogue_turn_state_machine` 结果 shape 相等；首条 narration、末条 thought、`speaker_role="narrator"`、`speaker_gender="unknown"`。
- `test_thought_turn_does_not_pollute_speaker_inheritance`：THOUGHT 的 b3 不出现在 `resolve_dialogue_speaker_inheritance` 结果，b4 不继承「道振」。
- `test_explicit_speech_lead_binds_next_untagged_quote`：「道振说：」+「“滚出去。”」→ speech、`speaker_role` 为道振。
- `test_plain_narration_stays_narration`：普通叙述保持 narration 不变。

**S2 几何（5 例）**
- `test_nearby_cuts_merge_into_single_cut`：`_cluster_cut_points([100,110,300,305,309,700], min_distance=20) == [105,305,700]`。
- `test_cluster_cut_points_keeps_far_cuts`：`[50,90,130]` 不变。
- `test_closed_border_short_block_survives_fragment_merge`：闭合外框 150:250 块保留，`protected[1] == (150,250)`；不传 image 时 legacy 合并为 `[(0,250)]`。
- `test_frameless_fragment_still_merges_with_image`：无框碎片仍被合并。
- `test_merge_signature_stays_backward_compatible`：`[(0,600),(600,610)]` → `[(0,610)]`。

**测试 fixture 隔离补强**（顺带修了 v438 / v442 两条陈旧断言）：`client` fixture 统一把工作区指向临时目录，同时替换 `s7_renderer`、`web.server` 与 `core.config` 三处 `assets_root`，并清空 `normalize._SFX_REGISTRY_CACHE`——本机自建的自定义音效（`custom_sfx.json`）不再混进 `/api/sfx-library` 的条目数（此前 24 → 26）。

**交付验证结果**：`pytest -n auto --dist loadfile` → 1318 passed；`ruff check src tests` → All checks passed；`npx tsc --noEmit` 零错误；`npm run build` 通过。

---

## 五、兼容性与回滚

**兼容性**

- S2：`merge_sfx_fragment_blocks` 的 `image` 是可选关键字参数，缺省走 v4.44 的 legacy 合并；`_cluster_cut_points` 在无同名切点时不改变切点集合。
- S4：`apply_dialogue_speaker_inheritance` 签名与语义未变（只多了 THOUGHT 清零分支）；`turn_state` 不落盘，旧剧本读回不受影响。
- S3b：`_recap_prompt()` 增加可选 `characters` 参数；无档案时注入开放世界块，等同于旧提示词的「无档案」路径。
- 前端：批量栏默认折叠，不改变既有 Tab 的任何默认交互与快捷键。
- 平台噪声边界（`copyright_notice` / `promo_banner` / 章节标题条）完全未变。

**回滚**

本补丁是单 commit，整体回滚即可：

```bash
git revert 7839b09 --no-commit
```

需要局部回滚时的边界：

- 只要「S2 不切薄片」：单独删 `_cluster_cut_points` 调用，改回 `sorted(set(cuts))`——`image` 保护参数可独立保留。
- 只要「喊话格不被丢」：删 `is_text_only_card` 里的 `_has_drawn_panel_carrier` 分支即可，画外通道与状态机不受影响。
- 回滚后必须重跑 S2（切分）与 S4（剧本）两级产物，再重跑 S5~S7；只重跑 S5 会读到旧说话人分配。

**已知限制**

- 匿名路由只按性别分流到两个通用槽位，同话出现多个匿名男性时共用同一条声线（尚未做「按话内序号分批」）。
- 话轮状态机只在「上一条以：/—— 收尾 + 心理引导」这一种模式下锁 THOUGHT；引导句与引号句之间插入别的叙述句时不触发。
- `_has_drawn_panel_carrier` 依赖视觉模型对摘要的文字描述，模型没提及载体时会退回旧判据。
