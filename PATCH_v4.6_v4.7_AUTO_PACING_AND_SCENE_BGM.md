# PATCH v4.6 / v4.7 —— 叙事节奏自动留白 + 按幕 AI 配乐与多轨混音

- 基线提交：`c2e9b13`（Patch v4.5 提交，`2f5c5ac` 的父提交）
- 变更规模：5 个提交、16 个文件、**+4512 / −203**。各 commit 贡献见下表（`test_patch_v46_auto_pacing.py` / `test_patch_v47_scene_bgm.py` 两个文件被多次追加）

| commit | 主题 | 文件数 | 规模 |
| :--- | :--- | :--- | :--- |
| `2f5c5ac` | v4.6 自动节奏留白 + v4.7 按幕 AI 配乐与多轨混音（主体） | 13 | +3632 / −53（含两个新测试文件 712 + 677 行、`BgmLibraryDrawer.tsx` 新 372 行） |
| `aa33013` | 修复多幕 BGM 混音增益被 `loudnorm` 抹平 | 4 | +212 / −95 |
| `39da562` | 加宽自动节奏留白档位 + 修复停顿改动后重跑吃到旧数据 | 5 | +287 / −33 |
| `d7ba4d3` | 规则 D：跨分镜切换底线留白 400ms | 6 | +192 / −15 |
| `19b46f8` | 收紧引导句判定 + 补同图 150ms 保底留白 | 7 | +189 / −7 |

- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v46_auto_pacing.py tests/test_patch_v47_scene_bgm.py -q`

> **编号说明（必读）**：本文件按提交分组（v4.6 = 自动节奏，v4.7 = 按幕配乐），但源码注释里的补丁号与分组并不一一对应，如实记录、不臆造：`2f5c5ac` 自述 v4.6 + v4.7；`aa33013` 为 v4.7 修复；`39da562` 注释写 **Patch v4.8**；`d7ba4d3` 注释写 **Patch v4.9**；`19b46f8` 注释写 **Patch v4.10**。

---

## 一、为什么做这个补丁

### 1.1 节奏：LLM 写出来的停顿是「平的」

Stage 4 让模型在每句上给 `pause_after_ms`，提示词只有一句「合理停顿」。实际产出高度集中在 300~450ms：**跨幕、大转折、连续高潮之间几乎没有呼吸**，81 句的解说听下来是一条没有起伏的直线。而抖音竖屏解说的节奏感恰恰来自「该停的地方停够 1 秒，不该停的地方别拖」。

靠模型自觉不可控（同一个剧本重跑两次停顿分布完全不同），所以 v4.6 把它做成**确定性后处理**：LLM 仍出 `pause_after_ms`，`apply_narrative_pacing` 再按规则把它抬到目标档位。

### 1.2 BGM：一话一首歌，情绪全错位

v4.5 之前整话只有一条 BGM：`RenderConfig.default_bgm = "suspense"`，或人工 `--bgm`。问题：

| 现象 | 根因 |
| :--- | :--- |
| 前半话是日常、后半话是凶案，BGM 全程同一个情绪 | BGM 是**整话级**单曲，没有「幕」的概念 |
| 想单独给某一幕换曲，只能整话换 | 无法按幕指定文件、增益 |
| 素材库里有什么曲目、哪首对应什么情绪，全凭记忆 | 没有曲库视图、没有情绪分档 |
| 按幕拼接试过但各幕音量被拉平，配乐失去层次 | `loudnorm` 放在总线/轨内，把每幕 `volume` 增益抹平（详见 Part 6） |

v4.7 的答案：**幕级配乐模型**（`StoryboardScene.bgm_mood / bgm_suggestion / bgm / bgm_gain_db`）+ **确定性情绪推断**（关键词打分，不走 LLM 也能出结果）+ **按幕多轨混音**（每幕一条轨、各自增益、交叉淡入淡出）。

## 二、铁律

1. **纯函数、不改入参**：`apply_narrative_pacing` 用 `paced = [dict(beat) for beat in beats]` 操作副本，返回 `(新列表, PacingReport)`；同输入必同输出（不留随机、不读时间）。
2. **一条 beat 最多命中一条规则**：规则按优先级 A→E 依次判定，`rule_hit is None` 才继续，避免 1150 + 950 叠成 2100ms。
3. **人工值不可覆盖**：`scene.bgm`（人工指定曲目）与 `scene.bgm_gain_db` 永不被自动建议改写；`suggest_storyboard_bgm(overwrite=False)` 只补空值。
4. **失败只降级，不阻断出片**：多幕 BGM 预合成失败时退回单曲 BGM 路径，S7 照常出片。
5. **增益必须真的生效**：`loudnorm` 不得出现在多轨总线或多轨各自的增益之后（这条是 `aa33013` 用真机波形测出来补上的，见 Part 6）。

---

## 三、v4.6：叙事节奏自动留白

### Part 1 常量与数据结构（`backend/src/stages/s4_scriptwriter.py`）

最终档位（`39da562` 加宽后 + `d7ba4d3` + `19b46f8` 增量）：

| 常量 | 当前值 | 含义 |
| :--- | :--- | :--- |
| `PACE_LEAD_IN_MAX_MS` | `80` | 引导句（旁白引出一个引号发声）的停顿上限，**任何规则都不许抬高它** |
| `PACE_SCENE_END_MS` | `1150` | 跨幕收尾（v4.6 初值 650，`39da562` 加宽） |
| `PACE_TURN_MS` | `950` | 大转折（v4.6 初值 700，`39da562` 加宽） |
| `PACE_BREATH_MS` | `480` | 长句连读时的换气口 |
| `PACE_PANEL_SWITCH_MS` | `400` | 规则 D：画面切到新分镜图 |
| `PACE_SAME_PANEL_MIN_MS` | `150` | 规则 E：同图内保底 |
| `PACE_STREAK_TRIGGER_MS` | `11000` | 连续语音达到该值时插入换气 |
| `PACE_MIN_BEAT_GAP` | `3` | 两条长停顿之间至少隔 3 个 beat |
| `PACE_EXISTING_LONG_MS` | `420` | 「已经有停顿了」的判定线，命中即重置 streak |
| `PACE_LONG_PAUSE_MS` | `450` | 计入 `last_long_idx` 的线 |
| `PACE_PAUSE_MIN_MS` / `MAX_MS` | `0` / `2000` | 最终夹逼区间 |

判据表：

| 名称 | 取值 |
| :--- | :--- |
| `PACE_TURN_KEYWORDS` | 其实/竟然/居然/然而/没想到/却发现/真相/秘密/另一面/原来/直到这时/可就在这时/谁也没想到/不仅如此/更可怕的是/突然/骤然/猛地/开始播放 |
| `PACE_TURN_SFX` | `{"heart_thump", "gasp", "crash", "door_slam"}` |
| `PACE_SUSPENSE_ENDINGS` | `("……", "…？", "？！", "...？")` |
| `PACE_BREATH_ENDINGS` | `("。", "！", "？", "”", "……")` |
| `PACE_NARRATOR_ROLES` | `{"narrator", "旁白", "解说"}` |
| `PACE_SENTENCE_ENDINGS` | `("。", "！", "？", "……", "”", "’", '"', "'")` |

报告对象：

```python
@dataclass(slots=True)
class PacingReport:
    updated_count: int
    scene_end_count: int
    turn_count: int
    breath_count: int
    panel_switch_count: int     # d7ba4d3 新增
    changed_beat_ids: list[str]
```

### Part 2 规则 A~E

```
apply_narrative_pacing(beats, *, scenes=None, audio_durations_ms=None,
                       min_long_gap_beats=PACE_MIN_BEAT_GAP,
                       streak_trigger_ms=PACE_STREAK_TRIGGER_MS,
                       panel_switch_ms=PACE_PANEL_SWITCH_MS)
    -> tuple[list[dict], PacingReport]
```

辅助函数：`_beat_text`、`_beat_speaker`、`_is_lead_in(beat, next_beat)`、`_is_suspense_ending(text)`（尾标点命中，或去标点后 ≤16 字的短反问/惊呼）、`_scene_panel_index(scenes)`（按出现顺序只统计 `enabled` 且 `panel_ids` 非空的幕，序号从 1 递增，`panel_to_scene.setdefault` 保证一格多幕时取第一幕）、`_beat_scene_ordinal(beat, panel_to_scene)`。

语音时长估计：优先 `audio_durations_ms[beat_id]`，缺失时 `max(900, 字数 * 210)`。遍历时维护两个游标：

```python
if original >= PACE_EXISTING_LONG_MS: streak_ms = 0      # 已有长停顿 → 连读清零
if original >= PACE_LONG_PAUSE_MS:   last_long_idx = i   # 记住上一个长停顿
gap_ok = last_long_idx is None or (i - last_long_idx) >= min_long_gap_beats
```

| 规则 | 命中条件 | 动作 |
| :--- | :--- | :--- |
| **A 跨幕收尾** | 本条与下一条分属不同幕（`_beat_scene_ordinal` 不同）；或本条是全话最后一条且启用幕 ≥ 2 | `pause = max(pause, PACE_SCENE_END_MS)` |
| **B 大转折** | 文本含 `PACE_TURN_KEYWORDS`，或该条挂 `PACE_TURN_SFX`，或 `_is_suspense_ending(text)`；且 `gap_ok` | `pause = max(pause, PACE_TURN_MS)` |
| **C 换气** | `i + 1 < total`、`streak_ms >= streak_trigger_ms`、`stripped.endswith(PACE_BREATH_ENDINGS)`、距下一幕边界 ≥ 3 句（`next_boundary - i >= 3`） | `pause = max(pause, PACE_BREATH_MS)` |
| **D 切分镜（v4.9）** | `_beat_last_panel_id(beat) != _beat_first_panel_id(next_beat)`，且 `panel_switch_ms > 0` | `pause = max(pause, panel_switch_ms)`，**只加计数**：不重置 `streak_ms`、不动 `last_long_idx` |
| **E 同图保底（v4.10）** | `rule_hit is None and original < PACE_SAME_PANEL_MIN_MS` | 抬到 `150ms` |

- 规则 A/B/C 命中时统一 `streak_ms = 0`、`last_long_idx = i`（视为一次「已消化」的停顿）；
- 规则 D 刻意**不**重置游标：400ms 低于 `PACE_EXISTING_LONG_MS(420)` 与 `PACE_LONG_PAUSE_MS(450)`，本来就是「不算长停顿」的档位，若重置就会平白抹掉后续的换气判定（`test_panel_switch_does_not_reset_streak_or_block_next_rules` 锁死这点）；
- 所有规则都只在**抬高**方向生效（`max`），因此 `test_panel_switch_never_lowers_existing_pause` 成立；引导句（`_is_lead_in`）在规则前置判断处直接跳过（`test_lead_in_pause_never_extended`）；
- 结果 `max(PACE_PAUSE_MIN_MS, min(PACE_PAUSE_MAX_MS, pause))`。

### Part 3 规则 0 收紧：谁能当「引导句」（`19b46f8`）

v4.6 初版的 `_is_lead_in` 太宽：只要「停顿 ≤80ms 且下一句开头是引号」就永久豁免，导致若干**本身已经结束的句子**（句末带 `。！？` 或以闭合引号收尾）也被判成引导句，于是跨幕留白被错误跳过——`b5→b6` 只有 419ms。

收紧后：

```python
def _is_lead_in(beat, next_beat) -> bool:
    # 只有旁白能作为「引出引号发声」的引导句
    if _beat_speaker(beat).strip().lower() not in PACE_NARRATOR_ROLES: return False
    text = _beat_text(beat)
    if text.endswith(PACE_SENTENCE_ENDINGS):
        return False            # 句子已经收尾 → 不是引导句
    ...
    if current_pause <= PACE_LEAD_IN_MAX_MS and (下一句以引号开头): return True
```

实测效果（提交说明）：Ep1 重跑后 `b5→b6` 停顿恢复 419ms → 跨幕档位生效，人声重叠句 8 → 0。

### Part 4 Stage 4 接入与提示词

`backend/src/stages/s4_scriptwriter.py` 尾部（当前约 5828 行）：

```python
if len(merged_beats) >= 6 or (scene_mode and len(active_scenes) >= 2):
    merged_beats, report = apply_narrative_pacing(
        merged_beats, scenes=active_scenes,
        audio_durations_ms=None, style_profile=..., pacing_spec=...,
    )
    logger.info("[s4_scriptwriter] 自动节奏留白：共调整 %d 处停顿（跨幕 %d / 转折 %d / 换气 %d / 切分镜 %d），beat=%s", ...)
```

- **门槛**：beat < 6 且不是「分幕模式 + ≥2 幕」时不跑——短片片段不需要节奏编排，避免把单元测试/短剧本改花；
- v4.44 起 `apply_narrative_pacing` 多一个 `style_profile` 与 `pacing_spec` 覆盖通道：`scene_end_ms = int(pacing_spec.scene_end_ms) if pacing_spec else PACE_SCENE_END_MS`（`turn_ms` 同理），风格预设可整体调节奏而不改常量。作品级覆写入口是 `SeriesConfig.style_overrides`，例如 `{"pacing": {"panel_switch_ms": 160}}`。

提示词 `backend/prompts/script_narrate.md`「【铁律二点八五：句间停顿与转折留白 `pause_after_ms`】」（v4.6 落地，v4.8/v4.9 两轮改档）：

| 场景 | 建议值 |
| :--- | :--- |
| 引号引导词后（旁白引出对话） | 50~80 |
| 普通叙述 / 同图拆句 | 150~250 |
| 切到新分镜图 | 400~450（底线 400） |
| 段落换气口 | 450~550 |
| 大转折 / 跨场景 / 悬念 / 高潮 | 900~1200（跨场景结尾约 1150，大转折约 950） |
| 全话总量 | 6~10 处 |

### Part 5 接口与前端

- `POST /api/episodes/{episode_id}/script/auto-pacing`（`server.py:4628`）：读剧本 → `apply_narrative_pacing` → 只写回 `pause_after_ms` 变化的 beat → 同步写回 `script.json` 与 manifest；无剧本返回 404。
- `WorkspaceView` 的 episode summary 增加 `auto_pacing` 汇总（`updated_count` / `scene_end_count` / `turn_count` / `breath_count` / `panel_switch_count` / `changed_beat_ids`）。
- `src/components/EpisodeStudioView.tsx`：新增「自动节奏留白」按钮与结果条，文案分别：
  - 成功 `自动节奏留白完成：共调整 N 处停顿（跨幕 … / 转折 … / 换气 … / 切分镜 …）`；无改动 `自动节奏留白检查完成：现有停顿已符合叙事节奏规则，未做调整。`；
  - 有未保存草稿时拒绝执行并提示 `请先保存解说稿再执行自动节奏留白`；请求失败 `自动节奏留白执行失败，请查看后端日志后重试`。
- `39da562` 的重跑防残留（`EpisodeStudioView.tsx` +264、`App.tsx` +3）：
  - `onRerunFromStage` 改为返回 `Promise`；重跑前**先把草稿自动落盘**，落盘失败即中止重跑（不许「拿旧数据跑新配置」）；
  - 送音相关字段（`tts_text` / `speaker_role` / `emotion_instruction` / `voice_override` / `speed_override`）有改动时弹内联横幅，让用户二选一：「从 Stage 5 重跑配音」或「仍从当前阶段重跑」；
  - 只改了停顿（`pause_after_ms`）后点 S7 重跑时，起点 **自动升级到 S6**（时间轴重排），并提示「停顿改动需重排时间轴，已自动从 S6 重跑」；
  - 自动节奏结果条右侧加「立即从 S6 重跑成片（0 TTS 费用）」按钮；
  - 停顿输入框 0~2000ms 整数钳位，非法输入回填原值。
- `src/types/studio.ts`（+57，含 v4.7 部分）：`AutoPacingSummary`、`StoryboardScene` 的四个 bgm 字段、`BgmLibraryResponse`、`BgmMoodPreset`。

---

## 四、v4.7：按幕 AI 配乐与多轨混音

### Part 6.1 情绪分档（`backend/src/stages/s3b_scenes.py`）

`BGM_MOOD_PRESETS` 五档，每档含 `label` / `description` / `search_keywords` / `default_suggestion` / `keywords`：

| mood | 中文名 | 音乐特征 | 关键词（节选） |
| :--- | :--- | :--- | :--- |
| `sad_piano` | 忧伤钢琴 | 60~70 BPM 钢琴 + 大提琴 | 哭/泪/悲伤/难过/离别/告别/回忆/孤独/失落/心痛/眼泪/呜咽/啜泣/遗憾/思念 |
| `conflict_tension` | 冲突对峙 | 85~100 BPM 低音脉冲 + 弦乐拨奏 | 打/冲突/争吵/对峙/追/逃/搏斗/拳/摔/吼/怒/争执/扭打/战斗/拦住 |
| `warm_intimate` | 温暖亲密 | 70~80 BPM 电钢琴 + 原声吉他 | 笑/温暖/拥抱/牵手/温柔/幸福/治愈/重逢/安慰/陪伴/喜欢/心动/轻声/阳光 |
| `suspense_lurk` | 悬疑潜伏 | 75~85 BPM 冷合成器 + 低频心跳 | 黑影/脚步/悄悄/潜伏/谜团/秘密/诡异/可疑/偷看/屏住呼吸/走廊/黑暗/未知/窥视 |
| `thriller_climax` | 惊悚高潮 | 低音轰鸣 + 弦乐颤音（**避免重摇滚**） | 震惊/竟然/真相/崩溃/尖叫/血/死亡/爆炸/危机/绝望/反转/轰然/恐怖/噩梦/末日 |

- VLM 侧产出两行结构化建议，`_BGM_MOOD_LINE_RE = re.compile(r"【配乐情绪】\s*([^\n\r】]+)")`、`_BGM_SUGGESTION_LINE_RE = re.compile(r"【配乐建议】\s*([^\n\r】]+)")`；提示词要求以「4. 最后另起两行输出这一幕的配乐建议…【配乐情绪】仅从五档中选一档；【配乐建议】一句话中文，写清主乐器、BPM 区间与氛围，并附 3~4 个英文搜歌关键词」结尾；
- `_parse_bgm_lines(content) -> tuple[str, str] | None` 解析，`_strip_bgm_lines(content)` 在写回 `visual_recap` 前把这两行剥掉（否则会被当成画面描述喂给后续 Stage）；
- **确定性兜底**：`_scene_bgm_text(scene, panel_map)` 汇总 `title` / `location` / `visual_recap` / `user_note` + 各格 `scene_summary` + 对白 `text` + `sfx_list`；`suggest_scene_bgm(scene, panel_map)` 逐档累计关键词命中数，**全 0 分回落 `_DEFAULT_BGM_MOOD = "suspense_lurk"`**，平票按声明顺序取第一个——VLM 没给出或给出非法档位时，配乐仍然是确定的；
- `suggest_storyboard_bgm(storyboard, vision=None, *, overwrite=False)`：只处理 `enabled` 幕；`overwrite=False` 只补空值，已有合法 `bgm_mood` 不动；`scene.bgm` / `scene.bgm_gain_db` 的人工值永不覆盖（`test_suggest_storyboard_bgm_preserves_manual_fields`）；
- `auto_build_storyboard` 末尾返回 `suggest_storyboard_bgm(storyboard, vision)`。

`backend/src/core/schemas.py::StoryboardScene` 四个字段：

```python
bgm_mood: str = ""
bgm_suggestion: str = ""
bgm: str | None = None                                            # None = 自动按 mood 选
bgm_gain_db: float | None = Field(default=None, ge=-30.0, le=6.0)  # None = 用 RenderConfig.bgm_gain_db
```

### Part 6.2 曲库与按幕解析（`backend/src/stages/s7_renderer.py`）

- `BGM_DIR_NAME = "bgm"`、`DEFAULT_BGM_CROSSFADE_MS = 1400`、`_BGM_SILENT_FADE_MS = 700`；
- `list_bgm_library(series_dir, assets_dir=None)`：扫作品级 `<series>/assets/bgm`（`scope="series"`，排前）与全局 `<assets>/bgm`（`scope="global"`），返回 `filename / scope / path / size_bytes`；
- `resolve_scene_bgm_path(scene, *, series_dir, series_config, settings, assets_dir=None) -> tuple[Path | None, float]` 四分支：

| `scene.bgm` | 解析 | 增益 |
| :--- | :--- | :--- |
| `none` / `silent` | `(None, gain)` —— 该幕静音 | `scene.bgm_gain_db ?? settings.render.bgm_gain_db` |
| 具体文件名 | 作品库优先 → 全局库兜底 → 裸路径；找不到打印 `[s7] 警告：幕 X 指定的 BGM … 不存在，回退自动配乐` 后转自动 | 同上 |
| 空 | 按 `bgm_mood` 同名命中 → 回退作品级/全局默认 | 同上 |

- `build_scene_bgm_spans(storyboard, timeline, *, ..., cover_duration_ms=0, outro_duration_ms=0, beat_scene_map=None) -> list[BgmSpan]`：只取 `enabled and panel_ids` 的幕；时间格对不上任何幕时归前幕（开头悬空归第一幕），区间**不留空洞**；相邻幕同文件且增益（保留 1 位小数比较）相同则合并；首段向前含封页时长、末段向后含结尾时长。

### Part 6.3 多轨混音：为什么 `loudnorm` 被挪到单文件预处理（`aa33013`）

`2f5c5ac` 初版把 `loudnorm` 放在**多轨总线**上，结果是：每幕按 `bgm_gain_db` 设的 `volume` 被整体拉回 -16 LUFS。实测把某幕设成 `-14dB`，混出来仍是 `-15.3dB`——各幕层次全被抹平，盖过旁白，`test_synthesize_multi_bgm_wav_keeps_scene_gain` 直接失败。

改成「轨内 `loudnorm`」也不行：放在 `adelay` 之后时，ffmpeg 9 遇到有限流 EOF 会提前透传结束信号，大延迟轨的缓冲样本不被 flush，**整轨丢失**。

最终方案（`synthesize_multi_bgm_wav(spans, *, total_s, out_path, ffmpeg_bin="ffmpeg", crossfade_ms=DEFAULT_BGM_CROSSFADE_MS) -> Path | None`）：

```
单曲阶段：ffmpeg -i <track> -af loudnorm=I=-16:TP=-1.5:LRA=11 -ar <_AUDIO_RATE> -ac 2 -c:a pcm_s16le <tmp/track_N.wav>
多轨阶段：每轨只做 volume=<gain> + afade 淡入淡出 + adelay=<绝对时间> → amix 混合（不再归一）
```

- 每首曲目先单独归一到一个固定基准，**此后各幕的 `volume` 增益就是最终相对关系**；
- 每条非静音 span 独立成轨，单边扩展 `min(crossfade_ms, 邻段时长 * 0.35, 本段时长 * 0.35) // 2` 用于交叉淡化；
- 静音幕不生成轨道（`_BGM_SILENT_FADE_MS` 只用于相邻段的收尾淡出）；
- 全静音返回 `None`（`test_synthesize_returns_none_when_all_silent`）。

### Part 6.4 `render_episode` 接线

```python
if bgm_path:                    # 显式 --bgm
    storyboard = None           # 不进入按幕逻辑
else:
    storyboard = load_storyboard(...)
    spans = build_scene_bgm_spans(...)
    if len(distinct_keys) >= 2 or has_silent:
        multi = synthesize_multi_bgm_wav(spans, ...)   # work_dir / "multi_bgm.wav"
        if multi: resolved_bgm, mixed_bgm_gain, bgm_pre_mixed = multi, 0.0, True
        logger.info("[s7] 按幕 BGM 预合成：%d 段、%d 种曲目/增益，静音幕 %d", ...)
```

- **触发门槛**：曲目/增益只有 1 种且无静音幕时不做多轨——单曲路径更省事也更稳；
- 预合成产物落在 `07_out/_work/multi_bgm.wav`，随 `_work` 一起清理；
- 预合成失败只 warning 并退回单曲 BGM，不阻断出片（铁律 4）；
- `mixed_bgm_gain = 0.0` + `bgm_pre_mixed = True` 阻止后续再叠一次全局增益。

### Part 6.5 后端接口

| 接口 | 说明 |
| :--- | :--- |
| `GET /api/series/{series_id}/bgm-library` | `_bgm_library_payload` 返回 `{series_id, moods: [{mood, **preset}], tracks}` |
| `GET /api/series/{series_id}/bgm-file/{scope}/{filename}` | 试听。`scope` 只允许 `series` / `global`；`Path(filename).name` 防目录穿越；后缀查 `BGM_ALLOWED_SUFFIXES`；`content_disposition_type="inline"` |
| `POST /api/series/{series_id}/bgm-library/upload` | `BgmUploadRequest`：JSON + Base64；`mood_slot` 命中五档时文件名改为 `{mood_slot}{suffix}`（选择即建档） |
| `DELETE /api/series/{series_id}/bgm-library/{filename}` | 删作品级曲目 |
| `POST /api/episodes/{episode_id}/storyboard/suggest-bgm` | 无 storyboard 但有 vision 时内存 `auto_build`；调 `suggest_storyboard_bgm` 后 save |

`PUT storyboard` 的字段保留规则：`bgm` / `bgm_gain_db` 的 `None` 是**合法值**（自动选择 / 默认增益），未提交时继承 `existing.bgm_gain_db`；`bgm_gain_db` 非数字报 `第 N 幕的 bgm_gain_db 必须是数字`，越界报 `第 N 幕的 bgm_gain_db 必须在 -30~6 dB 之间`。

### Part 6.6 前端

- 新建 `src/components/BgmLibraryDrawer.tsx`（372 行）：曲库抽屉，`aria-label="BGM 曲库管理"`，关闭按钮 `aria-label="关闭曲库抽屉"`；上传（Base64）/删除/试听，`scope` 分组显示作品级与全局；上传或删除后回调父级刷新（`aa33013` 补）。
- `src/components/EpisodeStudioView.tsx`（stat 改动 428 行，`aa33013` 再 23 行）：按幕分组卡片，每幕展示 `bgm_mood` 徽标 + 选曲下拉 + 增益输入 + 试听 + 「一键建议」；
  - `saveSceneBgm`：全量 PUT storyboard（后端按 `scene_id` 继承未提交字段），成功提示 `已保存本幕配乐，点击上方 S7 从此步重跑即可出片`；
  - `handleSuggestBgm`：POST `suggest-bgm`，成功提示 `已补全 N 幕的 AI 配乐建议，可在各幕卡片选择具体曲目`；
  - 试听用 `bgmAudioRef` + `bgmPlayingSceneId`，同一时刻只播一条。
- `src/components/StoryboardEditor.tsx`（+18）：幕卡片显示配乐徽标。

---

## 五、验收与测试覆盖

### 5.1 `backend/tests/test_patch_v46_auto_pacing.py`（712 行，19 项）
夹具：`_beat` / `_short_beats(count, pause=150)` / `_long_beats` / `_two_scenes`，mock LLM `_chat_response` / `_script_envelope` / `_dispatch`。
| 分组 | 用例 | 断言要点 |
| :--- | :--- | :--- |
| 常量 | `test_pacing_constants_match_patch_v48_bands` | 1150 / 950 / 480 / 400 / 150 五档对齐 |
| 规则 0 | `test_lead_in_pause_never_extended` | 引导句 80ms 不被抬高 |
| 规则 0 | `test_lead_in_protection_only_covers_narrator_openings` | 非旁白 / 句末已收尾的句子不豁免 |
| 规则 A | `test_scene_boundary_pause_uses_scene_end_ms` | 跨幕 = 1150 |
| 规则 A | `test_disabled_scene_is_ignored` | `enabled=False` 的幕不构成边界 |
| 规则 A | `test_scene_id_takes_priority_over_panel_lookup_for_scene_boundary` | 有 `scene_id` 时以它为准 |
| 规则 B | `test_turn_signals_use_turn_ms` | 转折 = 950 |
| 规则 B | `test_turn_pause_respects_min_beat_gap` | 距上次长停顿 < 3 句时不叠加 |
| 规则 C | `test_long_streak_inserts_breath_pause` | 连读 ≥ 11000ms 插 480 |
| 规则 D | `test_panel_switch_raises_only_when_picture_changes` | 同图不动、换图抬到 400 |
| 规则 D | `test_panel_switch_never_touches_lead_in_pause` | 规则 D 也不碰引导句 |
| 规则 D | `test_panel_switch_does_not_reset_streak_or_block_next_rules` | 不重置游标 |
| 规则 D | `test_panel_switch_never_lowers_existing_pause` | 只抬高 |
| 规则 E | `test_same_panel_min_raises_only_below_floor` | 同图 <150 抬到 150，≥150 不动 |
| 纯函数 | `test_pacing_is_pure_and_keeps_other_fields` | 入参未被修改、其余字段原样 |
| API | `test_auto_pacing_404_without_script` | 无剧本 404 |
| API | `test_auto_pacing_endpoint_writes_script_and_manifest` | 接口同时写 `script.json` 与 manifest |
| API | `test_put_script_syncs_manifest_and_reaches_s6_timeline` | 改停顿 → PUT → S6 时间轴真的变了（`39da562` 的「重跑吃旧数据」回归） |
| 工具 | `test_sync_helper_supports_dict_container_and_missing_file` | 同步辅助函数三种容器形态 |

### 5.2 `backend/tests/test_patch_v47_scene_bgm.py`（677 行）

| 组 | 用例 | 断言要点 |
| :--- | :--- | :--- |
| 1 情绪推断 | `test_suggest_scene_bgm_keyword_scoring_and_fallback` | 关键词打分、全 0 回落 `suspense_lurk`、平票取声明顺序 |
| 1 情绪推断 | `test_suggest_storyboard_bgm_preserves_manual_fields`（`_FakeLLM`） | `bgm` / `bgm_gain_db` 人工值不被覆盖；`overwrite=False` 不重算已有 mood |
| 2 按幕解析 | `test_resolve_scene_bgm_path_branches` | 四分支：`none`/`silent` → None；具体文件作品库优先；缺失回退自动；空值按 mood |
| 3 时间轴 | `test_build_scene_bgm_spans_split_merge_and_branding_extension` | 分幕切分、同曲同增益合并、首段含封页 / 末段含结尾 |
| 3 时间轴 | `test_build_scene_bgm_spans_silent_scene_kept` | 静音幕仍占位不产生空洞 |
| 4 混音（真 ffmpeg） | `test_synthesize_multi_bgm_wav_timeline` | 输出时长与各段起止 |
| 4 混音（真 ffmpeg） | `test_synthesize_multi_bgm_wav_keeps_scene_gain` | `_rms_at` / `_mean_dbfs` 测得各幕增益差异**真的保留**（`aa33013` 的核心回归） |
| 5 Web API | `test_bgm_library_list_upload_and_delete` | 列表 / 上传（`mood_slot` 重命名）/ 删除 |
| 5 Web API | `test_bgm_library_guards` | `scope` 白名单、路径穿越、后缀白名单 |
| 5 Web API | `test_put_storyboard_preserves_bgm_fields` | `None` 合法 + 继承未提交值 + 非法增益报错文案 |
| 5 Web API | `test_suggest_bgm_endpoint_fills_scenes` | 一键建议补全 `enabled` 幕 |

## 六、兼容性与回滚

**兼容性**

| 维度 | 影响 |
| :--- | :--- |
| 老 `storyboard.json` | 四个 bgm 字段均为可选默认值 → 全空时 `resolve_scene_bgm_path` 落回「默认 BGM」，与 v4.5 行为一致 |
| `RenderConfig` | `bgm_gain_db = -8.0`、`auto_bgm = True`、`default_bgm = "suspense"` 未被改动 |
| 输出 | BGM 从单轨变成 2~N 轨 `amix`，成片响度仍按原 `loudnorm` 收尾，人声为主轨不变 |

**回滚**

- 只关自动节奏：不调用 `POST /script/auto-pacing`，并把 `apply_narrative_pacing` 的调用门槛当开关即可（脚本里已有 `pause_after_ms` 的旧值不会被自动改写）。
- 只关按幕配乐：把各幕 `bgm` 设为 `none`（或删掉 `bgm_library`），或直接 `--bgm <文件>` 走单曲；`aa33013` 之前的增益抹平问题不会复现，因为多轨路径不再触发。
- 整体回滚：`git revert 19b46f8 d7ba4d3 39da562 aa33013 2f5c5ac`（倒序）。注意 `39da562`/`d7ba4d3`/`19b46f8` 已把 `test_patch_v46_auto_pacing.py` 的常量断言改到新档位，单独 revert 中间某个提交会导致该测试红灯，必须整组回滚。
