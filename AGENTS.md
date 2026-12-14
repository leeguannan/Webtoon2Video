# AGENTS.md —— Webtoon2Video 仓库约定

漫画条漫 → 1080×1920 抖音竖屏解说视频流水线。前端 `src/`（React 19 + Vite），
后端 `backend/`（Python，src-layout，导入根 `backend/src`）。
总规范见 `WEBTOON2VIDEO_DEV_SPEC.md`，后端细节见 `backend/README.md`。

## 代码组织（v4.59 结构重构后）

原来的四个巨石文件已按职责拆分，**改代码先找对文件，别在门面里改**：

| 关注点 | 去哪改 |
| :--- | :--- |
| HTTP 端点（按业务域） | `backend/src/web/routes/*.py`（series / storyboard / script / tts_media / memory / jobs_export / publish） |
| 请求体定义 | `backend/src/web/schemas.py` |
| 作品/话次列表怎么拼 | `backend/src/web/workspace_views.py`（`WorkspaceView`） |
| 单话「AI 发布文案」（生成/清洗/落盘/导出） | `backend/src/core/publish_copy.py`（业务模块）+ `backend/src/web/routes/publish.py`（端点）+ `backend/prompts/publish_copy.md`（Prompt） |
| Stage 4 镜头组范围 / 节奏 / 动效 / 记忆同步 | `backend/src/stages/s4_parts/*.py` |
| Stage 7 滤镜 / 音频混音 / 段缓存 | `backend/src/stages/s7_parts/*.py` |
| 审核台子组件与状态 | `src/components/studio/`（`useStudioController.tsx` 是状态中枢） |
| 「镜头编排」逐格检视器（大图 + 描述 + 角色 + 对白原文，v4.77 起可在弹窗内直接改描述 / 标记出镜人物 / 改对白归属） | `src/components/PanelInspectorModal.tsx`；入口与卡片/筛选在 `src/components/StoryboardEditor.tsx` |
| 画面出镜人物 `characters`（人工标记，进 S4 `[出镜：…]` 标签） | 契约 `backend/src/core/schemas.py` + 归一 `backend/src/core/normalize.py` + 写入 `backend/src/web/routes/storyboard.py` + Prompt 注入 `backend/src/stages/s4_scriptwriter.py`（`format_panel_list`） |
| 逐格核对进度（`panel_review_marks.json`） | `backend/src/core/review_marks.py`（读写）+ `backend/src/web/routes/storyboard.py`（`PATCH .../panels/{panel_id}/review`） |
| 本格旁白（`panel_narration.json`，纯字卡等「AI 判定不讲」的格子人工补旁白） | 读写 `backend/src/core/panel_narration.py` + S4 注入 `backend/src/stages/s4_parts/s4_panel_narration.py`（`inject_marked_narrations` / `generate_marked_narrations`）+ 端点 `web/routes/storyboard.py`（`PUT/DELETE .../panels/{panel_id}/narration`）+ Prompt `backend/prompts/panel_narration.md` |
| 记忆确认卡（角色档案 / 本话新增伏笔的人工增删） | `src/components/MemoryConfirmCard.tsx`（角色行稳定 key）+ `backend/src/core/memory_draft.py::allocate_thread_ids`（新增伏笔分配空闲 `tN`）+ `backend/src/web/routes/memory.py::_reserved_thread_ids`（保留集＝基线快照 ∪ live 记忆体）+ `backend/src/web/server.py::_apply_memory_draft_edits` |
| 出片同源闸门（时间轴 × 剧本） | `backend/src/core/memory_draft.py::compute_script_content_hash`（剧本指纹）+ `backend/src/core/schemas.py::RenderTimeline.script_hash` + `backend/src/stages/s6_timeline.py::build_timeline`（剔除零时长音频 / 写指纹）+ `backend/src/stages/s7_parts/s7_audio_mix.py::_beat_start_map`（无落点不再兜底 0 秒）+ `backend/src/stages/s7_renderer.py::_assert_timeline_matches_script`（指纹不符拒绝出片） |
| 剧本 Beat 结构不变量（硬切分 / 一格多句） | `backend/src/stages/s4_parts/s4_beat_invariants.py`（引导句归并 + 画面增量体检）+ `backend/src/stages/s4_parts/s4_memory_sync.py`（剧透清理链跨过引导句 / 转述型动词 / 同格硬规则）+ `backend/prompts/script_narrate.md`、`story_draft.md`、`script_story_draft.md`（写稿契约） |
| 内联音效额度（作者编排的 `[sfx:key]`） | `backend/src/stages/s6_timeline.py::select_sfx_events`（内联额度独立 + 丢弃留痕）+ `backend/src/core/schemas.py::RenderTimeline.sfx_dropped` |
| 气泡原文 `original_text` | 契约 `backend/src/core/schemas.py`（`DialogueBubble`）+ 归一 `backend/src/core/normalize.py` + Prompt `backend/prompts/vision_extract(.batch).md` |
| Raw → Frontend 数据归一 | `src/api/adapters.ts` |
| 人称点名（旁白/标题/简介里的他·她 → 角色名） | `backend/src/core/pronoun_guard.py`（判断与替换：引号保护、同小句排斥、只挡不换）+ `backend/src/stages/s4_parts/s4_pronoun_names.py`（S4 收口、候选分层、`04_script/pronoun_report.json`）+ Prompt 铁律见 `story_draft.md` / `script_narrate.md` / `script_overview.md` / `memory_induce.md` / `publish_copy.md` |
| 原子写盘 | `backend/src/core/io_utils.py`（`write_text_atomic` / `write_json_atomic`） |

铁律：`web/server.py`、`stages/s4_scriptwriter.py`、`stages/s7_renderer.py` 现在是**门面**——
它们以 `X as X` 重导出搬走的符号，`from web.server import ...` / `monkeypatch.setattr(s7_renderer, ...)`
等旧用法必须继续有效。往子模块搬东西时，**不要**在子模块里做「模块级别名快照」去引用门面符号，
否则 `monkeypatch` 会失效（正确做法：调用时再取属性，或走 `_renderer_proxy` 式的转发）。

## 测试跑法（最重要）

后端共 **2447** 条 pytest 用例（114 个测试文件，实测 2026-12-14），`pytest-xdist` 已装在 `backend/.venv`。
**开发期默认只跑快档，交付前再跑一次全量。**

```bash
cd backend

# 1) 快速回归（日常小改动）：纯单测 + API，跳过重型 ffmpeg，约 20 秒
.venv/bin/python -m pytest -n auto -m "not slow"

# 2) 定向验证（改了某个模块就跑它），例：
.venv/bin/python -m pytest tests/test_patch_v412_single_beat_tts.py

# 3) 全量并发兜底（改了 s5/s6/s7 媒体链路、或准备提交前必跑），约 40~80 秒
.venv/bin/python -m pytest -n auto --dist loadfile
```

- `slow` 标记只给「真拉起 ffmpeg/ffprobe 做**视频编码 / 长链路渲染 / 完整 E2E**」的用例
  （当前 42 条）；纯 mock / 纯 Python / 纯 TestClient 一律不标，所以快档覆盖率与全量一致。
- 快档**仍会调用 ffmpeg**，但只是轻量音频滤镜（`silenceremove`/`loudnorm` 裁剪，每条几十毫秒），
  视频编码 `libx264` 为 0 次——这些调用测的正是「裁剪后真实时长」，砍掉会丢断言，故保留。
- `--dist loadfile` 让同一文件的用例固定在一个 worker，module 级 fixture 不重复执行，
  全量档比默认 `--dist load` 快约 1/3。
- 默认 `pytest`（不带 `-n`）行为不变：串行跑全部 2447 条。

前端检查：

```bash
npx tsc --noEmit        # 类型检查
npm run build           # 构建
```

后端 lint（本机 ruff 在全局，backend/.venv 内没有）：

```bash
cd backend && /opt/homebrew/bin/ruff check src tests
```

### 耗时对比（Apple M3 / 8 核；用例数 2325，耗时为首轮 2194 条时的实测基准）

| 场景 | 用例数 | 耗时 |
| :--- | :--- | :--- |
| 全量串行 `pytest` | 2194 | 约 1m50s |
| 快档 `pytest -n auto -m "not slow"` | 2152 | 15~27s（实测 17s） |
| 全量并发 `pytest -n auto --dist loadfile` | 2194 | 40~82s（2402 条实测 35.1s） |

> 历史基准（v4.4x 时期、880 条时代）：全量串行 5m59s → 58s，全量并发 46s，
> `--dist loadfile` 再快 1/3 到 30s。用例数翻倍后绝对值上升，但相对收益一致。

## 改动纪律

- 后端改动在 `backend/`；前端 `src/` 是与后端同仓联调的真实控制台（React 19 + Vite），
  可以改动，但改动后必须跑 `npx tsc --noEmit` 与 `npm run build`，并注意不要破坏既有交互。
- 字幕与读音双文本必须分离（`narration_text` 与 `tts_text`），不得合并。
- **旁白必须「说人话」**（v4.66 起跨题材通用铁律）：Stage 4 的旁白是念给观众听的，
  一律用日常口语的完整主谓句；**禁止**照抄分幕 `location` 短标签当开场（`黄昏巷弄。`）、
  禁止四字名词块与文言压缩词（`拳脚相交。`）、禁止电报式半文言引导（`只问一句:` / `片刻后`）。
  改这块的入口：`backend/prompts/story_draft.md`（铁律二点五）、`backend/prompts/script_story_draft.md`、
  `backend/prompts/script_narrate.md`（铁律一点五）；地点标签的传入声明在
  `backend/src/stages/s4_parts/s4_storyboard_scope.py`；确定性收敛与体检在
  `backend/src/stages/s4_parts/s4_memory_sync.py`（`sanitize_telegraphic_leads` / `flag_telegraphic_fragments`）。
  改 Prompt 文案前先跑 `tests/test_patch_v466_colloquial_narration.py`，它与 v4.65 / v4.44 / v4.50 的
  文本断言互相牵制（例如 `styles/drama_suspense.md` 不得出现 `连招` / `蒙太奇` / `8~18 字`）。
- **发布文案必须跨题材通用**（v4.67 起）：AI 发布文案只基于**本话已定稿剧本**提炼，
  严禁剧透底牌与后话、严禁编造剧本外人物；严禁写死任何单部作品、角色名或固定流派标签
  （兜底词池只能用形态词与通用情绪词）；发布标签恒定 `>= 4` 个。
  改这块的入口：`backend/prompts/publish_copy.md`（写作规范）、`backend/src/core/publish_copy.py`
  （`normalize_tags` / `ensure_minimum_tags` / `normalize_publish_copy`）、`backend/src/web/routes/publish.py`
  （三端点）；改 Prompt 文案前先跑 `tests/test_patch_v467_publish_copy.py`，它断言 Prompt 不含
  书名号包裹的作品名、不含电报式压缩词，且任何脏模型输出都能补齐到 4 个标签。
- **多站点采集：站点头按域名派生**（v4.69 起）：`Referer: https://www.webtoons.com/` 仍是
  `core.http_client.build_client()` 的默认注入，不得在 Stage 0 / Stage 1 里各自拼请求头；
  Naver Webtoon（`comic.naver.com` / `m.comic.naver.com` 与 `*.pstatic.net` 图床）例外，
  由 `headers_for_url(url)` 派生移动版 `Referer` 与 UA（桌面站是 SPA，只有移动版是 SSR）。
  改这块先跑 `tests/test_patch_v469_naver_and_kr_translation.py`，它与 `test_s0_catalog.py` /
  `test_s1_crawler.py` 的逐请求 Referer 断言、v4.13 / v4.56 的 vision prompt 文本断言互相牵制。
- 提交 / 推送必须由用户显式下令；不要自行 commit 或 push。
- 测试、ruff、tsc、build 任一不过，不算完成。
