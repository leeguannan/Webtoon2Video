# PATCH v4.71 —— 16:9 横屏成片 + 纯黑底 + 免责水印 + 竖/横双版发布封面图

- 基线提交：`e0f1f0f`（`PATCH v4.70` 收口后的 `main`）
- 涉及范围：
  - 后端修改：`backend/src/core/config.py`、`backend/src/core/schemas.py`、`backend/src/core/branding_render.py`、`backend/src/stages/s6_timeline.py`、`backend/src/stages/s7_parts/s7_filters.py`、`backend/src/stages/s7_renderer.py`、`backend/src/web/server.py`、`backend/src/web/routes/series.py`、`backend/src/web/routes/publish.py`
  - 前端修改：`src/types/studio.ts`、`src/api/studioApi.ts`、`src/components/SeriesBrandingPanel.tsx`、`src/components/studio/PublishCopyPanel.tsx`、`src/components/studio/PreviewTab.tsx`、`src/components/ConfigDictView.tsx`、`src/components/CatalogView.tsx`、`src/App.tsx`
  - 测试：新增 `backend/tests/test_patch_v471_landscape_and_watermark.py`（22 条）；适配 `test_config.py` / `test_schemas.py` / `test_web_server.py` / `test_patch_v45_branding.py` / `test_patch_v452_draft_preview.py` / `test_pipeline_e2e.py`
- 验收命令：

      cd backend && /opt/homebrew/bin/ruff check src tests
      cd backend && .venv/bin/python -m pytest tests/test_patch_v471_landscape_and_watermark.py
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

竖屏 9:16（1080×1920）是抖音的标准，但条漫原图绝大多数是**横向长图**，
塞进竖屏只能靠「2x 超采样 + 平移运镜」硬切，主体常被裁掉两侧。同时平台对
「AI 生成内容」的合规要求越来越明确，成片需要一条全程可见、又不挡画面的免责声明；
发布素材也需要一张**带上本话标题**的成品封面，而不是让运营自己拿底图去叠字。

本补丁三件事：

1. **成片画幅默认改成 16:9（1920×1080）**，横屏版式独立标定；9:16 仍是受支持的一等公民。
2. **横屏背景走纯黑 contain**：主画面等比缩进安全框，**绝不为填满画面裁切内容**，四周纯黑留边。
3. **免责水印 + 发布封面图**：水印是 Pillow 渲染的透明 PNG，由 S7 叠在整条成片上；
   发布封面按已确认的发布标题渲染，竖/横两版各取自己画幅的底图。

---

## 二、画幅：从「写死 9:16」到「按宽高比分支」

### 2.1 配置契约（`backend/src/core/config.py`）

| 符号 | 行号 | 说明 |
| :--- | :--- | :--- |
| `VideoConfig.aspect_ratio` | `:116` | `Literal["16:9", "9:16"]`，默认 `"16:9"` |
| `VideoConfig.width / height / fps` | `:117-119` | 默认 `1920 / 1080 / 30` |
| `VideoConfig.disclaimer_enabled` | `:121` | 默认 `True` |
| `VideoConfig.disclaimer_text` | `:123` | `"故事纯属虚构 切勿带入现实"` |
| `VideoConfig.landscape_bg_color` | `:125` | `"#000000"`，横屏垫底色 |
| `VideoConfig._check_aspect_ratio` | `:128` | 9:16 → `width*16 == height*9`；16:9 → `width*9 == height*16` |

改画幅前先想清楚一件事：**Stage 6 / Stage 7 的宽高全部来自 `config.video`**
（`web/job_runner.py`、`cli.py` 都传 config 值），所以只要改这里的默认值，
整条渲染链路就跟着走，不需要在每个 stage 里各改一遍。

`SeriesConfig.disclaimer_text`（`:431`）是作品级覆盖：`None` = 沿用全局，
空串 = 本作品不叠水印（配合全局开关一起生效）。

### 2.2 版式几何（`backend/src/stages/s7_parts/s7_filters.py`）

新增一组横屏常量（`:88` 起）：

| 常量 | 值 | 含义 |
| :--- | :--- | :--- |
| `LANDSCAPE_DEFAULT_WIDTH / HEIGHT` | `1920 / 1080` | 横屏基准画布 |
| `LANDSCAPE_SAFE_WIDTH` | `1360` | 主画面安全框宽 |
| `LANDSCAPE_SAFE_BOX_HEIGHT` | `900` | 主画面安全框高（包围盒） |
| `LANDSCAPE_SAFE_TOP` | `36` | 安全框上沿 y |
| `LANDSCAPE_SAFE_ZONE_HEIGHT` | `910` | 安全区纵向带总高 |
| `LANDSCAPE_SS_WIDTH / HEIGHT` | `2720 / 1800` | 平移运镜 2x 超采样画布 |

`_layout_geometry()`（`:270`）最前面多了一个分支：`canvas_w > canvas_h` 时按
1920 基准等比缩放并 `_even` 取偶；草稿档（`fast_draft=True`）取消超采样，`ss = safe`。
实测：

- `_layout_geometry(1920, 1080)` → `(1360, 900, 36, 910, 2720, 1800)`
- `_layout_geometry(960, 540, fast_draft=True)` → `(680, 450, 18, 456, 680, 450)`
- `_layout_geometry(1080, 1920)` → `(1020, 1220, 180, 1260, 2040, 2440)`（**竖屏逐字不变**）

### 2.3 字幕口径（`backend/src/stages/s6_timeline.py`）

`subtitle_layout()`（`:113`）按画幅返回 `(font_size, margin_v, margin_h, margin_l, margin_r)`：
横屏 `46 / 48 / 160 / 160 / 160`，竖屏沿用 `56 / 250 / 65 / 65 / 65`。`render_ass` /
`render_dynamic_ass` / `render_subtitle_pngs` 的默认值全部改成 `None`，由这个函数兜底，
所以旧调用方不传参也不变行为。

### 2.4 时间轴契约（`backend/src/core/schemas.py`）

`RenderTimeline.aspect_ratio` 放宽为 `Literal["9:16", "16:9"]`，但**宽高默认仍保留
1080×1920**。原因很实际：`tests/test_patch_v45_branding.py` 里的 `_make_timeline_workspace`
不传宽高、手造竖屏素材，把默认改成 1920×1080 会让 xfade 直接报
`First input link main parameters (size 1080x1920) do not match ... (size 1920x1080)`。
默认值只是「没写时的兜底」，真实成片宽高由 config 决定，不冲突。

---

## 三、背景：横屏纯黑 contain

`core/branding_render.py:185 fit_image_to_canvas()` 增加 `width > height` 分支：
源图等比缩进画布后，四周填**纯黑**，不再高斯模糊柔暗垫底（竖屏逻辑原样保留）。

`s7_renderer.py:722 _prepare_background()` 增加 `bg_color` 参数：横屏用
`-f lavfi -i color=c={color}:s={w}x{h}:d=1 -frames:v 1` 出一帧纯色底，
配合 `_normalize_hex_color()`（`:795`，非法值回落 `#000000`）把配置里的颜色
安全地转成 ffmpeg 能吃的 `#RRGGBB`。`render_timeline(background_color=...)`
（`:1508`）一路透传到分段渲染，并参与分段缓存哈希（`bg={color}`，`:1889`）。

---

## 四、免责水印

### 4.1 渲染：透明 PNG（`core/branding_render.py:246`）

`render_disclaimer_overlay(text, out_path, *, width, height, font_name=None)`：

- RGBA 画布，除文字外全透明（不挡画面）；
- 字号按 `DISCLAIMER_BASE_WIDTH = 1920`（`:243`）等比缩放，基准 `22px`；
- 锚点 `x=36 / y=28`，白字 `alpha=148` + 黑描边 `alpha=110`，够看清但不抢戏。

### 4.2 叠加：S7 统一 overlay（`stages/s7_renderer.py`）

`_render_segment(..., disclaimer_png=...)`（`:1073`）在字幕链之后、outro 之前插入：

    [{disclaimer_index}:v]format=yuva420p,scale={width}:{height}[vdisc]
    [{video_label}][vdisc]overlay=0:0:repeatlast=1[vwatermark]

outro 分支首行仍是 `[{video_label}]fps=...,format=yuv420p[vmain]`，改动只是把
`overlay` 的输入从 `video_label` 换成 `vwatermark`，xfade 链路不变。
`_file_signature()`（`:810`）把水印文件内容摘要进分段缓存哈希，换文案会自动失效缓存。

### 4.3 接线：`render_episode`（`:2339`）

`is_landscape = out_w > out_h`；横屏且 `disclaimer_enabled` 且文案非空时，
先在 `work_dir/disclaimer.png` 渲染水印，再传 `render_timeline(disclaimer_png=...)`。
作品级 `series_config.disclaimer_text` 优先于全局配置；`""` 表示本作品不叠。

---

## 五、发布封面图（`backend/src/web/routes/publish.py`）

三个端点（`:229` / `:328` / `:356`）：

| 方法 + 路径 | 作用 |
| :--- | :--- |
| `POST /api/episodes/{id}/publish-covers/generate` | 按已确认标题渲染竖/横两版 PNG |
| `GET /api/episodes/{id}/publish-covers/status` | 两版是否已生成（含防缓存 URL） |
| `GET /api/episodes/{id}/publish-covers/{orientation}` | 下载 PNG（文件名带话次+标题+画幅） |

产物落在 `episodes/ep_XXX/07_out/`，元信息 `publish_cover_meta.json`。

三条硬规则：

1. **标题门槛**：标题取发布文案的 `title`（`PUT publish-copy` 保存后即确认稿），
   空标题直接 400「请先确认并保存本话发布标题后再生成封面图」——不拿「第 x 话」糊。
2. **底图不互借**：横屏读 `cover_landscape_image`、竖屏读 `cover_image`；
   某画幅没底图就**跳过**并在 `warning` 说明，两版都缺才 404。
3. **画幅固定**：竖屏 1080×1920 / 横屏 1920×1080，不允许运营自己传尺寸。

`core/branding_render.py:324 render_publish_cover_image()` 负责叠字：
底图按目标画幅 contain 到纯黑画布，标题按 `cover_text` 规格（横屏取
`cover_landscape_text`）写在封页文字锚点上，空标题抛 `ValueError`。

---

## 六、前端

| 文件 | 改动 |
| :--- | :--- |
| `src/types/studio.ts` | `SeriesBrandingConfig` 增加三个横屏图 + `cover_landscape_text`；`SeriesBrandingResponse` 增加三个 URL |
| `src/api/studioApi.ts` | 新增 `PublishCoverVariant` / `EpisodePublishCoversResponse` 与 `generateEpisodePublishCovers` / `fetchEpisodePublishCovers` / `episodePublishCoverDownloadUrl` |
| `src/components/SeriesBrandingPanel.tsx` | 上传区 3 → 6 槽位（竖屏 9:16 / 横屏 16:9 各三张）；封页文字编辑器加「竖屏 / 横屏」切换，两套规格各自保存；预览盒按画幅切换 `aspect` 与字号基准 |
| `src/components/studio/PublishCopyPanel.tsx` | 新增「发布封面图」区块：确认标题门槛提示 + 生成双版 + 两版缩略图 + 下载 |
| `PreviewTab.tsx` / `ConfigDictView.tsx` / `CatalogView.tsx` / `App.tsx` | 画幅提示文案 1080×1920 → 1920×1080；「9:16 竖屏」改成「默认 16:9」；说明默认横屏、可切回竖屏 |

前端**没有**改布局与组件状态机：`PreviewTab` 的预览框仍是 9:16 竖屏框，
横屏成片按 `object-contain` 正确留黑边（注释里写明这不是 bug）。

---

## 七、测试

新增 `backend/tests/test_patch_v471_landscape_and_watermark.py`（22 条，覆盖）：

- 配置契约：默认 16:9 / 1920×1080、两种声明各自校验、横屏文字规格、作品级水印字段；
- 几何：横屏安全框、草稿档 0.5 等比、竖屏逐字不变、字幕两套口径；
- Pillow：横屏纯黑 contain、竖屏保留模糊底、水印是 RGBA 且真的画了字、空标题拒绝渲染；
- `resolve_effective_branding(is_landscape=True)` 不借用竖屏底图；
- Stage 7 横屏真渲染（`slow`，草稿档产出 960×540，水印叠加不报错）；
- `/publish-covers/*` 三端点：生成 / 状态 / 下载、缺横屏底图跳过、封面预览画幅切换、
  YAML 回环、非法文字 400。

适配的既有断言（契约变了，断言随之更新，业务行为未变）：

| 文件 | 改动 |
| :--- | :--- |
| `tests/test_config.py` | 默认画幅断言改 16:9 / 1920×1080；`test_non_9x16_video_config_is_rejected` 改成「两种声明各自校验 + 合法组合通过」 |
| `tests/test_schemas.py` | `test_render_timeline_rejects_other_aspect_ratio` 改成「16:9 合法 + 4:3 报错」 |
| `tests/test_web_server.py:491` | `aspectRatio` 期望改 `"16:9"` |
| `tests/test_patch_v45_branding.py` | `FAST_RENDER_CONFIG` 显式钉 9:16（该文件素材全是竖屏） |
| `tests/test_patch_v452_draft_preview.py` | 同上，显式钉 9:16，保住 540×960 / 1080×1920 两档覆盖 |
| `tests/test_pipeline_e2e.py` | 改名 `test_w2v_run_produces_landscape_video`，断言 1920×1080 |

---

## 八、已知边界

- **水印只做横屏**。竖屏成片不叠免责声明（需求只点名横屏）；要开竖屏，
  在 `render_episode` 里把 `is_landscape` 条件去掉即可，链路已通。
- **发布封面不写进成片**。它是发布素材（图片文件），不进时间轴。
- **9:16 作品仍可出片**：把 `video.aspect_ratio` 写成 `"9:16"`、宽高写回
  1080×1920 即可，版式与字幕会走竖屏分支。

---

## 九、收口记录（评审后修复 3 处）

首版交付后评审发现三处问题，均属于「横屏这一支没走通」的同类缺陷，一并收口。

### 9.1 横屏 `pan_down` / `pan_up` 画面暴涨 + 扫速偏快

**症状**：横屏下切到 pan_down，画面突然比前一个 static 镜头宽近一倍；扫镜速度也比竖屏快一截。

**根因有两处**：

1. `_pan_plan` 的长竖格判据是竖屏口径 —— `scaled_h > 2 * safe_h * 1.06`，
   竖屏 (safe_h=1220) 等于「高宽比 > 1.268 才算长竖格」。搬进横屏后
   safe_h 只有 900，阈值降到 1908 超采样 px，按 `ss_w=2720` 换算，
   **高宽比 0.70 以上的普通画格全部被判成长竖格**，于是 `scale=2720`
   直接铺满成片 1360px；而同段 static / zoom_in 的 690×900 画格等比适配后只有 690px 宽。
2. `_pan_axis_expressions` 的速度归一化只认宽度尺度 `ss_w / SS_WIDTH`。
   横屏 `ss_w=2720`、`SS_WIDTH=2040`，竖扫速度被乘了 **1.33 倍**；
   而竖扫画布高度只有 1800（比竖屏的 2440 小），本该更慢。

**修复**（`backend/src/stages/s7_parts/s7_filters.py`）：

- `_pan_plan` 增加 `safe_w > safe_h` 分支（竖屏分支一字未改）：
  - 只有 `src_h / src_w >= TALL_PANEL_RATIO`（1.5）才算长竖格；
  - 长竖格的渲染宽度收敛为 `_even(min(ss_w, safe_h * 2 * 1.08))`，
    1920×1080 下 = **1944 超采样 px → 成片约 972px 宽**，居中留黑；
  - 高宽比 < 1.5 的普通画格走 `fit_scale`（等比适配 + 1.16x 余量），
    与 static / zoom_in 尺寸自然衔接，镜头切过去不再「突然推近」。
- `_pan_axis_expressions` 的速度基准改成按轴取尺度：
  竖扫 `ss_h / SS_HEIGHT`、横扫 `ss_w / SS_WIDTH`。
  竖屏仍 1.0；横屏竖扫 0.738、横扫 1.333；草稿档两轴都是 0.5 倍，
  位移比例与正式版一致。
- 新增常量 `LANDSCAPE_TALL_PAN_WIDTH_MARGIN = 1.08`。

**新增单测**（同一测试文件，4 条）：

| 用例 | 断言 |
| :--- | :--- |
| `test_landscape_pan_down_normal_panel_uses_fit_scale` | 690×900 走表达式方案，`scale=2720` 不出现 |
| `test_landscape_pan_down_tall_panel_uses_comfortable_width` | 690×2200 → 画布宽 1944，成片约 972px，且 < 安全宽的 0.8 |
| `test_landscape_vertical_speed_cap_uses_height_scale` | 竖扫封顶 = 520×1800/2440×(50/30)，横扫仍 = 600×2720/2040×(50/30) |
| `test_portrait_pan_plan_and_speed_unchanged` | 竖屏长竖格仍铺满 2040、普通画格仍走 fit_scale、速度仍 520 |

### 9.2 发布封面防呆：标题未保存能点生成、过期旧封面能下载

**症状**：改完标题还没点保存，就能点「生成双版封面」（后端会按旧标题出图）；
生成后改标题，缩略图与「下载竖版/横版 PNG」仍然可点，下载到的是旧标题的图。

**修复**（`src/components/studio/PublishCopyPanel.tsx`）：

- 新增 `coverTitle` 状态，由 `fetchEpisodePublishCovers` / `generateEpisodePublishCovers`
  返回的 `title` 赋值，记录「画面上这版封面是哪个标题的快照」；
- 派生 `titleDirty`（输入框与已保存标题不一致）与
  `coverStale`（已有封面且 `coverTitle !== savedTitle` 或 `titleDirty`）；
- 「生成双版封面」在 `savedTitle === ''` 或 `titleDirty` 时禁用，`title` 提示说清原因；
- `coverStale` 时显示「标题已修改，当前封面已过期，请重新生成。（画面上这版对应「…」）」，
  并把下载链接换成不可点的 `span`（`cursor-not-allowed opacity-50`），
  **宁可多生成一次，也不让运营发错标题的封面**。

### 9.3 横屏封页文字预览容器宽度不匹配

**症状**：切到横屏封页文字时，预览盒是 16:9 但被外层 `240px` 列宽压住，
实际只渲染到 240px 宽，而 `previewScale = 360 / 1920` 仍按 360px 算，字号与真渲染对不上。

**修复**（`src/components/SeriesBrandingPanel.tsx`）：外层网格列宽随 `isLandscapeText`
切换 —— 横屏 `lg:grid-cols-[360px_minmax(0,1fr)]`、竖屏 `lg:grid-cols-[240px_minmax(0,1fr)]`，
预览盒真实占满 360px，与 `previewScale` 严格一致。

### 9.4 收口后验收

```
cd backend && /opt/homebrew/bin/ruff check src tests   → All checks passed
cd backend && pytest tests/test_patch_v471_...py        → 26 passed（新增 4 条 pan 用例）
cd backend && pytest -n auto -m "not slow"              → 全绿
cd backend && pytest -n auto --dist loadfile            → exit 0，全量绿
npx tsc --noEmit                                       → 通过
npm run build                                          → ✓ built（706.76 kB）
```
