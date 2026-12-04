# PATCH v4.60 —— 视频画面、运镜与字幕表现力增强（第三轮升级）

- 基线提交：`bdaebbb`（第一轮整理）+ 本轮 v4.59 模块拆分基线
- 变更规模：20 个既有文件 +2,041 / −25，新增 5 个文件 +3,211（净 +5,227 行）
- 验收命令：`cd backend && /opt/homebrew/bin/ruff check src tests`、`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

前两轮（v4.57 / v4.58）解决的是「记忆库不可信」与「识图认错人」，把**内容正确性**拉回可用线。第三轮要解决的是**成片表现力**：同样的分镜、同样的配音，画面和字幕还有多少提升空间。

本机实测暴露了四个具体瓶颈：

| 瓶颈 | 现象 | 本补丁的对策 |
| :--- | :--- | :--- |
| **主体焦点靠 VLM 自由发挥** | VLM 给的 `focus_region` 经常落在空白或对白气泡上，成片推镜推了个寂寞 | Part 1：本地 ONNX 面部检测兜底纠偏 |
| **幕与幕之间只有硬切** | 段落之间「啪」地一下，情绪断裂 | Part 2：FFmpeg 原生 `xfade` 幕间转场 |
| **`zoompan` 整数坐标步进** | 慢推时画面每帧跳 1~2px，出现微抖与锯齿 | Part 3：OpenCV 亚像素缓动引擎 + 2.5D 景深视差 |
| **字幕整句同时亮起** | 有 v4.54 的字级时间戳却没用上，逐字高亮做不出来 | Part 4：`pysubs2` 生成 `\kf` 扫色 ASS + libass 烧录 |

同时立四条硬约束（**不是事后补的，是发包时就写死的**）：

1. **16GB 内存机器上不能卡死渲染。** 因此严禁 PyTorch 全量依赖；本地 AI 视觉推理统一走轻量 `onnxruntime`（CPU/CoreML），且所有推理结果**必须做磁盘缓存**。字幕从「几十路透明 PNG overlay」改成「单个 `ass=` 滤镜烧录」，本身就是为压内存峰值服务。
2. **默认兼容既有历史行为。** 全部新特性由配置项开关控制，默认全关；关闭时逐字沿用旧路径。既有 1595 条 pytest 不得出现任何回归。
3. **不动 MiniMax TTS。** 合成策略、音色映射、参数规则一律不碰，逐字字幕**直接复用 v4.54 已沉淀的字级时间戳数据**。
4. **不自行 commit / push。**

## 二、铁律

1. **零新增重型依赖。** `onnxruntime` 走可选依赖组 `vision`（`pip install -e ".[vision]"`），未安装时全部静默降级；`pysubs2` 是纯 Python 轻量包，进主依赖。
2. **不联网。** 模型权重**只从本地路径读取**，界面给出获取指引但**绝不自动下载**；单测全程离线（fake ONNX session / mock ffmpeg）。
3. **新特性全部开关化、默认关闭。** 关闭时的行为必须与 v4.59 逐字一致（转场链退回 `concat`、运镜退回 `zoompan`、字幕退回 PNG overlay）。
4. **字幕与送音文本分离。** 本补丁不触碰 `narration_text` / `tts_text` 分离规则。
5. **不 commit / push**（除非用户显式下令）。

## 三、实现细节

### Part 1｜S3 智能主体焦点精修（可选 ONNX）

**新增 `backend/src/core/vision_detector.py`（778 行）**

```python
DetectionBox(x, y, w, h, score=0.0)          # frozen dataclass，area / center / to_dict / from_dict
PanelDetection(panel_id, faces=(), text_bubbles=())   # has_face / face_count / text_count
VisionDetector(face_model_path, text_model_path, *,
               cache_dir=None, providers=("CPUExecutionProvider",),
               input_size=640, conf_threshold=0.25, iou_threshold=0.45)
detect_panel(image_path, *, panel_id=None) -> PanelDetection | None
```

1. **静默降级是第一原则。** `onnxruntime` 没装、模型文件不存在、session 创建失败、推理抛异常——四种情况一律返回 `None` / `[]`，只写 `logger.debug`，**绝不打断 Stage 3 主链路**。
2. **预处理**：Pillow 读图 → letterbox（等比缩放 + 居中灰边 114）→ 归一化到 0~1 → NCHW `(1,3,640,640)` float32。
3. **输出解析**：兼容 `(1,4+1+nc,N)`（YOLOv8 标准）与 `(1,N,C)` 两种排布（按「属性维 ∈ [5,256]」启发式判定），类别无关 NMS（score 降序 + IoU 抑制）。
4. **坐标回映射**：letterbox 偏移先减、再按缩放比归一化，最后裁剪到 `[0,1]`。
5. **两级缓存**：进程内内存缓存（key = 检测类型 + 模型指纹 + 图片指纹）+ 磁盘 JSON 缓存（`<panel_id>__<face|text>__<sha1[:16]>.json`，`write_json_atomic` 原子写）。图片指纹含 `abspath + mtime_ns + size`——图片改了缓存自动失效。

**Stage 3 接入（`backend/src/stages/s3_vision.py`）**

新增 `apply_local_face_focus(panels, *, panels_dir, face_model_path="", text_model_path="", cache_dir=None) -> int`，
在 `audit_and_guard_vision_panels(...)` 之后、`save_model(output, path)` 之前调用。

纠偏触发条件（三者任一）：

- 面板缺失 `focus_region`；
- 焦点中心落在检测到的**对白气泡框**内；
- 焦点中心离**主面部中心**距离 > 0.35（落在纯空白）。

纠偏动作：以主面部框（面积最大、被气泡压盖最少者）为中心，向上 0.45 / 向下 0.55 / 左右各 0.28 比例外扩，
保留头肩与构图安全边距（`_FOCUS_SAFE_MARGIN = 0.02`），并夹紧到 `[0,1]`。

> 纠偏只写 `focus_region`，**不改动 VLM 的 `scene_summary` / `dialogues`**——画面语义仍以 VLM 为准，本地块只管构图锚点。

### Part 2｜S7 正文镜头间轻量转场（FFmpeg 原生 xfade，零新依赖）

**数据契约（`backend/src/core/schemas.py`）**

```python
TransitionKind = Literal["none", "fade", "fadeblack", "fadewhite", "dissolve", "wipeleft", "wiperight"]

class TimelineScene:
    ...
    transition_in: TransitionKind = "none"        # 默认 none = 硬切
    transition_duration_ms: int = 0

class RenderTimeline:
    ...
    subtitle_ass_path: str | None = None
```

**决策在 Stage 6，执行在 Stage 7**——这样关掉开关时 Stage 7 的行为逐字不变。

`backend/src/stages/s6_timeline.py` 新增 `_assign_scene_transitions(scenes, *, beats_by_id, default_kind, duration_ms, memory_kind, fps)`，规则表：

| 场景 | 转场 | 理由 |
| :--- | :--- | :--- |
| 第 0 个场景 | `none` | 没有「入点」 |
| 同一 beat 内（一句多格） | `none` | 硬切才有信息密度 |
| 接力扫镜（`pan_start_ratio` / `pan_end_ratio` 非空） | `none` | 转场会打断扫镜行程 |
| 动作连招（`shake` 运镜或 `sfx_cue ∈ {crash, whoosh, door_slam, heart_thump, footstep}`） | `none` | 高燃段落要「快」 |
| 跨幕 · 常规 | `fadeblack`（默认 250ms） | 章节切换的黑色呼吸 |
| 跨幕 · 回忆 / 独白转折 | `fadewhite`（亮场） | 时间跳变的情绪标记 |

转场时长 = `min(配置时长, 上一场时长, 下一场时长)`，再**向下对齐帧栅格**（30fps → 33ms）；不足一帧自动退回 `none`，绝不产生半帧。

**执行（`backend/src/stages/s7_parts/s7_filters.py`）**

新增 `build_transition_chain(scenes, *, fps=30, out_label="vcat") -> tuple[list[str], str]`：

- **无转场时**：逐字沿用历史 `[s0][s1]concat=n=2:v=1:a=0[vcat]`（零变化）。
- **有转场时**：`xfade` 的正确语义是输出 `t ∈ [offset, offset+d]` 混合 `A[t-d,t]` 与 `B[t-offset, t-offset+d]`，
  因此**左侧必须先 `tpad=stop_duration=d:stop_mode=clone` 延长 d 毫秒**，否则第一个输入时长不足 `offset + duration`，ffmpeg 直接报错。
  补偿之后 **输出总长 == 原始场景时长之和**，重叠帧被精确还回去，音画毫秒级不漂移。
- 转场两侧统一补 `settb=AVTB,fps=..,format=yuv420p` 对齐时基与格式。

#### 转场链的两个真机语法坑（单元测试没抓到，ffmpeg 真跑才暴露）

初版实现把 `settb/fps/format` 与 `xfade` 写在**同一条逗号链**里，真机 ffmpeg 直接报错：

```text
# 坑 1：两个滤镜名粘在一起（缺逗号）
format=yuv420pxfade=transition=fadeblack:duration=0.250:offset=1.000
→ Error applying option 'yuv420pxfade' to filter 'format': Option not found      (exit 234)

# 坑 2：逗号链里出现双输入滤镜
[accpad1][s1]settb=AVTB,fps=30,format=yuv420p,xfade=transition=...
→ More input link labels specified for filter 'settb' than it has inputs: 2 > 1 (exit 234)
```

**修法**：改成「每路输入各自 align 到**独立 label** 再汇合」——

```text
# 硬切
[acc0]settb=AVTB,fps=30,format=yuv420p[acc0a]
[s1]settb=AVTB,fps=30,format=yuv420p[acc0b]
[acc0a][acc0b]concat=n=2:v=1:a=0[acc0]

# 转场（左侧先 tpad 补时长，再汇合）
[acc0]settb=AVTB,fps=30,format=yuv420p,tpad=stop_duration=0.250:stop_mode=clone[accpad0]
[accpad0]settb=AVTB,fps=30,format=yuv420p[acc0a]
[s1]settb=AVTB,fps=30,format=yuv420p[acc0b]
[acc0a][acc0b]xfade=transition=fadeblack:duration=0.250:offset=1.000[acc0]
```

**新增语法自检 `validate_transition_chain(chains) -> list[str]`**（同文件，渲染前调用）：
剥离末尾输出 label → 解析前导输入 label → 按逗号切滤镜；用白名单
`_TRANSITION_FILTER_INPUTS = {settb:(1,1), fps:(1,1), format:(1,1), tpad:(1,1), null:(1,1), xfade:(2,2), concat:(2,None)}`
校验输入数（**链式后续滤镜只吃上一个的输出，不消费新 label**，所以只有片段首个滤镜校验输入数；
`xfade` / `concat` 属多输入滤镜，必须单独成段），并用正则检测「参数值里混进已知滤镜名 `=`」的粘连。

**兜底降级**（`backend/src/stages/s7_renderer.py`）：拼接前先 `validate_transition_chain(transition_chains)`，
非空则打印告警并用 `scene.model_copy(update={"transition_in": "none", "transition_duration_ms": 0})`
把该链重建为**硬切 concat**——转场出问题也绝不影响成片产出。

### Part 3｜S7 亚像素平滑运镜 + 可选 2.5D 景深视差

**新增 `backend/src/stages/s7_parts/s7_motion.py`（581 行）**

| 能力 | 实现 |
| :--- | :--- |
| 缓动曲线 | `quintic_ease_in_out(t) = 6t⁵ − 15t⁴ + 10t³`（五次平滑，端点精确、中点 0.5、单调） |
| 运镜变换 | `motion_transform(motion, progress)` → `MotionTransform(zoom, offset_x, offset_y)`；幅度与历史 `zoompan` 表达式对齐（zoom_in 1.00→1.08、zoom_out 1.08→1.00） |
| 逐帧渲染 | `bake_motion_frames(...)` 用 `cv2.warpAffine`（`INTER_LANCZOS4` + `BORDER_REPLICATE`）做亚像素变换 |
| 深度估计 | `DepthEstimator(model_path, *, cache_dir)` → `estimate(image_path, panel_id)`，结果落盘 `03_vision/depth_cache/{panel_id}.npy` |
| libass 探测 | `probe_libass_support(ffmpeg_bin)`（`lru_cache`）扫 `ffmpeg -hide_banner -filters`，找 `ass` / `subtitles` |

**落地方式（关键）**：亚像素引擎把前景**逐帧仿射后与背景安全框预合成**，输出 `safe_w × safe_h` 的 JPEG 帧序列
（`frame_%06d.jpg`）。Stage 7 该场景的前景输入由 `-loop 1 -framerate fps -t Xs -i png` 换成 `-framerate fps -i dir/frame_%06d.jpg`——
**输入数量与顺序不变**，滤镜链走 `prebaked_motion=True` 分支（跳过 `trim` / `zoompan`，直接 `format=yuva420p`），
随后照常 `[b{i}][f{i}]overlay=...`。

> 为什么预合成而不是「前景 PNG + 亚像素滤镜」？因为 ffmpeg 的 `zoompan` / `crop` 全部是整数坐标，
> 只有把变换搬到 Python 侧用 `warpAffine` 才能拿到真正的亚像素精度；而预合成让 ffmpeg 侧的滤镜图结构**完全不变**。

**磁盘预算护栏**：`estimate_frame_bytes` 估算单场与总量，超过 `MAX_SCENE_FRAME_BYTES`（48MB）/ `MAX_TOTAL_FRAME_BYTES`（256MB）
就打印「亚像素帧预算不足，场景 N 回退 zoompan」并跳过该场——16GB 机器上不至于把磁盘和内存吃穿。

**2.5D 景深视差**：仅对「高潮 / 特写」场景（`motion == zoom_in` 且有 `focus_region`）触发**单次**深度推理；
渲染时用 `cv2.remap` 按深度权重让前景 / 背景错位。未配置模型 → 平滑回退到纯亚像素缓动。

### Part 4｜复用字级时间戳的动态高亮字幕

**新增 `backend/src/core/subtitle_render.py` 的三个函数（既有函数一行未改）**

```python
build_dynamic_ass(subtitle_lines, *, word_timestamps_by_beat=None, width=1080, height=1920, ...) -> str
dynamic_ass_has_karaoke(ass_text) -> bool      # 判断是否含 "\kf"
write_ass_file(ass_text, out_path) -> Path      # 原子写
```

1. **有字级时间戳** → 逐字切分并生成 `{\kf<cs>}扫色` + `{\fad(80,80)}` 轻量标签（`ASS_DYNAMIC_FADE_MS = 80`）。
2. **没有字级时间戳** → 退化为整句事件，不产 `\kf`（与旧静态 ASS 完全兼容）。
3. **事件时长恒等**：切分只发生在正文内部，事件的 `Start` / `End` 永远等于原字幕时长——**字幕不会因为逐字高亮而变长或变短**。
4. **中文避头尾禁则**：折行复用既有 `wrap_text`（`_NO_LINE_START_CHARS` / `_NO_LINE_END_CHARS`），
   标点绝不孤立出现在行首；字体不可用时降级为不折行单行，不抛错。
5. `pysubs2` 为软依赖：缺失时走纯 Python 等价实现，输出格式一致。

> **⚠️ `pysubs2` 1.x API 适配（2026-12-04 真机验证时修的坑）**
>
> 首版实现按 0.x 的 API 写，1.9.1 下会抛 `AttributeError` 并**静默降级**成纯 Python 实现——
> 产物看着完全正常（`\kf` 一样在），但声明的依赖等于没生效。三处 API 差异：
>
> | 用途 | 0.x | 1.9.1 实测 | 本补丁写法 |
> | :--- | :--- | :--- | :--- |
> | 颜色类 | `pysubs2.ASSColor` | **`pysubs2.Color(r, g, b, a)`**（顶层无 `ASSColor`、无 `pysubs2.colors`） | 先试 `Color` 再试 `ASSColor` |
> | 事件类 | `pysubs2.SSAEvent` | **`pysubs2.SSAEvent`**（顶层无 `Event`） | 先试 `SSAEvent` 再试 `Event` |
> | 序列化 | `str(subs)` | **`str(subs)` 只返回 `<SSAFile with 1 events...>` 摘要**，必须 `subs.to_string("ass")` | 优先 `to_string("ass")`，失败才回退 `str(subs)` |
>
> 另外 1.9+ 的 `SSAStyle.alignment` 传 int 会发 `DeprecationWarning`，本补丁改传 `pysubs2.Alignment` 枚举。
> `backend/tests/test_patch_v460_video_upgrades.py` 里有两条**真实 `pysubs2`** 断言守着这条线
> （`test_real_pysubs2_branch_is_used_not_silently_downgraded` / `test_real_pysubs2_matches_pure_python_semantics`），
> 防止以后再出现「静默降级但看不出来」。

**两条渲染路径（按 ffmpeg 能力自动选择）**

| ffmpeg 能力 | 渲染方式 | 内存表现 |
| :--- | :--- | :--- |
| 含 `ass` / `libass` | 单个 `ass=filename='...'` 滤镜烧录整段动态字幕 | 省掉几十路透明 PNG overlay，**显著降低 16GB 内存峰值** |
| 不含 libass | 自动无感回退既有 Pillow PNG overlay 路径 | 观感不变；**仍交付带 `\kf` 的 `subtitles.ass` 外挂字幕** |

> **本机实测**：`/opt/homebrew/bin/ffmpeg` 9.0.1 的 configuration 里**没有 `--enable-libass`**；
> Homebrew 的 `ffmpeg-full` 是**独立的 keg-only formula**（路径 `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`），
> 它**带 `--enable-libass`**，`-filters` 里能看到 `ass` 与 `subtitles` 两个滤镜。
> 因此本机默认走 PNG 降级路径；把 `render.ffmpeg_bin` 指向 ffmpeg-full 即自动切到 `ass=` 烧录。
> 探测结果有 `lru_cache`，不会每场重复起进程。

**时间基准**：`subtitles.ass` 是**全局时间**（外挂交付）；Stage 7 烧录用的是**段内相对时间**——
`_build_segment_dynamic_ass` 会把字幕与字级时间戳统一减去 `seg_start_ms`，再叠加 `subtitle_shift_ms`。

## 四、配置项

全部新增项都在 `RenderConfig`（`backend/src/core/config.py`），**默认值全部为「关」或「无路径」**：

| 配置键 | 默认值 | 作用 |
| :--- | :--- | :--- |
| `enable_local_face_focus` | `False` | 本地面部焦点精修（Part 1） |
| `local_face_model_path` | `""` | `yolov8n_animeface.onnx` 本地路径 |
| `local_text_detector_model_path` | `""` | `comic-text-detector.onnx` 本地路径 |
| `local_vision_cache_dir` | `""` | 检测结果磁盘缓存目录（空 → 只走内存缓存） |
| `enable_scene_transitions` | `False` | 自动幕间转场（Part 2） |
| `scene_transition_default` | `"fadeblack"` | 常规跨幕转场类型 |
| `scene_transition_duration_ms` | `250` | 常规跨幕转场时长 |
| `scene_transition_memory` | `"fadewhite"` | 回忆 / 独白转折的转场类型 |
| `enable_subpixel_motion` | `False` | OpenCV 亚像素缓动引擎（Part 3） |
| `enable_depth_parallax` | `False` | 2.5D 景深视差（Part 3） |
| `depth_model_path` | `""` | `Depth-Anything-V2-Small` ONNX 本地路径 |
| `depth_cache_dir` | `""` | 深度图缓存目录（默认 `03_vision/depth_cache`） |
| `depth_parallax_strength` | `0.012` | 视差错位强度 |
| `enable_dynamic_subtitles` | `False` | 动态逐字字幕（Part 4） |
| `ffmpeg_bin` | `"ffmpeg"` | **Patch v4.60 补录**：FFmpeg 可执行文件路径。留空 = PATH 里的 ffmpeg；指向 `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` 即启用 libass 烧录 |

透出链路：`core/config.py` → `web/schemas.py`（`ConfigUpdateRequest`）→ `web/routes/series.py`（`PUT /api/config`）
→ `web/server.py`（`_config_payload`）→ 前端 `src/types/studio.ts` / `src/api/adapters.ts` / `src/components/ConfigDictView.tsx`
→ `src/App.tsx`（保存白名单补齐 11 个字段，**否则 UI 存不进去**）。

界面新增「表现力增强（画面 / 运镜 / 字幕）」区块，并附**轻量权重获取指引**（只读文案，指出模型来源与放置路径）——
**不自动联网拉取**。

**FFmpeg 路径（`ffmpeg_bin`）的透出链路**（Patch v4.60 补录，与上面 14 项同一条链路）：
`core/config.py`（`RenderConfig.ffmpeg_bin`，默认 `"ffmpeg"`）
→ `web/schemas.py`（`ConfigUpdateRequest.ffmpegBin`）
→ `web/routes/series.py`（`PUT /api/config`，**空串落盘成 `"ffmpeg"`**，空路径会让子进程起不来）
→ `web/server.py`（`_config_payload` 下发 `ffmpegBin`）
→ `src/types/studio.ts` / `src/api/adapters.ts` / `src/components/ConfigDictView.tsx`（新增「FFmpeg 可执行文件路径」输入框）
→ `src/App.tsx`（保存白名单）。

## 五、测试

新增四个测试文件，其中三个**离线**（fake ONNX session、mock `run_ffmpeg`、mock `ffmpeg -filters`），
不下载权重、不做视频编码；第四个是**真机 ffmpeg 冒烟**（仅在装了 ffmpeg 的机器上跑，未装则 skip）：

| 文件 | 用例 | 覆盖 |
| :--- | ---: | :--- |
| `backend/tests/test_patch_v460_video_upgrades.py` | 43 | 面部兜底纠偏（5）、xfade 时长补偿与 offset（5）、Stage 6 转场分配（6）、亚像素帧生成与深度视差（5）、深度缓存命中（2）、`\kf` 生成与事件时长 / 避头尾（5）、libass 探测（3）、渲染路径选择（4）、**真实 pysubs2 防静默降级（2）**、**`ffmpegBin` 配置透出（1）**、**权重路径清空（1）** |
| `backend/tests/test_patch_v460_vision_detector.py` | 16 | 缺依赖降级、letterbox、NMS、坐标回映射、双级缓存 |
| `backend/tests/test_patch_v460_ass_subtitles.py` | 11 | `\kf` 生成、事件时长、避头尾、转义、文件写盘 |
| `backend/tests/test_patch_v460_real_ffmpeg.py` | 7 | **真机 ffmpeg 跑硬切链 / 混合链 / 全转场链并用 ffprobe 核对时长（3，`slow`）**、**真机 libass 烧录含 `\kf` 的 ASS（1，`slow`）**、**转场链语法自检（3）** |

真机用例的断言不是「跑完不报错」，而是**核对输出时长**：3 段 1s 素材在 fadeblack(250ms) + fadewhite(250ms)
叠加后，总时长必须**精确等于 3.000000s**——重叠帧被 `tpad` 补回，既不丢帧也不多帧。

既有套件零回归：`backend/tests/test_schemas.py` 的字段锁（`TimelineScene` / `RenderTimeline`）与 `CameraMotion` 取值白名单
按新契约同步（新增 3 个运镜值 + 2 个转场字段 + 1 个 ASS 路径字段）。

## 六、兼容性与回滚

1. **默认零影响。** 14 个新配置项默认值全部为「关」/「空路径」。关闭时：
   - 转场链退回 `concat`（逐字一致）；
   - 运镜退回 `zoompan`（逐字一致）；
   - 字幕退回 PNG overlay（逐字一致）；
   - Stage 3 不引入任何 ONNX 依赖。
2. **软依赖可缺。** `onnxruntime` 未安装 → 面部精修整体静默跳过；`pysubs2` 未安装 → 走纯 Python 等价实现；
   ffmpeg 无 libass → PNG 降级。**任何一种缺失都不影响主链路跑通。**
3. **回滚边界**：
   - 只想关掉某一项 → 配置项置 False，**不需要回滚代码**；
   - 回滚本补丁 → 需同时回滚 `core/schemas.py` 的 3 个新字段与 `core/normalize.py` 的 3 个运镜值，
     并同步回滚 `backend/tests/test_schemas.py` 的字段锁期望值（否则该文件会红）。
4. **数据兼容**：`TimelineScene` / `RenderTimeline` 的新字段都有默认值，旧 `timeline.json` 可直接读入；
   新增的 `03_vision/depth_cache/` 与 `03_vision/vision_cache/` 目录可安全删除（纯缓存）。
5. **提交状态**：本补丁主体已于 2026-12-04 由用户显式下令提交（`1d9bcaf`）。
   其后的**第二批修复**（`pysubs2` 1.x API 适配、`ffmpeg_bin` 配置透出、转场链真机语法修复 + 自检降级、真机冒烟测试）
   为独立批次，提交状态见下方「提交状态（第二批）」。

## 七、验收记录（本机实测 2026-12-04，macOS Apple Silicon / 16GB）

### 环境

| 组件 | 实测值 | 说明 |
| :--- | :--- | :--- |
| `/opt/homebrew/bin/ffmpeg` | 9.0.1 | configuration 中**无 `--enable-libass`** → 默认走 PNG 降级路径 |
| `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` | 9.1（keg-only） | **带 `--enable-libass`**，`-filters` 有 `ass` / `subtitles` → 设 `ffmpeg_bin` 即走 `ass=` 烧录；同目录 `ffprobe` 同步生效（`_ffprobe_bin` 取同目录） |
| `pysubs2` | 1.9.1 | 已装 → 动态 ASS 走 pysubs2 真实分支（1.x API 已适配，见 Part 4 的坑位表） |
| `onnxruntime` | 1.32.0 | 已装；`get_available_providers()` = CoreML / Azure / CPU（**无 PyTorch**） |
| `opencv-python` | 5.0.0 | 亚像素 `warpAffine` / 深度 `remap` |
| `numpy` | 2.5.4 | 深度图 `.npy` 缓存 |

### libass 真机烧录验证（2026-12-04）

```text
$ probe_libass_support("/opt/homebrew/bin/ffmpeg")                       → False
$ probe_libass_support("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg")       → True
$ probe_libass_support("ffmpeg")                                         → False   # PATH 解析到 9.0.1

# 用 build_dynamic_ass 产出含 \kf 的 ASS，用 ffmpeg-full 真烧录：
$ ffmpeg -f lavfi -i color=c=0x202020:s=1080x1920:d=3:r=30 \
      -vf "ass=filename='.../subtitles.ass'" -t 3 -c:v libx264 out.mp4
exit 0                                                                            # 真实烧录成功
```

### 转场链真机验证（2026-12-04，ffmpeg-full 9.1）

```text
# 3 场景混合链（硬切 + fadeblack + fadewhite），真跑 ffmpeg 后用 ffprobe 核对时长：
$ ffmpeg -i p0.png -i p1.png -i p2.png -filter_complex "<链>" -map "[vcat]" out.mp4
exit 0
$ ffprobe -v error -show_entries format=duration -of csv=p=0 out.mp4
3.000000        # 3×1s 素材，两次 250ms 重叠被 tpad 精确补回 → 一帧不丢

# 全硬切链 / 全转场链：同样 exit 0，时长同样 3.000000s
```

自检器的三次修正记录（开发教训）：

1. **末尾输出 label 未剥离** → `[vcat]` 被当成滤镜名误报「未知滤镜 `null[vcat]`」；
2. **`concat` 允许 N 个输入**（历史路径 `[s0][s1][s2]concat=n=3`）→ 白名单从「最大输入数」改为「(最少, 最多)」元组；
3. **链式滤镜不消费新 label** → 只有片段的首个滤镜校验输入数，后续滤镜隐式吃上一级输出。

### 命令与结果

```text
$ cd backend && /opt/homebrew/bin/ruff check src tests
All checks passed!

$ cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
1672 passed in 35.57s (0:00:35)

$ cd backend && .venv/bin/python -m pytest -n auto -m "not slow"   # 快档
1630 passed in 15.76s (0:00:15)

$ cd backend && .venv/bin/python -m pytest          # 串行基准
1665 passed in 95.19s (0:01:35)      # 第二批修复前；补真机用例后共 1672 条

$ npx tsc --noEmit && npm run build
✓ 1690 modules transformed.
✓ built in 332ms
```

用例数从基线 **1595 → 1672**（新增 77 条：面部检测 16 + 动态字幕 11 + 表现力升级 43 + 真机冒烟 7），
`slow` 从 **38 → 42**（新增 4 条真机 ffmpeg/ffprobe 用例），既有 1595 条**零回归**。

## 八、提交状态（第二批修复）

第二批 = 主体提交 `1d9bcaf` 之后的返工批次，内容与验收：

| # | 内容 | 根因 / 触发方式 |
| :--- | :--- | :--- |
| 1 | `pysubs2` 1.x API 适配（`Color` / `SSAEvent` / `to_string("ass")` / `Alignment` 枚举） | 真机烧录时 stderr 报 `no attribute 'ASSColor'` → **pysubs2 分支从未真正执行**，一直静默降级到纯 Python 实现 |
| 2 | `ffmpeg_bin` 配置透出（前端「FFmpeg 可执行文件路径」输入项） | 装了 ffmpeg-full 却无法在界面切换，libass 烧录路径形同虚设 |
| 3 | 转场链语法修复（滤镜名粘连 / 逗号链内多输入滤镜） | 真机 ffmpeg 跑转场链报 `Option not found` / `More input link labels`，**单元测试只做子串包含断言，完全没暴露** |
| 4 | 新增 `validate_transition_chain` 渲染前自检 + 硬切降级 | 转场链出错不应拖垮整条渲染；自检不通过就退回硬切，保证出片 |
| 5 | 新增 `backend/tests/test_patch_v460_real_ffmpeg.py`（7 条） | 把「链能不能真跑、时长对不对」纳入回归，避免再出现「单测全绿、真机全挂」 |

**提交状态**：待用户显式下令（本批涉及 8 个文件：后端 4 源文件 + 1 测试文件 + 文档 3 处，
外加第一批已提交的 `1d9bcaf`）。

## 九、复核修复（第三批）：两处只在主入口触发的隐患

第二批合入后做了一次**主入口路径复核**（不再只测底层函数），抓到两处隐患，
外加一处同源误报。三处都只在「走真实上层入口」时才会暴露。

### 隐患 1｜开启亚像素运镜后 `render_timeline` 必现 `AttributeError`

**位置**：`backend/src/stages/s7_renderer.py` → `_encode_segments` 组装 `segment_kwargs`。

**根因**：`motion_frame_dirs` 的键**本来就是 int（`scene_index`）**——
`_bake_subpixel_motion_frames` 返回 `dict[int, Path]`，`_render_segment` 也按
`int(scene.scene_index)` 取键。但切片那段代码把键当 `TimelineScene` 对象解包：

```python
# 旧（必崩）
"motion_frame_dirs": {
    int(scene.scene_index): path
    for scene, path in motion_frame_dirs.items()   # ← scene 其实是 int
    if int(scene.scene_index) in seg_scene_indices
},
```

只要开启 `enable_subpixel_motion` 且本话**至少有 1 个场景被烘焙**，
`scene.scene_index` 就会抛 `AttributeError: 'int' object has no attribute 'scene_index'`。

**为什么上一轮没抓到**：原单测 `test_render_segment_uses_baked_motion_frame_sequence`
直接调底层的 `_render_segment(..., motion_frame_dirs={0: frames_dir})`，
**绕过了 `render_timeline` 里这段切片逻辑**——单测全绿、真机必崩的典型样本。

**修复**：按 int 键切片（owner 就是这段切片代码，烘焙与取键逻辑一个字没动）：

```python
"motion_frame_dirs": {
    int(scene_idx): path
    for scene_idx, path in motion_frame_dirs.items()
    if int(scene_idx) in seg_scene_indices
},
```

### 隐患 2｜`render_episode` 的默认参数会覆盖 `config.render.ffmpeg_bin`

**位置**：`backend/src/stages/s7_renderer.py` → `render_episode` 签名与 ffmpeg 解析。

**根因**：`ffmpeg_bin` 的默认值是非空字符串 `"ffmpeg"`，于是

```python
resolved_ffmpeg = str(ffmpeg_bin or settings.render.ffmpeg_bin)
```

里的 `or` **恒取左值**——任何「传了 `config` 但省略 `ffmpeg_bin`」的调用，
都会静默忽略配置里的 ffmpeg 路径（例如用户配了 `ffmpeg-full` 想启用 libass 烧录，
却悄悄走回系统 ffmpeg，界面配置形同虚设）。

**修复**：默认值改成 `None`，解析改成三段优先级：

```python
ffmpeg_bin: str | None = None,          # 签名
resolved_ffmpeg = str(ffmpeg_bin or settings.render.ffmpeg_bin or "ffmpeg")
```

显式传参 > 作品配置 > 默认 `"ffmpeg"`。
（生产调用方 `web/job_runner.py` / `cli.py` 本来就显式传 `config.render.ffmpeg_bin`，
所以历史行为零变化；这条修复补的是「第三方/新调用方只传 config」这条路。）

### 附带修复｜转场链自检器对 `concat=n=1` 的误报

写第三批测试时，单场景话次打印出：

```text
[s7] 转场链语法自检未通过，降级为硬切拼接：片段 0 的滤镜 'concat' 至少需要 2 个输入，却只收到 1 个：[s0]concat=n=1:v=1:a=0[vcat]
```

真机验证 `concat=n=1` **完全合法**（`ffmpeg -filter_complex "[0:v]null[a];[a]concat=n=1:v=1:a=0[out]"` → exit 0）：
自检器把 `concat` 的输入下限写死成 2，单场景话次会白白打印降级告警并走无效分支。

**修复**：`concat` 的实际输入数由 `n=` 决定，改为动态计算——
`backend/src/stages/s7_parts/s7_filters.py` 新增 `_TRANSITION_DYNAMIC_INPUT_COUNT = {"concat": "n"}`，
自检时按 `n=` 取值判定（`n=1` → 1 个输入合法；`n=3` 却只喂 2 个输入仍会被拦下）。

### 新增测试（3 条）

| 用例 | 文件 | 覆盖点 |
| :--- | :--- | :--- |
| `test_render_timeline_with_subpixel_motion_does_not_crash` | `backend/tests/test_patch_v460_video_upgrades.py` | 真跑 `render_timeline`（`enable_subpixel_motion=True` + `zoom_in` 场景）→ 断言不抛 `AttributeError`、`motion_frame_dirs` 传给分段时是 **int 键**、ffmpeg 参数里出现 `frame_%06d.jpg` |
| `test_render_episode_prefers_config_ffmpeg_bin_then_explicit` | 同上 | 真跑 `render_episode`：省略 `ffmpeg_bin` → 下游收到 `/custom/ffmpeg-full`；显式传入 → 以 `/explicit/ffmpeg` 优先 |
| `test_validate_transition_chain_accepts_single_scene_concat` | `backend/tests/test_patch_v460_real_ffmpeg.py` | `concat=n=1` 不误报；`n=3` 只喂 2 个输入仍被拦下 |

前两条**只 mock 外部 ffmpeg / 音频合成调用**
（`run_ffmpeg`、`_prepare_audio`、`_mix_and_master_audio`、`_prepare_background`），
`render_timeline` / `render_episode` 主入口**全部真跑**，
因此「主入口才触发」的缺陷能被这类测试真正拦住。

**RED 证据**（修复前临时回退两处改动）：

```text
FAILED tests/test_patch_v460_video_upgrades.py::test_render_timeline_with_subpixel_motion_does_not_crash
FAILED tests/test_patch_v460_video_upgrades.py::test_render_episode_prefers_config_ffmpeg_bin_then_explicit
E   AssertionError: assert {'ffmpeg'} == {'/custom/ffmpeg-full'}
```

修复后同两条用例转绿。


