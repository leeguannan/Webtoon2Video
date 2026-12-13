# PATCH v4.75 — 单话「人工素材」导入（锁定话次的第二来源）

> 状态：已实现并通过快速全量验证（2262 passed）。**本次不含 git commit / push**
> （按仓库约定，等待人工确认后再决定是否入库）。
>
> 涉及文件：
> - `backend/src/stages/episode_source.py`（新增，素材层核心）
> - `backend/src/stages/s1_crawler.py`（`crawl_episode` / `crawl_episodes` 接入人工素材）
> - `backend/src/web/job_runner.py`（`_stage_download` 优先走人工素材）
> - `backend/src/web/workspace_views.py`（话次视图叠加素材状态）
> - `backend/src/web/routes/series.py`（4 个端点）
> - `backend/src/web/schemas.py`（2 个请求体）
> - `src/components/EpisodeSourceDialog.tsx`（新增，导入弹窗）
> - `src/components/CatalogView.tsx` / `src/App.tsx`（锁定话次的导入入口）
> - `src/api/studioApi.ts` / `src/types/studio.ts` / `src/api/adapters.ts`
> - `backend/tests/test_patch_v475_episode_source_import.py`（新增，18 条）

---

## 一、现象

「向鬼祈祷」（Naver `titleId=812381`，作品目录 `workspace/nv_812381`）第 9 话起
在 Naver 上转为付费 / 锁定：

- `catalog.json` 里第 1~8 话 `is_locked=false` 有观看地址，**第 9 话起
  `is_locked=true` 且 `viewer_url=""`**；
- Stage 1（`s1_crawler.crawl_episode`）对锁定话次直接短路跳过；
- 前端 `CatalogView` 灰显锁定行、禁用勾选，`App.tsx` 的选中集合也把它们滤掉。

结果：整部作品从第 9 话起**全是灰的，无法操作**。而用户手上其实有素材
（自己在别的渠道下载 / 购买的图集），只是流水线里没有任何入口能把它放进去。

## 二、设计：为什么是「叠加层」而不是「改写目录」

最直觉的做法是把 `catalog.json` 里那一话改成 `is_locked=false` + 本地路径。
但目录是**站点快照**：一旦为了人工素材去改它，两件事会同时坏掉——

1. **重新抓取目录会把修改覆盖掉**（`CatalogRegistry.save_catalog` 整体重写
   `catalog.json`），用户导入过的 9 话在第 10 话抓回来时又变灰了；
2. **「站点锁定」这个事实消失了**，以后再想重抓或对账就分不清哪些是真免费、
   哪些是人工补的。

所以本补丁引入一个与站点快照**正交**的层：

```
workspace/{series_id}/
├── catalog.json            ← 站点快照，一字不改（第 9 话仍然 is_locked=true）
├── sources/                ← 【新增】人工素材层
│   └── ep_009/
│       ├── source.json     ← 来源 / 导入时间 / 张数 / 格式
│       └── 001.jpg 002.jpg …
└── episodes/ep_009/01_raw/ ← 由 sources/ 硬链接过来（Stage 1 的产物目录）
```

读取时「站点快照 ∪ 人工素材层」：某话有素材就覆盖为可操作，目录重新抓取
不影响它。写入时 `catalog.json` 保持只读语义。

## 三、实现细节

### 3.1 素材层核心 `stages/episode_source.py`

| 关注点 | 做法 |
| :--- | :--- |
| 导入源 | 本地目录，或本机 ZIP（浏览器上传的 ZIP 走 base64 端点，后端只用一次即删临时文件） |
| 排序 | 自然序（`2.jpg` 在 `10.jpg` 前）。字典序会把第 10 张排到第 2 张前面，直接毁掉整话顺序 |
| 落盘命名 | 统一重命名 `001.jpg` / `002.png`（复用 `s1_crawler.image_filename`），格式以**魔数**判定而非后缀 |
| 校验 | 复用 `s1_crawler.validate_image_bytes`（文件头 + `deep_verify` 完整解码），单张 ≤ 32MB |
| 原子性 | 先写 `sources/.ep_009.tmp/`，再「旧目录 → .bak → 新目录 → 删 .bak」整体替换；失败时清空临时目录并收掉空的 `sources/` |
| 整批取消 | 任何一张校验失败就 **全部取消**、不落任何文件——半话素材比没有素材更能坑下游 |
| 上限 | 单话 ≤ 1200 张 / ≤ 1.5GB，ZIP ≤ 5000 条目 / 解压后 ≤ 1.5GB / 上传 ≤ 256MB（压缩炸弹在写盘前挡下） |
| ZIP 容错 | 忽略 `__MACOSX` / 隐藏文件 / 非图片后缀；图片多套一层目录时自动下钻；多个子目录则按相对路径合并并给出提示 |
| `01_raw` | 从 `sources/` **硬链接**（同盘零额外占用，失败退回复制），并清掉不属于本次素材的旧切片 |
| 清单 | 导入后把 S1 标为 done、清掉 S2 及下游旧产物（含人工编排的镜头组——那是按旧图切的） |

`dry_run=True` 只回报张数 / 总字节 / 格式 / 首图分辨率 / 前 5 个文件名 /
失败项，**不写任何文件**。这是刻意做成两步的原因：选错目录（比如整个下载
文件夹）时，用户能先看到「3000 张」再决定，而不是先落盘再回滚。

### 3.2 Stage 1 接入

`crawl_episode` 新增可选参数 `imported_source_dir`，**放在 `is_locked` 判断之前**：

```python
if imported_source_dir is not None:      # 人工素材优先，且完全不看 is_locked
    saved, skipped = materialize_raw_dir(Path(imported_source_dir), target_dir)
    ...
    return result

if episode.is_locked or not (episode.viewer_url or "").strip():   # 原逻辑不变
    ...
```

- `crawl_episodes`（CLI 批量下载口径）自动检测每话是否有人工素材并透传；
- `job_runner._stage_download` 同样优先检测，命中时不 `build_client()`、
  不发请求，并在任务日志里写明「使用人工导入素材（N 张，来源 …）」；
- 缺省 `None` 时**逐字保留**原有行为（含锁定话次的「跳过下载」失败项）。

### 3.3 为什么素材要另存一份

`ManifestManager.reset_from_stage("s1_crawler")` 会**清空 `01_raw/`**，而
`job_runner` 在每次点「从 S1 重跑」前都会调它。如果素材只存在 `01_raw/` 里，
用户点一次重跑就得重新导入一遍。留存 `sources/` + 硬链接重建解决了这一点：
清掉 `01_raw` 之后 Stage 1 能从素材层原样恢复（有专门用例覆盖）。

### 3.4 端点

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `POST` | `/api/series/{sid}/episodes/{no}/source` | 本机路径导入；`dry_run` 缺省 `true` |
| `POST` | `/api/series/{sid}/episodes/{no}/source/upload` | 浏览器选 ZIP（base64，与作品图片上传同口径，不引入 `python-multipart`） |
| `GET` | `/api/series/{sid}/sources` | 列出已导入素材的话次 |
| `DELETE` | `/api/series/{sid}/episodes/{no}/source` | 删除素材，该话回到「完全按站点目录判断」 |

约束：话次必须已存在于目录（否则 404）——人工导入只**覆盖**已有话次，
不新增话次；`EpisodeSourceError` 统一转 400 并带可读原因。
**导入成功后不触发任何阶段任务**，S2 之后由用户手动运行。

### 3.5 话次视图

`episode_item` 新增 4 个可选字段，并在有素材时把 `is_locked` 覆盖为 `false`：

```json
{ "is_locked": false, "source_type": "manual", "source_origin": "…",
  "source_imported_at": "…", "source_image_count": 57 }
```

`catalog.json` 里的 `is_locked` 保持原样；前端「已锁定」筛选仍然基于视图值。

### 3.6 前端

- 锁定话次的操作列出现「导入素材」（已导入的显示「重导素材」）；
- `EpisodeSourceDialog`：路径输入 / 选 ZIP → 预检（张数、总大小、首图分辨率、
  前几张文件名、失败项）→ 确认导入；已有素材时必须显式勾「覆盖」；
  另有「删除已导入素材」；
- 状态列新增靛蓝色徽标「已导入素材 · N 张」，title 里带来源路径与导入时间；
- 导入 / 删除完成后通过 `onRefreshSeries` 刷新整部作品。

## 四、验证

```bash
cd backend && .venv/bin/python -m pytest tests/test_patch_v475_episode_source_import.py   # 18 passed
cd backend && .venv/bin/python -m pytest -n auto -m "not slow"                           # 2262 passed
cd backend && /opt/homebrew/bin/ruff check src tests                                     # All checks passed
npx tsc --noEmit && npm run build                                                        # clean / built
```

18 条用例覆盖：自然序与重命名、预检不落盘、ZIP（含 `__MACOSX` 与嵌套目录、
非图片条目）、坏图整批取消且不留空壳、覆盖导入清掉多余旧切片、锁定话次走人工
素材且零网络请求（`_ExplodingClient` 兜底）、无素材的锁定话次仍然跳过、
「从 S1 重跑」后自动重建、`JobRunner._stage_download` 真的走了素材分支、
目录被整体重写后导入依然有效、4 个端点的正常与异常路径、自然序键本身。

## 五、兼容性与回滚

- 所有对外契约只**新增可选字段/参数**：`EpisodeCatalogItem` 未改、
  `catalog.json` 未改、`crawl_episode` 新增参数有默认值、话次视图只多 4 个字段。
- 删除 `workspace/{sid}/sources/` 即等价回滚：那些话次立刻回到站点目录口径
  （原本锁定的重新锁定）。`DELETE` 端点做的就是这件事。
- 与 v4.69（Naver 抓取）互不影响：正常话次仍走网络下载，参考头逻辑未动。
- 回滚代码前注意：`test_patch_v475_episode_source_import.py` 与该版硬绑定，
  连同文件一起删即可；`s1_crawler` / `job_runner` / `workspace_views` 的改动
  都是「有素材才生效」，不影响既有用例。

## 六、已知边界

- **只支持人工导入**：不写任何第三方站点抓取器、不做 URL 列表导入，
  也不绕过 Naver 付费墙；素材来源与版权由用户自行负责。
- 不新增话次：目录里没有的第 9 话无法导入（Naver 目录里有，只是锁定）。
- 不做图像纠偏 / 去重：素材里有重复页或水印，会原样进入下游。
- `DELETE` 会删素材层、清 `01_raw` 切片并重置清单，但**话次目录本身保留**
  （`episodes/ep_XXX/` 及 manifest 空壳）；想彻底回到「从没导入过」，直接删该目录即可。
