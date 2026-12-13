# PATCH v4.76 —— 镜头编排「逐格检视器」+ 气泡原文留存

> 状态：已实现（代码 + 用例 + 手工验收）
> 主题词：逐格核对 / 大图检视 / 原文 original_text / 核对进度 / 胶片条

## 一、为什么做这个补丁

用户的原话：

> 「镜头编排」页面需要优化，以提高工作效率，例如，点击某一个分镜头后，可以在弹出的页面里查看该镜头的图片、解释文字、角色和对白（对白需要显示原文）等，在这个弹出页面也可以快速切换到上个镜头、下个镜头等。
> 核心原因是，漫画有可能不是中文的，所以我需要每一个镜头每一个镜头的仔细看、仔细核对。

也就是说，这条流水线的真实使用方式不是「浏览分镜」，而是**逐格校对译文**。旧的镜头编排页做不了这件事，卡在三点：

1. **看不清**：卡片是固定 `h-56 + object-cover`，条漫的超长格子上下被裁掉；一屏几十个小图，画面细节根本没法核对。
2. **对不上**：一格之内要同时看「画面 / 画面描述 / 谁在说话 / 每句原文与译文」，旧卡片只有两行 `line-clamp-2` 摘要 + 对白 chip 横排，信息是散的。
3. **没有原文**：这是硬伤。`backend/prompts/vision_extract.md` 的【硬约束零】（v4.13 / v4.69）要求外语原话**直接意译为中文**、且 `scene_summary` / `dialogues[].text` / `speaker_guess` / `sfx_list` 四个字段「零外文残留」；`DialogueBubble` 里也没有任何字段能放原文。实测 `workspace/nv_812381/episodes/ep_002`（162 格韩漫）的 `vision.json`：摘要会写「纯白背景上显示三行**韩文**警示语」，而原句一个字都没留下——模型知道那是韩文，但没保存。
4. **接不上**：一话 150~300 格，逐格核对要跨好几天，旧页面无法标记「这格我核过了」。

所以本补丁 = 一个专门的检视器（看 + 标记）+ 原文采集（S3 契约）+ 进度落盘。

## 二、新增的数据契约

### 2.1 `DialogueBubble.original_text`（S3 —— 唯一允许外文的字段）

```python
class DialogueBubble(BaseModel):
    speaker_guess: str
    text: str            # 意译后的简体中文（下游字幕 / 配音只读它）
    emotion: Literal[...] = "calm"
    original_text: str = ""   # Patch v4.76：气泡原文逐字照录
```

规则（写进两份 vision Prompt 的硬约束零 e 项）：

* **逐字照录**：保持原语种原字符，**不翻译、不音译、不繁简转换、不加引号**；
* 中文原版（含繁体、港台用字）照录原字形，不先转简体；
* 必须来自气泡本身，不许回填译文、不许写「（无原文）」，看不清的部分不许猜；
* `original_text` 是**全链路唯一允许残留外文**的字段，**只给人工校对看**。

**下游一律不读它**：`s4_scriptwriter._format_vision_context` 只拼 `item.text`；
`s3b_scenes` / `s4_parts/*` 读的也是 `text` / `speaker_guess`。字幕与读音双文本分离
（`narration_text` / `tts_text`）不变。

**「零外文残留」告警的白名单**：`s3_vision.panel_untranslated_hangul_fields` 只检查
`scene_summary` / `dialogues[].text` / `speaker_guess` / `sfx_list` 四个字段。
`original_text` **故意不在检查范围内**——它本来就该是外文，算成漏译会让每一格都误报，
反而淹没真正的翻译遗漏。

### 2.2 `GET /api/episodes/{id}/storyboard` 的 `panels_index` 补齐

| 字段 | 说明 |
| :--- | :--- |
| `width` / `height` | 原图像素尺寸（前端按真实长宽比渲染，不再裁切）；缺图时为 `null` |
| `is_tall_panel` | 条漫超长格标记 |
| `has_vision` / `is_transition_blank` / `is_pure_text_card` | 视图标记 |
| `non_story_type` | `none / transition_blank / copyright_notice / promo_banner / sfx_only`，弹窗据此解释「这格为什么被跳过」 |
| `sfx_list` | 已本地化的拟声词 |
| `timeline_type` | `present / flashback / dream / unknown` |
| `source_slice_range` | 原始切图纵向区间 |
| `reviewed` | 人工是否已逐格核对（Patch v4.76 新增） |
| `image_url` | 仍是 `/api/episodes/{id}/panels/{file}`（`/workspace` 静态目录**不认 `?w=`**，不能换），但追加 `?v=<原图 mtime>`，裁剪/拆分/还原后浏览器与 `.thumbs` 缓存都会失效 |

同时**顺手去掉一次重复解析**：旧 `_storyboard_payload` 先调 `view.panels()` 再调
`view._vision_panels()`，`03_vision/vision.json` 被 JSON 解析两遍。现在两者合并为
`WorkspaceView._panels_bundle()`（一次扫描同时返回「面板摘要列表」与「Stage 3 面板对象」），
`panels()` 的签名与行为不变。

### 2.3 `PATCH /api/episodes/{id}/panels/{panel_id}/review`

请求 `{"reviewed": true}`，返回 `{"panel_id", "reviewed", "reviewed_count"}`。

进度落 **话次根目录** 的 `panel_review_marks.json`（`core/review_marks.py`）：

```json
{"version": 1, "panel_count": 1,
 "panels": {"p_027": {"reviewed": true, "at": "2026-12-13T12:34:56+00:00"}}}
```

为什么不放 `03_vision/`：核对进度是**人的工作痕迹**，横跨 Stage 2/3，不属于任何阶段产物；
重跑 Stage 3 会覆写 `03_vision/`，不该顺带清空人几天的工作。全部撤销后直接删除文件，
不留空壳；文件损坏按「全部未核对」降级（进度丢了可以重看，抛错会让人打不开页面）。

### 2.4 `PATCH .../panels/{panel_id}`（既有端点）行为完善

人工改画面描述/说话人时，`original_text` **原样带回且不做繁简转换**——否则改一次译文就把
校对用的原文抹掉了。老前端不带该字段时落空串。

## 三、前端实现

### 3.1 新组件 `src/components/PanelInspectorModal.tsx`

* **左图右文**：左侧原图 `object-contain`（不裁切）+ 原图解码前先用 `?w=800` 缩略图占位；
  右侧独立滚动，长对话时图片不跟着滚走。
* **缩放**：滚轮（原生非 passive 监听）/ `+` `-` `0` / 双击 1↔2 倍 / 拖拽平移 / 比例夹在 1~5。
* **键盘**：`←/→` 上一格/下一格，`↑/↓` 上一幕/下一幕（跳到相邻幕首格），`空格` 标记已核对并前进，
  `n` 跳下一格待核对，`Esc` 关闭，`+`/`-`/`0` 缩放。焦点在 `INPUT/TEXTAREA/contentEditable`
  里时一律让给光标（照抄 `PanelZoomModal.tsx` 的处理，那边已经踩过误触翻页的坑）。
* **角色**：`dialogues[].speaker_guess` 去重后匹配作品角色档案（主名 → 别名 → 包含匹配），
  命中显示「性别 · 外貌锚点」（如「李泰琳　女 · 黑色长直发配齐刘海，浅蓝色瞳孔」），
  未命中标「未收录到角色档案」。认错人是识图最大的一类错误，这条让人一眼判出。
* **对白**：逐句「译文在上、原文在下（靛蓝色左边线）」，未采集原文时显示
  「原文未采集（重跑 Stage 3 后才有）」并统计「N/M 句未采集原文」；每条对白带
  「钉入本幕」按钮（复用编排页的 `locked_quotes`）。
* **胶片条**：底部显示**本幕**全部分镜（`?w=140` 缩略图 + 已核对打勾），点击直达。
* **其它**：顶部显示「第 k 幕 · 本幕第 i/n 格 · 全话第 x/总数 格」与时空/超长格/非剧情页/纯字卡角标；
  一键复制本格文本（`navigator.clipboard`，非安全上下文回退 `execCommand`）；
  打开时预加载 ±2 格原图，连翻几乎无白屏。

### 3.2 `StoryboardEditor.tsx` 接入

* **入口**：缩略图本身变成按钮（`cursor-zoom-in`，hover 显示「检视」），点图即开；
  页面顶部另有「逐格核对」按钮，**从第一个未核对的分镜开始**。
* **缩略图不再裁切**：`thumbHeight()` 按原图真实宽高比算高度并夹在 96~360px。
* **核对进度**：卡片顶部居中「✓ 已核对」角标（左上序号、右上移除、左下识图存疑都不冲突）；
  幕头「已核 x/y」按钮，点一下直接进本幕第一格未核对的。
* **筛选**：`全部 / 只看未核对 / 只看识图存疑 / 只看有对白`。实现上先带真实 `localIdx`
  展开再过滤，所以「移除 / 上移 / 拆新幕」拿到的仍是幕内真实下标，不会删错格。
* **翻页主轴**：整话自然序（幕序 → 幕内顺序，重复引用只保留首次出现，未归幕的格子追加在末尾）。
  筛选**只影响卡片显示，不影响弹窗翻页顺序**——用户要的就是「上一个/下一个镜头」。

## 四、测试

新增 `backend/tests/test_patch_v476_panel_inspector.py`（20 条）：

* 原文契约：默认 `""`、`normalize_panel_payload` 逐字保留（繁体/韩文不被转写）、
  `source_text` 别名、`_panel_info_from_payload` 往返、切片合并保留；
* 告警白名单：`original_text` 里的韩文不报漏译，`text` 里的韩文照样报；
* Prompt：两份文件都含 `original_text` / 「唯一允许」/「逐字照录」，且既有的
  「零外文残留」「简体中文」与 `轉寫` 反向断言都不破；
* payload：新字段齐全、`?v=` 形态正确、`_vision_panels` **只调用一次**；
* 进度：往返、撤销删文件、损坏降级、忽略 `reviewed=false`、必须落在话次根目录；
* 端点：review 200 + 回读 `panels_index.reviewed`、未知话次 404；
* 纠偏不丢原文：`PATCH panels` 保留 `original_text`，老前端不带时落空串。

既有用例改动 **2 处**（都是契约锁，属预期）：

* `tests/test_schemas.py`：`DialogueBubble` 字段锁追加末尾的 `original_text`
  （前三个字段名字与顺序不变）；
* `tests/test_patch_v40_patch20_storyboard_api.py`：`image_url` 断言改为「路径相等 + 可选 `?v=<数字>`」。

手工验收（`nv_812381/ep_002`，162 格韩漫，真实浏览器）：

* 点卡片打开检视器 → 大图完整、韩文气泡可读；右侧显示画面描述、角色（李泰琳 + 性别外貌）、
  两句对白与「2/2 句未采集原文」、识图存疑告警；胶片条 12 格。
* `←/→` 连翻；`空格` 标记 p_017 并自动前进；`Esc` 关闭。
* 幕头变「已核 2/12」，p_016 卡片出现「✓ 已核对」。
* 切「只看未核对」后 p_016/p_017 从卡片流消失，其余仍在。
* 落盘核对：`panel_review_marks.json` 内容与回读 `panels_index.reviewed` 一致。

跑法：

```bash
cd backend && .venv/bin/python -m pytest tests/test_patch_v476_panel_inspector.py
cd backend && .venv/bin/python -m pytest -n auto -m "not slow"      # 2282 passed
cd backend && .venv/bin/python -m pytest -n auto --dist loadfile    # 2325 passed
cd backend && /opt/homebrew/bin/ruff check src tests
npx tsc --noEmit && npm run build
```

### 真实模型验证（不是只跑单测）

Prompt 改了以后必须确认模型真的照做，所以对 `nv_812381/ep_002/02_panels/p_016.png`
（画面自带韩语气泡 `왜 경찰한테 말 안 한 거야?`）**真实调用了一次** `analyze_panel`
（`qwen3.7-plus`，1 次视觉调用）：

```
{"speaker": "黑长发校服少女", "text": "为什么没跟警察说？", "original_text": "왜 경찰한테 말 안 한 거야?"}
{"speaker": "白衬衫黑发少年", "text": "什么……？",          "original_text": "뭘...?"}
panel_untranslated_hangul_fields -> []      # 原文里的韩文没有被误报成漏译
```

即：`text` 仍是中文意译、`original_text` 逐字照录韩文、漏译告警零误报，三点同时成立。


## 五、兼容性、限制与回滚

### 兼容

* `DialogueBubble` 新字段追加在末尾且默认 `""`：旧 `vision.json`、旧 API 调用、旧测试全部照常。
* `panels_index` 只加字段；`_storyboard_payload` 的 `image_url` 加了 `?v=`，路径不变。
* `web/server.py` 门面：新增 `PanelReviewRequest as PanelReviewRequest` 重导出，
  旧 `from web.server import ...` 用法不变；`WorkspaceView.panels()` 签名未变。
* 两份 vision Prompt 的既有铁律一字未删（只加了 e 项与字段说明）。

### 限制（必须知道）

* **老话次没有原文**：本轮按用户决定「老话无需处理」，所以已有 `vision.json` 的格
  `original_text` 都是空串，界面显示「原文未采集（重跑 Stage 3 后才有）」。
  想要原文只能重跑该话 S3（会连带作废 S4 及下游）。
  *缓解*：检视器左图是**完整原图**，外语气泡本身可读，仍能人工核对。
* **`original_text` 依赖模型自觉**：Prompt 已强制要求「必须同时给、缺视为漏抽」，并已用
  `p_016` 真实调用验证过一次（见第四节）。但它是软约束，长话次里仍可能个别格漏抽；
  界面对此显示「N/M 句未采集原文」而不是假装有。若后续实测漏抽明显，可再加一个
  「`text` 非空但 `original_text` 为空」的告警——但中文原版漫画会大面积命中，暂不做。
* **不做气泡级定位**：`focus_region` 是整格焦点区不是气泡框，图上框出「这句对白在哪」
  需要 S3 额外输出 `bubble_bbox`，属新的契约变更，未在本补丁范围。

### 回滚

全部是「新增文件 + 新增可选字段」：

1. 删 `src/components/PanelInspectorModal.tsx`；
2. 还原 `StoryboardEditor.tsx` / `EpisodeStudioView.tsx` / `types/studio.ts` / `api/studioApi.ts`；
3. 删 `backend/src/core/review_marks.py` 与 review 端点；
4. `DialogueBubble.original_text` 可保留（默认空串，无副作用）。

`vision.json` / `storyboard.json` / `catalog.json` 的结构全程没有破坏性改动，
**不存在数据迁移回滚问题**；`panel_review_marks.json` 只是可丢弃的进度文件。
