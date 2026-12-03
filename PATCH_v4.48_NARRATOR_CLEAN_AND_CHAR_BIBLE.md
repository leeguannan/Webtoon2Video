# PATCH v4.48 —— 旁白去语气词与句中停顿（保留 [sfx:key]）+ 跨话记忆库自动记录新角色

- 基线提交：`4672eef`（v4.47f 修复）
- 变更规模：1 个 commit `81c987f`，11 个文件 +996 / −22（后端 4 个、提示词 3 个、测试 2 个、前端 2 个）
- 验收命令：`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile` · `cd backend && /opt/homebrew/bin/ruff check src tests` · `npx tsc --noEmit` · `npm run build`

---

## 一、为什么做这个补丁

v4.47 把 AI 校正与全参数表现力补齐之后，两个此前被掩盖的问题浮上来：

| 症状 | 根因 | v4.48 的修法 |
| :--- | :--- | :--- |
| 旁白开始「叹气」「停顿两秒」，听起来像角色在念台词，解说节奏全乱 | v4.47 只拦了旁白的 `emotion` 与 `voice_effect`，**`tts_text` 与 `pause_after_ms` 对旁白仍然开放**，AI 会把语气标签与停顿标签塞进旁白句 | 校正器、S5、提示词三层同时收紧：旁白只保留 `[sfx:key]` 与 `motion`、`sfx` 两个通道 |
| 老工程（v4.47 前落盘的剧本）不重跑 S4 就会一直念旧标签 | 只改了生成端，没有兜底播放端 | S5 在 `build_spoken_text` 之前就地净化，老剧本也能干净出声 |
| 第 8 话新登场的「金秘书」永远进不了人物档案，第 12 话她再出场时性别/外貌全丢 | `character_updates` 只记「已有角色的新变化」，**首次登场的具名新角色没有任何地方建档**，S4 与 S5 拿到的是空档案 | S4 在写剧本时补录漏记的新角色；`/api/config` 保存时把补录同步进 `story_bible.json` 与按话快照；再给一个零 LLM 成本的「从剧本补扫角色」按钮，把历史话次一次性补齐 |

---

## 二、铁律

1. **旁白不做表演**：`speaker_role ∈ {narrator, 旁白, 解说, 讲解者, ""}` 的句子，`tts_text` 只允许出现 `[sfx:key]`，语气标签 `(sighs)` 等与 `<#0.4#>` 停顿标签一律清除；`emotion` / `tts_sound_effect` / `tts_intensity` 恒为 `None`。
2. **音效是画面事实，不是表演**：`[sfx:key]` 在旁白句里必须保留——它描述画面上发生了什么，与「谁在演」无关。
3. **人工锁定不可被净化**：旁白句若人工锁了 `tts_text`，净化不执行，记 `skipped_locked` 并在报告里回显。
4. **新角色只按「具名」建档**：泛称（路人甲 / 侍从 / 神秘黑衣男 / 黑衣人 / 无名 / narrator / 旁白 / 解说 / 讲解者 / 通用槽位名）永不入档；同名同音变体视为同一角色。
5. **补录不改变已有人物**：`collect_missing_characters_from_script` 只产出「档案里没有的」，已有角色一个字段都不覆盖。

---

## 三、实现细节

### Part 1：校正器不再给旁白送音与停顿（`backend/src/stages/s4b_calibrator.py`）

- 新增 `_strip_narrator_performance_tags(text) -> str`：用 `_strip_tags` 拿到正文与标签序列，只保留 `_is_inline_sfx(tag)` 成立的标签，再 `_rebuild` 拼回；无标签时直接返回原串（零开销路径）。
- `apply_calibration_decisions` 的旁白分支：
  - `tts_text`：`manual_locks` 含 `tts_text` → `report.skipped_locked += 1`；否则用 `_strip_narrator_performance_tags` 清残留，变化时 `report.field_counts["tts_text"] += 1`。
  - `pause_after_ms`：条件加 `and not narrator_beat`——旁白跳过 AI 的留白提案，保持 S4 写入的 400 / 1150 / 常规节奏。
  - `emotion` / `voice_effect` 的丢弃与残留清理沿用 v4.47e 逻辑，本次不变。

### Part 2：S5 播放端兜底净化（`backend/src/stages/s5_tts.py`）

- `_LOOSE_PAUSE_TAG_RE = re.compile(r"<#[^<>]{0,32}#>")`：兜住模型自造的、不在 `MINIMAX_INTERJECTION_TAGS` 白名单里的停顿标签。
- `_strip_narrator_tts_tags(text)`：先逐个 `replace` 掉 `MINIMAX_INTERJECTION_TAGS` 中的标签，再套用宽松正则清停顿标签。（后续 v4.55 给该函数追加了 `keep_pause_tags: bool = False` 开关，本补丁引入时无此参数。）
- `_resolve_beat_synth_plan` 在 `build_spoken_text` **之前**净化：

```python
beat = beat.model_copy(update={
    "narration_text": _strip_narrator_tts_tags(beat.narration_text),
    "tts_text": _strip_narrator_tts_tags(beat.tts_text or "") or None,
})
```

顺序是关键：净化后再分词与拼送音文本，指纹自然按净化后的文本算；老工程剧本不重跑 S4 也不会念出多余语气词。`_is_narrator` 与 v4.47e 的「旁白强制 `emotion = sound_effect = intensity = None`」共用同一个判定。

### Part 3：S4 自动补录跨话新角色（`backend/src/stages/s4_scriptwriter.py`）

新增常量与判定：

- `_GENERIC_SPEAKER_NAME_MARKERS = ("路人", "侍从", "众人", "围观", "神秘", "黑衣男", "黑衣女", "黑衣人", "无名")`
- `_is_generic_speaker_name(name)`：空串 / 在 `_GENERIC_ROLE_NAMES` / 等于「讲解者」/ `is_anonymous_speaker_role` / 含任一 marker → 视为泛称。
- `_beat_field(beat, key)`：同时兼容 dict 与 pydantic 对象读取（S4 内部两条代码路径都用）。
- `_speaker_gender_for_role(beats, role)`：取该角色首次出现的 `male` / `female`。
- `_character_profile_names(profile)`：本名 + 别名集合，用于档案比对。

新函数：

```python
def collect_missing_characters_from_script(
    beats, *, characters_present=(), existing_characters=(),
    character_updates=(), canonicalizer=None, episode_no=0,
) -> list[CharacterProfile]
```

- 扫描范围：每个 Beat 的 `speaker_role`，加上 `characters_present`（S3b 已识别但没开口的角色）。
- `canonicalizer.canonicalize_role(role)` 先做归一（别名/同音合并）；与 `existing_characters` + `character_updates` 按「本名 / 别名 / `are_homophone_name_variants`」三种口径比对，命中即跳过。
- 泛称跳过（规则见上）。
- 产出 `CharacterProfile(gender=_speaker_gender_for_role(...), first_seen_ep=episode_no, last_seen_ep=episode_no, visual_traits="", current_status="")`——性别交给后续 S5/S6 选声线，外貌留空等视觉阶段补。

配套 `load_existing_character_profiles(series_dir)`：读 `story_bible.json`（`StoryBibleV2`），文件缺失或损坏返回 `[]`（不抛错，避免一句话的坏档案卡死整话生成）。`write_episode_script` 末尾把补录结果追加进 `script.character_updates`——这样内存态的 `apply_episode_result()` 与落盘剧本看到的是同一份更新。

### Part 4：服务端把补录同步进记忆库（`backend/src/web/server.py`）

- `_apply_character_sync`：保存前记录 `old_characters`（深拷贝）与 `renames: list[CharacterRenameSync]`；`save_bible` 之后调用 `_sync_bible_snapshots(series_dir, bible, old_characters=..., renames=..., deleted_names=[])`，失败只打 `[server] 同步按话快照失败：{exc}`，不影响配置保存。
- 新增 `POST /api/series/{series_id}/memory/backfill-characters`（零 LLM 成本）：
  1. 按 `ep_*/04_script/script.json` 升序重扫（坏剧本跳过）；
  2. 每话调 `collect_missing_characters_from_script(...)`；
  3. `StoryBibleManager._merge_characters(live, missing, episode_no)` 合并；
  4. `save_bible` + `_sync_bible_snapshots`；
  5. 返回 `{"story_bible", "added_characters", "updated_snapshots"}`。
  幂等：第二次调用 `added_characters == []`。

### Part 5：前端（`src/`）

- `src/App.tsx`：新增 `handleBackfillCharacters(seriesId)` → POST 上述接口，刷新 `seriesList.story_bible`，toast 文案「补扫完成：新增 N 名角色（…）」或「各话剧本中的具名角色均已在档案中」。
- `src/components/MemoryView.tsx`：props 增加 `onBackfillCharacters`，Layer 1「人物实体图谱」标题旁加按钮「从剧本补扫角色」。

### Part 6：提示词三层口径

- `backend/prompts/calibrate.md`：narrator 条目改为「严禁 emotion / voice_effect / tts_text（语气词与 `<#...#>`）/ pause_after_ms，只可给 sfx 与 motion」；铁律 5 同步。
- `backend/prompts/script_narrate.md`：铁律三之一新增「**旁白句保持纯客观叙述（Patch v4.48）**」——`speaker_role` 为 narrator / 旁白 / 解说 / 讲解者（或留空）时，严禁加 `(sighs)` 等语气词与 `<#x#>`；只有具名角色对白或内心独白才能用；同时明确「旁白句的 `[sfx:key]` 仍可用，音效是画面事实，不是表演」。
- `backend/prompts/script_overview.md`：第 4 条改为 `character_updates` **必须包含两类**——① 本话首次登场且基线没有的具名新角色（`name` / `gender` / `visual_traits` / `current_status` / `first_seen_ep = last_seen_ep = {{EPISODE_NO}}`，泛称路人不要建档）；② 基线已有且本话有新变化的角色（`first_seen_ep` 填 0 表示沿用）。JSON 示例补 `"gender": "male | female | unknown"`。

### Part 7：改动文件清单与数据流

| 文件 | 规模 | 职责 |
| :--- | ---: | :--- |
| `backend/src/web/server.py` | +80 | 补录同步进 `bible_snapshots/`、新增补扫接口 |
| `backend/src/stages/s4_scriptwriter.py` | +169 | 泛称判定 + `collect_missing_characters_from_script` |
| `backend/src/stages/s5_tts.py` | +40 | 播放端兜底净化 |
| `backend/src/stages/s4b_calibrator.py` | +50 | 旁白 `tts_text` / `pause_after_ms` 收紧 |
| `backend/prompts/calibrate.md` | +10 | narrator 条目与铁律 5 |
| `backend/prompts/script_narrate.md` | +5 | 铁律三「旁白纯客观叙述」 |
| `backend/prompts/script_overview.md` | +10 | `character_updates` 必须含新角色 |
| `backend/tests/test_patch_v448_character_bible_sync.py` | 新增 443 | 本次 7 例（含 9 值 parametrize） |
| `backend/tests/test_patch_v447_emotion_and_calibrator.py` | +152 | 旁白净化 6 例 + 4 条旧夹具修正 |
| `src/App.tsx` | +35 | `handleBackfillCharacters` |
| `src/components/MemoryView.tsx` | +24 | 「从剧本补扫角色」按钮 |

角色补录的数据流（单向、不回头改写已有人物）：

```
S4 写剧本  ──►  script.character_updates（含本次补录）
                   │
                   ├─► memory.apply_episode_result()  ──► story_bible.json（live 档案）
                   │                                          │
                   └─► /api/config 保存                      └─► _sync_bible_snapshots()
                                                                   ──► bible_snapshots/ep_{N}.json
POST /memory/backfill-characters ── 重扫 ep_*/04_script/script.json
                                 └─► _merge_characters(live, missing, episode_no)
                                 └─► save_bible + _sync_bible_snapshots
```

`_sync_bible_snapshots(series_dir, live, *, old_characters, renames, deleted_names)` 是必填关键字调用：`old_characters` 用于算出「这一话之后哪些字段变了」，`renames: list[CharacterRenameSync]` 处理改名（旧名条目删除、新名条目写入），`deleted_names` 处理档案删除；快照目录不存在时直接返回，不创建。任何一次同步失败只打 `[server] 同步按话快照失败：{exc}`，不回滚 `story_bible.json`——档案是主数据，快照是可重建的派生数据。

---

## 四、验收与测试覆盖

新增测试文件 `backend/tests/test_patch_v448_character_bible_sync.py`（443 行，7 个 `def`，其中一个带 9 值 `parametrize`，合计 15 条用例）：

**补录判定**
- `test_collect_missing_characters_keeps_only_named_new_roles`：新角色「金秘书」`gender == "female"`、`first_seen_ep == last_seen_ep == 2`、`visual_traits` 与 `current_status` 为空串；「神秘黑衣男」「侍从」与无角色 Beat 被过滤，断言 `[p.name for p in missing] == ["金秘书"]`。
- `test_collect_missing_characters_skips_registered_and_generic_names`：档案中已存在（含别名/同音变体）与泛称一律不补录。
- `test_generic_speaker_names_never_enter_the_bible`（parametrize `["narrator", "旁白", "解说", "讲解者", "路人甲", "侍从", "神秘黑衣男", "", "male_supporting"]`）：每值都断言 `missing == []`。

**落库与快照**
- `test_backfilled_character_lands_in_bible_and_snapshot`：补录后 `story_bible.characters` 含该角色，按话快照 `bible_snapshots/ep_2.json` 同步出现。
- `test_register_character_sync_updates_existing_snapshots`：已有快照的角色信息变更后，`_sync_bible_snapshots` 会把改名/字段变化同步进 `bible_snapshots/ep_*.json`。

**接口**
- `test_backfill_characters_endpoint_scans_all_episodes`：两话剧本里的两个新角色一次补齐，返回 `added_characters` 含两者。
- `test_backfill_characters_endpoint_is_idempotent`：重复调用第二次 `added_characters == []`。

**同 commit 内 v4.47 测试补强**（旁白净化的播放端契约，位于 `test_patch_v447_emotion_and_calibrator.py`）：
`test_narrator_rejects_ai_tts_text_proposals`（AI 给旁白提 `tts_text` 被拒、`skipped_locked`/字段计数符合预期）、`test_narrator_strips_legacy_tags_but_keeps_inline_sfx`（老剧本里的 `(sighs)` 被清掉，`[sfx:thunder]` 保留）、`test_narrator_keeps_locked_performance_tags`（人工锁定则不净化）、`test_narrator_skips_pause_proposal`（旁白 `pause_after_ms` 保持 S4 原值）、`test_s5_plan_drops_narrator_interjection_and_pause_tags`（送音文本与指纹都不含语气/停顿标签）；另有 4 条旧夹具按「旁白只可给 sfx / motion」的新口径修正。

**交付验证**：`pytest -n auto --dist loadfile` 全绿（1595 条）；`ruff check src tests` → All checks passed；`npx tsc --noEmit` 零错误；`npm run build` 通过。

**定向验证命令**（本补丁只需这两个文件即可覆盖全部改动语义）：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v448_character_bible_sync.py -q
.venv/bin/python -m pytest tests/test_patch_v447_emotion_and_calibrator.py -q
```

**手工验收步骤**（不依赖自动测试）：

1. 打开任一老工程第 N 话，确认 `04_script/script.json` 里某条旁白 beat 的 `tts_text` 仍带 `(sighs)` 或 `<#0.5#>`；
2. 只重跑 Stage 5（不重跑 S4 / 不重跑校正），从 `05_audio/` 听该句：语气词与停顿消失，且该句的 `[sfx:...]` 仍按时出现；
3. 在人物档案页点「从剧本补扫角色」，toast 应报「补扫完成：新增 N 名角色（…）」；再点一次应报「各话剧本中的具名角色均已在档案中」；
4. 检查 `story_bible.json` 与 `bible_snapshots/ep_{N}.json`：新角色出现在首次登场的那一话快照及之后各话，之前的话次不出现（防剧透）。

---

## 五、兼容性与回滚

**兼容性**

- 老剧本：S5 的净化是播放端兜底，不重跑 S4 / 不重跑校正也能去掉旁白的语气词与停顿标签；`narration_text` 与 `[sfx:key]` 不动，字幕零变化。
- 人工编辑：`manual_locks` 含 `tts_text` 的旁白句不会被净化，前端编辑结果不会被静默覆盖。
- 记忆库：`_merge_characters` 只增不覆盖；`backfill-characters` 幂等，可反复点。
- 提示词：`script_overview.md` 的 `{{EPISODE_NO}}` 占位沿用既有渲染，模板变量无新增。
- 无数据库/无迁移：全部是 json 与提示词文件。

**回滚**

```bash
git revert 81c987f --no-commit
```

局部回滚边界：

- 只要「旁白不净化」：删 `s5_tts._resolve_beat_synth_plan` 里的 `model_copy` 净化块与校正器旁白 `tts_text` 分支即可；`[sfx:key]` 保留逻辑无需改动。
- 只要「不自动补录」：`write_episode_script` 末尾追加 `character_updates` 的那几行可单独撤掉，`POST /memory/backfill-characters` 仍可手动补。
- 回滚后建议重跑 S4 → S5，否则旧剧本的旁白标签还会念出来（除非采用上面的 S5 兜底方案）。

**已知限制**

- 仅靠 `speaker_role` 与 `characters_present` 判定新角色：模型把新角色写成旁白转述（「旁边有个穿西装的女人说」）时不会建档。
- 补录的 `visual_traits` / `current_status` 为空，需要回到视觉阶段（S3b / 人物档案页）手工补全或等下一次 S3b 命中。
- `_strip_narrator_tts_tags` 的宽松正则只清 `<#...#>` 形式，模型自造的 `[pause:1.2]` 之类变体不在清理范围（当前 MiniMax 协议未使用该语法）。
- 旁白判定依赖 `speaker_role` 取值规范；S4 之前的旧剧本若把旁白写成某个具名角色，本次净化不会生效。
