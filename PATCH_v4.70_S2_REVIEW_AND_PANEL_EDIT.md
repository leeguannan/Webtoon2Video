# PATCH v4.70 —— Stage 2 切图后审校暂停 + 任意画格框选裁剪/横向拆分 + S3 长图焦点择优

- 基线提交：`70e4dbb`（`PATCH v4.70: Stage 2 切图后审校暂停 + 任意画格框选裁剪/横向拆分 + S3 单步接力`）
- 收口内容：`split_panel_image()` 两处缺陷修复（顺延备份互相覆盖、非 PNG 面板扩展名造假）+ 回归测试 + 本文档
- 涉及范围：
  - 后端新增：`backend/src/core/panel_edit.py`
  - 后端修改：`backend/src/web/routes/storyboard.py`、`backend/src/web/schemas.py`、`backend/src/web/workspace_views.py`、`backend/src/web/server.py`、`backend/src/stages/s3_vision.py`
  - 前端新增：`src/components/studio/PanelImageEditor.tsx`
  - 前端修改：`src/api/studioApi.ts`、`src/App.tsx`、`src/components/EpisodeStudioView.tsx`、`src/components/studio/PanelsTab.tsx`、`src/components/studio/useStudioController.tsx`、`src/types/studio.ts`
  - 测试：`backend/tests/test_patch_v470_panel_edit.py`（11 条）
- 验收命令：

      cd backend && /opt/homebrew/bin/ruff check src tests
      cd backend && .venv/bin/python -m pytest tests/test_patch_v470_panel_edit.py
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

单话工作室此前只能「从头跑到尾」：想先看切图效果，得在 S4 之前手动掐断；
想只重跑识图，也没有独立的按钮。与此同时，Stage 2 切出来的格子常有两类毛病：

| 毛病 | 现象 | 以前只能怎么办 |
| :--- | :--- | :--- |
| 主体占比太小 | 画面四周大片空白、水印、邻格残边，识图把整张当主画面 | 整话重切 |
| 两格粘连 | 一格塞进上下两个画面，长图送 VLM 后只识别出上半 | 整话重切 |

整话重切等于 200+ 格子推倒重来，人工已经调好的格子一起丢；而且废格要在 S3 之后
才能标，等于「必须先花一次识图的钱，才能标掉不想识图的格子」。

还有一个独立存在的 Bug：超长格切片喂 VLM 时，`_merge_tile_payloads` 用
`if focus_region is None` 收集焦点区域，**永远锁死第 1 片**。而第 1 片常常正是
纯标题字卡，核心人物所在切片的坐标被直接丢掉，前端「视觉焦点框」就框在标题上。

本补丁的目标是把「切图 → 审图 → 识图」拆成可停、可改、可单步走的步进流程。

---

## 二、后端：改图业务模块（`backend/src/core/panel_edit.py`，新增 608 行；收口后 624 行）

| 符号 | 行号 | 作用 |
| :--- | :--- | :--- |
| `ORIGINALS_DIRNAME = ".originals"` | `:47` | 单格原图备份目录，**必须是子目录** |
| `THUMBS_DIRNAME = ".thumbs"` | `:49` | 缩略图缓存目录 |
| `LAST_SPLIT_BACKUP_DIRNAME = "last_split_backup"` | `:51` | 最近一次拆分的整目录快照 |
| `MIN_PANEL_EDGE_PX = 32` | `:54` | 裁剪/拆分后任一边的像素下限 |
| `SPLIT_Y_MIN / SPLIT_Y_MAX = 0.03 / 0.97` | `:56-57` | 切分点范围，防切出细条 |
| `PANEL_FILENAME_TEMPLATE = "p_{index:03d}.png"` | `:59` | 重编号唯一模板，**无后缀变体** |
| `crop_panel_image()` | `:310` | 归一化框 → 像素盒裁剪，覆盖原图 |
| `restore_panel_image()` | `:364` | 备份覆盖回原图并消费掉备份 |
| `_snapshot_for_split()` | `:404` | 拆分前整组图 + 清单 + 单格备份快照 |
| `split_panel_image()` | `:447` | 一刀切分 + 全目录重编号 |
| `undo_split_panels()` | `:588` | 按快照整体回滚 |

三条设计红线：

1. **备份只能在子目录**。`s3_vision.list_panel_images` 与 `s6_timeline.scan_panels`
   只扫 `02_panels/` 顶层文件，任何备份一旦落在顶层就会被当成多出来的一格。
2. **首次裁剪才写备份，之后绝不覆盖**。连续裁剪多次后点「恢复原图」，
   回到的必须是 S2 切出来的那一张，不是上一次裁剪的结果。
3. **备份跟着编号走，但绝不就地改名**。见第四节的收口修复。

---

## 三、后端 API 端点（`backend/src/web/routes/storyboard.py`）

| 端点 | 行号 | 说明 |
| :--- | :--- | :--- |
| `PATCH /api/episodes/{id}/panels/{panel_id}` | `:247` | 无 `vision.json` 时走 `_flag_panel_without_vision` |
| `POST .../panels/{panel_id}/crop` | `:416` | body `{"box": [x1, y1, x2, y2]}` 归一化 |
| `POST .../panels/{panel_id}/restore` | `:435` | 无 body |
| `POST .../panels/{panel_id}/split` | `:454` | body `{"split_y": 0.0~1.0}` |
| `POST .../panels/undo-split` | `:477` | 无 body |

### 3.1 S2 后即可预标废格（`_flag_panel_without_vision`，`:328`）

`03_vision/vision.json` 不存在时不再一刀切 404：

- 请求只带 `is_transition_blank` → 直接改 `02_panels/panels.json` 里该格的字段并原子写回。
  `s3_vision.blank_panel_ids()` 读的正是这份清单，所以这次标记在 S3 里**真的会生效**；
- 请求试图改 `scene_summary` / `dialogues` → 400
  「请先运行 Stage 3 视觉抽取后再编辑画面描述与台词」。

### 3.2 改图必让下游失效（`_reset_downstream_vision`，`:377`）

crop / restore / split / undo-split 四个端点共用：仅当 `03_vision/vision.json` 存在时
调用 `ManifestManager.reset_from_stage(episode_no, "s3_vision", include_human_storyboard=False)`。
两个刻意的选择：

- `include_human_storyboard=False`：人工编过的分镜组不能因为改一张图就被清掉；
- 只从 `s3_vision` 起清：`02_panels/` 在 S3 上游，清理绝不能把刚切好的图一起删。

### 3.3 数据返回（`backend/src/web/workspace_views.py`）

| 字段 | 行号 | 说明 |
| :--- | :--- | :--- |
| `image_url` 尾缀 `?v={st_mtime_ns}` | `:637` | 与 `panelThumbUrl(url, width)` 拼 `?v=..&w=240` 兼容 |
| `has_original_backup` | `:640` | 该格是否还有可还原的原图 |
| `has_split_backup` | `:279` | 话次级：是否存在可撤销的拆分 |
| `has_vision` | `:643` | 该话 `vision.json` 是否存在且匹配到该格 |

`?v=` 解决的是：「裁剪后图片在磁盘上变了，但浏览器与 `.thumbs/` 都还按旧 URL 命中缓存」。
`backend/src/web/server.py:2419` 侧对应的 `file_by_id` 用
`Path(str(item["image_url"]).split("?", 1)[0]).name` 剥掉版本参数，避免把 `?v=` 当成文件名。

---

## 四、收口修复：`split_panel_image()` 的两处缺陷

重编号实现是「全部搬进 `.staging_rename/`，边搬边改名，最后整批搬回」。
第一版在这条流水线里踩了两个坑。

### 4.1 缺陷一：连续平移重命名会砸掉还没读到的备份（`:495`、`:550-566`）

假设 `p_012` 与 `p_013` 都裁剪过（`.originals/` 下同时有 `p_012.png` 与 `p_013.png`），
此时拆分 `p_011`。遍历到 `p_012` 时新编号是 `p_013`，旧代码写的是：

```python
single = original_backup_path(root, current_id)          # .originals/p_012.png
if single.is_file():
    single.replace(original_backup_path(root, new_id))     # 就地改成 .originals/p_013.png
```

`replace()` 就地覆盖，**把还没处理的 `p_013.png` 砸掉了**。于是 `p_013..p_N` 的
「恢复原图」全部错位：`p_014` 拿到的是 `p_013` 的原图，一路串下去；
而拆分产生的新格本该没有备份，却继承了一张别人的。

修复：单格备份**复制**进 `staging/.originals/{new_id}.png`（暂存），等旧顶层图全部
搬迁完毕、旧备份统一作废之后，再把暂存里的备份统一搬回 `.originals/`：

```python
staged_originals = staging / ORIGINALS_DIRNAME          # :495
...
shutil.copyfile(single, staged_originals / f"{new_id}.png")
...
_clear_originals_for_renamed(root, set())               # 旧备份全部作废
for path in staged_originals.iterdir():
    path.replace(original_backup_path(root, path.stem))
staged_originals.rmdir()
```

顺序反过来就是原 Bug：先回填、后清理，刚写好的备份会被清理顺手删掉。

### 4.2 缺陷二：非 PNG 面板被写成「PNG 扩展名装着 JPEG 流」（`:530-540`）

历史话次或手工放进来的面板可能是 `.jpg` / `.webp`，但重编号目标名恒为
`p_{index:03d}.png`。旧代码直接 `shutil.copyfile(src, staging/new_name)`，
得到一个后缀是 `.png`、内容却是 JPEG 字节流的文件。Pillow 靠魔数还能打开，
但按扩展名判断格式的环节（导出、部分 CDN、外部脚本）会踩坑。

修复：

```python
if source_path.suffix.lower() == ".png":
    shutil.copyfile(source_path, staging / new_name)
else:
    with Image.open(source_path) as image_obj:
        image_obj.load()
        _save_image(image_obj, staging / new_name)   # 真转存为 PNG
```

`.png` 保持不变（避免无意义的重新编码与体积膨胀），非 `.png` 走 Pillow 转存。

---

## 五、Stage 3：长图切片 focus_region 择优（`backend/src/stages/s3_vision.py`）

| 符号 | 行号 | 作用 |
| :--- | :--- | :--- |
| `_FOCUS_TARGET_AREA = 0.35` | `:114` | 理想焦点面积（占整格比例） |
| `_rank_focus_candidate(tile, payload)` | `:876` | 排序键：纯字卡 → sfx 卡 → 对白数 → 面积偏差 → 切片序 |
| `area_deviation = abs(area - _FOCUS_TARGET_AREA)` | `:912` | 面积过大（≥0.98）直接记为 1.0，等价于「整格切了等于没切」 |
| `best_focus = min(focus_candidates, ...)` | `:1034` | 取排名最靠前的候选 |

坐标映射回整格：`gy = (tile.top + y * span) / total`，`tile.top` / `tile.bottom` /
`total_height` 来自切片元数据。候选来自所有**有效**切片（跳过 `is_transition_blank`
与坐标非法者），不再无条件锁定第 1 片。

---

## 六、前端

### 6.1 单话按步推进（`src/components/EpisodeStudioView.tsx`）

| 阶段卡片 | 按钮 | 调用 |
| :--- | :--- | :--- |
| `s1_crawler` | 「只跑到切图 (S1→S2)」 | `handleStageRerunClick('s1_crawler', undefined, 's2_segmenter')` |
| `s2_segmenter` | 「重跑此步 (仅切图)」 | `handleStageRerunClick('s2_segmenter', undefined, 's2_segmenter')` |
| `s3_vision` | 「运行 S3 识图 / 仅跑本步」 | `handleStageRerunClick('s3_vision', undefined, 's3_vision')` |

`to_stage` 由 `JobRunner` 既有逻辑处理（`backend/src/web/job_runner.py:526-541`），
只跑到 `end_index` 就停，`_maybe_prepare_storyboard` / `end_index` 的既有行为未改动。
`ManifestManager.reset_from_stage("s3_vision")` 的清理范围止于 S3，`02_panels/` 不受影响。

### 6.2 审图工作台（`src/components/studio/PanelImageEditor.tsx`，新增 484 行）

- **框选裁剪模式**：Pointer Events + `getBoundingClientRect()` 归一化；
  八手柄（四角 + 四边中点，`data-crop-handle` 识别）可微调已有选框；
  `MIN_BOX_SPAN` 防退化；`cropReady` 按像素 ≥ `MIN_PANEL_EDGE_PX` 判，与后端一致。
- **横向切分模式**：水平虚线跟随鼠标，提示 `Y = 38% · 926px`；点击固定后再确认。
- **误操作护栏**：已有 S3 结果时，裁剪/还原/拆分先弹行内确认
  「修改原图将重置本话 Stage 3 及下游识图结果，需重跑 Stage 3。」
- `!has_vision` 时右侧给友好提示卡（含「标记为过渡废格(跳过)」），不显示空白。

### 6.3 其余接线

- `src/api/studioApi.ts`：`cropPanelImage` / `restorePanelImage` / `splitPanelImage` / `undoSplitPanels`；
- `src/App.tsx`：四个 handler + `afterPanelEdit`（整话刷新；重置下游时 toast 提示重跑 S3）；
- `src/components/studio/PanelsTab.tsx`：顶部 S2 审图引导条（`!episode.panels.some(p => p.has_vision)`
  时出现，与阶段卡片同一套 `handleStageRerunClick`）；拆分/撤销后按新编号自动重选；
- `src/types/studio.ts`：`PanelItem` 加 `has_original_backup` / `has_vision`，
  `EpisodeItem` 加 `has_split_backup`。

---

## 七、测试（`backend/tests/test_patch_v470_panel_edit.py`，11 条）

| # | 用例 | 看守的契约 |
| :--- | :--- | :--- |
| 1 | `test_flag_panel_without_vision_persists_to_panels_json` | 无 `vision.json` 也能标废格，且 `blank_panel_ids()` 读得到 |
| 2 | `test_flag_panel_without_vision_rejects_vision_fields` | 改画面描述/台词 → 400 且提示含 "Stage 3" |
| 3 | `test_crop_keeps_first_backup_and_restore_returns_original` | 600×900 → 300×450 → 150×225，备份始终 600×900 |
| 4 | `test_crop_rejects_degenerate_box` | 框太窄 400 且不动原图 |
| 5 | `test_split_renumbers_strictly_and_undo_restores` | 3 格 → 4 格、编号无字母后缀、撤销复原 |
| 6 | `test_undo_split_without_backup_is_400` | 没拆过就撤销 → 400（不是 500） |
| 7 | `test_crop_and_split_invalidate_stale_vision` | `reset_downstream=True`、旧 `vision.json` 被删、`02_panels` 不动 |
| 8 | `test_merge_tile_payloads_prefers_dialogue_tile_focus` | 第 1 片纯字卡、第 2 片含对白 → 取第 2 片 `[0.2, 0.65, 0.6, 0.85]` |
| 9 | `test_merge_tile_payloads_without_focus_returns_none` | 全无 focus → 保持 `None`，不凭空编框 |
| 10 | `test_split_shifts_original_backups_without_overwriting` | **收口**：备份顺延不互相覆盖，restore 与 undo 都精确 |
| 11 | `test_split_converts_non_png_panel_to_real_png` | **收口**：`.jpg` 面板重编号后 `Image.open().format == "PNG"` |

第 10 / 11 条是这次收口新增的。把 `panel_edit.py` 回退到 `70e4dbb` 那一版再跑，
两条**都会红**（备份互相覆盖 → restore 拿到别人的原图；`.png` 里装着 JPEG），
说明它们确实在看守这两个缺陷，不是摆设。

第 10 条用纯色涂抹（`_paint`）给每格打标记，再用 `_rgb` 读回 (尺寸, 颜色) 二元组，
这样「谁的备份」是一眼可断言的，不靠文件名自证。

---

## 八、验收（实跑结果）

```
cd backend && /opt/homebrew/bin/ruff check src tests
→ All checks passed!

cd backend && .venv/bin/python -m pytest tests/test_patch_v470_panel_edit.py
→ 11 passed

cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
→ 2163 passed in 16.98s

cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
→ 2205 passed in 35.70s

npx tsc --noEmit && npm run build
→ TSC_OK；✓ built in 249ms（index 701.63 kB / gzip 191.33 kB）
```

用例数 **2203 → 2205**（+2）；本文件 9 → **11** 条。测试文件总数 99，`slow` 仍为 42 条。
（2203 是 `70e4dbb` 提交时的全量数，本收口只加测试、不加功能。）

真实工作区冒烟（`wt_5081_ep_018`，89 格）：

```
GET /api/series/wt_5081
→ image_url: /workspace/wt_5081/episodes/ep_018/02_panels/p_001.png?v=1796904872070605617
→ has_original_backup: False / has_vision: True / has_split_backup: False
POST /api/episodes/nope/panels/p_001/crop（无 body）→ 422（端点已注册）
POST /api/episodes/nope/panels/p_001/crop（有 body）→ 404 "找不到话次：nope"
```

---

## 九、兼容性与回滚

不新增配置项、不改既有函数签名、不改 `panels.json` 既有字段语义
（只同步 `width` / `height` / `aspect_ratio` / `is_tall_panel` 与 `panel_id` / `image_path`）。

| 回滚粒度 | 操作 | 影响 |
| :--- | :--- | :--- |
| 只停前端改图入口 | 回退 `PanelImageEditor.tsx` + `PanelsTab.tsx` 接线 | 后端四端点仍在，可用 curl 调；第 3~7 组测试仍绿 |
| 只停 S3 焦点择优 | 回退 `s3_vision._merge_tile_payloads` 与 `_rank_focus_candidate` | 第 8 / 9 组红，其余不受影响 |
| 只停预标废格 | 回退 `_flag_panel_without_vision` | 第 1 / 2 组红，S2 后无法再标废格 |
| 全量回退 | 代码一起回退，并删除 `test_patch_v470_panel_edit.py` | 少这个文件会 import 失败 |

与 v4.59 结构重构的关系：本补丁的 `panel_edit.py` 是**新增**业务模块，
没有往三个门面文件里搬符号，`from web.server import ...` /
`monkeypatch.setattr(s7_renderer, ...)` 等旧用法不受影响。

---

## 十、遗留与已知边界

- **写操作未做真机验收**。改图会 `reset_from_stage("s3_vision")`，对在生产话次上
  点一下的代价是清掉它现有的识图结果，因此只在离线单测里验证过。
  `PanelImageEditor` 的拖拽手感、切分线命中、八手柄微调都是静态推导 + 类型检查 +
  单测覆盖的结论，**建议首次使用拿一话无关紧要的过一遍**。
- **拆分不可嵌套撤销**。`last_split_backup/` 只保留最近一次快照，
  连拆两次只能撤回第二次（与「保留最近一次」的既有约定一致）。
- **拆分后 `source_slice_range` 只继承不重算**。拆出的上下两格都沿用原格的
  `[start, end]`，因为它是「来自原长条的哪一段」而非像素坐标；若后续 S4 需要
  精确到子段，得另加字段，不能靠改这个语义。
- **`undo-split` 会整组回写**。撤销按快照 `copyfile` 覆盖回目录，此时若用户在拆分
  之后又单独裁剪了某格，那次裁剪会随撤销一起丢失（快照语义如此）。
- **`.thumbs/` 只按格清**。`clear_thumb_cache()` 删的是该 `panel_id` 命名的缓存文件；
  重编号后旧 ID 的缓存由 `clear_all_thumb_cache()` 在拆分/撤销结束时统一清。
