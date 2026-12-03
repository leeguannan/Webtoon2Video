# PATCH v4.22 —— qwen3.7-plus 升级为主力识图模型，原生多图批窗抽取 + 视觉失败护栏

- 基线提交：`f0e843e`（v4.21 之后）
- 变更规模：13 个文件，+1425 / −60；后端 `backend/src/stages/s3_vision.py`、`s3b_scenes.py`、`backend/src/core/config.py`、`backend/src/web/server.py`，新增提示词 `backend/prompts/vision_extract_batch.md`（156 行），前端 `src/App.tsx`、`src/components/ConfigDictView.tsx`、`src/types/studio.ts`，测试 `backend/tests/test_patch_v422_qwen37_vision.py`（488 行，新增）、`backend/tests/test_patch_v422_vision_failure_guard.py`（307 行，新增），以及 `test_cli.py` / `test_config.py` / `test_web_server.py` 的同步修正
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v422_qwen37_vision.py tests/test_patch_v422_vision_failure_guard.py`

---

## 一、为什么做这个补丁

Stage 3 是整条流水线里**最贵**的一环：每格面板都要调一次视觉模型。一话 60~100 格，
就是一小时里 60~100 次带图请求。v4.21 之前是「逐格单图」模式，两个问题：

1. **成本与延迟都高。** qwen3-vl-plus 单图单格，请求数 = 格数；
   而 qwen3.7-plus 支持一次请求喂多张图，天然适合「2~4 格一批」。
2. **失败不可见。** 视觉模型 ID 下线（返回 404 `Model not exist`）或无权限（403 `Access denied`）时，
   每一格都抛异常、被 `on_panel_error="skip"` 吞掉，最后 `vision.json` 里只有 0~2 格，
   流水线继续往下跑，用户看到的是「这一话几乎没画面」而不是「模型名字错了」。
   更糟的是空响应——模型返回空 content，`skip` 之后就当成「这一格没内容」，
   实际是模型根本不支持图片输入。

v4.22 因此做四件事：

1. 默认视觉模型从 `qwen3-vl-plus` 换成 **`qwen3.7-plus`**；
2. 支持 **2~4 格批窗**（一份提示词 + 前格 640px 参考图 + N 张 1280px 主图），
   请求数降到逐格模式的 1/3~1/4；
3. 统一 **`enable_thinking=False`** + **模型降级链**；
4. 加**失败护栏**：全军覆没时立即中止且不覆盖旧 `vision.json`；空响应给出
   「模型不支持图片」的明确提示。

| 维度 | v4.21 行为 | v4.22 行为 |
| :--- | :--- | :--- |
| 默认视觉模型 | `qwen3-vl-plus` | `qwen3.7-plus` |
| 每格一次调用 | 是 | 多图模型 4 格/次；单图模型仍 1 格/次 |
| 思考开关 | 未透传 | `enable_thinking=False` 全链路 |
| 模型不可用 | 直接失败 | 按 `VISION_MODEL_FALLBACK_CHAIN` 降级 |
| 全部格失败 | 静默产出 0 格 | 抛 `VisionError` 中止，旧 `vision.json` 不覆盖 |
| 模型返回空内容 | 当作「无内容」跳过 | 抛 `VisionError` 提示换多模态模型 |
| 分镜文件是空编排 | 视为「已有编排」保留 | 视为无效，重建 |

---

## 二、铁律

1. **批窗不改变结果语义。** 一批 4 格的输出必须与逐格 4 次调用的结果等价；
   缺格、错序一律由代码补齐，不许让「批」成为结果不确定的来源。
2. **超高画格不进批窗。** 长条格必须独立切片抽取，与邻居拼批会把切片逻辑冲掉。
3. **空镜不烧模型。** 过渡空页永远走占位分支，既不进批窗，也不进邻格滑窗。
4. **降级只对「模型访问错误」生效。** 解析失败、内容为空等业务错误不得触发换模型重试，
   否则会用四倍的调用量把错误放大。
5. **失败必须中止，不许半成品。** 「所有面板都失败」与「部分失败」是两种结局：
   前者中止且不写盘，后者照常写入并在 `vision_failures.json` 留痕。
6. **旧产物必须可被自动修复。** 磁盘上存在空编排 `storyboard.json` 时，视为无效并重建。

---

## 三、实现细节

### Part 1：模型与配置（`backend/src/core/config.py`）

```python
class ModelConfig(...):
    vision: str = "qwen3.7-plus"   # 原 "qwen3-vl-plus"
```

`backend/src/web/server.py` 新增服务端模型清单：

```python
VISION_MODEL_OPTIONS = (
    "qwen3.7-plus",
    "qwen-vl-max",
    "qwen3-vl-plus",
    "deepseek-v4.1-flash-1017",
)
```

`_config_payload` 增加 `"visionModelOptions": list(VISION_MODEL_OPTIONS)`。
前端 `src/App.tsx`、`src/components/ConfigDictView.tsx`、`src/types/studio.ts` 改为
**从服务端下发的清单渲染下拉**，不再在前端硬编码模型名——以后换模型只改后端一处。

> `deepseek-v4.1-flash-1017` 是百炼多模态，作为对比测试项保留；
> 它在空内容提示里被点名推荐，因为它确实支持图片输入。

### Part 2：视觉调用的统一入口（`backend/src/stages/s3_vision.py`）

新增常量：

```python
BATCH_PROMPT_FILENAME = "vision_extract_batch.md"
_VISION_NO_THINKING_KWARGS = {"enable_thinking": False}
VISION_MODEL_FALLBACK_CHAIN = ("qwen3.7-plus", "qwen-vl-max", "qwen3-vl-plus")
_MULTI_IMAGE_MODEL_PREFIXES = ("qwen3.7", "qwen3.8", "qwen4", "deepseek-v4")
_SINGLE_IMAGE_MODEL_PREFIXES = ("qwen3-vl-plus", "qwen-vl-max")
DEFAULT_VISION_BATCH_SIZE = 4
VISION_BATCH_TOKENS_PER_PANEL = 900
```

降级链里 `qwen-vl-max` 保留在第二位是有实测依据的：**qwen-vl-max 已下线（404 Model not exist）**，
代码注释写明了这一点。它保留在链上是为了「万一又被重新开通」，同时让 404 变成可观测的降级事件
而不是整条流水线的硬失败。

```python
def _vision_fallback_candidates(primary: str) -> list[str]:
    # VISION_MODEL_FALLBACK_CHAIN 中剔除 primary
```

```python
async def _call_vision_chat(client, *, messages, model, temperature=0.2, max_tokens=2000):
    # 依次尝试 [model, *candidates]
    # 只有 is_model_access_error(exc) 为真才降级并写 stderr
    # 其余异常原样 raise
```

```python
def resolve_vision_batch_size(model: str, batch_size: int | None = None) -> int:
    # 显式 batch_size >= 1 优先
    # 单图前缀 → 1
    # 多图前缀 → 4
    # 其他未知模型 → 1（保守）
```

批窗的 token 预算：

```python
max_tokens = max(2000, n * VISION_BATCH_TOKENS_PER_PANEL)   # n = 批内格数
```

### Part 3：批窗抽取

```python
async def _analyze_panel_batch(
    client, *, paths, panel_ids, model, characters=(), series_title="",
    episode_no=0, template=None, temperature=0.2, prev_context_path=None,
) -> dict[str, PanelVisionInfo]:
```

- 提示词变量：`CHARACTERS` / `SERIES_TITLE` / `EPISODE_NO` / `TARGET_PANEL_IDS` /
  `PANEL_COUNT` / `PREV_CONTEXT_NOTE`。
- 消息内容顺序：提示词 → 前格 640px 参考图 → 各格 1280px 主图。
  前格参考图只用于跨批的说话人延续，不参与本批的 JSON 输出。
- 结果归档：按 `panel_id` 映射；若模型返回的 id 全部合法且不重复，按 id 归档；
  否则**按数组顺序**归档（兜底模型不守格式的情况）。
- 缺格由调用方逐格补抽（见 Part 4）。

新增两个结构化转换函数：

| 函数 | 作用 |
| :--- | :--- |
| `_panel_info_from_payload(payload, *, panel_id)` | `normalize` → `non_story_type` 白名单校验 → banner 同步 `is_transition_blank` → `model_validate`；异常抛 `VisionError` |
| `_ensure_vision_content(response, *, model)` | 空内容抛 `VisionError("视觉模型 {model} 返回空内容（该模型很可能不支持图片输入，请改用多模态视觉模型）")` |

`_ensure_vision_content` 是「空响应」与「真的没内容」的分界线：
它只在 response 的 content 为空时触发，正常的「这一格是空白页」会由模型给出 `transition_blank` 标记。

### Part 4：`extract_episode_vision` 的分组与容错

签名新增 `batch_size=None`、`batch_template=None`。

```python
effective_batch = resolve_vision_batch_size(model, batch_size)
```

分组规则（顺序执行，互斥）：

1. 面板在 `blanks` 里 → 出占位结果，**不烧模型**，也不进入邻格滑窗；
2. `effective_batch > 1` 且 `_is_tall_panel(path)` 为真 → 独立成组，并**断开当前累积组**
   （`_is_tall_panel` 只读图片尺寸，判断 `height > TALL_PANEL_SLICE_THRESHOLD`）；
3. 否则累积进当前组，达到 `effective_batch` 即封组；
4. 收尾时残留的组按实际格数处理（1 格走单格路径，≥2 走批窗）。

`analyze_group` 的容错层级：

- 1 格 → `analyze_one`；失败按 `on_panel_error` 决定记入 `failures` 还是抛出；
- ≥2 格 → 批窗；整批抛异常且 `on_panel_error != "skip"` → **逐格重试**；
  批窗返回的模型缺格 → **逐格补抽**。

结果最后按 `paths` 的原始顺序重排，保证「批」不改变面板顺序。

### Part 5：失败护栏（`run_stage3`）

```python
blanks = blank_panel_ids(panels_dir)
expected = 非空镜格数
produced = 成功抽取的格数
```

当 `expected` 非空且 `produced == 0`：

```python
raise VisionError(
    "视觉模型 {model} 抽取失败：{expected} 个面板全部失败（成功 0 个）。"
    "首个错误：{first_error}。"
    "请检查视觉模型名称是否仍然可用（模型 ID 下线会返回 404 Model not exist，"
    "无权限会返回 403 Access denied），改好后重新运行本阶段。"
)
```

并且：**先把 `failures` 写进 `vision_failures.json`，但绝不覆盖已有的 `vision.json`**。
这条是「不产生半成品」的核心——上一版成功的抽取结果必须原样保留，
用户改个模型名重跑就能接上，而不是先被 0 格覆盖再来重建。

### Part 6：分镜编排的空文件视为无效（`backend/src/stages/s3b_scenes.py`）

`load_or_build_storyboard` 与 `resolve_or_build_storyboard` 都加了同一段判断：

```python
if existing is not None and not existing.scenes:
    existing = None      # 空编排视为无效，走重建
elif ...
```

动机：前面几版在某些失败路径下写出过 `{"scenes": []}`，之后每次运行都会「保留既有编排」，
导致这一话永远没有分镜。空编排不是「用户的编辑结果」，是失败产物。

`enrich_storyboard_with_vision` 改为走 `s3_vision._call_vision_chat(...)`，
`max_tokens` 从 1200 提到 **1500**，并继承思考开关与降级链——整幕复核和单格抽取
使用同一套调用语义。

### Part 7：批窗提示词（`backend/prompts/vision_extract_batch.md`，新增 156 行）

- 与单格 `vision_extract.md` **并存**，单格提示词保持不变（单图模型与切片路径仍用它）。
- 必需占位符：`CHARACTERS`、`SERIES_TITLE`、`EPISODE_NO`、`TARGET_PANEL_IDS`、
  `PANEL_COUNT`、`PREV_CONTEXT_NOTE`；输出必须是带 `"panels"` 键的 JSON 数组。
- 明确要求逐格输出、id 与 `TARGET_PANEL_IDS` 一一对应、不得合并或补写未给的面板。

---

## 四、验收与测试覆盖

### 4.1 批窗与降级：`backend/tests/test_patch_v422_qwen37_vision.py`（488 行，11 例）

| 用例 | 断言要点 |
| :--- | :--- |
| `test_qwen37_batches_four_panels_per_request` | 一批画面只产生 **2 次调用**（4 格一组 + 剩余 2 格一组，另有一个空镜不进批）；首组 4 张图且全是 `_MAIN_SIZE`；次组 `[MAIN, MAIN, NEIGHBOR(640)]`；第二组提示词锚点 `["p_005","p_006"]`；最后一张图的标注以「【仅作参考的前格」开头；每调用 `enable_thinking is False`；`max_tokens == max(2000, 4 * VISION_BATCH_TOKENS_PER_PANEL)`；空镜 `p_007` 不出现在任何提示词里，且输出 `is_transition_blank is True` |
| `test_tall_panel_is_not_batched` | 超高格不走批窗（`batch_calls == 1` 只含 `p_003/p_004`，明确 `p_002 not in` 批窗目标）；切片调用存在，切片尺寸 `width <= 1024`、`height <= 1600`；输出 id 集合完整 |
| `test_batch_missing_panel_falls_back_to_single` | 批窗漏掉 `p_004` 时补抽；`len(client.calls) == 2`，补抽请求的 id 命中 `p_004` |
| `test_batch_failure_falls_back_to_single_without_losing_panels` | 整批失败后逐格重试，`len(client.calls) == 5`（1 批 + 4 单格），输出仍为 4 格 |
| `test_unavailable_model_falls_back_to_next_candidate` | `models[0] == "qwen3.7-plus"`、`models[1] == "qwen-vl-max"`；输出 `["p_001","p_002"]` 完整 |
| `test_resolve_vision_batch_size_keeps_single_image_models_at_one` | `qwen3-vl-plus → 1`、`qwen-vl-max → 1`、`qwen3.7-plus → 4`、`qwen4-max → 4`、显式 `2 → 2` |
| `test_single_image_model_calls_per_panel` | 单图模型 3 格 3 次调用；每次 `enable_thinking is False`；提示词含当前格锚点；输出顺序 `p_001..p_003` |
| `test_enrich_storyboard_disables_thinking` | 整幕复核 1 次调用且 `enable_thinking is False` |
| `test_default_vision_model_and_options` | `ModelConfig().vision == "qwen3.7-plus"`；`VISION_MODEL_OPTIONS[0] == "qwen3.7-plus"`，且含 `qwen-vl-max`、`qwen3-vl-plus`、`deepseek-v4.1-flash-1017` |
| `test_batch_prompt_template_contains_required_placeholders` | 模板含全部占位符与 `"panels"` 键 |
| `test_vision_window_output_keeps_panel_order` | 批窗结果按 `p_001`、`p_002` 原序输出 |

### 4.2 失败护栏：`backend/tests/test_patch_v422_vision_failure_guard.py`（307 行，7 例）

| 用例 | 断言要点 |
| :--- | :--- |
| `test_stage3_aborts_when_every_panel_fails` | 抛出的错误信息同时含 `"qwen-vl-max"`、`"全部失败"`、`"Model not exist"` |
| `test_stage3_keeps_previous_vision_when_all_panels_fail` | 旧 `vision.json` 文件仍在、`read_text() == before`（字节不变）、`load_model(...).panels` 仍为 3 格 |
| `test_stage3_reports_empty_model_content` | 错误信息含「返回空内容」并点名 `deepseek-v4.1-flash-1017`（推荐可用的多模态模型） |
| `test_stage3_partial_failure_still_writes` | 部分失败照常写盘：输出 `["p_002"]`，`failures[0]["panel_id"] == "p_001"` |
| `test_empty_storyboard_on_disk_is_rebuilt` | 磁盘上是空编排时重建：`board.scenes` 非空且首幕有 `panel_ids` |
| `test_empty_storyboard_on_disk_is_rebuilt_sync` | 同步入口同样重建 |
| `test_configured_vision_model_is_not_retired` | `config.yaml` 里 `models.vision` 非空，且**不在已下线模型集合 `_RETIRED_VISION_MODELS` 里** |

完整验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v422_qwen37_vision.py tests/test_patch_v422_vision_failure_guard.py
.venv/bin/python -m pytest -n auto --dist loadfile
cd .. && npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
```

---

## 五、兼容性与回滚

### 兼容性

- **单图模型仍完全可用**：`resolve_vision_batch_size` 对 `qwen3-vl-plus` / `qwen-vl-max`
  返回 1，走的是原来的逐格单图路径与 `vision_extract.md`；批窗只是增量能力。
- **配置兼容**：`config.yaml` 里显式写了 `models.vision` 的用户不受默认值变更影响；
  没写的会从 `qwen3-vl-plus` 变成 `qwen3.7-plus`。
- **前端下拉**：由前端硬编码变为服务端下发，`/config` 响应多出 `visionModelOptions` 字段，
  旧前端忽略该字段时行为不变（只是拿不到新模型）。
- **产物兼容**：`vision.json` 结构不变；新增的 `vision_failures.json` 只是旁路证据文件。
- **成本**：多图模型下请求数约为逐格模式的 1/3~1/4；单图模型不变。
  但**失败时**因为逐格重试，单次运行可能反而更贵（1 批 + N 单格）。
- **行为变化**：全军覆没从「静默产出 0 格」变为「中止并报错」。这是目的；
  依赖「失败也继续跑」的自动化脚本需要感知 `VisionError`。

### 回滚

`git revert 50252ae`。

回滚后：

1. 默认模型回到 `qwen3-vl-plus`，请求数与耗时回升到逐格模式；
2. 批窗提示词文件会随 revert 删除，但**磁盘上已有的 `vision.json` 不受影响**；
3. 全军覆没重新变成静默 0 格，`vision_failures.json` 不再产生；
4. 前端下拉回到本地硬编码（如果回滚代码而保留新后端，`visionModelOptions` 会被忽略）；
5. 已标 `auto_strategy` 的分镜不受影响（属 v4.21）。
