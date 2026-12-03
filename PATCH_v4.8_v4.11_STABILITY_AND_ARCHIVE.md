# PATCH v4.8 / v4.9 / v4.10 / v4.11 —— 字幕避头尾、成片提醒、渲染分段降载、话次归档清理

- 基线提交：`f92e903`（`e16b13b` 的父提交）
- 变更规模：5 个提交、27 个文件、**+2331 / −175**。主体是 v4.11 归档清理（`cd2108e` 单提交 +1376/−146），其次是 v4.9 的成片提醒（`2890128` +498/−0，**纯新增，零删除**）

| commit | 子节 | 内容 | 文件数 | 规模 |
| :--- | :--- | :--- | :--- | :--- |
| `e16b13b` | v4.8 | s6 字幕折行中文避头尾禁则 | 2 | +232 / −7（含新测试 151 行） |
| `2890128` | v4.9 | 成片完成声音提醒与桌面通知 | 2 | +498 / −0（`notifications.ts` 新 220 行） |
| `d0eaebc` | v4.10 | 渲染分段 8 幕降到 4 幕，避免换页卡死 | 2 | +9 / −3 |
| `cd2108e` | v4.11 | 已出片话次一键清理过程文件 + 成片硬链接 | 10 | +1376 / −146 |
| `80b9dac` | 测试基建 | pytest-xdist 与 `slow` 标记分级 | 15 | +216 / −19 |

- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_subtitle_render_kinsoku.py tests/test_patch_v411_archive_cleanup.py tests/test_s7_renderer.py -q`

> **编号说明（必读）**：任务要求按 v4.8~v4.11 分子节，本文件按提交顺序分组撰写。源码注释里的补丁号与此分组存在冲突，如实记录、不臆造：

| commit | 源码/提交内注记 |
| :--- | :--- |
| `e16b13b` | 无编号注记（本文件归入 v4.8 子节） |
| `2890128` | `src/utils/notifications.ts` 注释写 **Patch v4.10** |
| `d0eaebc` | 无编号注记（`backend/README.md` 只写「为什么是 4 而不是 8」） |
| `cd2108e` | 注记 **Patch v4.11**（本文件与之一致） |
| `80b9dac` | chore，无功能编号 |

另外：v4.8/v4.9/v4.10 这三个编号在代码里也被节奏补丁（`39da562`/`d7ba4d3`/`19b46f8`）占用，见 `PATCH_v4.6_v4.7_AUTO_PACING_AND_SCENE_BGM.md` 的编号说明表。

---

## 一、为什么做这个补丁

这五个提交都来自「自家作品跑通之后」撞到的真实问题，彼此独立，主题是**让流水线在长话次上不崩、不出丑、不浪费**：

| # | 现象 | 根因（改动前） |
| :--- | :--- | :--- |
| 1 | 字幕换行把「，」「。」「：」甩到行首，或引号/括号被拆成两半（`」` 开头、`「` 结尾） | `wrap_text` 按字符宽度朴素折行，完全不认中文避头尾禁则 |
| 2 | 一话 97 幕渲染要 20+ 分钟，切到别的窗口就忘了回来，也不知道跑完没 | 无任何完成反馈；浏览器标签页不提示 |
| 3 | 16GB M3 Air 渲染到第 10 段时 ffmpeg 打开输出后 11 分钟零字节进展、进程不死，`swap 13.2/14.3GB`、空闲 158MB | 每段 8 幕 → 滤镜输入 19~23 路，内存被推到换页 |
| 4 | 一话出片后过程文件堆到数百 MB~GB（`01_raw` 原图、`05_audio` wav、`07_out/_work` 中间件），手工删又怕删到成片 | 无归档语义；`07_out` 与 `exports` 两份成片各占一份体积 |
| 5 | 全量 880 条 pytest 串行 6 分钟，改一行也不敢跑 | 无并发、无慢测试分级，测试与生产一起跑 `medium` 编码预设 |

## 二、铁律

1. **字幕不许丢字**：折行只决定「在哪里断」，不改任何字符——`"".join(wrapped_lines) == paragraph` 是硬断言。
2. **归档只删过程文件**：`07_out/*.mp4`、本话 `manifest.json`、作品级 `story_bible.json` 永不删除；两份成片靠硬链接合并，不做「删一份」。
3. **归档必须可撤销**：任何从早期阶段重跑都会经 `reset_from_stage` 自动清除归档标记，重新生成过程文件。
4. **提醒不伪造历史**：首次加载只建基线，绝不为「昨天就跑完的话次」补发通知。
5. **内存优先于速度**：分段上限按实测内存定，宁可多切几段，也不让机器进换页。

---

## 三、v4.8：s6 字幕折行中文避头尾禁则（`e16b13b`）

文件：`backend/src/core/subtitle_render.py`（+88）、`backend/tests/test_subtitle_render_kinsoku.py`（新增 151 行）。

### Part 1 禁则字符集

```python
_NO_LINE_START_CHARS = frozenset("，。、；：？！…—·’”）】》」』.,;:!?)]}%")   # 不准出现在行首
_NO_LINE_END_CHARS   = frozenset("“‘（【《「『([")                            # 不准出现在行尾
```

### Part 2 逐字折行 + 合法切点搜索

`wrap_text` 从「按宽度切块」改为逐字推进：

```python
for idx, char in enumerate(paragraph):
    if fits(current + char):
        current += char
        continue
    cut = _find_kinsoku_cut(current, char, idx, paragraph, font, max_width, stroke_width)
    if cut is None:                       # 无禁则冲突 → 允许在字符前断开（朴素折行）
        lines.append(current)
        current = char
    else:
        lines.append(current[:cut])
        current = current[cut:] + char
```

`_is_legal_cut(current, cut)`：断点后第一个字符不能是 `_NO_LINE_START_CHARS`，断点前最后一个字符不能是 `_NO_LINE_END_CHARS`。

`_find_kinsoku_cut(current, char, idx, paragraph, font, max_width, stroke_width) -> int | None` 的候选顺序：

1. 从 `len(current)` 往前找第一个**合法**切点；
2. **句末标点且新行全是标点时**（`tail_all_punct`），优先让新行带上 ≥2 个非标点字符，避免出现「一行只有『。」」的孤尾；
3. 常规情况取「最靠后的合法切点」，即尽量利用整行宽度；
4. `fits(cut)` 判定：`font.getlength(current[cut:] + char) + 2 * stroke_width <= max_width`（描边宽度必须算进去，否则渲染时会被裁）；
5. 一个合法切点都找不到 → 返回 `None`，退回朴素折行（宁可断在禁则处，也不许溢出）。

### Part 3 测试：`backend/tests/test_subtitle_render_kinsoku.py`（7 项）

用 `_FixedWidthFont` 等宽 mock 字体，缺中文字体时 `skip`。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_no_leading_fullwidth_colon_real_case` | 真实事故串里的 `：` 不再落到行首 |
| `test_no_orphan_period_keeps_two_chars_real_case` | 句末 `。` 不孤悬，新行至少带 2 个非标点字符 |
| `test_open_quote_carried_to_next_line` | `「` 不被留在行尾，与后文一起换行 |
| `test_trailing_punctuation_cluster_kept_glued` | 连续标点（`？！」`）整体不拆 |
| `test_empty_paragraph_and_narrow_width_safety` | 空串、极窄宽度不抛异常、不死循环 |
| `test_plain_break_keeps_legacy_position` | 无禁则冲突时断点与旧算法一致（不回归既有排版） |
| `test_render_subtitle_png_smoke` | 端到端出图冒烟 |

---

## 四、v4.9：成片完成声音提醒与桌面通知（`2890128`）

文件：`src/utils/notifications.ts`（新建 220 行）、`src/App.tsx`（+278）。

### Part 1 提醒工具模块

| 导出 | 说明 |
| :--- | :--- |
| `RENDER_NOTIFY_PREFS_KEY = 'w2v_render_notify_prefs'` | `localStorage` 键 |
| `interface RenderNotifyPrefs { soundEnabled: boolean; desktopEnabled: boolean }` | 两项默认 `true` |
| `loadRenderNotifyPrefs()` / `saveRenderNotifyPrefs(prefs)` | 读写；`try/catch` 静默降级（隐私模式下 `localStorage` 会抛） |
| `getAudioContext()` / `primeNotificationAudio()` | 懒建 `AudioContext` 并在用户手势时预热（否则首次提示音被浏览器策略吞掉） |
| `playRenderCompleteChime()` / `playRenderFailedTone()` | 三音上行「完成」/ 双音下行「失败」，**Web Audio 现场合成，不引入任何音频文件** |
| `getDesktopNotificationPermission()` | 返回 `NotificationPermission \| 'unsupported'` |
| `requestDesktopNotificationPermission()` / `showDesktopNotification(options)` | 权限申请与发送 |

### Part 2 `App.tsx` 接入

- `notifyPrefs` state + `notifyPrefsRef` 快照 + `updateNotifyPrefs(patch)`：state / ref / `localStorage` **三处同步**，避免 effect 闭包读到旧值；
- 轮询 job 状态时只比较 `s7_renderer` 的**状态跃迁**（`running` → `done` / `failed`），首次就绪**只建基线、绝不补发历史通知**（铁律 4）；
- 跃迁时：提示音 + 页内 toast + 桌面通知（`showDesktopNotification`，仅在 `desktopEnabled` 且权限已授予）；
- 页面在后台时**轮播标签页标题**（`titleFlashTimerRef` / `originalTitleRef` / `startTitleFlash` / `stopTitleFlash`），回前台还原原标题并顺带同步一次权限状态；
- 顶栏两个开关（声音 / 桌面通知），切换时 toast：`已开启成片完成提示音` 等；浏览器不支持或用户拒绝桌面通知权限时给对应提示，不静默失败。

---

## 五、v4.10：渲染分段 8 幕降到 4 幕（`d0eaebc`）

文件：`backend/src/stages/s7_renderer.py`（+10/−3）、`backend/README.md`（+2）。

```python
_MAX_SCENES_PER_SEGMENT = 4      # 原为 8
```

`backend/README.md` 同步把「每段输入场景数上限」从 ≤26 改到 ≤15，并补上事故记录：

- 环境：2026-11-19，16GB M3 Air；
- 8 幕/段时，前 10 段能跑完（每段约 7 秒），但滤镜图把内存推到换页：`swap 13.2 / 14.3 GB`、空闲内存 `158 MB`；
- 第 10 段 ffmpeg 已经打开输出文件，**11 分钟零字节进展**，进程也不退出（不是 Ctrl-C 能感知的「卡死」而是换页抖动）；
- 降到 4 幕后每段滤镜输入降到 11~15 路，97 场景 → 25 段，稳定跑完。

代价是段数增加（97 场景从 13 段变 25 段）、每段起停开销变多，但换来的是「不会在最后一小时前功尽弃」。

---

## 六、v4.11：已出片话次一键清理过程文件 + 成片硬链接（`cd2108e`）

文件：`backend/src/core/manifest.py`（+193）、`backend/src/stages/s7_renderer.py`（+332）、`backend/src/web/server.py`（+188）、`backend/tests/test_patch_v411_archive_cleanup.py`（新 369）、`backend/tests/test_s7_renderer.py`（+102）、前端 4 个文件（`App.tsx` +96、`CatalogView.tsx` +89、`EpisodeStudioView.tsx` +114、`types/studio.ts` +22、`utils/format.ts` +17）。

### Part 1 归档语义（`backend/src/core/manifest.py`）

```python
ARCHIVE_INTERMEDIATE_DIRS = ("01_raw", "02_panels", "03_vision", "03b_scenes",
                             "04_script", "05_audio", "06_plan")
```

注意 `03b_scenes` **不在** `STAGE_DIR_NAMES` 的七段映射里（它是 v4.0 分幕阶段的产物目录），所以这里按字面量维护，而不是从 stage 表推导——加目录时要两处都改。

新增工具：

- `dir_size(path)`：`rglob` 累加，**不跟随符号链接**（成片是硬链接，跟随会重复计数）；
- `_hardlink_or_copy(src, dst)`：先删目标再 `os.link`，`OSError` 回退 `shutil.copy2`。core 层不允许反向依赖 stages，所以与 `s7_renderer` 里的同名能力是两份等价实现；
- manifest 新增三个字段，旧 manifest 靠默认值向后兼容（`extra="forbid"` 不受影响）：

```python
archived: bool = False
archived_at: str | None = None
archived_duration_ms: int = 0
```

`reset_from_stage(...)` 末尾把这三个字段复位——这是「归档可撤销」的唯一实现点。

### Part 2 `archive_episode_keep_video(...)`

```python
archive_episode_keep_video(episode_no, *, duration_ms=0) -> dict
```

1. **前置条件**：`07_out/{episode_id}.mp4` 或 `exports/EP{no:03d}_*.mp4` 至少一份非空；都没有抛 `ValueError`（`test_archive_without_video_raises_and_keeps_everything`：**一个字节都不动**）；
2. **只有 exports 有片时**：先 `_hardlink_or_copy` 反向恢复到 `07_out`，保证 07_out 是规范源；
3. **时长**：优先用传入的 `duration_ms`，否则读 `06_plan/timeline.json` 的 `total_duration_ms`，写进 `archived_duration_ms`（清理后时间轴文件已被删，成片时长只能靠这个字段，见 `test_archive_uses_passed_duration_when_timeline_has_none`）；
4. `bytes_before = dir_size(episode_dir)`；
5. **删除范围**：`ARCHIVE_INTERMEDIATE_DIRS` 下所有子项（**目录本身保留**，只清内容）+ `07_out/_work` + `bible_snapshots/ep_{no:03d}.json`；
6. **明确不删**：`07_out/*.mp4`、本话 `manifest.json`、作品级 `story_bible.json`；
7. **双份成片合并**：`os.path.samefile` 判定是否已是同一 inode，未合并则 `_hardlink_or_copy` 合并（同盘只占一份体积）；
8. `freed_bytes = max(0, bytes_before - bytes_after)`、`kept_bytes = 07_out 下非符号链接 mp4 之和`；
9. 返回 `{episode_id, episode_no, archived, archived_at, archived_duration_ms, freed_bytes, kept_bytes}`。

幂等性：第二次归档安全且 `freed_bytes == 0`（`test_second_archive_is_safe_and_freed_zero`）。

### Part 3 渲染侧硬链接去重（`s7_renderer.py`）

- `_link_or_copy(src, dst) -> Path`：同 inode 直接跳过，跨设备回退复制；
- `dedupe_series_export_links(series_dir, episode_no, *, episode_id=None) -> Path | None`：以 `07_out` 为**规范源**重建 `exports` 硬链接；`07_out` 缺失时从 `exports` 反向恢复；两侧皆无返回 `None`；
- `07_out/_work` 开跑前先清崩溃残留，成功后 `try/finally` 也清一次（异常也清，避免留下半成品中间件）。

### Part 4 接口（`backend/src/web/server.py`）

| 接口 | 行为 |
| :--- | :--- |
| `POST /api/episodes/{episode_id}/cleanup-intermediates` | 运行中 → 409 `该话正在后台执行任务，请等待完成后再清理`；已归档 → 400 `该话已清理过过程文件（仅留成片）`；无成片 → `ValueError` → 400；成功返回 `{episode_id, freed_bytes, kept_bytes, archived, episode}` |
| `POST /api/series/{series_id}/cleanup-intermediates` | 作品不存在 → 404 `作品未登记：{series_id}`；批量遍历 catalog，**运行中 / 已归档 / 无成片（`ValueError`/`FileNotFoundError`）一律跳过**并进 `skipped_episode_ids`；返回 `{cleaned_count, freed_bytes, skipped_episode_ids}` |

`episode_item` 增加 `archived` 与 `reclaimable_bytes`（归档后为 0，`test_seg_cache_counts_as_reclaimable_and_disappears_after_archive` 用 `_work` 缓存验证）。归档话次保持 `status=done`，**不退化成 idle**；时长三级兜底：`timeline.json` → `archived_duration_ms` → ffprobe。

### Part 5 前端

- `src/components/EpisodeStudioView.tsx`：归档话次显示「已归档（仅留成片）」；按钮「清理过程文件（只留成片）」+「预计释放约 {formatBytes(reclaimable_bytes)}」；点击后先出**内联二次确认条**（禁用 `window.confirm`，避免阻塞式弹窗）；
- `src/components/CatalogView.tsx`：作品级汇总「预计共释放约 …」，说明文案「运行中与已归档的话次自动跳过；`07_out` 与 `exports` 两份成片合并为硬链接，同盘只占一份体积。」；清理结果 toast 展示释放量与跳过数；
- `src/types/studio.ts`：`archived` / `reclaimable_bytes`；`src/utils/format.ts`：新增 `formatBytes`。

### Part 6 测试

`backend/tests/test_patch_v411_archive_cleanup.py`（14 项）：

| 用例 | 断言要点 |
| :--- | :--- |
| `test_archive_clears_intermediates_and_merges_hardlinks` | 七个中间目录清空、双份成片同 inode、`freed_bytes > 0` |
| `test_archive_without_video_raises_and_keeps_everything` | 无成片抛 `ValueError` 且零删除 |
| `test_archive_restores_out_copy_from_exports` | 只有 exports 有片时反向恢复到 `07_out` |
| `test_archive_uses_passed_duration_when_timeline_has_none` | 传入时长优先，写进 `archived_duration_ms` |
| `test_reset_from_stage_clears_archive_flags` | 三个归档字段复位 |
| `test_second_archive_is_safe_and_freed_zero` | 幂等，二次释放 0 |
| `test_seg_cache_counts_as_reclaimable_and_disappears_after_archive` | `_work` 计入可回收、归档后归零 |
| `test_cleanup_api_success_keeps_done_status_and_duration` | 接口后 `status=done`、时长不为空 |
| `test_cleanup_api_conflict_while_running` | 运行中 409 |
| `test_cleanup_api_rejects_without_video` | 无成片 400 |
| `test_cleanup_api_rejects_double_archive` | 重复归档 400 与文案 |
| `test_cleanup_api_unknown_episode_404` | 未知话次 404 |
| `test_series_cleanup_skips_running_archived_and_videoless` | 批量跳过三类，`skipped_episode_ids` 正确 |
| `test_series_cleanup_unknown_series_404` | 未知作品 404 |

`backend/tests/test_s7_renderer.py` 加 4 项：`test_render_episode_clears_work_dir_on_failure`、`test_dedupe_series_export_links_merges_duplicate_copies`、`test_dedupe_series_export_links_restores_missing_out_copy`、`test_dedupe_series_export_links_without_any_video`。

---

## 七、测试基建：pytest-xdist 与 `slow` 分级（`80b9dac`）

15 个文件、+216/−19，功能代码零改动。

- `backend/pyproject.toml`：dev 依赖加 `"pytest-xdist>=3.6"`；`[tool.pytest.ini_options]` 加 `markers = ["slow: 真正拉起 ffmpeg/ffprobe 做视频编码、长链路渲染或完整 E2E 的耗时测试（轻量音频滤镜裁剪不在此列）"]`；
- 22 条真渲染 / E2E 用例标 `slow`；真渲染用例的 `video_preset` 改 `"ultrafast"`（**仅测试调用点**，生产仍走 `RenderConfig.video_preset` 默认 `medium`）；
- 让测试可注入 sleep：
  - `backend/src/providers/tts_minimax.py`：`_RateLimiter.acquire(...)` 与 `MiniMaxTTS.__init__` 增加 `sleep: Callable[[float], Awaitable[None]] = asyncio.sleep`（限流闸门与重试退避共用），测试注入空实现 → 单条用例 270s 降到 2.8s；
  - `backend/src/stages/s0_catalog.py`：`_fetch_catalog_page(..., sleep=asyncio.sleep)`、`_fetch_catalog_batch` 同样可注入；
- 新增根 `AGENTS.md`、扩写 `backend/README.md`：三档测试命令与耗时对比（全量串行 5m59s → 58s；快档 `-n auto -m "not slow"` 12s；`-n auto` 46s；`-n auto --dist loadfile` 30s）。

`--dist loadfile` 的意义：同一文件的用例固定在同一 worker，module 级 fixture 不重复执行，全量档比默认 `--dist load` 快约 1/3。

---

## 八、验收与测试覆盖（汇总）

```bash
cd backend
.venv/bin/python -m pytest tests/test_subtitle_render_kinsoku.py -q          # v4.8
.venv/bin/python -m pytest tests/test_patch_v411_archive_cleanup.py -q       # v4.11
.venv/bin/python -m pytest tests/test_s7_renderer.py -q                      # v4.10 + v4.11 渲染侧
.venv/bin/python -m pytest -n auto -m "not slow"                             # 快档（v4.9 前端无 pytest 覆盖）
npx tsc --noEmit && npm run build                                            # v4.9 / v4.11 前端
```

前端人工回归：

1. 跑一话 S7 → 完成瞬间有提示音 + 桌面通知；切到后台时标签页标题闪烁，回前台还原；
2. 刷新页面 → **不**补发历史通知（基线逻辑）；
3. 字幕预览含长句 + 引号 + 句末标点 → 换行处不出现行首标点、不出现「一行只有一个。」；
4. 出片后点「清理过程文件」→ 二次确认条出现 → 确认后目录只剩成片，`07_out` 与 `exports` 硬链接同 inode，目录体积明显下降；再点一次提示「已归档」。

## 九、兼容性与回滚

**兼容性**

| 维度 | 影响 |
| :--- | :--- |
| 字幕 | 折行位置可能变化（这是本补丁的目的），字符内容不变；`test_plain_break_keeps_legacy_position` 保证无禁则冲突时与旧算法一致 |
| 通知 | 全部本地 Web Audio + Notification API，无网络、无新依赖；`localStorage` 不可用时静默降级为默认开启 |
| 渲染分段 | 只改段数上限，输出的成片内容不受影响；段数变多 → 同名中间文件后缀序号变化，`_work` 清理逻辑不变 |
| 归档 | manifest 三个新字段有默认值，旧 manifest 可直接读；未归档话次 `reclaimable_bytes` 照常计算 |
| 硬链接 | 仅在**同一文件系统**内生效；跨设备自动回退 `shutil.copy2`（会失去「只占一份」的收益，但不报错） |

**回滚**

- v4.8：`git revert e16b13b`，`wrap_text` 回到朴素折行，避头尾现象复现。
- v4.9：`git revert 2890128`，仅前端，无数据迁移。
- v4.10：把 `_MAX_SCENES_PER_SEGMENT` 改回 8 即可（或 revert `d0eaebc`）；8GB/16GB 机器上请勿回滚此项。
- v4.11：`git revert cd2108e`。**注意**：已归档话次的中间目录已被删除，回滚代码不会把它们变回来——需从 `07_out`/`exports` 成片出发重跑对应阶段（`reset_from_stage` 会清标记，重跑会重新生成中间产物）。回滚前建议先备份 `manifest.json` 与成片。
- 已归档话次的 `archived_duration_ms` 是时长唯一来源（timeline 已删），回滚前不要清这个字段，否则列表时长会退化成 ffprobe 读取（较慢但可用）。
