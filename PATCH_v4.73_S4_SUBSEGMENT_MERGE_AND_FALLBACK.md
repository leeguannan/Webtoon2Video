# PATCH v4.73 — S4 必保台词「跨子段互删」修复 + 确定性兜底补齐

> 状态：已实现并通过全量验证。**本次不含 git commit / push**（按用户要求，
> 等待人工看成片后再决定是否入库）。
>
> 涉及文件：
> - `backend/src/stages/s4_parts/s4_storyboard_scope.py`
> - `backend/src/stages/s4_scriptwriter.py`
> - `backend/tests/test_patch_v473_locked_quotes_no_drop.py`（新增）
> - `PATCH_v4.73_S4_SUBSEGMENT_MERGE_AND_FALLBACK.md`（本文件，新增）

---

## 一、现象

ep_018 实测：台本里 **85 句必保台词**，Stage 4 跑满 3 轮补写后成片里
**只剩 2 句**——其余 83 句在成片中「凭空蒸发」。用户侧表现为：画面在，
人物张嘴说话，但那句关键台词一个字都没念。

## 二、根因（三条，叠加放大）

### 根因 1：`_merge_scene_beats` 跨子段互删

v4.72 为了实现「多轮补写只补缺词、不整幕重讲」，新增了增量合并函数
`_merge_scene_beats`。它的**作用域**判定写成了：

```python
same_panels = bool(scene_panels) and bool(ids & scene_panels)
same_scene  = bool(scene_id) and beat.get("scene_id") == scene_id
return same_panels or same_scene      # ← 问题在这
```

`split_scene_for_4b` 把长幕切成多个子段时，子段是用
`scene.model_copy(update={"panel_ids": ..., "locked_quotes": ...})` 生成的，
**`scene_id` 不变、`locked_quotes` 各自只留本段的台词**。于是：

- 合并第 2 个子段的补写时，`same_scene` 把**第 1 个子段**的旧句也拖进作用域；
- 去留判断用的却是**第 2 个子段的** `locked_quotes`；
- 第 1 子段的旧句念的是第 1 子段的台词 → 在第 2 子段的台词表里查不到 →
  被当成「残句」整段删除。

结果就是：**第 1 轮补好的句子，在第 2 轮被抹掉**。多轮补写永远补不齐。

### 根因 2：旧句「已念到必保台词」的判定口径与覆盖校验不一致

覆盖校验走 `_quote_spoken`：短句（≤ 8 字）整句包含，长句允许
「头 8 字 + 尾 6 字」双锚点命中。而合并时的去留判断只用严格包含
（`core in narration_core`）。于是**明明已通过覆盖校验的旧句**会被误判成
残句删掉——即使作用域判定修对了，这一条仍会持续漏词。

### 根因 3：补不出来只报不补

多轮补写跑满后，旧实现只把剩余漏词写进 stderr 就收工：

```
[s4_scriptwriter] 第 3 幕（走廊）经 3 轮补写仍有 1 条必保台词未念到：……
```

然后就结束了。成片里那几句就此消失——**日志说得很清楚，但成片还是缺词**。

### 附带问题：繁简口径不一致 + 长句归属不到单格

- 台本里用户手录的台词可能是繁体，模型产出恒为简体；两侧不统一就永远
  比不中，表现为「大量台词判定为漏念」。
- 长台词被用户微调一两个字后，整句包含失效，`locate_quote_panels` 归属
  不到具体分镜 → 全部落进最后一个子段，台词与画面对不上。

---

## 三、修复

### 修复 1：合并作用域严格限定到分镜窗口

```python
def _merge_scene_beats(
    beats, scene, new_beats, ordered_panel_ids, *, full_scene=None
): ...
    def _is_scope_beat(beat) -> bool:
        ids = set(coerce_str_list(beat.get("target_panel_ids") or []))
        if scope_panels:
            # 只认分镜窗口，绝不按 scene_id 跨子段捞人
            return bool(ids & scope_panels)
        return bool(scene_id) and beat.get("scene_id") == scene_id
```

- `scope_panels` 非空 → **只看分镜窗口**；同幕其它子段、其它分镜的解说
  一根汗毛都碰不到。
- `scope_panels` 为空（退化场景）→ 才回退 `scene_id` 判定。

### 修复 2：保留判断吃整幕台词 + 与覆盖校验同口径

- 新增关键字参数 `full_scene`：传入**整幕**对象（`locked_quotes` 是整幕
  全部必保台词），子段场景只负责界定分镜窗口。
- 保留判断改用 `_quote_spoken(core, spoken)`，与覆盖校验**逐字同口径**：
  念到任意一条必保台词的旧句一律保留。
- 去重只在**新句逐字包含该台词核心**时才丢弃旧句（避免同一句讲两遍）；
  新句只靠锚点撞车时旧句仍保留。

### 修复 3：按批 + 窗口级合并（调用侧）

补写循环里原先把各批结果攒成 `collected` 一次性合并，现在**按批合并**：

```python
batch_scope = plan_scene.model_copy(update={"panel_ids": list(batch_window)})
merged_beats = _merge_scene_beats(
    merged_beats, batch_scope, new_beats, ordered_panel_ids, full_scene=scene
)
```

`full_scene=scene` 是整幕对象，保证保留判断拿得到整幕台词。

### 修复 4：确定性兜底补齐（新增 `inject_missing_locked_quotes`）

模型多轮补写跑满仍漏词时，**不再只报错**，而是按分镜原文把漏掉的台词
逐句补回成独立 beat：

- **归属面板**：`locate_quote_panels` 找到出现这句对白的分镜；找不到时回退
  到该幕有效分镜的中间格（宁可位置不够精准，也不能让台词凭空消失）。
- **说话人与情绪**：取该格 `dialogues` 里重合度最高的那个气泡；气泡情绪
  经 `_BUBBLE_EMOTION_MAP` 收敛到 MiniMax 稳定声场取值（`tense → fearful`、
  `shocked → surprised` 等），匹配不到时用 `未知角色` / `calm`。
- **插入位置**：按分镜顺序精准插入（插到「幕内位置 ≤ 归属格」的最后一条
  之后），保证全话分镜时间顺序严格单调不倒流。
- **补入后重跑收口链**：`_canonicalize_beat_panel_ids` → `split_mixed_quote_beats`
  → `deduplicate_adjacent_beats` → 对白状态机 / 说话人继承 → 剧透清洗 →
  电报引导收敛 → 重排重编号 → `validate_beat_alignment` → 复检覆盖校验。

新增日志（保留 v4.72 的既有日志关键词，既有测试不断言）：

```
[s4_scriptwriter] 第 1 幕（门厅）经 3 轮补写仍有 1 条必保台词未念到（将执行确定性兜底补入）：……
[s4_scriptwriter] 确定性兜底补入 3 条必保台词（按分镜原文与真实归属面板插入）：第 1 幕「……」→ p_001；……
[s4_scriptwriter] 兜底补入后镜头组覆盖校验通过。
```

### 修复 5：繁简统一 + 长句锚点定位

- `_quote_core` / `_scene_spoken_text` / `locate_quote_panels` 三处比对口径
  统一为「先转简体、再去标点」（`_simplified_quote_core`，带 `lru_cache`）；
  纯简体文本原样返回，零回归。
- `locate_quote_panels` 对核心文本 ≥ 8 字的台词，额外支持「前 8 字锚点」
  命中，用户微调一两个字也能归属到具体分镜。

---

## 四、影响面

- **不改动** 9:16 竖屏链路、7 阶段契约、HTTP 端点与前端。
- **不改动** `_splice_scene_beats`（整幕重讲）与 `split_scene_for_4b` 的切分规则。
- `_merge_scene_beats` 新增的是**带默认值的关键字参数** `full_scene=None`，
  旧调用方（`from web.server import ...` / `monkeypatch` 门面路径）行为不变。
- 既有日志关键词 `仍有 {N} 条必保台词未念到` 原样保留
  （`tests/test_patch_v472_locked_quotes_budget_and_repair.py` 依赖它）。

---

## 五、验收

```bash
cd backend

# 1) 本补丁新增用例
.venv/bin/python -m pytest tests/test_patch_v473_locked_quotes_no_drop.py -v

# 2) 相邻补丁回归（v4.72 依赖日志关键词与旧接口）
.venv/bin/python -m pytest tests/test_patch_v472_locked_quotes_budget_and_repair.py \
  tests/test_patch_v473_story_word_budget_quotes.py -v

# 3) S4 全链路回归
.venv/bin/python -m pytest tests/test_s4_scriptwriter.py \
  tests/test_patch_v40_patch19_storyboard.py \
  tests/test_patch_v40_patch20_storyboard_api.py \
  tests/test_patch_v429_storyboard_s4_alignment.py \
  tests/test_patch_v432_storyboard_scope_enforcement.py \
  tests/test_patch_v436_storyboard_prep_and_context_split.py \
  tests/test_patch_v439_script_order_consistency.py -v

# 4) 全量并发兜底（交付前必跑）
.venv/bin/python -m pytest -n auto --dist loadfile

# 5) lint
/opt/homebrew/bin/ruff check src tests

# 6) 前端
npx tsc --noEmit && npm run build
```

## 六、人工回归提示

机测只能证明「覆盖率与顺位」达标，**成片观感仍需人工确认**：

1. 兜底补入的台词在画面上是否配到了正确的分镜（尤其是归属不到单格、
   回退到本幕中间格的那些）；
2. 兜底句是「念台词」而不是「转述台词」，语音语调是否自然；
3. 字幕是否与台词逐字一致（`narration_text` 与 `tts_text` 双文本分离）。
