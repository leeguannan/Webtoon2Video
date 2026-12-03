# PATCH v4.24 —— 超扁窄条（出版方水印等）不再进入成片

- 基线提交：`79479d8`（v4.22 → v4.23 之后）
- 变更规模：3 个文件，+332 / −2；`backend/src/stages/s3_vision.py`、`backend/src/stages/s6_timeline.py`，新增测试 `backend/tests/test_patch_v424_ultra_thin_panel_guard.py`（257 行）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v424_ultra_thin_panel_guard.py`

---

## 一、为什么做这个补丁

成片在 b80 与 b81 之间多出一整帧**灰底画面**。定位结果是：

> p_088 —— **690×61** 的出版方水印条，白底上一个 `IAFDAM MEDIA` 的 logo。

它是一条纯粹的非叙事画面，却一路穿过了三道闸门。

### 1.1 为什么三道闸门都没挡住

**Stage 2（切分）：`is_thin_decoration_strip` 漏判。**
该函数要求四条判据**同时成立**才判为装饰条。水印条卡在「含文字」这一条上：

- 水印 logo 把条带边缘的密度顶到了 `0.0353`（阈值 `0.015`），看起来「内容很多」；
- 条带近乎全白，触发了「含文字」的豁免分支。

结果：判成普通画格，编号正常分配。

**Stage 3（识图）：摘要被批窗串味。**
v4.22 引入多图批窗后，这条水印条与上一格被放进同一批。模型给出的 `scene_summary`
几乎是上一格的翻版（同样的场景描述、同样的角色），于是：

- 它不是「纯文字卡」（v4.20 的 `is_text_only_card` 看的是摘要语义，摘要有画面描述）；
- 它在切幕时被并进上一幕；
- 它在 Stage 4 的候选池里被当作可用面板。

**Stage 6（时间轴）：兜底只认纯字卡。**
v4.20 的 Stage 6 兜底调 `text_card_panel_ids(...)`，只剔除 `is_text_only_card` 命中的面板。
摘要被串味的这条水印条自然躲过。

于是它进了成片，在 b80 与 b81 之间占了一帧。

### 1.2 为什么不动 Stage 2

最直接的做法是收紧 Stage 2 的 `is_thin_decoration_strip` 判据。**本补丁刻意不这么做**：

Stage 2 负责切分并给画格**编号**（`p_001`、`p_002`……）。一旦某条被重新判成装饰条，
它就不再占编号，**它之后的所有面板编号会整体前移一位**。而人工编排的分镜
（`source == "human"` 的 `storyboard.json`）里写的是 `panel_ids` —— 编号位移会让
所有已有人工编排指向错误的画面，这是不可接受的破坏。

所以修在**下游按几何特征过滤**：编号保持稳定，只是这些条不参与识图、不进成片。

| 环节 | v4.23 行为 | v4.24 行为 |
| :--- | :--- | :--- |
| Stage 2 切分与编号 | 水印条算普通格 | **不变**（编号稳定，人工编排不位移） |
| Stage 3 是否烧模型 | 是（还进了批窗） | 否——按空镜处理，出占位结果 |
| Stage 3 邻格滑窗 | 水印条可作为邻格参考 | 不作为邻格，且会**断开**邻格链 |
| Stage 6 时间轴 | 只剔纯字卡 | 追加几何兜底：剔除超扁窄条 |
| 成片 | b80/b81 之间多一帧灰底 | 该帧消失，b80 由两帧变一段 |

---

## 二、铁律

1. **编号稳定优先。** 任何过滤都不得改变 Stage 2 的切分与编号；破坏人工编排的修复等于没修。
2. **几何判据要窄。** 只抓「真的扁」的条：高度 ≤ 150px **且** 宽高比 ≥ 7.5，两条同时成立才判。
3. **超扁条按空镜处理。** 不烧视觉模型、不参与邻格滑窗、不参与批窗，产出 `is_transition_blank=True`、
   `non_story_type="transition_blank"` 的占位结果，与真正的过渡空页走同一条下游通路。
4. **Stage 6 必须有独立兜底。** 不能假设上游脚本是新版；旧脚本产出的时间轴里残留的引用要挡住。
5. **判据只读元数据，不读像素内容。** 宽高来自 `panels.json` 清单，纯数值判断，成本为零、无副作用。

---

## 三、实现细节

### Part 1：几何护栏（`backend/src/stages/s3_vision.py`）

新增两个常量：

```python
ULTRA_THIN_PANEL_MAX_HEIGHT_PX = 150
ULTRA_THIN_PANEL_MIN_ASPECT_RATIO = 7.5
```

新增两个函数：

```python
def is_ultra_thin_panel_geometry(width: int, height: int) -> bool:
    # 宽、高均 > 0；height <= 150；width / height >= 7.5
```

```python
def ultra_thin_panel_ids(panels_dir: str | Path) -> set[str]:
    # 遍历 load_panels_manifest(panels_dir) 的 {panel_id: {width, height, ...}}
    # width/height 取不到（KeyError 之外的 TypeError/ValueError）跳过该格
    # 逐格调 is_ultra_thin_panel_geometry，命中则收集
```

它的 docstring 写明了失败策略：「读不到清单 / 尺寸缺失时返回空集合——宁可放过，
也不要因为旧产物格式变化把整话判废。」

阈值取 150 / 7.5 的边界含义：

- 690×61 的水印条：宽高比 ≈ 11.3、高度 61 → 命中；
- 690×150 的条：宽高比 4.6 → 不命中（不够扁）；
- 1080×120 的横幅：宽高比 9 → 命中（高度 120，同样属于「非叙事条」）；
- 1080×150 的横幅：宽高比 7.2 → 不命中（差一点点，落在安全侧）；
- 测试常量 `_NORMAL_SIZE` 与 `_BANNER_SIZE` 都断言为 `False`，即正常画格与装饰横幅
  都不会被这条几何判据误抓。

`is_ultra_thin_panel_geometry(0, 0) is False` —— 缺失尺寸一律不判，避免元数据不全时误杀真画格。

接线：

```python
# extract_episode_vision
blanks = set(blank_ids or set()) | ultra_thin_panel_ids(panels_dir)

# run_stage3
blanks = blank_panel_ids(panels_dir) | ultra_thin_panel_ids(panels_dir)
```

把超扁条并进 `blanks` 集合，直接复用 v4.19/v4.22 已经验证过的空镜通路：

- 在 `extract_episode_vision` 里走早退分支，产出 `is_transition_blank=True` 的占位；
- `_neighbor_paths(paths, blanks)` 里，`ids[index-1] not in blanks` 的判断自动让
  **邻格链在水印条处断开**——跨过它取「隔壁」会把前后两个不相干的场景缝在一起，
  这一点在 `test_stage3_skips_ultra_thin_panel_and_breaks_neighbor_chain` 里被钉住；
- 批窗分组时它根本不进入候选集。

> 代码注释里把这段改动写作「Patch v4.23」，而 commit 标题与本文档版本为 **v4.24**。
> 撰写本文档时以 commit 标题为准；注释里的版本字样属于笔误，不影响行为。

### Part 2：Stage 6 几何兜底（`backend/src/stages/s6_timeline.py`）

`build_timeline_from_workspace` 在 v4.20 的纯字卡剔除**之后**，再追加一段几何过滤：

```python
from stages.s3_vision import is_ultra_thin_panel_geometry   # 局部导入
ultra_thin_ids = {
    panel.panel_id for panel in panels
    if is_ultra_thin_panel_geometry(panel.width, panel.height)
}
```

剔除后往 stderr 打印：

```
[s6_timeline] 剔除超扁窄条面板：['p_088', ...]
```

设计意图与 v4.20 的纯字卡兜底一致：**旧脚本里残留的引用也要被挡住**。
即便 Stage 3 的 `vision.json` 是 v4.23 及更早产出的（水印条仍标为普通格），
成片也不会再多出那一帧。

需要注意：`panel.width` / `panel.height` 来自时间轴里的面板元数据，
和 `ultra_thin_panel_ids(panels_dir)` 读的 `panels.json` 是两个来源。
本补丁**两条路径都实现**——Stage 3 用 manifest（此时 manifest 已生成），
Stage 6 用时间轴里的面板对象（此时 manifest 可能已被改写）。

---

## 四、验收与测试覆盖

测试文件：`backend/tests/test_patch_v424_ultra_thin_panel_guard.py`（257 行，3 个用例）。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_ultra_thin_panel_ids_only_picks_flat_strips` | `ultra_thin_panel_ids(panels_dir) == {"p_002"}`（只有真正的扁条命中）；`is_ultra_thin_panel_geometry(*_STRIP_SIZE) is True`；`(*_NORMAL_SIZE) is False`；`(*_BANNER_SIZE) is False`；`(0, 0) is False` |
| `test_stage3_skips_ultra_thin_panel_and_breaks_neighbor_chain` | 3 格画面只有 **2 次**模型调用（水印条没烧模型）；两次调用的提示词里都**不含 `p_002`**（不做邻格参考）；输出仍包含 `p_001`/`p_002`/`p_003` 三格；`by_id["p_002"].is_transition_blank is True`、`non_story_type == "transition_blank"`；`by_id["p_001"].is_transition_blank is False`（正常格未被误伤） |
| `test_stage6_drops_ultra_thin_panel_from_timeline` | 时间轴使用面板中 `"p_002" not in used_panels`；`beat_id == "b80"` 只对应 **1 段**（此前是两帧） |

三条用例分别对应三层保证：**判据准确**（只抓扁条、不误杀正常格与横幅）、
**进不了识图**（不烧模型、不当邻格）、**进不了成片**（Stage 6 独立兜底）。

### 真机验证（commit message 记录）

- 项目 `wt_5081` / `ep_005`：时间轴 **99 → 98 场景**；
- `p_088` 消失；
- `b80` 由两帧变一段；
- 重渲成片尾段抽帧确认灰底水印帧已消除；
- `pytest` **972 passed** / ruff 通过 / tsc 通过 / build 通过。

完整验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v424_ultra_thin_panel_guard.py
.venv/bin/python -m pytest -n auto --dist loadfile
cd .. && npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
```

---

## 五、兼容性与回滚

### 兼容性

- **编号与人工编排完全不受影响**：本补丁不碰 Stage 2，`p_XXX` 编号与 `panels.json`
  一一对应关系不变，已有人工 `storyboard.json` 里的 `panel_ids` 依然指向同一批画面。
- **产物结构不变**：超扁条仍然出现在 `vision.json` 里（只是标成 `transition_blank`），
  下游凡是按「过渡空页」处理的逻辑都自动生效，无需额外分支。
- **零成本**：判据只读宽高数值，不读像素、不调模型。
- **误杀风险**：极端构图（例如超宽的横向动作长镜头，1080×140 这种）会被判成超扁条并从成片中剔除。
  当前阈值（≤150px 且宽高比 ≥7.5）是按条漫的常见版式定的，遇到真实反例应调整阈值，
  而不是关掉护栏——这一点在阈值常量的名字上已经写明是「几何」判据，便于定位。
- **与 v4.20 纯字卡过滤的关系**：两者是**并联**的独立护栏。
  一份摘要被串味的水印条躲得过纯字卡判据（内容语义），躲不过几何判据（数值），这是本补丁的关键。

### 回滚

`git revert 25f8f75`。

回滚后：

1. 出版方水印条会重新进入识图（还会占用批窗配额、还会作为邻格参考污染前后格摘要）；
2. 成片在 b80/b81 之间会重新出现那一帧灰底画面；
3. Stage 6 的几何兜底消失，旧脚本产出的时间轴不再被自动修复；
4. 已落盘的时间轴与成片需要重新渲染才会体现回滚影响，已有产物不会自动还原。
