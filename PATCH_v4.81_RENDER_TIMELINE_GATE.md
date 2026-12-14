# PATCH v4.81 —— 出片「时间轴 × 剧本」同源闸门：成片开头不再凭空多一句旁白

## 一、现象（真实事故）

用户反馈（`nv_812381/ep_002` 15:57 渲出的审片草稿）：

> 「我刚做的草稿视频，为什么一开始就有一句『哭泣的女生…问到』？我的解说词和 tts 中并没有这一句啊。」

实测证据：

| 检查 | 结果 |
| :--- | :--- |
| 成片 0–2.2 秒（ASR） | 一句**不在任何剧本里**的台词（全 workspace grep 无此句） |
| 成片 227.5 秒画面 | 烧录字幕还是 b72「“没关系，秀贞应该也去了一个好地方……”」，**b73 的字幕整条没出现**（229 秒无字幕、231.5 秒已是 b74） |
| 成片 227–229 秒音频 | **静音**（RMS 838，而按现盘时间轴重建的音轨同一段是 4224） |
| b73 那句旁白的声音 | 出现在**片头** |
| 用现盘 `06_plan/timeline.json` 离线重跑 S7 混音 | **完全正常**：b73 落在 227.04 秒、片头是 b1 —— 问题不复现 |

## 二、根因（三层，逐层可查）

### 1. Stage 6 留下「有音频条目、没场景」的孤儿

`stages/s6_timeline.py::build_timeline` 排布时对 `duration_ms <= 0` 的音频片段直接
`continue`——它**既没有画面落点也没有字幕**——但循环外 `audios=list(audios)` 把**整份清单
原样塞进时间轴**。于是时间轴里出现了这种条目：

```json
{"beat_id": "b9", "audio_path": "beat_b9.wav", "duration_ms": 0, "pause_after_ms": 120}
```

### 2. Stage 7 把没有落点的片段**兜底到 0 秒（片头）**

`s7_parts/s7_audio_mix.py::_beat_start_map` 用「时间轴 scenes」反推每条旁白的落点
（`starts.setdefault(beat_id, scene.start_ms)`）；反推不到的片段，旧实现塞一个 cursor
兜底值，而 **cursor 从 0 起算**——排在清单最前的那条孤儿就落在 **0 秒**。

结果就是这句旁白：**出现在成片最开头**（画面没有、字幕没有），而它自己该在的那一段
（227–229 秒）是**静音**。

### 3. 整条链路一声不吭，而且时间轴与剧本可以不同源

* `_prepare_audio` 只在「找不到音频**文件**」时打印警告，**落点异常完全不报警**；
* Stage 7 只读 `06_plan/timeline.json`、**不看剧本**——只要时间轴文件还在，
  「上一版剧本的时间轴」就能拿去渲新剧本（本次事故的直接条件）；
* Stage 6 写盘与 Stage 7 读取之间**没有任何一致性闸门**。

## 三、修法（三条）

### ① 源头剔除：Stage 6 不把零时长音频放进时间轴

`build_timeline` 现在显式把 `duration_ms <= 0` 的片段剔出 `timeline.audios`，并打一条
日志点名。效果：**时间轴里不再存在「有音频条目、没场景」的孤儿**。

### ② 不再兜底到片头：Stage 7 跳过 + 计数 + 登记

* `_beat_start_map` 只返回「有时间轴落点」的 beat（去掉了 cursor 兜底）；
* `_prepare_audio` 遇到没有落点的片段 → **跳过（静音处理）** + 打印警告 + 计数，
  写进 `report`；
* `render_episode` 把计数写进 `07_out/render_meta.json`
  （`audio_without_scene` / `audio_beats_without_scene` / `audio_missing_file`）。

原则：**宁可这句没声音，也不能插到片头**——插到片头会让观众听到一句没有画面的旁白，
而那句话本身还会在原位置消失。

### ③ 同源闸门：时间轴与剧本指纹不一致 → 拒绝出片

* Stage 6 把**剧本内容指纹**写进 `timeline.json`（新字段 `script_hash`）：
  `core/memory_draft.compute_script_content_hash` = beat id + 正文 + 目标分镜的 sha256 前 16 位；
* Stage 7 出片前（`render_episode`）用现盘 `04_script/script.json` 现算指纹比对：
  * **不一致 → 直接拒绝出片**（`RenderError`），提示「请重跑 Stage 6」；
  * 时间轴没有指纹（旧档）→ 只告警放行，历史产物照常出片；
  * 剧本文件不存在 → 放行（没有可比对的对象）。

## 四、改动清单

| 关注点 | 文件 |
| :--- | :--- |
| 剧本内容指纹 | `backend/src/core/memory_draft.py::compute_script_content_hash` |
| 时间轴模型加字段 | `backend/src/core/schemas.py::RenderTimeline.script_hash` |
| Stage 6：剔除零时长音频 + 写指纹 | `backend/src/stages/s6_timeline.py::build_timeline` |
| Stage 7：落点不再兜底 0 秒 | `backend/src/stages/s7_parts/s7_audio_mix.py::_beat_start_map` |
| Stage 7：跳过 + 计数 | 同文件 `_prepare_audio`（新增 `report` 出参） |
| Stage 7：出片登记写体检结果 | `backend/src/stages/s7_renderer.py`（`render_timeline` / `render_episode`） |
| Stage 7：同源闸门 | 同文件 `_assert_timeline_matches_script` |
| 用例 | `backend/tests/test_patch_v481_render_timeline_gate.py`（13 条） |

## 五、兼容性

* **时间轴模型新增字段有默认值**（`script_hash: str = ""`）：旧 `timeline.json` 照常反序列化；
* 旧档时间轴**没有指纹时只告警不拦**，历史产物（`workspace/` 里已有的成片）不受影响；
* `_prepare_audio` 新增的 `report` 是**可选关键字参数**，返回值仍是三元组，旧调用方不变；
* `render_timeline` 新增的 `report` 同样是可选出参；
* 正常数据（每条 beat 都有落点）的混音结果**一个字节都不变**——被改的只有「没有落点
  的片段」这一条分支。

## 六、验证

```bash
cd backend
.venv/bin/python -m pytest tests/test_patch_v481_render_timeline_gate.py   # 13 passed
.venv/bin/python -m pytest -n auto -m "not slow"                       # 全部通过
.venv/bin/python -m pytest -n auto --dist loadfile                     # 全部通过
/opt/homebrew/bin/ruff check src tests                                  # All checks passed
```

用例覆盖：指纹稳定 / 正文变 / 目标分镜变 / beat 数变都会改指纹；Stage 6 剔除零时长音频
且时间轴里不再有孤儿、写入 `script_hash`；`_beat_start_map` 不再返回没有场景的 beat；
`_prepare_audio` 把孤儿排除出 ffmpeg 输入并在 `report` 里计数；同源闸门**不一致拒绝**、
一致放行、旧档（无指纹）放行、剧本缺失放行；旧 `timeline.json` 反序列化后 `script_hash` 为空串。

## 七、已知限制

* 闸门只在**时间轴带指纹**时有效；旧档时间轴（无 `script_hash`）仍可能带旧剧本出片，
  只能靠「重跑 Stage 6」保证——这是**刻意的取舍**，为了不把历史存档全部堵死；
* 零时长音频的**根因**在 Stage 5（为什么会出现 `duration_ms = 0` 的条目）本次没动：
  补丁只保证它不会再流到成片里。下一步应在 S5 侧查「为什么清单里会有零时长条目」；
* `script_hash` 只覆盖 beat id / 正文 / 目标分镜——**改了配音文本（`tts_text`）或音色
  不会让时间轴失效**，这是刻意的（配音侧改动不必重跑 S6）。
