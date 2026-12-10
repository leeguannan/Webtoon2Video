# 全量补丁索引（PATCH_INDEX）

> 本索引覆盖仓库根目录全部 **68 份**补丁规格书（即 68 个 `PATCH_v*.md`，不含本索引文件），按版本号升序列出。
> **代码提交**列给的是该补丁主体代码落地的 commit（多个提交以 `+` 连接）；
> 早期版本若代码与文档同批提交，取文档入库提交。逐补丁的完整实现细节、验收断言与回滚边界见各自文档正文。
>
> 当前基线：`bdaebbb`（main，第一轮整理闭环）+ v4.59 结构重构 + v4.60 表现力增强 + v4.61~v4.63 音效库真实素材化与官方扩展包分发 + v4.64 MiniMax 普通话 58 音色补齐与账户克隆音色同步（`test_patch_v464_minimax_voices.py` 60 条）+ v4.65 Stage 4 旁白引导禁剧透（`test_patch_v465_no_spoiler_lead.py` 138 条）+ v4.66 Stage 4 旁白文风全面纠偏（`test_patch_v466_colloquial_narration.py` 109 条）+ v4.67 单话「AI 发布文案」生成与导出（`test_patch_v467_publish_copy.py` 21 条）+ v4.68 Stage 4 旁白禁「换个句式提前转述」（`test_patch_v468_no_spoiler_paraphrase.py` 100 条）。全量回归口径见 [`AGENTS.md`](AGENTS.md)：
> **2159 条** pytest 用例（97 个测试文件），其中 `slow` **42 条**。

| 版本 | 补丁文档 | 代码提交 | 核心能力 | 对应测试 |
| :--- | :--- | :--- | :--- | :--- |
| **v2.5** | [PATCH_v2.5_OPTIMIZATION.md](PATCH_v2.5_OPTIMIZATION.md) | `7d1ddb9` | 前端审核台与导出优化（片尾过滤等） | `既有全量套件` |
| **v2.6** | [PATCH_v2.6_ALIGNMENT_AND_STORY.md](PATCH_v2.6_ALIGNMENT_AND_STORY.md) | `7d1ddb9` | 切图粒度修复 + 故事反写与音画严密对齐 | `既有全量套件` |
| **v3.0** | [PATCH_v3.0_DOUYIN_REBUILD.md](PATCH_v3.0_DOUYIN_REBUILD.md) | `7d1ddb9` | Story-First 说书体叙事 + 一幕一镜去重 + 抖音竖屏安全分区 | `既有全量套件` |
| **v3.1** | [PATCH_v3.1_AUDIO_STORY_POLISH.md](PATCH_v3.1_AUDIO_STORY_POLISH.md) | `daff14d` | 男声说书多角色配音 + 无版权 BGM/音效混音 + 剧情精修 | `test_patch_v31_audio.py / test_patch_v31_hygiene.py` |
| **v3.2** | [PATCH_v3.2_VOICE_CAST_AND_AUDIO_UX.md](PATCH_v3.2_VOICE_CAST_AND_AUDIO_UX.md) | `4822ecd` | 作品级多角色配音与语速试听 + 引号切角色声线 + BGM 响度修复 | `test_patch_v32_tts_settings.py 等` |
| **v3.3** | [PATCH_v3.3_FULL_VOICES_AND_MODELS.md](PATCH_v3.3_FULL_VOICES_AND_MODELS.md) | `9ddd656` | 全量 34+ 音色库 + Stage 4 升级 qwen4-max / qwen3.7-plus | `test_patch_v33_voices_and_models.py` |
| **v3.4** | [PATCH_v3.4_MINIMAX_SPEECH_2_8.md](PATCH_v3.4_MINIMAX_SPEECH_2_8.md) | `9ddd656` | 接入 MiniMax Speech 2.8 + 成片音频质检 5 大问题根治 | `test_patch_v34_minimax_tts.py / test_patch_v34_audio_hygiene.py` |
| **v4.0** | [PATCH_v4.0_SCENE_STORYBOARD.md](PATCH_v4.0_SCENE_STORYBOARD.md) | `9f710a0` | 识图纠偏 + Scene-First 镜头组架构 + 镜头编排审核台 | `test_patch_v40_patch19_storyboard.py / ..._patch20_storyboard_api.py` |
| **v4.1** | [PATCH_v4.1_CASCADE_CLEAN_AND_FIXES.md](PATCH_v4.1_CASCADE_CLEAN_AND_FIXES.md) | `309b91b` | v4.0 评审修复 + 按步骤级联清理与状态重置 | `test_patch_v41_cascade_reset.py` |
| **v4.2 / 4.3** | [PATCH_v4.2_v4.3_BEAT_VOICE_AND_RATE_LIMIT.md](PATCH_v4.2_v4.3_BEAT_VOICE_AND_RATE_LIMIT.md) | `cb30730 + abcddaf` | 逐句音色与角色选择 + 审核台保存修复 + MiniMax 限流防护 | `test_patch_v42_voice_override.py / test_patch_v43_tts_rate_limit.py` |
| **v4.4** | [PATCH_v4.4_BEAT_SPEED_OVERRIDE.md](PATCH_v4.4_BEAT_SPEED_OVERRIDE.md) | `23f0010` | 单句 TTS 语速微调（speed_override） | `test_patch_v44_beat_speed.py` |
| **v4.5** | [PATCH_v4.5_COVER_AND_OUTRO.md](PATCH_v4.5_COVER_AND_OUTRO.md) | `c2e9b13` | 作品级通用封页写字 + 双结尾图 + 淡入淡出转场 | `test_patch_v45_branding.py` |
| **v4.6 / 4.7** | [PATCH_v4.6_v4.7_AUTO_PACING_AND_SCENE_BGM.md](PATCH_v4.6_v4.7_AUTO_PACING_AND_SCENE_BGM.md) | `2f5c5ac + aa33013 + 39da562 + d7ba4d3 + 19b46f8` | 叙事节奏自动留白 + 按幕 AI 配乐与多轨混音 | `test_patch_v46_auto_pacing.py / test_patch_v47_scene_bgm.py` |
| **v4.8 ~ 4.11** | [PATCH_v4.8_v4.11_STABILITY_AND_ARCHIVE.md](PATCH_v4.8_v4.11_STABILITY_AND_ARCHIVE.md) | `e16b13b + 2890128 + d0eaebc + cd2108e + 80b9dac` | 字幕避头尾 + 成片提醒 + 渲染分段降载 + 话次归档清理 | `test_patch_v411_archive_cleanup.py / test_subtitle_render_kinsoku.py` |
| **v4.12 ~ 4.14** | [PATCH_v4.12_SINGLE_BEAT_AND_VOICE_LABELS.md](PATCH_v4.12_SINGLE_BEAT_AND_VOICE_LABELS.md) | `ba31f48` | 单句重配 TTS + 幕与分句解耦 + 全链路简体 + 语气词与停顿标签 | `test_patch_v412_single_beat_tts.py / test_patch_v413_v414.py` |
| **v4.15** | [PATCH_v4.15_DEEPSEEK_AND_MINIMAX_ONLY.md](PATCH_v4.15_DEEPSEEK_AND_MINIMAX_ONLY.md) | `a367e3e` | 接入百炼 DeepSeek + 音色选择仅保留 MiniMax | `test_patch_v415_deepseek_and_voices.py` |
| **v4.16** | [PATCH_v4.16_CHAR_UNIFY_AND_S5_CACHE.md](PATCH_v4.16_CHAR_UNIFY_AND_S5_CACHE.md) | `a367e3e` | 角色名全链路自动统一 + Stage 5 音频增量检测与缓存复用 | `test_patch_v416_char_unify_and_s5_cache.py` |
| **v4.17** | [PATCH_v4.17_CONFIG_HOT_RELOAD_AND_FALLBACK.md](PATCH_v4.17_CONFIG_HOT_RELOAD_AND_FALLBACK.md) | `a367e3e` | 配置热重载同步调度器 + Stage 4 降级链纳入 DeepSeek | `test_patch_v417_config_hot_reload_and_fallback.py` |
| **v4.18** | [PATCH_v4.18_NO_INSTRUCTION_CACHE.md](PATCH_v4.18_NO_INSTRUCTION_CACHE.md) | `032e00b` | 移除前端 TTS 情绪指令设置 + 缓存指纹剔除 instruction | `test_patch_v418_no_instruction_cache.py` |
| **v4.19** | [PATCH_v4.19_CONTEXT_WINDOW_AND_SEMANTIC_SCENES.md](PATCH_v4.19_CONTEXT_WINDOW_AND_SEMANTIC_SCENES.md) | `c19f90f` | 识图上下文滑窗 + 语义切幕 + 故事与分镜严对齐 | `test_patch_v419_context_and_scenes.py` |
| **v4.20** | [PATCH_v4.20_TEXT_CARD_AND_RELATION_NAMES.md](PATCH_v4.20_TEXT_CARD_AND_RELATION_NAMES.md) | `f730898` | 纯文字卡不进成片 + 关系称谓不被角色名归一改写 | `test_patch_v420_text_card_and_relation_names.py` |
| **v4.21** | [PATCH_v4.21_SEMANTIC_ACTIVATION_AND_FALLBACK.md](PATCH_v4.21_SEMANTIC_ACTIVATION_AND_FALLBACK.md) | `f0e843e` | 语义切幕不被前端预览绕过 + 思考开关与模型降级链 | `test_patch_v421_semantic_scene_activation.py` |
| **v4.22** | [PATCH_v4.22_QWEN37_VISION_AND_GUARD.md](PATCH_v4.22_QWEN37_VISION_AND_GUARD.md) | `50252ae` | qwen3.7-plus 升级为主力识图 + 原生多图批窗 + 视觉失败护栏 | `test_patch_v422_qwen37_vision.py / ..._vision_failure_guard.py` |
| **v4.23** | [PATCH_v4.23_MANUAL_SAVE_CHAR_CHECK.md](PATCH_v4.23_MANUAL_SAVE_CHAR_CHECK.md) | `79479d8` | 人工保存取消强制恢复角色名，改为检查提醒 + 用户确认放行 | `test_patch_v423_manual_save_char_check.py` |
| **v4.24** | [PATCH_v4.24_ULTRA_THIN_PANEL_GUARD.md](PATCH_v4.24_ULTRA_THIN_PANEL_GUARD.md) | `25f8f75` | 超扁窄条（出版方水印等）不再进入成片 | `test_patch_v424_ultra_thin_panel_guard.py` |
| **v4.25** | [PATCH_v4.25_S2_BUBBLE_COLLAPSE_AND_PERF.md](PATCH_v4.25_S2_BUBBLE_COLLAPSE_AND_PERF.md) | `1abc1c2` | Stage 2 气泡合并修复 + 按幕折叠 + 大分镜性能 + 角色档案同步 | `test_patch_v425_s2_and_studio_perf.py` |
| **v4.26** | [PATCH_v4.26_EDITABLE_STORY_BIBLE_CHARACTERS.md](PATCH_v4.26_EDITABLE_STORY_BIBLE_CHARACTERS.md) | `0192254` | 记忆库 Layer 1 人物图谱可编辑 + 快照与专属音色联动 | `test_patch_v426_story_bible_edit.py` |
| **v4.27** | [PATCH_v4.27_BEAT_VOICE_OVERRIDE.md](PATCH_v4.27_BEAT_VOICE_OVERRIDE.md) | `04926e9` | 单句音色覆盖 + 角色名写法确认弹窗修复 | `test_patch_v427_beat_voice_override.py` |
| **v4.28** | [PATCH_v4.28_MOTION_AND_AUTO.md](PATCH_v4.28_MOTION_AND_AUTO.md) | `e383621` | 扫镜不压扁 + 横向扫镜 + 全自动分配画面动效 | `test_patch_v428_motion_sweep_and_auto.py` |
| **v4.29** | [PATCH_v4.29_STORYBOARD_S4_ALIGNMENT.md](PATCH_v4.29_STORYBOARD_S4_ALIGNMENT.md) | `d8ccf27` | 镜头编排重组后 Stage 4 与分镜头对齐 | `test_patch_v429_storyboard_s4_alignment.py` |
| **v4.30** | [PATCH_v4.30_MOTION_PACING.md](PATCH_v4.30_MOTION_PACING.md) | `d8ccf27` | Stage 7 运镜手感优化 | `test_patch_v430_motion_pacing.py` |
| **v4.31** | [PATCH_v4.31_NO_VERTICAL_PAN_AND_BREATHING.md](PATCH_v4.31_NO_VERTICAL_PAN_AND_BREATHING.md) | `a40c4bb` | 取消竖扫 + 同画防跳变 / 呼吸节奏自动动效 | `test_patch_v431_no_vertical_pan_and_breathing.py` |
| **v4.32** | [PATCH_v4.32_STORYBOARD_SCOPE_ENFORCEMENT.md](PATCH_v4.32_STORYBOARD_SCOPE_ENFORCEMENT.md) | `0f02bb2` | 镜头编排范围强制收口（成片不再出现没选过的画面） | `test_patch_v432_storyboard_scope_enforcement.py` |
| **v4.33** | [PATCH_v4.33_MAIN_PANEL_ONLY.md](PATCH_v4.33_MAIN_PANEL_ONLY.md) | `2980d51` | 「全部按主画面」：成片画面 = 审核台选中画面 | `前端 tsc/build（无后端用例）` |
| **v4.34** | [PATCH_v4.34_TOOLBAR_ICONS.md](PATCH_v4.34_TOOLBAR_ICONS.md) | `2980d51` | 审核台工具栏图标化 | `前端 tsc/build（无后端用例）` |
| **v4.35** | [PATCH_v4.35_STUDIO_UX_REDESIGN.md](PATCH_v4.35_STUDIO_UX_REDESIGN.md) | `af76551` | 审核台 / 分镜台 / 放大审校的 UI-UX 重构 | `前端 tsc/build（无后端用例）` |
| **v4.36** | [PATCH_v4.36_STORYBOARD_PREP_AND_CONTEXT_SPLIT.md](PATCH_v4.36_STORYBOARD_PREP_AND_CONTEXT_SPLIT.md) | `613401d` | 切幕预备模式 + 4A/4B 双层解耦 | `test_patch_v436_storyboard_prep_and_context_split.py` |
| **v4.37** | [PATCH_v4.37_AUDIO_MASTERING.md](PATCH_v4.37_AUDIO_MASTERING.md) | `057fadb` | SFX 瞬时响度对齐 + 双源侧链避让 + 整片 -14 LUFS 两遍母带 | `test_patch_v437_audio_mastering.py` |
| **v4.38** | [PATCH_v4.38_SFX_LIBRARY_AND_CC0_TOOL.md](PATCH_v4.38_SFX_LIBRARY_AND_CC0_TOOL.md) | `607eff5` | 音效曲库扩到 24 键 + CC0 采编工具 + 试听选配 | `test_patch_v438_sfx_library.py` |
| **v4.38.1** | [PATCH_v4.38.1_SFX_FETCH_FIXES.md](PATCH_v4.38.1_SFX_FETCH_FIXES.md) | `36bfd64` | 离线 CC0 音效采编工具修复 + 13 个音效落盘 | `test_patch_v438_sfx_library.py` |
| **v4.39** | [PATCH_v4.39_SCRIPT_ORDER_CONSISTENCY.md](PATCH_v4.39_SCRIPT_ORDER_CONSISTENCY.md) | `12532a3` | 剧本顺序一致性（成片不再「回头看」前面的画面） | `test_patch_v439_script_order_consistency.py` |
| **v4.40** | [PATCH_v4.40_SFX_INLINE_TIMING.md](PATCH_v4.40_SFX_INLINE_TIMING.md) | `1de4819` | 句内音效精准落点（[sfx:key] 内联标签 + Beat 首/中/尾锚点） | `test_patch_v440_inline_sfx_timing.py` |
| **v4.41** | [PATCH_v4.41_SFX_INLINE_GAIN.md](PATCH_v4.41_SFX_INLINE_GAIN.md) | `da1dace` | 句内音效与整句级音效分档增益 | `test_patch_v441_inline_sfx_gain.py` |
| **v4.42** | [PATCH_v4.42_SFX_EXPLORER.md](PATCH_v4.42_SFX_EXPLORER.md) | `d3819f1` | Studio 音效资源管理器标签页 | `test_patch_v442_sfx_explorer.py` |
| **v4.42.1** | [PATCH_v4.42.1_SFX_EXPLORER_FIXES.md](PATCH_v4.42.1_SFX_EXPLORER_FIXES.md) | `caca2d7` | 音效资源管理器三处交互修复 | `test_patch_v438_sfx_library.py` |
| **v4.43** | [PATCH_v4.43_SFX_GLOBAL_REPO.md](PATCH_v4.43_SFX_GLOBAL_REPO.md) | `caca2d7` | 全局音效资源库 + 纯 [sfx:key] 单入口 + S4 语义推荐 | `test_patch_v443_sfx_repo_and_s4_recommender.py` |
| **v4.44** | [PATCH_v4.44_STYLE_PROFILES_AND_ACTION_MONTAGE.md](PATCH_v4.44_STYLE_PROFILES_AND_ACTION_MONTAGE.md) | `8d26d83` | 多风格引擎（StyleProfileSpec）+ 动作连招蒙太奇 + 繁中前置规范化 | `test_patch_v444_style_profiles_and_action_montage.py` |
| **v4.45** | [PATCH_v4.45_UNIVERSAL_PIPELINE_HARDENING.md](PATCH_v4.45_UNIVERSAL_PIPELINE_HARDENING.md) | `7839b09` | 开放世界实体 + 视觉/语义双通道 + 话轮状态机 + S2 几何 | `test_patch_v445_universal_pipeline_hardening.py` |
| **v4.46** | [PATCH_v4.46_SFX_NORMALIZATION_AND_SLOTS.md](PATCH_v4.46_SFX_NORMALIZATION_AND_SLOTS.md) | `92ef062` | 音效库标准化清洗 + 16 槽位扩充 + Stage 7 时长护栏 | `test_patch_v446_sfx_normalization.py` |
| **v4.47** | [PATCH_v4.47_AI_CALIBRATOR_AND_EXPRESSIVE_TTS.md](PATCH_v4.47_AI_CALIBRATOR_AND_EXPRESSIVE_TTS.md) | `e9a9500…4672eef（9 提交）` | AI 校正模型配置 + MiniMax 全参数表现力 + AI 导演联动校正 | `test_patch_v447_emotion_and_calibrator.py` |
| **v4.48** | [PATCH_v4.48_NARRATOR_CLEAN_AND_CHAR_BIBLE.md](PATCH_v4.48_NARRATOR_CLEAN_AND_CHAR_BIBLE.md) | `81c987f` | 旁白去语气词与句中停顿 + 跨话记忆库自动记录新角色 | `test_patch_v448_character_bible_sync.py` |
| **v4.49** | [PATCH_v4.49_CALIBRATION_FILTER_AND_CONCURRENCY.md](PATCH_v4.49_CALIBRATION_FILTER_AND_CONCURRENCY.md) | `cc46c68` | 审核台校正筛选高亮 + 新角色外貌提取 + S5 前试听 + 校正并发 | `test_patch_v449_studio_and_concurrency.py` |
| **v4.50** | [PATCH_v4.50_TRUE_FILTER_AND_CLEAN_TTS_TEXT.md](PATCH_v4.50_TRUE_FILTER_AND_CLEAN_TTS_TEXT.md) | `dd1d53b` | 审核台筛选真过滤 + Stage 4 送音文本清空 | `test_patch_v450_filter_and_clean_s4_tts.py` |
| **v4.51** | [PATCH_v4.51_S4_ALIGNMENT_AND_S7_SEGMENT_CACHE.md](PATCH_v4.51_S4_ALIGNMENT_AND_S7_SEGMENT_CACHE.md) | `77e084c + 0a91868` | S4 分镜错位根治 + 4B 并发拆拍 + S7 硬件编码与分段缓存 | `test_patch_v451_s7_encoder_cache.py / ..._sync_and_throughput.py` |
| **v4.52** | [PATCH_v4.52_DRAFT_PREVIEW_AND_ONE_CLICK_HD.md](PATCH_v4.52_DRAFT_PREVIEW_AND_ONE_CLICK_HD.md) | `2d22349` | 低画质快速审片草稿出片 + 一键转正式高清 | `test_patch_v452_draft_preview.py` |
| **v4.53** | [PATCH_v4.53_CALIBRATION_SYNC_AND_STAGE_FLOW.md](PATCH_v4.53_CALIBRATION_SYNC_AND_STAGE_FLOW.md) | `80af193` | AI 校正送音显示与写入修复 + S5/S6 单步重跑 + S7 正片/草稿全链路 | `test_patch_v453_tts_display_and_stage_flow.py` |
| **v4.54** | [PATCH_v4.54_INLINE_SFX_WORD_TIMESTAMPS.md](PATCH_v4.54_INLINE_SFX_WORD_TIMESTAMPS.md) | `cb634eb` | 句内音效整句同步合成 + MiniMax 字级时间戳对齐 | `test_patch_v454_inline_sfx_sync.py` |
| **v4.55** | [PATCH_v4.55_NARRATOR_FLUENT_AND_COMMA_PAUSE.md](PATCH_v4.55_NARRATOR_FLUENT_AND_COMMA_PAUSE.md) | `b0fa9d1` | 旁白屏蔽隐式 fluent 情绪 + 逗号停顿恢复 + [sfx:] 残余空白收敛 | `test_patch_v455_narrator_and_inline_pause_fix.py` |
| **v4.56** | [PATCH_v4.56_MEMORY_INTEGRITY_AND_AUDIT.md](PATCH_v4.56_MEMORY_INTEGRITY_AND_AUDIT.md) | `ef53b6f` | 跨话记忆防污染护栏 + 4B 后置记忆归纳 + 快照全层同步 | `test_patch_v456_memory_integrity_and_audit.py` |
| **v4.57** | [PATCH_v4.57_MEMORY_CONFIRM_AND_GATE.md](PATCH_v4.57_MEMORY_CONFIRM_AND_GATE.md) | `ee81ec4 + 992d065` | 单话记忆确认卡 + 跨话推进闸门 | `test_patch_v457_memory_confirm_and_gate.py` |
| **v4.58** | [PATCH_v4.58_VISION_IDENTITY_GUARD.md](PATCH_v4.58_VISION_IDENTITY_GUARD.md) | `34e0704 + 4bed89e` | Stage 3 识图外貌一票否决 + 性别/出场核查 + 格级快捷纠偏 | `test_patch_v458_vision_identity_guard.py` |
| **v4.59** | [PATCH_v4.59_MODULARIZATION.md](PATCH_v4.59_MODULARIZATION.md) | `git log --grep="PATCH v4.59"` | **纯结构重构**：`server.py` 6355→2450（请求体/视图/69 端点分 6 个 APIRouter）、`s4_scriptwriter.py` 6421→3065、`s7_renderer.py` 4004→1974、`EpisodeStudioView.tsx` 8930→1329；新增 `core/io_utils.py` 统一原子写盘；无功能变更 | `既有全量套件 1595 条（门面重导出，import 路径零改动）` |
| **v4.60** | [PATCH_v4.60_VIDEO_CAPABILITY_UPGRADES.md](PATCH_v4.60_VIDEO_CAPABILITY_UPGRADES.md) | `git log --grep="PATCH v4.60"` | **第三轮表现力升级**：本地 ONNX 面部焦点兜底（S3）+ FFmpeg `xfade` 幕间转场 + OpenCV 亚像素运镜 / 2.5D 景深视差 + `pysubs2` 逐字 `\kf` 动态字幕（libass 烧录 / PNG 降级）；14 个新配置默认全关，软依赖缺失静默降级；**补录**：`pysubs2` 1.x API 适配（`Color`/`SSAEvent`/`to_string("ass")`，防静默降级）+ `ffmpeg_bin` 配置透出（切 ffmpeg-full 启用 libass 烧录）+ **真机 ffmpeg 抓出并修复转场链两个语法坑**（滤镜名粘连 / 逗号链内多输入滤镜）+ 新增 `validate_transition_chain` 渲染前自检与硬切降级；**第三批复核修复**：主入口 `render_timeline` 的 `motion_frame_dirs` int 键切片崩溃（`AttributeError`）+ `render_episode` 的 `ffmpeg_bin` 默认值覆盖 `config.render.ffmpeg_bin` + 自检器对 `concat=n=1` 的误报 | `test_patch_v460_video_upgrades.py（45）/ ..._vision_detector.py（16）/ ..._ass_subtitles.py（11）/ ..._real_ffmpeg.py（8，含 4 条真机 ffmpeg+ffprobe 时长核对）` |
| **v4.61** | （无独立规格书，沿革见 [v4.63](PATCH_v4.63_SFX_PACK_DISTRIBUTION.md) 第二节） | `10960df` | **音效库真实素材化（第一批）**：ElevenLabs Sound Effects 批量生成脚本（零硬编码密钥 / `--dry-run` / `--sync-manifest` / 指数退避）+ 四要素 Prompt 词典；26 条内置换真实素材、18 条扩展进 `custom/`，曲库 40 → 60 条 | `test_generate_elevenlabs_sfx.py（28，mock HTTP 与 ffmpeg）` |
| **v4.62** | （无独立规格书，沿革见 [v4.63](PATCH_v4.63_SFX_PACK_DISTRIBUTION.md) 第二节） | `c00dab0` | **音效库重建与清理（第二批）**：13 条内置按新 Prompt 重建（876 credits，实测 800~2400ms、0 告警）+ 5 条废用音效清理（2 条自定义移除、3 条内置走停用机制，`SFX_CUE_CATALOG` 40 条不动）+ 目录语义解耦（`sfx_group_of`/`sfx_fallback_key` 回落静态目录、新增 `is_known_sfx_key`） | `test_generate_elevenlabs_sfx.py / test_patch_v438_sfx_library.py / v442 / v446` |
| **v4.63** | [PATCH_v4.63_SFX_PACK_DISTRIBUTION.md](PATCH_v4.63_SFX_PACK_DISTRIBUTION.md) | `git log --grep="PATCH v4.63"` | **官方扩展音包纳入版本分发**：44 条 ElevenLabs 扩充音效迁入 `assets/sfx/pack_elevenlabs/`（随仓库分发，`custom/` 与 `custom_sfx.json` 继续忽略）+ `pack_manifest.json`（`default_hidden` 随仓库生效、本机 `unhidden` 可压回）+ 素材查找三级链 `custom/ > sfx/ > pack/` + `source_type` 新增 `elevenlabs`（不再误报 `freesound_cc0`）+ `--dest pack` 与 `--dest builtin` 自动摘除过期 CC0 溯源 | `test_patch_v463_sfx_pack.py（23）` |
| **v4.64** | [PATCH_v4.64_MINIMAX_VOICES.md](PATCH_v4.64_MINIMAX_VOICES.md) | `git log --grep="PATCH v4.64"` | **MiniMax 普通话 58 音色全量补齐 + 账户克隆音色动态同步**：真机 `POST /v1/get_voice` 核准 327 条系统音色、按「排除外语/粤语前缀 + 排除英文彩蛋」口径筛出 58 条普通话（原 28 条只收录一半，新增 30 条含 4 条童声 `age_group="child"`）+ 新增 `POST /api/tts/voices/sync` 与两个前端「同步账户/克隆音色」入口（`SeriesTtsPanel` / `ConfigDictView`，共用 `VoiceSyncButton`）+ `GET /api/tts/voices` 保持**零外网请求**（同步结果缓存 + 工作区落盘，见第九节）+ 未配置 Key / 网络异常一律 `degraded=True` 且保留静态目录绝不 500 + 修掉 `gender === 'male' ? '男' : '女'` 把 unknown 误显示成女；默认模型 `speech-2.8-hd` / 默认音色 `Chinese (Mandarin)_Radio_Host` / 既有 28 条 ID 一字不改；**收口（第九节）**：补 `base_resp.status_code` 校验（1004 鉴权 / 1002 限流 / 2049 GroupId 不再误报「暂无克隆音色」）+ 降级不再清空上次同步结果 + 同步结果原子落盘 `workspace_root/minimax_synced_voices.json` 并启动恢复 | `test_patch_v464_minimax_voices.py（60）/ test_patch_v34_minimax_tts.py（64，断言改为引用清单长度）` |
| **v4.65** | [PATCH_v4.65_NO_SPOILER_LEAD.md](PATCH_v4.65_NO_SPOILER_LEAD.md) | `git log --grep="PATCH v4.65"` | **Stage 4 旁白引导句禁剧透（跨题材通用）**：三份全局 Prompt `story_draft.md` / `script_story_draft.md` / `script_narrate.md` 同步补齐【旁白引导禁剧透原则】（引导句只写「谁 + 画面可见动作/眼神/神态/语气 + 中性开口词」，禁止「道歉道 / 反驳他 / 拒绝道 / 质问说」这类**台词内容总结型**言说动词，并给出极简中性引导 / 动作神态 + 中性开口词 / 省略冗余引导三种推荐写法）+ `s4_memory_sync.py` 新增确定性兜底 `sanitize_spoiler_dialogue_leads()`（四条件全满足才触发：旁白 + 冒号收尾 + 命中约 90 词根黑名单 + 下一条确为角色引号台词；**介词对象短语拆分两步处理**，`少年低头向她认错道：` → `少年低头说道：` 不留病句；无主语退到 `开口道：`）+ 接入 `s4_scriptwriter.py` 主流程与补写分支（拆分→去重→话轮状态机→说话人继承→**本清洗**→顺位校验）；不动 `calibrate.md`（4B 铁律 1 禁改 `narration_text`）；无新增配置项、零回归 | `test_patch_v465_no_spoiler_lead.py（138）` |
| **v4.66** | [PATCH_v4.66_COLLOQUIAL_NARRATION.md](PATCH_v4.66_COLLOQUIAL_NARRATION.md) | `git log --grep="PATCH v4.66"` | **Stage 4 旁白文风全面纠偏：所有题材都「说人话」（跨题材通用）**：先修正上游 Prompt 里**本身就在诱导缩写**的四处旧措辞——`script_story_draft.md` 的「读起来像小说梗概」改为「像真人面对面用口语讲故事（自然连贯，不要写成压缩梗概或电报短句）」、`story_draft.md` 铁律三澄清「收紧收的是重复剧情与无意义废话，不是砍句子的零件」、`script_narrate.md` 明确「10~45 字是宽裕上限参考，撞上限就拆两条 Beat，绝不砍虚词硬塞」、`styles/action_combat.md` 补充「短促是指动作切换干脆，不是压成四字名词块」；再在 `story_draft.md`【铁律二点五】/ `script_story_draft.md` / `script_narrate.md`【铁律一点五】三份全局 Prompt 立下【口语说人话】四条铁律（说人话 + 禁四字名词块与无谓语缩写开场 + 禁半文言电报式省略 + 与 v4.65 禁剧透协同），正反例全部跨题材通用（`黄昏巷弄。`→`黄昏时分，小巷子里……`；`只问一句:`→`开口问到:`），并补**短情绪句豁免**（`门忽然开了。`/`他愣住了。` 照常写）；`styles/drama_suspense.md` 另补「留白是慢，不是省」；传入层在 `s4_storyboard_scope.py` 的幕表与幕指令两处就地标注「地点仅作分幕定位参考，禁止直接照抄当解说句开头」——**这是「照抄 4~12 字 `location` 标签」的根因路径**（`scene_split.md:34` → `s3b_scenes.py:298` `第 N 幕 · {location}` → 幕表/幕指令 → Prompt）；`s4_memory_sync.py` 新增 `_is_telegraphic_fragment()`（文言过渡词整句 + 照抄地点标签，地点**由调用方传入绝不硬编码**，靠 40 个口语标记零误伤）/ `flag_telegraphic_fragments()`（只体检不改写）/ `sanitize_telegraphic_leads()`（仅对 6 条无主语电报引导整句锚定收敛，严格限定在已拆分引导 Beat 且后跟角色台词）；接入 `s4_scriptwriter.py` 主流程与补写分支（紧跟 v4.65 清洗之后），碎片只打 `WARNING` **不阻断**；字数预算核查确认 `compute_story_word_budget()` 单幕下限 600 字无压窄；无新增配置项、零回归 | `test_patch_v466_colloquial_narration.py（109）` |
| **v4.67** | [PATCH_v4.67_PUBLISH_COPY.md](PATCH_v4.67_PUBLISH_COPY.md) | `git log --grep="PATCH v4.67"` | **单话「AI 发布文案」生成与导出（跨题材通用）**：新增全局 Prompt `backend/prompts/publish_copy.md`（变量 `{{SERIES_TITLE}}` / `{{EPISODE_NO}}` / `{{SERIES_CONTEXT}}` / `{{EPISODE_SCRIPT}}`；标题 12~26 字、介绍文案 60~140 字三段式「开头钩子 → 本话看点 → 关注钩子」、标签 5~7 个且每个 2~8 字；**防剧透 + 说人话 + 禁营销黑话 + 不写作品名角色名**六条硬约束跨题材成立，模板内零具体作品名）；新增 `backend/src/core/publish_copy.py`（`EpisodePublishCopy` 落盘到 `episodes/ep_XXX/publish_copy.json` 原子写、`load_publish_copy()` 坏档/坏 JSON/字段类型错一律返回 `None` 不阻断列表与详情、`normalize_tags()` 剥 `#` 去空白大小写不敏感去重保序超长截断单字丢弃、**`ensure_minimum_tags()` 用跨题材通用词池（漫画解说/二次元漫剧/剧情向/悬念反转/高能名场面/追更必看）补齐到 `>= 4` 保证落盘恒满足**、`build_episode_script_context()` 只喂本话 beats+digest **不喂后续话次摘要**防剧透）；新增 `backend/src/web/routes/publish.py` 三端点（GET 读取 / POST 生成覆盖写盘 / PUT 人工保存置 `edited_by_user=True`，缺剧本 400、无模型 503、模型输出非法 502、标签 <4 拒收 400）+ `export?format=publish` 导出纯文本（缺档 404）+ 话次详情新增 `publish_copy` 字段（缺省 `null`）；自动化挂 `JobRunner._stage_script` 的 `auto_calibrate` 之后（**模块级函数 `_auto_generate_publish_copy()`，实现为 `self` 方法会打破既有 `_FakeRunner` 契约**），人工稿不覆盖、失败只告警不阻断 S4、离线 mock 静默跳过；前端 `PublishCopyPanel.tsx` 面板（可编辑标题/简介带实时字数/标签胶囊区 <4 阻止保存 + 复制标题·简介·#标签·全套 + 「AI 重新生成」「保存修改」）；不新增任何配置项 | `test_patch_v467_publish_copy.py（21）` |

| **v4.68** | [PATCH_v4.68_NO_SPOILER_PARAPHRASE.md](PATCH_v4.68_NO_SPOILER_PARAPHRASE.md) | `git log --grep="PATCH v4.68"` | **Stage 4 旁白禁「换个句式提前转述」（跨题材通用）**：v4.65 只拦「总结动词 + 冒号」，模型改用①句号陈述句（`角色A窜到墙边抱着脑袋，背对着所有人请求对方先离开。` 紧接 `“你可以……先离开这里吗……”`）②剧透子句 + 逗号 + 中性开口词（`角色A请求对方先离开，低声说：` 紧接 `“能先离开吗？”`）两种写法绕过兜底；本补丁把规则从「句式」改成「语义」——**只要旁白把紧接台词的意图 / 诉求 / 立场 / 结论说破，无论冒号、句号还是逗号，都是剧透**。三份全局 Prompt 补【禁「换个句式提前转述」】铁律（`story_draft.md`【铁律一点九五】/ `script_story_draft.md` v4.65 段后子条 / `script_narrate.md`【铁律二点八二】，含「三种句式一律禁止」、22 个高频漏网交际意图动词清单、自检问句，正反例角色名一律占位）+ `script_narrate.md` 另立**同格画面硬规则**（旁白与紧随对话 Beat `target_panel_ids` 重叠时不得转述该格气泡语义）；`s4_memory_sync.py` 新增 `_SPOILER_PARAPHRASE_EXTRA_VERBS`（请求/要求/催促/叮嘱/嘱咐/拜托/挽留/劝说/劝告/指责/责备/责怪/斥责/训斥/怒斥/提醒/求救/求助/表白/告白/告别/道别/夸奖/称赞/发誓/起誓/保证/询问/打听/反问/抗议/提议/建议/嘲笑/感叹，在 `:1157` 并入 v4.65 主表 `_SPOILER_LEAD_VERBS` 使冒号兜底同步吃到）+ 确定性兜底 `sanitize_spoiler_dialogue_paraphrases()`（`:1844`，三条件全满足才动：旁白 + 下一条为角色引号台词 + 句尾小句命中高置信剧透尾巴；高置信判定 = 条件 B 总结动词带代词宾语+从句 或 条件 A 与下一句台词有 **≥2 字实词 n-gram 重合** `_content_ngrams`/`:1582`；**六道零误伤护栏**：动词前一字 `的地得` 视为名词用法、`_SPOILER_PARAPHRASE_CLAUSE_NEGATIONS` 未果词表、动词前 4 字否定窗口、带 `了/过` 且无从句放过、后续非引号台词放过、本条非旁白放过；裁剪时先用 v4.65 `_trim_preposition_object` 吞掉动词状语介词短语防半截句；收口三态 `_classify_lead_prefix`：`empty`/`dangling`→`开口道：`、`subject`（`_is_subject_only` 长度≤5 且不含 33 个谓语标记，**刻意不含「她/他」**）→`X开口道：`、其余保留画面动作+中性开口词；只改 `narration_text` 不碰 `tts_text`/说话人/分镜字段）；接入 `s4_scriptwriter.py` 主流程 `:2344` 与补写分支 `:2515`（v4.65 之后、v4.66 之前）+ 门面 `_FACADE_EXPORTS` 两处活引用（`:143` / `:299`）；不动 `calibrate.md`（4B 铁律禁改 `narration_text`）；不动 `src/`、不新增配置项、零回归 | `test_patch_v468_no_spoiler_paraphrase.py（100）` |

---

## 使用说明

1. **想查某个能力是谁引入的**：先在表里按能力关键词找版本，再打开对应文档看「一、为什么做这个补丁」与「三、实现细节」。
2. **想回滚某一版**：每份文档最后一节「兼容性与回滚」写明了哪些测试与该版硬绑定——只回滚代码会把那些用例打红。
3. **想复跑某一版的验收**：用表里的测试文件名做定向验证，例如：

```bash
cd backend && .venv/bin/python -m pytest tests/test_patch_v458_vision_identity_guard.py
```

4. **测试文件命名约定**：绝大多数补丁对应 `backend/tests/test_patch_v<版本号去点>_<主题>.py`；
   少数纯前端补丁（v4.33 / v4.34 / v4.35）没有后端用例，靠 `npx tsc --noEmit` + `npm run build` 把关。
5. **纯结构重构补丁**（v4.59）不新增用例，它的验收就是「既有全部用例一条不少、一条不改 import 全绿」；
   该版文档第四节列出了为跟随代码搬迁而改动的 3 个前端源码文本断言。

## 相关文档

- [总开发规范（六条铁律与工作区拓扑）](WEBTOON2VIDEO_DEV_SPEC.md)
- [仓库约定与测试跑法](AGENTS.md)
- [后端详细说明](backend/README.md)
