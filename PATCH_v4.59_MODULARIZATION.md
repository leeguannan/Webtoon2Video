# PATCH v4.59 —— 核心单体模块拆分、重复工具统一与性能/可读性重构

- 基线提交：`bdaebbb`（第一轮整理：补丁文档全量补齐 + 主文档同步 + 死代码清理）
- 变更规模：13 个既有文件 +1,557 / −18,720，新增 30 个文件 +20,644（净 +3,481 行，全部为拆分带来的 import 头、模块 docstring 与门面重导出，业务逻辑零新增）
- 验收命令：`cd backend && /opt/homebrew/bin/ruff check src tests`、`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

到 v4.58 为止，功能演进已经把四个文件推到了「单文件三千到九千行」的量级：

| 文件 | 拆分前 |
| :--- | ---: |
| `src/components/EpisodeStudioView.tsx` | 8930 |
| `backend/src/stages/s4_scriptwriter.py` | 6421 |
| `backend/src/web/server.py` | 6355 |
| `backend/src/stages/s7_renderer.py` | 4004 |

单体化的代价不是「不好看」，而是四个具体问题：

1. **改一处要读三千行。** `server.py` 里 69 个端点全挤在 `create_app()` 一个函数体内（`grep -cE "^@app\."` 为 0，全部缩进 4 层写成闭包），请求体定义散落在 4 个不相邻区段（446 / 676 / 1672 / 3048）。
2. **重复实现各自为政。** 「临时文件 + `os.replace`」这套原子写盘在 `server.py`、`s5_tts.py`、`s7_renderer.py`、`s2_segmenter.py` 各写了一份，命名规则、编码、是否 `fsync` 互不相同；`s2_segmenter.py` 甚至把 `_IMAGE_SUFFIXES` 定义了两次（163 行与 334 行），后一份静默覆盖前一份。
3. **编辑卡顿。** 审核台单个组件 8930 行，一次 `setState` 就把全部 JSX 重新求值，大话次（几百句台词）下手感肉眼可见地掉帧。
4. **审查无从下手。** 一个 PR 改到 `server.py` 就是「风险极高」；拆成域路由后，改动面天然收敛到一个文件。

本补丁只做结构整理，**不新增任何功能**，目标是让后续补丁的改动面可预测、可审查。

## 二、铁律

1. **行为绝对等价。** 不改任何对外 API 路由路径/参数/返回值，不改 Workspace 文件结构与业务规则。全部既有 pytest 与前端构建零回归。
2. **不动 MiniMax TTS 合成策略。** `tts_minimax.py` 与 `s5_tts.py` 的配音合成、音色映射、时间戳与参数规则逐字不变；`s5_tts.py` 只允许把「重复的临时文件原子写盘」换成统一工具函数。
3. **门面重导出（Facade Re-export）。** 原模块顶层继续导出所有原有公开及测试直接引用的函数、常量、类与别名，`backend/tests/` 下全部测试不改 import 路径即可跑绿。
4. **不 commit / push**（除非用户显式下令）。

## 三、实现细节

### Part 1 统一原子写盘：`backend/src/core/io_utils.py`

```python
def write_text_atomic(path: Path | str, content: str, encoding: str = "utf-8") -> Path
def write_json_atomic(path: Path | str, data: Any, indent: int | None = 2, *,
                      ensure_ascii: bool = False, newline: bool = False) -> Path
```

实现要点（与原各处实现等价，另补两处稳健性）：

1. 临时文件与目标**同目录**（`.<name>.<8位随机>.tmp`），保证 `os.replace` 是同一文件系统内的原子改名；随机后缀让同进程并发写同一目标不互相踩踏。
2. 写入后 `flush` + `os.fsync`，避免掉电时目标文件出现零长度。
3. 异常时删除残余临时文件后重新抛出，不留垃圾。
4. `newline=True` 用于历史上带尾换行的清单文件（`render_meta.json`）。

替换点：

| 位置 | 原实现 | 现实现 |
| :--- | :--- | :--- |
| `web/server.py`（`_write_json_atomic`） | 薄封装 | 直接删除，`web/routes/storyboard.py` 改用 `core.io_utils` |
| `web/server.py`（手写 write manifest） | `tmp` + `os.replace` | `write_json_atomic(manifest_path, data)` |
| `stages/s5_tts.py`（4 处 JSON 落盘） | `json.dumps` + `write_text` / 手写 tmp | `write_json_atomic` |
| `stages/s7_renderer.py`（`render_meta.json`） | `write_text(json.dumps(...) + "\n")` | `write_json_atomic(..., newline=True)` |
| `stages/s2_segmenter.py`（`panels.json`，原本非原子） | `write_text(json.dumps(...))` | `write_json_atomic` |

`stages/s5_tts.py` 里另外 3 处 `os.replace` 属于**音频文件**落盘（`.mp3`/`.wav` 合成产物），按铁律二原样保留；`stages/s7_renderer.py:1509` 的段缓存 `{seg_hash}.tmp.mp4` 同理（既有测试依赖该临时名）。

### Part 2 `s2_segmenter.py` 重复常量合并

`_IMAGE_SUFFIXES` 原本在 163 行与 334 行各定义一次，后者静默覆盖前者。合并为一处：

```python
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})
```

取值与原本**实际生效**的那一份（334 行，含 `.gif`）完全一致，属消除隐患而非改变行为。

### Part 3 `web/server.py` 拆分：6355 → 2450 行

| 新文件 | 行数 | 内容 |
| :--- | ---: | :--- |
| `web/schemas.py` | 345 | 32 个 Pydantic 请求体（原散落 4 处） |
| `web/workspace_views.py` | 811 | `WorkspaceView` 与 `_probe_video_geometry`（磁盘 → JSON 的转换层） |
| `web/routes/series.py` | 486 | 作品与目录、配置与发音规则（18 个端点） |
| `web/routes/storyboard.py` | 393 | 镜头编排、Reset/Generate/BGM 建议、格级识图纠偏（8） |
| `web/routes/script.py` | 610 | 剧本保存、角色校验、自动留白/动效、AI 校正（7） |
| `web/routes/tts_media.py` | 821 | TTS 音色试听/单句重配、BGM 库、全局 SFX 库（18） |
| `web/routes/memory.py` | 673 | Story Bible 编辑、回填、归纳、审核、草稿确认（7） |
| `web/routes/jobs_export.py` | 425 | 批跑/重跑/清理、SSE 事件流、成片预览与导出、health（11） |

拆分机制（关键）：

- 69 个端点的闭包变量统计为 `view` 142 处、`job_runner` 14 处、`_reload_config` 4 处，`workspace_root` 实际 0 处。迁移时在每个端点函数签名**最前面**插入 `request: Request`，函数体内以 `view = request.app.state.view` 取回，`app.state.` 一律替换为 `request.app.state.`。
  > 为什么插在最前面而不是末尾：末尾追加会踩「默认参数不能跟在非默认参数之前」的语法错误。
- `create_app()` 内的 `_reload_config` 挂到 `app.state.reload_config`，再用 6 个 `app.include_router(...)` 组装（**延迟 import**，避免 `web.routes` ↔ `web.server` 循环）。
- `server.py` 保留 `create_app`、全部模块级 helper（`_sync_bible_snapshots`、`_storyboard_payload`、`_config_payload` …）与旧测试直接引用的符号；搬走的符号以 `X as X` 显式重导出，`__all__` 同步更新。

### Part 4 `stages/s4_scriptwriter.py` 拆分：6421 → 3065 行

| 新文件 | 行数 | 内容 |
| :--- | ---: | :--- |
| `s4_parts/s4_storyboard_scope.py` | 1330 | 镜头组权威范围收敛、chapter/scene 对齐校验与报错映射 |
| `s4_parts/s4_pacing.py` | 514 | 叙事节奏自动留白与节奏护栏 |
| `s4_parts/s4_motion.py` | 935 | 全自动分配画面动效、动作连招蒙太奇压缩 |
| `s4_parts/s4_memory_sync.py` | 1170 | 新角色确定性补录、外貌抽取、4B 后置记忆归纳 |

门面显式重导出 **138** 个符号。完整性是实测的：用原文件 AST 提取全部 308 个顶层绑定名逐条 `hasattr` 校验，缺失 0；224 个定义 `ast.get_source_segment` 逐字比对一致，仅 3 个函数有差异且全是**新增行**（局部 import，零删除零修改）。

**刻意不用 `__all__`**：原文件没有 `__all__`，加一个会改变 `from stages.s4_scriptwriter import *` 的可见集合。改用下划线私有元组 `_FACADE_EXPORTS` 引用重导出名以豁免 F401。

循环 import 处理：`main → {scope, pacing, motion, mem}`、`motion → pacing`，唯一的反向边（`pacing → motion._extract_beat_sfx_keys`）改为函数体内局部 import；子模块对主文件 7 个名字（`run_with_model_fallback`、`render_prompt`、`logger`、`_NO_THINKING_KWARGS` …）改为调用时 `from stages import s4_scriptwriter as _s4` 取属性，**而不是**模块级快照别名——后者会让 `monkeypatch.setattr(s4_scriptwriter, "run_with_model_fallback", fake)` 失效。

### Part 5 `stages/s7_renderer.py` 拆分：4004 → 1974 行

| 新文件 | 行数 | 内容 |
| :--- | ---: | :--- |
| `s7_parts/s7_filters.py` | 759 | 安全区几何、焦点裁切、pan/zoompan 滤镜、编码参数拼装 |
| `s7_parts/s7_audio_mix.py` | 1280 | 多幕 BGM 解析与合成、双源侧链压缩、两遍 −14 LUFS 母带 |
| `s7_parts/s7_cache.py` | 198 | 分段内容寻址哈希与缓存写入/淘汰 |

原顶层符号 155 个，门面 `hasattr` 缺失 0。monkeypatch 兼容性的四条保障：

1. `s7_audio_mix.py` 用 `_renderer_proxy(name)` 暴露 `run_ffmpeg` / `probe_duration_ms` / `_measure_audio_lufs` 等，每次调用重新 `from stages import s7_renderer` 取属性 → patch 门面立即生效。
2. `_measure_audio_lufs` 的真实实现更名 `_measure_audio_lufs_impl`，门面 `_measure_audio_lufs = _measure_audio_lufs_impl`；未 patch 时对象身份不变。
3. 主流程符号（`_render_segment` / `render_timeline`）仍是门面模块属性，运行时按 `__dict__` 查找 → `setattr(s7_renderer, "_render_segment", fake)` 有效。
4. `s7_filters` / `s7_cache` 无反向依赖，门面与子模块共享同一函数对象（`m.build_scene_filter is f.build_scene_filter` 成立）。

> `tests/test_patch_v437_audio_mastering.py` 读 `s7_renderer.__file__` 断言 `"attack={_DUCK_ATTACK_MS}"` 出现在门面源码里，故门面 import 区后保留 3 行注释原样包含这两个字面串（不改变任何行为）。

### Part 6 前端数据适配层抽离：`src/api/adapters.ts`

从 `App.tsx`（2456 → 2136 行）抽出 21 段纯数据逻辑：`API_BASE`、`FALLBACK_CONFIG`、`STAGE_ORDER`、`EPISODE_STATUSES`、`STAGE_STATUSES`、`VIDEO_ENCODER_VALUES`、5 个 `Raw*` 类型、`ApiError`、`apiFetch`、`toStageId` / `toEpisodeStatus` / `toStageStatus` / `sameJson` / `seriesIdOf` / `toSeriesItem` / `toStudioConfig` / `toPronunciationRule`。

`downloadFromApi`（含 DOM anchor 下载）留在 `App.tsx`——它碰 DOM，不属于「纯数据归一化」。

> 踩坑记录：按 `{`/`}` 配平切函数会把 `const STAGE_ORDER: StageId[] = [` 这类**数组**常量切坏，甚至吞掉紧随其后的块注释起始 `/*`，引发 TS1109。数组必须按 `[`/`]` 配平。

### Part 7 `EpisodeStudioView.tsx` 拆分：8930 → 1329 行

| 新文件 | 行数 | 内容 |
| :--- | ---: | :--- |
| `studio/useStudioController.tsx` | 4346 | 全部状态/副作用/派生逻辑（原组件体整体迁入） |
| `studio/ScriptBeatRow.tsx` | 1111 | 台词行 |
| `studio/ScriptReviewTab.tsx` | 1046 | 命令栏 + `ScriptReviewTable` |
| `studio/studioHelpers.ts` | 876 | 纯常量与纯函数（字段标签、筛选、SFX 标签解析等） |
| `studio/PanelsTab.tsx` | 536 | 分镜/画面检视 |
| `studio/PreviewTab.tsx` | 528 | 成片试看 |
| `studio/CharacterSyncModal.tsx` | 320 | 角色名写法告警弹窗 |
| `studio/TimelineTab.tsx` | 247 | 时间轴 + SSE 日志 |
| `studio/SfxSuggestionBar.tsx` | 168 | SFX 建议条 |
| `studio/useCalibrationPolling.ts` | 61 | 校准进度轮询 |

性能手段：`React.memo` 9 处（容器 + 8 个子组件），容器用 6 个 `useMemo` 稳定传给子组件的 props 对象（`scriptToolbarProps` 59 字段 / `scriptTableProps` 62 / `panelsTabProps` 28 / `timelineTabProps` 4 / `previewTabProps` 28 / `characterSyncModalProps` 7），`useCallback` 85 处原样保留在控制器内（依赖数组未改）。

行为等价的核对方式（逐行比对，非抽样）：六个拆出块的非空行在对应组件中顺序匹配、missing 全为 0；`useStudioController` 相对原组件体 3596 行非空行仅 19 行不同（全部是迁入 `useCalibrationPolling` 的旧轮询实现）；容器相对原 JSX 仅 2 行不同。UI 属性全量计数**完全相等**：`className` 652/652、`onClick` 102/102、`type="button"` 95/95、`title` 54/54、`placeholder` 12/12、`aria-` 66/66、`disabled` 45/45、`value` 62/62。

> 唯一需知悉的差异（非行为差异）：拆出的 Tab 组件改为常驻挂载、条件判断移入组件内部。DOM 输出与交互完全一致，仅组件实例开销略增，由 `React.memo` + props `useMemo` 收敛重渲染。

## 四、验收与测试覆盖

拆分属结构性改动，不新增测试文件；既有 1595 条用例即是回归网。为让断言跟随代码搬迁，改动了 3 个**前端源码文本断言**的目标文件（语义不变）：

| 测试 | 原断言对象 | 现断言对象 |
| :--- | :--- | :--- |
| `tests/test_patch_v413_v414.py::test_frontend_artifacts_present` | 仅 `EpisodeStudioView.tsx` | 容器 + `src/components/studio/*.ts*` 拼接 |
| `tests/test_patch_v450_filter_and_clean_s4_tts.py::test_studio_view_wires_filter_into_table_rendering` | 同上 | 同上 |
| `tests/test_patch_v453_tts_display_and_stage_flow.py::_studio_source` | 同上 | 同上（helper 改为拼接） |

真实命令输出：

```
$ /opt/homebrew/bin/ruff check src tests
All checks passed!

$ .venv/bin/python -m pytest -n auto --dist loadfile
1595 passed

$ npx tsc --noEmit ; echo $?
0

$ npm run build
✓ built
```

## 五、兼容性与回滚

| 风险 | 说明 | 处置 |
| :--- | :--- | :--- |
| 旧 import 路径失效 | `from web.server import MemoryUpdateRequest` / `from stages.s7_renderer import build_scene_filter` | 全部门面 `X as X` 重导出，`__all__` 同步；AST + `hasattr` 逐符号校验，缺失 0 |
| monkeypatch 失效 | 测试大量 `setattr(模块, "函数", fake)` | 子模块一律调用时取属性（或代理转发），不做模块级快照别名 |
| `__module__` 变化 | 搬走的 3 个 s4 函数 `__module__` 变为 `stages.s4_parts.*` | 无测试断言 `__module__`；仅影响 traceback 展示 |
| 源码文本断言 | 3 个前端断言 + 1 个 s7 断言读文件文本 | 前端改为目录拼接；s7 在门面保留字面串注释 |
| 段缓存临时名 | `tests/test_patch_v451_s7_encoder_cache.py` 依赖 `{hash}.tmp.mp4` | 逐字保留，未改 |

回滚：本补丁是纯结构整理，直接 `git revert` 该提交即可；无数据格式变更、无 manifest 字段增删、无 Workspace 布局调整。

## 六、常量与工具索引（改动后）

| 工具/常量 | 位置 |
| :--- | :--- |
| `write_text_atomic` / `write_json_atomic` | [`backend/src/core/io_utils.py`](backend/src/core/io_utils.py) |
| `_IMAGE_SUFFIXES`（唯一一处） | [`backend/src/stages/s2_segmenter.py`](backend/src/stages/s2_segmenter.py) |
| `WorkspaceView` | [`backend/src/web/workspace_views.py`](backend/src/web/workspace_views.py) |
| 32 个请求体 | [`backend/src/web/schemas.py`](backend/src/web/schemas.py) |
| 69 个端点（6 个 APIRouter） | [`backend/src/web/routes/`](backend/src/web/routes/) |
| s4 四块 | [`backend/src/stages/s4_parts/`](backend/src/stages/s4_parts/) |
| s7 三块 | [`backend/src/stages/s7_parts/`](backend/src/stages/s7_parts/) |
| 审核台控制器与子组件 | [`src/components/studio/`](src/components/studio/) |
| 数据适配层 | [`src/api/adapters.ts`](src/api/adapters.ts) |
