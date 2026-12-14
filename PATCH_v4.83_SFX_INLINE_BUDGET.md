# PATCH v4.83 —— 内联音效额度独立：作者写的 `[sfx:key]` 不再被静默丢弃

## 一、现象

> 「b108 处，我明明增加了音效，但是视频的产物中没有？我在 tts 中的填充是：
> `[sfx:whoosh]下一瞬，泰琳看到的，是李秀贞生前的记忆。` 还有很多处都是这样的。」

真实数据（`nv_812381/ep_002`）：

| 环节 | 实测 |
| :--- | :--- |
| 脚本里的送音文本 | `b108.tts_text = "[sfx:whoosh]下一瞬，泰琳看到的，是李秀贞生前的记忆。"` ✓ |
| Stage 5 合成 | 正常，人声里没有把标签念出来 ✓ |
| 音频清单 `audio_manifest.json` | `b108` 有 `inline_sfx = [("whoosh", 0)]` ✓ |
| **Stage 6 时间轴** | **`sfx_events` 只有 8 条，b108 不在里面** ✗ |
| Stage 7 混音 | 忠实按时间轴混，素材都在 ✓ |

一句话：**问题不在音效本身，也不在合成，而在 Stage 6 排时间轴时把绝大多数音效砍掉了。**

## 二、根因：两类音效共享一个额度，且丢弃不留痕

`stages/s6_timeline.py::select_sfx_events` 里：

```python
limit = max(0, int(max_events))          # = SFX_MAX_EVENTS = 8
...
for start, key in sorted(inline_candidates, ...):
    if len(kept_inline) >= limit:        # ← 内联被 8 条总额度卡住
        break
...
for start, key in sorted(beat_candidates, ...):
    if len(kept_inline) + len(kept_beat) >= limit:   # ← 两类共享额度
        break
```

两个概念被当成一件事：

| | `inline`（送音文本里的 `[sfx:key]`） | `beat`（`sfx_cue` / 关键词兜底） |
| :--- | :--- | :--- |
| 谁决定的 | **作者**在送音文本里显式写 | 模型按画面描述自动挑 |
| 语义 | 「这一句我要这个音效」 | 点睛：全话 4~8 处 |
| 期望 | **写进去** | 少而精 |

`SFX_MAX_EVENTS = 8` 是 v3.1 Patch 11 给**自动挑选**那一类定的上限；v4.40 之后内联音效
的性质已经变了（作者显式编排），但两者仍然共享额度 → **作者在第 9 句之后写的任何内联
音效都会被静默丢弃**。

实测这一话：manifest 里 **28 条**带内联音效的条目，时间轴里只剩 **8 条**
（保留的是时间最早的 8 条），b108（3 分 52 秒）排在第 14 位 → 被砍。
而**丢弃时没有任何日志、没有任何记录**——这就是「加了音效但成片没有」查无实据的原因。

## 三、修法

1. **额度彻底分开**（`SFX_INLINE_MAX_EVENTS = 64`）：
   * 内联用自己的额度，只受自身「1200ms 不重叠」约束；
   * 整句级仍是 8 条 + 6000ms 节流（点睛原则不变），但**额度不再被内联占用**；
   * 内联额度「宽松但有界」：一句里塞上百个标签也不至于把渲染器淹掉。
2. **丢弃必须留痕**：`select_sfx_events(..., dropped=...)` 收集被丢的条目
   （音效键 / 时间 / 来源 / 原因：`max_events` / `min_gap` / `yield_to_inline`），
   由 Stage 6 打进 stderr，并写进 `timeline.json` 的新字段 **`sfx_dropped`**。
   「我加了音效但成片没有」从此有据可查。
3. **既有契约同步更新**：`test_patch_v441_inline_sfx_gain.py` 里那条
   「内联与整句级共享『全话 8 条』总额度」的断言，按新契约改为「8 + 1 = 9 条，
   两类额度互不占用」。

## 四、真实数据验证

用现在磁盘上的产物重编一遍时间轴（只读，不写任何文件）：

```
修复前：sfx_events 8 条（全是内联）—— b108 被砍
修复后：sfx_events 38 条，其中内联 30 条 —— 全部保留
        内联落点：0 / 4305 / 6724 / 29178 / 31018 / 33330 / 61740 / 99193 / 108372 /
                  138330 / … / 232617(=b108) / 265155 / …
        被丢弃：5 条，全部是**整句级**（模型自动挑的 door_slam），且有日志与清单
```

b108 的 `whoosh` 回到它该在的 **3 分 52 秒**；成片里这一声终于听得见。

## 五、改动清单

| 关注点 | 文件 |
| :--- | :--- |
| 额度分离 + 丢弃留痕 | `backend/src/stages/s6_timeline.py`（`select_sfx_events` / `build_timeline` / `SFX_INLINE_MAX_EVENTS`） |
| 时间轴新增字段 | `backend/src/core/schemas.py::RenderTimeline.sfx_dropped` |
| 既有契约更新 | `backend/tests/test_patch_v441_inline_sfx_gain.py` |
| 用例 | `backend/tests/test_patch_v483_sfx_inline_budget.py`（9 条） |

## 六、兼容性

* 旧 `timeline.json` 没有 `sfx_dropped` 字段 → 反序列化时按空列表处理，不影响出片；
* 整句级音效的行为**完全没变**（8 条上限 + 6000ms 节流 + 内联让位规则照旧）；
* 内联之间的 1200ms 最小间隔不变（避免两声叠在一起糊掉）；
* 音效素材缺失仍然跳过并打警告（S7 既有行为）。

## 七、验证

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v483_sfx_inline_budget.py   # 9 passed
.venv/bin/python -m pytest tests/test_patch_v441_inline_sfx_gain.py     # 23 passed
.venv/bin/python -m pytest -n auto --dist loadfile                     # 2447 passed
/opt/homebrew/bin/ruff check src tests                                 # All checks passed
```

用例覆盖：内联超过 8 条仍全部保留、整句级仍是 8 条、两类额度互不占用、内联额度有界、
三类丢弃原因（额度 / 间隔 / 让位）都留痕、内联最小间隔仍生效、时间轴字段落盘与往返。

## 八、已知限制与流程提醒

* 内联之间 1200ms 内的第二条仍会被丢（留痕），避免两声叠在一起；
* 内联额度 64 是上限，超出丢弃并留痕；
* **流程提醒**：改送音文本里的 `[sfx:key]` 之后**必须重跑 Stage 5**——
  音频指纹里含送音文本，S5 会重新合成并把落点写进 manifest；
  只重跑 Stage 6 / Stage 7 不会让新标签生效（manifest 里没有这条内联）。
* 音效**不进入配音音频**（v4.54 起的契约）：它是时间轴上的独立事件，由 Stage 7 叠放，
  所以「人声里听不到但画面里有」是正常表现。
