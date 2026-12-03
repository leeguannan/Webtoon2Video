# PATCH v4.52 —— 低画质快速审片草稿出片 + 一键转正式高清

- 基线提交：`0a91868`（PATCH v4.51 收尾：分段缓存归档清理 + 可回收口径对齐 + 章节并发接入配置页）
- 变更规模：9 个文件改动 +1911/−108；新增 `backend/tests/test_patch_v452_draft_preview.py`（616 行），后端 4 文件、前端 4 文件
- 验收命令：`cd backend && pytest -n auto --dist loadfile`、`cd backend && ruff check src tests`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

v4.51 把 Stage 7 的**重复出片**成本压下去了（分段缓存命中零编码），但**第一次**出片仍然是全量正式渲染：1080×1920、30fps、`libx264 medium`、两遍 `loudnorm`。一条 60 秒的成品在 M3 上要 6~8 分钟。

这就造成一个尴尬的工作流：

| 阶段 | 用户真正想知道的 | 代价 |
| :--- | :--- | :--- |
| 第一次出片 | 分镜对不对、字幕位置偏不偏、运镜顺不顺 | 6~8 分钟 |
| 发现问题改一处运镜 | 同上 | 又 6~8 分钟（缓存只救改动没碰到的段） |
| 改了 8 轮才满意 | 同上 | 累计 1 小时 |

高画质在"审片"这个环节是**纯浪费**——审的是构图与节奏，不是码率。于是这一版把"出片"拆成两档：

| 档位 | 分辨率 | 帧率 | 编码 | 用途 |
| :--- | :--- | :-- | :--- | :--- |
| `draft`（审片草稿） | 540×960 | 15fps | `ultrafast` / `crf 26` / `900k` | 审片，落在 `07_out/_draft/` |
| `final`（正式高清） | 1080×1920 | 30fps | `medium` / 既有码率 | 交付，落在 `07_out/` 与 `exports/` |

真机实测（`wt_3924/ep_001`）：草稿 **81.7 秒**出片，540×960@15fps + AAC 44.1kHz。相比 6~8 分钟，审片循环从"喝杯咖啡"变成"刷个手机"。

但这带来新的风险：**草稿一旦混进正式目录，就会被下载、被归档、被批量打包**。所以这个补丁的复杂度有八成花在"隔离"上，而不是渲染本身。

## 二、铁律

1. **草稿只写 `07_out/_draft/{episode_id}_draft.mp4`，绝不写 `exports/` 正式目录。** 草稿不是"差一点的成品"，是"临时审片件"，它不配拥有正式交付路径。
2. **草稿与正式的分段缓存互不污染。** `quality` 与 `fast_draft` 必须进 `_compute_segment_hash`，否则草稿渲出的 540p 分段会被正式渲染复用。
3. **只有草稿、没有正式成片时，归档必须报错而不是静默成功。** 归档会删 `_work` 与 `_seg_cache`，若此时唯一的成片是草稿，删完就只剩一个 540p 的审片件被当成交付物。
4. **重跑 Stage 7 必须保留 `_seg_cache`。** 否则"改一处运镜重跑"会退化成整话全量编码——v4.51 的缓存收益在草稿流程里会被瞬间抹平。
5. **「一键转高清」必须走 `quality=final` 的完整渲染，不允许把草稿视频流上采样或直接改名。** 540p 上采样成 1080p 是假高清，画质比草稿更糟（模糊 + 大文件）。
6. **草稿的几何参数化不得改动正式档常量。** 1080×1920 的安全区、超采样倍率必须与 v4.51 逐值一致。

## 三、实现细节

### 3.1 Part 1 —— Stage 7 双画质渲染（`s7_renderer.py`）

**类型与常量。**

```python
RenderQuality = Literal["final", "draft"]
```

| 常量 | 值 | 含义 |
| :--- | :-- | :--- |
| `_DRAFT_DIR_NAME` | `"_draft"` | 草稿输出目录名 |
| `_RENDER_META_FILENAME` | `"render_meta.json"` | 成片元数据 |
| `_DRAFT_FPS` | `15` | 草稿帧率上限 |
| `_DRAFT_SCALE` | `0.5` | 草稿画幅比例 |
| `_DRAFT_VIDEO_PRESET` | `"ultrafast"` | 草稿 x264 preset |
| `_DRAFT_VIDEO_CRF` | `26` | 草稿 CRF |
| `_DRAFT_VIDEO_BITRATE` / `_MAXRATE` / `_BUFSIZE` | `"900k"` / `"1400k"` / `"1800k"` | 草稿码率三件套 |
| `_DRAFT_BACKGROUND_BLUR_FILTER` | `"boxblur=10:2"` | 草稿背景模糊（半径减半，省 CPU） |

**几何参数化 `_layout_geometry(width, height, *, fast_draft=False)`** 返回 `(safe_w, safe_h, safe_top, safe_zone_h, ss_w, ss_h)`：

- 1080×1920 非草稿时**严格**返回现网常量 `(SAFE_WIDTH, SAFE_BOX_HEIGHT, SAFE_TOP, SAFE_ZONE_HEIGHT, SS_WIDTH, SS_HEIGHT)` = `(1020, 1220, 180, 1260, 2040, 2440)`（铁律 6）；
- 其它尺寸按 `ratio = canvas_w / DEFAULT_WIDTH` 等比缩放 + `_even` 取偶：540×960 → `(510, 610, 90, 630)`；
- `fast_draft=True` 时 `ss = safe`，**取消 2x 超采样** —— 草稿不需要抗锯齿级精度，超采样是草稿档最贵的一环。

**扫镜速度按超采样宽度折算。** `_pan_axis_expressions(...)` 内 `speed_cap *= max(0.0, float(ss_w) / float(SS_WIDTH))`，保证草稿与正式档的"扫镜视觉位移占画面比例"一致，否则同一份运镜参数在草稿里会显得更快。

**编码参数 `_build_video_encode_args(..., fast_draft: bool = False)`：** 草稿分支**不**给 `-minrate`（`900k` 与既有 `_VIDEO_MINRATE` 的 `2500k` 直接矛盾，ffmpeg 会报错），**不**给 `-x264-params aq-mode=3`（ultrafast 下无意义且拖慢）。

**母带走捷径。** `fast_draft` 时打印 `[s7] 母带（草稿档）：跳过两遍 loudnorm，直接使用预混结果` 并 `shutil.copyfile(pre_master, master_path)`。`amix` + `alimiter` 照旧（那是混音正确性，不是画质），只砍掉两遍响度分析——对 60 秒音轨来说这是纯 CPU 开销。

**字幕 PNG 复用 Stage 6 资产。** `_prepare_subtitle_png(png_path, out_path, *, scale_x=1.0, scale_y=1.0)`：先裁 bbox，再按 `sx/sy` 以 BILINEAR resize，返回 `(round(x0*sx), round(y0*sy))` 作为新偏移。**不重新渲染字幕**，只缩放既有 PNG —— 草稿与正式的字幕视觉完全同源。

**成片图整体缩放。** 新增 `_scale_composed_image(src, dst, *, width, height)`：RGBA + LANCZOS 整图缩放。封面与片尾是 Stage 7 在 1080×1920 上合成好的，草稿档整体缩到目标尺寸后在 `work_dir/cover_draft.png`、`outro_draft.png` 使用。

**缓存键加画质（铁律 2）。** `_compute_segment_hash` 新增 `quality: str = "final"` 与 `fast_draft: bool = False`，parts 追加 `quality={x}|draft={0|1}`。

**`render_timeline(..., quality: RenderQuality = "final")`：**

```python
draft_mode = str(quality).strip().lower() == "draft"
out_w = _even(max(270, round(width * 0.5)))
out_h = _even(max(480, round(height * 0.5)))
out_fps = min(fps, 15)
```

`max(270, ...)` / `max(480, ...)` 是下限保护：传入一个畸形小画布时不会算出 0 或负数。

**`render_episode(..., quality: RenderQuality = "final")`：** 草稿路径 `out_dir / "_draft" / f"{episode_id}_draft.mp4"`，正式路径 `out_dir / f"{episode_id}.mp4"`；渲染后写 `out_dir/render_meta.json`：

```json
{
  "latest_quality": "draft",
  "draft":  {"width": 540, "height": 960, "fps": 15, "size_bytes": ..., "rendered_at": ..., "duration_ms": ..., "path": "..."},
  "final":  {...}
}
```

草稿档**不写 `exports/`**（铁律 1）。`meta["draft"]` / `meta["final"]` 各自独立累积，互不覆盖。

### 3.2 Part 2 —— 重跑保留缓存与归档安全（`core/manifest.py`）

**`reset_from_stage(..., preserve_seg_cache: bool = False)`：**

```python
elif stage == "s7_renderer" and preserve_seg_cache:
    _clear_dir_keeping(stage_dir, (SEG_CACHE_DIR_NAME,))
```

清 Stage 7 目录时**保留** `_seg_cache`（铁律 4）。默认 `False`，即既有行为不变——只有"审片后改一处重跑"这条链路才传 `True`。

**归档拒绝只有草稿的话次（铁律 3）：**

```python
if not out_ready and not export_paths:
    if 存在 _draft/*.mp4:
        raise FileNotFoundError(f"ep_{episode_no:03d} 没有可用正式成片（只有审片草稿），请先完成正式高清出片后再归档")
```

`server.py` 侧把 `FileNotFoundError` 转成 `HTTPException(409)`；批量清理路径 `except (ValueError, FileNotFoundError)` 跳过该话继续处理。

**归档清理补 `_draft`：** `archive_episode_keep_video` 增加 `shutil.rmtree(out_dir / "_draft", ignore_errors=True)`，与 v4.51 加的 `_seg_cache` 清理并列。归档后 `07_out/` 只剩正式成片。

### 3.3 Part 3 —— 调度器透传画质（`web/job_runner.py`）

- `submit(..., quality: str = "final")`，日志 `[调度器] 已入队：{from_stage} 起，模式 {mode}，出片画质 {quality_label}`（`quality_label` 为「审片草稿」/「正式高清」）；
- `_run_episode` / reset 链路全量透传 `quality`；
- Stage 7 重置时固定 `preserve_seg_cache=True`（草稿链路必然要复用分段）；
- `_stage_s7` 调 `render_episode(..., quality="draft" if quality == "draft" else "final")` —— 显式白名单而非直接透传，防脏值；
- 阶段摘要按画质分档：`stage_state["summary"] = "审片草稿 540×960·15fps"` / `"正式高清 1080×1920·30fps"`。

### 3.4 Part 4 —— API 层（`web/server.py`）

**新增 `_probe_video_geometry(path)`：** 用 ffprobe 读 `width` / `height` / `r_frame_rate`，失败返回 `{}`。历史成片没有 `render_meta.json`，靠它现场兜底。

**新增 `_resolve_export_mp4(episode_dir, episode_id, episode_no, render_status, quality) -> tuple[Path, str]`：**

| quality | 解析规则 |
| :--- | :--- |
| `final` | 只认 `07_out/{episode_id}.mp4`，没有就返回 `__missing_` 占位（由调用方转 404） |
| `draft` | 只认 `_draft/{episode_id}_draft.mp4` |
| `auto` | 优先正式；只有草稿时改名为 `ep_XXX_draft.mp4` 下载 |

找不到时统一返回 `out_dir / f"__missing_{episode_id}.mp4"` 这个哨兵路径，调用方判名字决定 404 文案。

**`WorkspaceView.episode_render_status(...)`：** 返回 `{draft_ready, final_ready, latest_quality, draft_info, final_info}`。每个话次列表项都带上，前端不用二次查询。

**新增内联播放接口：**

```
GET /api/episodes/{episode_id}/video?quality=auto|draft|final
```

- `auto` 优先 `latest_quality`，其次回退到实际存在的那个；
- 404 `找不到话次：{episode_id}` / `尚未生成可播放的成片`；
- `FileResponse(target, media_type="video/mp4")`，**不带 `attachment`** —— 浏览器要能直接 `<video>` 播放（带 `attachment` 会触发下载）。

**导出接口加 `quality`：** `export_episode` 用 `_resolve_export_mp4` 决定文件名，草稿下载名带 `_draft` 后缀。

**批量出片透传：** `submit_batch(..., quality=payload.quality)`；`RunRequest` 与导出请求都新增 `quality: Literal["final", "draft"] = "final"`。

**批量打包只认正式：** export-zip 走 `isFinalReady` 口径，只要话次只有草稿，该话次不进包（整批只有草稿时 404）。

**磁盘口径：** `episode_disk_metrics` 增加 `reclaimable += dir_size(episode_dir / "07_out" / "_draft")` —— 草稿是临时文件，归档会清它，口径与 v4.51 的 `_seg_cache` 一致。

### 3.5 Part 5 —— 前端（4 文件）

**`types/studio.ts`：** 新增 `export type RenderQuality = 'final' | 'draft'`、`EpisodeRenderStatus`（`draft_ready` / `final_ready` / `latest_quality` / `draft_info` / `final_info`）、`EpisodeItem.render_status?`，以及

```ts
export const isFinalReady = (ep) =>
  ep.render_status?.final_ready ?? (ep.stages?.find(s => s.id === 's7_renderer')?.status === 'done')
```

`??` 后面的兜底是给老数据用的（没有 `render_status` 字段时退回看 Stage 7 状态）。同时新增 `RENDER_QUALITY_STORAGE_KEY = 'w2v.renderQuality'` 与 `readStoredRenderQuality()` / `storeRenderQuality()`，让画质选择跨刷新生效。

**`CatalogView.tsx`：** 新增「出片画质」开关（正式高清 1080p / 审片草稿 540p），`title` 直说草稿「只落在 `07_out/_draft/`，绝不写入 `exports/` 正式目录」。成片状态列升级为三态：

- 「审片草稿 · 540p」琥珀徽章 + 「转高清」按钮（`Sparkles` 图标，调 `onRerunFromStage(ep.episode_id, 's7_renderer', 'final')`）；
- 「正式成片 · 1080p」翡翠徽章；
- 下载按 `isFinalReady ? 'final' : draft_ready ? 'draft' : 'auto'` 选 quality。

`renderedCount` 与「可一键清理」口径同步改用 `isFinalReady(e)`，否则"有草稿没正式"的话次会被算成已出片。

**`EpisodeStudioView.tsx`：** 新增 `renderStatus` / `hasDraftVideo` / `isDraftStage = !hasFinalVideo || latestRenderQuality === 'draft'`、`videoCacheKey` state（URL 加 `t=` 破缓存）；`handleStageRerunClick(stage, quality)` 支持带画质重跑；S7 卡片加「快速草稿 (540p)」按钮；TAB 4 从"成片预览"升级为「真片审核台」：

```tsx
<video controls src={`/api/episodes/${episode_id}/video?quality=${playableQuality}&t=${videoCacheKey}`} />
```

9:16 竖屏容器；状态文案「审片草稿 540×960 · 15fps 已就绪（未写入 exports/）」；操作按钮「审核无误 · 一键正式高清出片 (1080p)」「再出一版草稿 (540p)」「下载草稿 (.mp4)」，并显式提示草稿未写 `exports/`。

**`App.tsx`：** 画质状态提在顶层，读写 `localStorage`，向 `CatalogView` / `EpisodeStudioView` 下传；导出回调签名扩展为 `(episodeId, stageId, quality?)`。

## 四、验收与测试覆盖

新增 `backend/tests/test_patch_v452_draft_preview.py`（616 行，**15 例**）。模块 docstring 声明四块：Stage 7 草稿渲染（真跑 ffmpeg）、输出隔离与归档安全、分段缓存跨重跑保留、Web API。

**1. 双画质渲染（5 例）**

- `test_draft_render_timeline_is_540x960_at_15fps`：ffprobe 检到 video 与 audio 流都在；`width == 540`、`height == 960`、`14.0 <= fps <= 16.0`。
- `test_final_render_still_1080x1920`：正式档仍是 `1080×1920`（铁律 6 的反向守卫）。
- `test_draft_and_final_use_separate_segment_cache`：`_DRAFT_FPS == 15`、`_DRAFT_SCALE == 0.5`、`_DRAFT_VIDEO_PRESET == "ultrafast"`；同一时间线 `draft_hash != final_hash`（铁律 2）。
- `test_layout_geometry_keeps_final_constants_and_scales_draft`：`_layout_geometry(1080, 1920) == (1020, 1220, 180, 1260, 2040, 2440)`；草稿 `(safe_w, safe_h, safe_top, safe_zone_h) == (510, 610, 90, 630)`、`(ss_w, ss_h) == (510, 610)`（超采样被取消）；`_layout_geometry(540, 960)[4:] == (1020, 1220)`（`ratio < 1` 时不越界）。
- `test_draft_render_episode_only_writes_draft_output`：`out_path.name == "ep_001_draft.mp4"`、`out_path.parent == out_dir / "_draft"`；正式 `ep_001.mp4` 不存在、`exports/` 目录不存在（铁律 1）；`meta["latest_quality"] == "draft"`、`meta["draft"]` 的 width/height/fps/size_bytes 齐全、`"final" not in meta`。

**2. 输出隔离与归档（3 例）**

- `test_final_render_episode_writes_formal_output`：`out_path == out_dir / "ep_001.mp4"`、`exports/` 有文件、`meta["latest_quality"] == "final"`、终稿 1080×1920。
- `test_archive_rejects_episode_with_only_draft`：异常信息含「正式高清」（铁律 3）。
- `test_archive_cleans_draft_dir_after_formal_render`：正式出片后归档 `summary["archived"] is True`、`_draft` 被删、`ep_001.mp4` 保留。

**3. 分段缓存跨重跑保留（2 例）**

- `test_reset_from_stage_preserves_segment_cache_on_request`：`preserve_seg_cache=True` 时 `seg_v_0123456789abcdef.mp4` 保留，而旧正式成片仍被清（铁律 4：只保缓存，不保成品）。
- `test_reset_from_stage_default_clears_segment_cache`：不传参时缓存被清，默认行为与 v4.51 一致。

**4. Web API（5 例）**

- `test_video_endpoint_serves_draft_and_rejects_final`：`/video` 200、`content-type` 以 `video/mp4` 开头、**无 `attachment`**；`quality=final` → 404；`quality=auto` → 200（回退草稿）。
- `test_export_endpoint_downloads_draft_with_draft_filename`：`content-disposition` 含 `ep_001_draft.mp4`；`quality=final` → 404。
- `test_export_zip_rejects_draft_only_series`：只有草稿时不打包，404。
- `test_episode_payload_reports_render_status`：`draft_ready True`、`final_ready False`、`latest_quality "draft"`、`draft_info` 为 540×960、`final_info is None`。
- `test_rerun_endpoint_forwards_quality`：`seen[0]["quality"] == "draft"`、`seen[0]["from_stage"] == "s7_renderer"`（画质与起始阶段都透传到位）。

### 4.1 提交自述的验证结果

`pytest -n auto --dist loadfile` → **1469 passed**；ruff 全过；`npx tsc --noEmit` 0 错；`npm run build` 通过。
真机验收（`wt_3924/ep_001`）：草稿 81.7 秒出片，540×960@15fps + AAC 44.1kHz。

## 五、兼容性与回滚

**后端兼容性**

- `render_timeline` / `render_episode` 的 `quality` 默认 `"final"`，所有既有调用点（含测试与其他 Stage 的间接调用）无需改动；不传即与 v4.51 逐字节等价。
- `_layout_geometry` 对 1080×1920 非草稿输入返回 v4.51 的常量元组，有测试锁死；`.venv` 内无 `_draft` 的历史话次不产生任何新目录。
- `reset_from_stage` 的 `preserve_seg_cache` 默认 `False`，v4.51 的既有传参不受影响。
- `render_meta.json` 是**新增文件**，不存在时 `episode_render_status` 用 ffprobe 现场兜底，老话次照样能显示成片状态。
- 新增 `GET /api/episodes/{id}/video` 与 `quality` 查询参数；既有下载路由 `/api/episodes/{id}/export` 的语义不变，只是多了一个可选参数。
- **行为变更**：`episode_disk_metrics` 的 `reclaimable_bytes` 现在包含 `_draft`，磁盘面板的"可回收"数字会比 v4.51 大；这与归档实际行为一致（归档会删 `_draft`），不是统计错误。

**前端兼容性**

- `EpisodeItem.render_status` 是可选字段，`isFinalReady` 对老数据回退到 Stage 7 状态判断。
- `onRerunFromStage(episodeId, stageId, quality?)` 的 `quality` 是可选第三参，既有两参调用不破。
- 新增 `localStorage` key `w2v.renderQuality`，缺省 `final`。

**回滚方式**

1. **只关草稿功能**：前端不暴露「审片草稿」按钮即可，后端 `quality` 默认 `final`，不会有人产生 `_draft` 目录。
2. **回滚缓存保留**：把 `job_runner` 里 Stage 7 重置的 `preserve_seg_cache=True` 去掉，退回 v4.51 的"重跑清缓存"。
3. **回滚归档保护**：删掉 `archive_episode_keep_video` 里那段 `FileNotFoundError` 判断 —— 会精确复现"只剩草稿也能归档"的隐患，`test_archive_rejects_episode_with_only_draft` 会红。
4. **整体回滚**到 `0a91868` 需同时回滚 `s7_renderer.py` / `core/manifest.py` / `web/server.py` / `web/job_runner.py`、4 个前端文件与新增测试文件。注意：已产出的 `_draft/` 目录与 `render_meta.json` 不会被自动清理，需手工删；`localStorage` 里的 `w2v.renderQuality=draft` 会让老前端忽略该值（老前端不读这个 key，无影响）。
5. 若只回滚渲染层而不回滚 API 层：`_resolve_export_mp4` 仍会去找 `_draft/`，但没人再生成它，行为退化为"草稿下载 404"，不会崩。
