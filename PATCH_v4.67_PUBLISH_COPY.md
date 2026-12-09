# PATCH v4.67 —— 单话「AI 发布文案」生成与导出（跨题材通用）

> **一句话**：每一话出片后，AI 基于**本话真实剧本**生成概括性标题、带关注钩子的介绍文案与不少于 4 个发布标签，一键复制到各视频/图文平台发布。
>
> **三条硬约束**（贯穿全篇）：
> 1. **跨题材通用**——不写死任何单部作品、角色名或固定流派标签，兜底词池也只用形态词与通用情绪词。
> 2. **不破坏既有契约**——`tests/test_s4_scriptwriter.py` 对 `write_episode_script()` 的 LLM 调用次数（`call_count`）契约一字未动；自动生成挂在 `JobRunner._stage_script` 之后，而非 Stage 4 内部。
> 3. **测试零外网**——新增用例全部用内存假 LLM 替换 `BailianClient`，不发任何真实请求。

---

## 一、为什么做这个补丁

### 1.1 现状缺口

v4.59~v4.66 把「成片质量」这条主线推到了很后面（分镜对齐、旁白说人话、禁剧透），但**成片之后的最后一步仍然是纯手工**：标题、简介、标签要人工在每个平台现编一遍。手工的问题不是「慢」这么简单：

| 问题 | 具体表现 |
| :--- | :--- |
| **口径不统一** | 同一话在抖音叫「他终于看清了真相」，在小红书叫「细思极恐的第七天」——没有统一的「本话看点」锚点 |
| **标签随手起** | `#漫剧 #剧情 #磕到了` 这类泛词淹没在信息流里，没有「本话关键冲突」这种可检索的具体词 |
| **容易剧透** | 人工写简介时为了吸引人，会顺手把底牌写进标题——v4.65/v4.66 刚刚在 Stage 4 侧堵掉的坑，从发布口又漏了出来 |
| **无法复用** | 历史话次没有发布文案存盘，换平台重发时只能从头回忆 |

### 1.2 这个补丁补的是哪一段

不是「再做一个 AI 功能」，而是把**成片交付的最后一公里**补上：

```
Stage 4 剧本（已定稿，v4.65/v4.66 保证「说人话 + 不剧透」）
      ↓
publish_copy.json（本补丁新增）
      ↓
审核台面板 → 一键复制 → 抖音 / 快手 / B 站 / 小红书 / 视频号
```

### 1.3 为什么必须「基于本话剧本」而不是「基于整部作品」

平台简介和标签是**单话级**物料，不是作品级物料。生成时如果喂整本大纲，模型必然去写「这一话讲的是全书第几幕」这种抽象话，或者提前带出后话信息。因此本补丁在 `build_episode_script_context()` 里做了两件硬性收口：

- **只喂本话**：`04_script/script.json` 的 beats + `episode_digest`（含 `one_line_hook` / `summary`）。
- **不喂后续话次摘要**：跨话摘要一律不进 Prompt，防止剧透与「总结全剧」式的空话。

---

## 二、数据结构与落盘

### 2.1 `EpisodePublishCopy`（`backend/src/core/schemas.py`）

沿用仓库兼容风格：所有字段都有安全默认值，缺字段不炸。

| 字段 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `title` | `str` | `""` | 概括本话核心冲突 / 亮点的发布标题 |
| `summary` | `str` | `""` | 介绍文案（开头钩子 + 本话看点 + 结尾关注钩子） |
| `tags` | `list[str]` | `Field(default_factory=list)` | 发布标签，**严格不少于 4 个**，纯词条不含前导 `#` |
| `generated_at` | `str` | `""` | ISO 时间戳 |
| `model` | `str` | `""` | 使用的模型名 |
| `edited_by_user` | `bool` | `False` | 人工保存后置 `True`；重跑 S4 时不轻易覆盖人工稿 |

### 2.2 落盘位置

```
workspace/<series_id>/episodes/ep_XXX/publish_copy.json
```

与 `render_options.json` 同级（话次目录根下），用既有 `core/io_utils.write_json_atomic` 原子写盘。

### 2.3 坏档容错（红线）

`load_publish_copy()` 对以下情况**一律返回 `None`，绝不抛异常、绝不阻断话次列表与详情读取**：

| 情况 | 行为 |
| :--- | :--- |
| 文件不存在 | 返回 `None` |
| JSON 语法损坏 | 返回 `None` |
| 顶层不是对象（如 `[]`） | 返回 `None` |
| 字段类型错（如 `tags` 是字符串） | 返回 `None` |

---

## 三、Prompt：`backend/prompts/publish_copy.md`

### 3.1 输入变量

| 变量 | 来源 |
| :--- | :--- |
| `{{SERIES_TITLE}}` | 作品名（作品级） |
| `{{EPISODE_NO}}` | 话次号 |
| `{{SERIES_CONTEXT}}` | 作品风格 / 背景概要（**只取作品名 + 叙事风格**，不含剧情摘要） |
| `{{EPISODE_SCRIPT}}` | 本话已定稿剧本正文（beats + digest） |

### 3.2 写作规范（跨题材通用）

Prompt 里写死了六条硬约束，**全部跨题材成立**：

1. **100% 基于本话剧本原文提炼**：严禁剧透底牌、严禁提前透露后话结局、严禁编造剧本里没有的人物 / 事件 / 设定。
2. **不写具体作品名 / 角色真名**：用「他 / 她 / 主角」这类通用指代。
3. **说人话**：日常口语完整句；不要只有名词没有谓语的四字名词块，也不要半文言电报式引导开场。（与 v4.66 的「口语说人话」铁律同源，但**不复述 v4.66 的具体反例词**，避免两处措辞互相牵制。）
4. **不堆砌感叹号**：最多 1 个感叹号。
5. **不写平台无关的营销黑话**：「爆款预定」「全网最全」这类空话一律禁止。
6. **跨题材通用**：热血 / 悬疑 / 日常 / 情感 / 搞笑 / 科幻 / 历史……同一套结构，不因题材套用固定标签模板。

### 3.3 三个字段的规格

| 字段 | 规格 |
| :--- | :--- |
| `title` | 12~26 字，精准概括本话核心冲突 / 转折 / 看点，口语顺畅有吸引力，不堆感叹号，不带 `#` 标签 |
| `summary` | 60~140 字完整口语推荐语，**三段式**：① 开头钩子（抛最大危机 / 反差 / 悬念）② 本话看点（说人话交代关键推进）③ 关注钩子结尾（未解悬念或温和追更引导，不生硬推销） |
| `tags` | 5~7 个，每个 2~8 字、不含 `#` 和空格；兼顾「漫剧形态词 + 题材流派词 + 本话关键冲突或情绪词」 |

### 3.4 输出格式

严格 JSON：

```json
{"title": "...", "summary": "...", "tags": ["...", "..."]}
```

---

## 四、后端实现

### 4.1 `backend/src/core/publish_copy.py`（新增，业务模块）

| 函数 | 职责 |
| :--- | :--- |
| `publish_copy_path(episode_dir) -> Path` | 话次目录 → `publish_copy.json` 路径 |
| `load_publish_copy(episode_dir) -> EpisodePublishCopy \| None` | 读档 + 坏档容错 |
| `save_publish_copy(episode_dir, publish_copy) -> Path` | 原子写盘 |
| `normalize_publish_title(text) -> str` | 去首尾空白与成对引号 |
| `normalize_publish_summary(text) -> str` | 同上 |
| `normalize_tags(raw) -> list[str]` | 剥前导 `#`、去空白、大小写不敏感去重保序、>8 字截断、<2 字丢弃 |
| `ensure_minimum_tags(tags) -> list[str]` | 不足 4 个时用跨题材通用词池补齐（上限 8 个） |
| `normalize_publish_copy(payload, *, model="") -> EpisodePublishCopy` | **任何脏 payload 都不抛异常**，且返回的 `tags` 恒 `>= 4` |
| `load_publish_copy_prompt() -> str` | 读 `backend/prompts/publish_copy.md` |
| `render_publish_copy_prompt(template, mapping) -> str` | 变量替换 |
| `build_episode_script_context(episode_dir) -> str` | 组装本话剧本上下文；**无 `script.json` 或 beats 为空 → 抛 `PublishCopyError`** |
| `build_series_context(series_dir, *, series_title="") -> str` | 组装作品级上下文（只取作品名 + 叙事风格） |
| `async generate_publish_copy(client, *, model, series_title, episode_no, series_context, episode_script, ...) -> EpisodePublishCopy` | 调模型 → `parse_json_response` → `normalize_publish_copy` |
| `export_publish_copy_text(publish_copy) -> str` | 导出纯文本：`标题\n\n简介\n\n#标签1 #标签2\n` |

### 4.2 通用兜底词池（`FALLBACK_TAGS`）

```python
FALLBACK_TAGS = ("漫画解说", "二次元漫剧", "剧情向", "悬念反转", "高能名场面", "追更必看")
```

全是**形态词与通用情绪词**，不含任何作品名 / 角色名 / 具体流派。模型输出波动时按需补齐到 `MIN_TAG_COUNT = 4`，**保证落盘与返回值永远满足 `len(tags) >= 4`**。

### 4.3 Web API（`backend/src/web/routes/publish.py`）

| 方法 | 路径 | 行为 | 错误 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/episodes/{episode_id}/publish-copy` | 读当前发布文案 | 话次不存在 → 404 |
| `POST` | `/api/episodes/{episode_id}/publish-copy/generate` | 随时触发生成 / 重新生成（覆盖写盘，重置 `edited_by_user=False`） | 无 Stage 4 剧本 → **400**；无可用模型 → **503**；模型不可用 → **503**；模型输出非法 → **502** |
| `PUT` | `/api/episodes/{episode_id}/publish-copy` | 保存人工编辑（去重清洗后标签 <4 → **400**） | 成功则写盘并置 `edited_by_user=True` |

模型选择：优先 `config.models.script`，留空回退 `config.models.story_model`；**禁止硬编码 API Key**，统一走既有 `BailianClient(config=config)`。

### 4.4 导出：`GET /api/episodes/{episode_id}/export?format=publish`

在既有 export 端点新增 `publish` 分支，输出可直接粘贴的纯文本（`Content-Disposition: attachment`）。**没有 `publish_copy` 时返回 404** 并给出清晰提示「尚未生成发布文案」。其余 `format` 分支行为不变。

### 4.5 话次详情带出

`backend/src/web/workspace_views.py` 的 `episode_item()` 增加 `publish_copy` 字段（未生成过时为 `null`），前端打开话次即自动回显，无需额外请求。

---

## 五、自动化衔接：`JobRunner._stage_script`

### 5.1 挂在哪

在 `_stage_script` 的 `_run()` 内，**`auto_calibrate` 之后**追加一段独立的 `try/except`：

```python
try:
    await _auto_generate_publish_copy(
        config=self.config, series_dir=series_dir, episode=episode,
        llm_client=llm_client, series_title=series_title,
    )
except Exception as exc:
    print(f"[job_runner] 告警：AI 发布文案未能自动生成（{type(exc).__name__}: {exc}）")
```

**不碰 `s4_scriptwriter.write_episode_script()` 本身** → `tests/test_s4_scriptwriter.py` 的 `call_count` 契约零改动。

### 5.2 三条保护

| 保护 | 行为 |
| :--- | :--- |
| **人工稿不覆盖** | 已有 `publish_copy.json` 且 `edited_by_user=True` → 直接返回，连 LLM 都不调用 |
| **失败不阻断** | 整个自动生成包在 `try/except` 里，失败只打告警日志，Stage 4 照常成功 |
| **离线/mock 友好** | 没有可用模型名、没有剧本、mock LLM 返回非 `publish_copy` 结构 → 静默跳过并记日志，不影响既有无网络用例 |

### 5.3 为什么用**模块级函数**而不是 `self` 方法

既有 `tests/test_patch_v31_hygiene.py::test_job_runner_stage_script_forwards_story_model` 用一个只实现了 `config / gate / _log` 的 `_FakeRunner` 调用 `JobRunner._stage_script`。若把自动生成写成 `self._auto_generate_publish_copy(...)`，该假 runner 会因缺少方法而 `AttributeError`。因此实现为**模块级函数** `_auto_generate_publish_copy(...)`，并用 `getattr(config, "models", None)` 逐层兜底——`_FakeRunner.config` 没有 `models` 属性 → 模型名为空 → 直接返回，**既不碰 `llm_client`，也不影响既有契约**。

---

## 六、前端工作台

### 6.1 类型与数据流

| 层 | 改动 |
| :--- | :--- |
| `src/types/studio.ts` | 新增 `EpisodePublishCopy` 接口；话次详情类型增加 `publish_copy: EpisodePublishCopy \| null` |
| `src/api/adapters.ts` | Raw → Frontend 归一：后端缺 `publish_copy` 字段时安全降级为 `null`，不抛异常 |
| `src/api/studioApi.ts` | 新增读取 / 生成 / 保存三个 API 函数（错误处理跟随既有风格） |
| `src/components/studio/PublishCopyPanel.tsx` | 新增面板组件（新建文件） |
| `src/components/studio/PreviewTab.tsx` | 在「成片交付与导出」下方挂载面板 |

### 6.2 面板交互清单

| 状态 | 表现 |
| :--- | :--- |
| **无文案** | 引导文案 + 主按钮「AI 生成发布文案」；若本话连 Stage 4 剧本都没有 → 按钮禁用并提示「请先生成剧本」 |
| **有文案** | 可编辑的「发布标题」输入框、「介绍文案（含钩子）」多行文本框（**实时字数统计**）、「发布标签（至少 4 个）」标签胶囊区（支持新增 / 删除） |
| **标签胶囊区** | 低于 4 个时给出提示并**阻止保存**；保存时与后端一致地去重、剥 `#`、去空白 |
| **快捷按钮** | 「AI 重新生成」「保存修改」「复制标题」「复制简介」「复制 #标签」「复制全套发布文案」 |
| **复制格式** | `#标签` → `#tag1 #tag2`；`复制全套` → `标题\n\n简介\n\n#tag1 #tag2`（与后端 `export?format=publish` 一致） |
| **复制反馈** | 复制成功后显示「已复制」；`navigator.clipboard` 失败时降级提示 |
| **状态同步** | 保存成功后刷新 episode 状态，切换 Tab 再切回来保持最新 |

---

## 七、测试

新增 `backend/tests/test_patch_v467_publish_copy.py`（**全部离线 mock，零真实外网请求**），覆盖五组：

1. **Prompt 契约**（2 条）：变量齐全、标题 / 钩子简介 / `>=4` 标签 / 防剧透 / 口语化 / 跨题材通用等关键词齐全；模板**不含书名号包裹的作品名**、不含电报式压缩词；兜底词池长度合法且无 `#`、无空格。
2. **归一化与兜底**（6 条）：标签剥 `#` / 去空白 / 大小写不敏感去重保序 / 超长截断 / 单字丢弃；脏形状（`None` / 数字 / 字符串 / 含 `None` 的数组）不抛异常；标签不足 4 个时补齐到 4；`normalize_publish_copy` 对任何脏 payload 都返回 `tags >= 4`；模型只给 1 个标签时生成结果仍 `>= 4`；缺 client / 缺模型名 / 模型输出非 JSON → 明确 `PublishCopyError`。
3. **原子落盘与坏档容错**（3 条）：落盘 → 读回一致、路径正确；坏 JSON / `[]` / 字段类型错 → 一律 `None`；话次详情正确带出 `publish_copy`（缺档时为 `null`）。
4. **Web API**（5 条）：无剧本 → 400；生成成功落盘 + 读取回显；PUT 标签不足 4 个 → 400、成功则置 `edited_by_user=True`；模型输出非法 → 502；`export?format=publish` 缺档 404 / 有档输出正确。
5. **JobRunner 保护**（3 条）：自动生成失败**不阻断 S4**（`run_stage4` 仍被调用且无落盘）；自动生成成功则落盘且 `tags >= 4`；`edited_by_user=True` 时**不再调用 LLM**（`llm.calls == 0`）且人工稿原样保留。

---

## 八、验收

```bash
# 后端 lint
cd backend && /opt/homebrew/bin/ruff check src tests

# 后端全量快档
cd backend && .venv/bin/python -m pytest -n auto -m "not slow"

# 前端类型检查与构建
npx tsc --noEmit && npm run build
```

实际执行结果（2026-12-09，Apple M3 / 8 核）：

| 命令 | 结果 |
| :--- | :--- |
| `cd backend && /opt/homebrew/bin/ruff check src tests` | `All checks passed!`（exit 0） |
| `cd backend && .venv/bin/python -m pytest tests/test_patch_v467_publish_copy.py` | `21 passed`（exit 0） |
| `cd backend && .venv/bin/python -m pytest --collect-only` | `2059 tests collected`（原 2038 + 新增 21） |
| `cd backend && .venv/bin/python -m pytest -n auto -m "not slow"` | `2017 passed in 15.65s`（exit 0） |
| `cd backend && .venv/bin/python -m pytest -n auto --dist loadfile` | `2059 passed in 30.29s`（exit 0，含 42 条 `slow`） |
| `npx tsc --noEmit` | 无输出，exit 0 |
| `npm run build` | `✓ built in 165ms`，exit 0（chunk>500kB 告警为改动前既有） |

> 备注 1：`backend/pyproject.toml` 的 `addopts = "-q"` 会让再叠加的 `-q` 变成 `-qq`，从而**不打印汇总行**；
> 判定成败请以退出码为准，不要只看终端输出。
>
> 备注 2：交付前复验时 `ruff` 曾报 `F841`（测试文件里一个赋值后未使用的局部变量 `episode_id`），
> 已删除该变量并复跑：`All checks passed!`、目标测试 `21 passed`、全量 `2059 passed`，三项均 exit 0。

---

## 九、兼容性与回滚

| 维度 | 结论 |
| :--- | :--- |
| **既有 API** | 零破坏。`GET /api/series/{series_id}` 的 `episodes[]` 只**新增** `publish_copy` 字段，缺省为 `null`；既有字段语义不变 |
| **既有测试** | `tests/test_s4_scriptwriter.py` 的 `call_count` 契约零改动；`test_patch_v447` / `test_patch_v31_hygiene` 等既有用例零回归 |
| **落盘兼容性** | `publish_copy.json` 是话次目录下的**新增可选文件**，老话次没有它也能正常读写列表与详情 |
| **回滚边界** | 删除 `backend/src/core/publish_copy.py`、`backend/src/web/routes/publish.py`、新增的 Prompt 与测试，并从 `web/server.py` / `workspace_views.py` / `job_runner.py` / `routes/jobs_export.py` 移除对应挂载即可；前端删除 `PublishCopyPanel.tsx` 与 `PreviewTab.tsx` 的挂载点 |
| **配置项** | 本补丁**不新增任何配置项**，模型沿用既有 `config.models.script` / `config.models.story_model` |
