# PATCH v4.21 —— 语义切幕不再被前端预览绕过，补齐思考开关与模型降级链

- 基线提交：`f730898`（v4.20 之后）
- 变更规模：4 个文件，+484 / −10；`backend/src/core/schemas.py`、`backend/src/stages/s3b_scenes.py`、`backend/src/web/server.py`，新增测试 `backend/tests/test_patch_v421_semantic_scene_activation.py`（413 行）
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v421_semantic_scene_activation.py`

---

## 一、为什么做这个补丁

v4.19 引入了语义切幕（`semantic_build_storyboard`），v4.20 又在 Stage 4 里把它接进
`resolve_or_build_storyboard`。但实测发现：**语义切幕在真实运行里几乎从不生效。**

原因是前端预览抢先落盘了。控制台打开分镜页时，GET `/storyboard` 发现没有分镜文件，
会调 `auto_build_storyboard`（规则切幕）并**立即写盘** `storyboard.json`。
之后 Stage 4 走到 `resolve_or_build_storyboard` 时，看到磁盘上已经有一份 auto 分镜，
判定「已有编排，保留」，直接返回——语义切幕根本没有被调用。

结果就是：v4.19 写好的 `scene_split.md`、修补逻辑、幕数校验全部闲置，
用户在分镜页看到的永远是规则均分的结果。

同时还有两个 v4.19 遗留问题：

1. **语义切幕没有走思考开关。** v4.19 的切幕调用是裸 `client.chat(...)`，
   没有透传 `enable_thinking=False`。qwen 系列默认开思考，切幕这种结构化输出任务
   会白烧大量 token 并拖慢一次完整分幕。
2. **语义切幕没有模型降级链。** 分镜写稿（4B）早就用 `run_with_model_fallback` 做模型降级，
   但切幕没有。主力模型被禁用 / 未开通 / 额度耗尽时，切幕直接失败并静默回退规则切幕，
   用户看不出「为什么这次分幕这么粗」。

本补丁的解法是把「这份分镜是谁切的、是否还需要升级」变成磁盘上的**显式状态**：

```python
auto_strategy: Literal["", "rule", "semantic"] = ""
```

- `""`：旧文件 / 未知来源（v4.19 及以前写的分镜没有这个字段）；
- `"rule"`：前端预览或 reset 生成的规则切幕**占位**，Stage 4 应当尝试升级；
- `"semantic"`：最终的语义切幕结果，不再重切。

| 场景 | v4.20 行为 | v4.21 行为 |
| :--- | :--- | :--- |
| 前端先预览过（磁盘上是 rule 占位） | 语义切幕被跳过，直接沿用规则分镜 | Stage 4 升级为 semantic 并落盘 |
| 磁盘上是 semantic 分镜 | 沿用 | 沿用（不重复烧模型） |
| 磁盘上是 human 分镜 | 沿用 | 沿用（连 `reset=True` 也不覆写） |
| 切幕调用是否关思考 | 未传 | `enable_thinking=False`，`max_tokens` 2000 → 3500 |
| 主力模型不可用 | 直接失败回退规则 | 按 `run_with_model_fallback` 降级到下一候选 |
| reset 后的分镜 | 无状态标记，可能被误当最终稿 | 标 `rule`，返回前剔除纯文字卡 |

---

## 二、铁律

1. **状态显式化。** 分镜是「占位」还是「最终」，必须写在文件里，不能靠调用时机推断。
2. **human 永不动。** 人工编排不升级、不重切、不覆写，`reset=True` 也不行。
3. **semantic 不重切。** 已经是语义切幕结果的分镜，第二次进入不得再烧一次模型。
4. **升级只做一次。** `rule → semantic` 的升级不循环、不递归；升级失败保留 rule 占位继续用。
5. **思考开关与降级链必须与 4B 写稿一致。** 统一用 `_NO_THINKING_KWARGS` 与
   `run_with_model_fallback`，不允许切幕路径自己另写一套。
6. **失败必须可见。** 所有回退分支一律写 stderr，不允许静默降级。

---

## 三、实现细节

### Part 1：`EpisodeStoryboard.auto_strategy`（`backend/src/core/schemas.py`）

```python
auto_strategy: Literal["", "rule", "semantic"] = ""
```

默认值为空字符串，含义是「旧文件 / 未知来源」。选择 `""` 而不是 `"rule"` 作为默认，
是因为 v4.19 及以前写下的 `storyboard.json` 里没有这个字段：反序列化后应当是
「不知道它是怎么来的」，而不是被误认成「前端规则占位」。

三态语义在 `s3b_scenes.py` 与 `web/server.py` 里各自有对应的写入位置（见下）。

### Part 2：语义切幕接上思考开关与降级链（`backend/src/stages/s3b_scenes.py`）

`semantic_build_storyboard` 内部改为延迟导入：

```python
from stages.s4_scriptwriter import _NO_THINKING_KWARGS, run_with_model_fallback
```

（延迟导入是为了避免 `s3b_scenes` ↔ `s4_scriptwriter` 的模块级循环依赖。）

内层抽出一个 `_call(model_name)`：

```python
async def _call(model_name: str):
    return await client.chat(
        ...,
        max_tokens=3500,            # v4.19 是 2000
        **_NO_THINKING_KWARGS,      # enable_thinking=False
    )

response = await run_with_model_fallback(model, _call, label="Stage 3b 语义切幕")
```

- `max_tokens` 从 2000 提到 **3500**：一次切幕要输出 3~10 幕的 JSON（每幕含 title、
  location、panel_ids），2000 token 在长话次上会被截断成非法 JSON，直接触发回退。
- 成功时构造 `EpisodeStoryboard(..., auto_strategy="semantic")`，并往 stderr 打印
  「语义切幕完成：N 幕（模型 m）」，让日志能区分「语义切幕成功」和「回退规则切幕」。
- 所有失败分支的 `print` 统一补 `file=sys.stderr`（v4.19 时部分分支是裸 `print`，混进了 stdout）。

### Part 3：rule 占位自动升级（`backend/src/stages/s3b_scenes.py`）

`resolve_or_build_storyboard` 的非 reset 分支新增一层判断：

```python
if existing.auto_strategy == "rule" and client is not None and model:
    upgraded = await semantic_build_storyboard(
        client, episode_id=episode_id, vision=vision, model=model, template=template,
    )
    # 落盘后再返回
    return strip_text_cards_from_storyboard(upgraded, vision)
elif ...:
    return existing
```

判定顺序（这也是四条铁律的落点）：

1. `source == "human"` → 直接返回，永不覆写（v4.19 既有行为，本补丁不改）；
2. `auto_strategy == "rule"` 且 `client` 与 `model` 均可用 → **升级一次**，落盘，返回清洗后的结果；
3. 其余（`semantic` / `""` / 无 client / 无 model）→ 返回既有分镜。

升级失败会怎样：`semantic_build_storyboard` 内部已经把所有异常吞成「回退 `auto_build_storyboard`」，
所以升级失败得到的是 `auto_strategy` 仍为 `"auto"` 来源的规则分镜，而 `existing`（rule 占位）
继续可用——不会出现「分镜变成空」。

### Part 4：前端预览与 reset 统一标记 rule（`backend/src/web/server.py`）

三处写入点全部补 `auto_strategy="rule"`：

| 接口 | 行为 |
| :--- | :--- |
| GET `/storyboard`（首次 auto_build） | `storyboard.model_copy(update={"auto_strategy": "rule"})` 之后再落盘 |
| POST `/storyboard/reset` | 重新规则切幕后标 `rule` 并落盘，返回前再套 `strip_text_cards_from_storyboard` |
| POST `/storyboard/generate` | 生成的占位编排同样标 `rule` |

这三处标记的作用是：**明确告诉下游「这份分镜只是预览用的占位，可以被升级」**。
v4.20 之前这些文件写下去只有 `source="auto"`，无法与「语义切幕成功」区分。

reset 返回前补 `strip_text_cards_from_storyboard` 是 v4.20 遗漏的一致性修复：
v4.20 只在 GET 的 auto 分支做了清洗，reset 路径漏了，导致 reset 之后前端又能看到纯文字卡幕。

---

## 四、验收与测试覆盖

测试文件：`backend/tests/test_patch_v421_semantic_scene_activation.py`（413 行，9 个用例，全部离线、不联网）。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_get_storyboard_marks_rule_placeholder` | GET 返回 200；`payload["auto_strategy"] == "rule"`、`source == "auto"`；磁盘上的 `on_disk.auto_strategy == "rule"`、`on_disk.source == "auto"` |
| `test_auto_build_storyboard_stays_strategy_empty` | 直接调用 `auto_build_storyboard` 时 `board.auto_strategy == ""`（占位标记只由 web 层写，纯函数不臆造状态） |
| `test_resolve_or_build_upgrades_rule_placeholder_to_semantic` | `len(client.calls) == 1`；`board.auto_strategy == "semantic"`、3 幕；拍平后为 `p_001…p_008`；落盘后 `on_disk.auto_strategy == "semantic"`、3 幕 |
| `test_semantic_storyboard_is_not_recut` | 磁盘上已是 semantic 时 `client.calls == []`、`resolved.auto_strategy == "semantic"`、`path.read_bytes() == before`（文件字节不变） |
| `test_human_storyboard_is_never_upgraded` | `client.calls == []`、`resolved.source == "human"`、文件字节不变 |
| `test_semantic_build_disables_thinking_and_raises_token_budget` | 1 次调用；`call["kwargs"].get("enable_thinking") is False`；`(call["max_tokens"] or 0) >= 3500`；`auto_strategy == "semantic"` |
| `test_semantic_build_falls_back_when_primary_model_not_enabled` | `client.models == [primary, expected_next]`（确实降级到下一候选）；`auto_strategy == "semantic"`、3 幕 |
| `test_semantic_build_falls_back_to_rule_when_all_models_fail` | 全链失败时 `auto_strategy == ""`、`source == "auto"`（回退到规则切幕） |
| `test_reset_storyboard_marks_rule_and_strips_text_cards` | reset 返回 200；`stripped` 为真（reset 确实调用了 `strip_text_cards_from_storyboard`）；`payload["auto_strategy"] == "rule"`；拍平结果不含 `p_009` / `p_010`；落盘 `auto_strategy == "rule"`、`source == "auto"` |

这组用例覆盖了四件事：
状态写入正确（前三条 + reset）、不该动的绝不动（semantic / human）、
调用参数正确（思考开关 + token 预算）、降级链真实生效（第 7、8 条）。

完整验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v421_semantic_scene_activation.py
.venv/bin/python -m pytest -n auto -m "not slow"
cd .. && npx tsc --noEmit && npm run build
cd backend && /opt/homebrew/bin/ruff check src tests
```

---

## 五、兼容性与回滚

### 兼容性

- **`schemas.py` 只加字段**：`auto_strategy` 有默认值 `""`，旧 `storyboard.json`
  （没有该字段）反序列化不需要迁移，会拿到 `""`。
  反方向——**新文件被旧版本代码读取**——本补丁未做验证（旧代码里没有这个字段，
  读到它是否报错取决于当时的 Pydantic 配置）。因此回滚时需要注意：
  如果同一话已经写出过带 `auto_strategy` 的分镜，建议在回滚后删掉该话 `storyboard.json`
  重生成，或先把它标成 `source: "human"`。
- **行为变化**：前端预览过的分镜会在 Stage 4 被升级成语义切幕，幕数与幕边界会与预览时不同。
  这是本补丁的目的；预览页上显示的分镜不再等于最终分镜。
- **成本**：每次升级多一次模型调用（最多 3500 token，关思考）。`semantic` / `human` 不会重复触发。
- **失败可见性**：日志从 stdout 改到 stderr，若有脚本按 stdout 解析日志需要相应调整。

### 回滚

`git revert f0e843e`。

回滚后：

1. 前端预览再次「锁死」切幕结果，语义切幕在正常操作路径上不生效；
2. 切幕重新带思考、2000 token，长话次截断概率回升；
3. 主力模型不可用时切幕直接回退规则分镜，不再尝试降级；
4. reset 后前端分镜页会重新出现纯文字卡幕（v4.20 的清洗被漏掉的路径复活）。
