# PATCH v4.51 —— S4 分镜错位根治 + 4B 并发拆拍 + S7 硬件编码与分段缓存

- 基线提交：`dd1d53b`（PATCH v4.50：筛选真过滤 + Stage 4 送音文本清空）
- 变更规模：2 个 commit（`77e084c` 主体 + `0a91868` 收尾）合计 25 处文件改动 +2974/−142；新增 `backend/tests/test_patch_v451_s7_encoder_cache.py`（704 行）、`backend/tests/test_patch_v451_sync_and_throughput.py`（776 行）
- 验收命令：`cd backend && pytest -n auto --dist loadfile`、`cd backend && ruff check src tests`、`npx tsc --noEmit && npm run build`

---

## 一、为什么做这个补丁

v4.50 之后，链路上还剩三个"每次重跑都疼一次"的结构性问题。它们分属三个 Stage，但病因同源：**并发化的前提是先把确定性做稳**。

| # | 痛点 | 表现 | 根因 |
| :-- | :--- | :--- | :--- |
| ① | S3 识图批量窗口串格 | 一次送 6 格，回来 5 条；某格的剧情贴到隔壁格上，第 8 条解说配了第 9 格图 | 一个批窗里"待抽主图 + 参考前格缩略图"混排，模型分不清哪张是待抽、哪张只是参考；解析端又按下标硬塞 |
| ② | S4 分镜抢跑 | 铺垫句被绑到下一格的结果图上，观众听到"他推开门"却看见屋里的景象 | 模型看到全话前情，顺手把后文剧情写进当前幕；钳制算法还会把抢跑连锁前推到后续句 |
| ③ | S4B 串行 + 整话重试 | 12 幕串行跑 4B；只要有一幕分镜对不齐，整话 12 幕全部重跑 | `for` + `await` 无并发窗口；重试粒度是"整话"而非"出事的那一幕" |
| ④ | S7 纯 CPU 全量编码 | 每次重跑 Stage 7 都从零编码所有分段，改一句字幕也要等全片；4K 素材在 M3 上单话 6~8 分钟 | 没有任何分段级缓存；`libx264` 是从 v1 起唯一的编码器 |

④ 还有个隐性代价：动画调参是**高频小改**（改个运镜、挪个字幕），却要付全量编码的钱。分段缓存的收益不在"第一次出片",而在"第 2 到第 20 次出片"。

## 二、铁律

1. **每张图必须自带 `panel_id` 文本锚点，主图在前、参考前格在最后。** 批窗里"待抽面板"必须是显式文本标签（`【待抽取面板 i/N：\`panel_id\`】`），参考前格既排在最后、又必须带"仅作参考、严禁写入输出数组"的说明。模型没有位置感，只有标签感。
2. **数量对不上绝不按下标硬塞。** 解析端只认 item 自带的 `panel_id` 且在目标集合内的结果；缺失格交外层逐格补抽。按下标补位等于用错误对齐换取"看起来完整"。
3. **抢跑回拉只改 `target_panel_ids`，不改文本。** 判定抢跑是不确定的（可能只是模型写法不同），回拉的代价必须可逆、可解释——所以只动绑定，不动字。
4. **局部重试只重跑出错的幕；无法精确归因时宁可全量重跑。** 归因是三路兜底（第 N 条解说 → `scene_id` → panel_id 反查），任何一条定位不了整个集合，就退回全量。宁可慢一轮，不要漏修。
5. **分段缓存绝不能放进 `_work`。** `render_episode` 的 `finally` 会整目录删 `_work`，缓存放进去等于没放。缓存目录必须是 `07_out/_seg_cache/`，与 `_work` 平级。
6. **缓存哈希必须覆盖一切影响像素的输入。** 画幅、fps、编码器、preset/crf/码率、每张图的 SHA256、每段字幕 PNG 的 SHA256、运镜参数、片段起止毫秒、封面与片尾都要进哈希。少一项就是"改了图却复用旧段"的静默事故。
7. **硬件编码失败必须整轮降级，不逐段重试。** `concat -c copy` 要求各段流参数同构；一半 videotoolbox 一半 libx264 拼出来的片子会花屏或直接失败。

## 三、实现细节

### 3.1 Part 1 —— S3 批窗错位根治（`s3_vision.py` + `vision_extract_batch.md`）

**批窗重排。** `_analyze_panel_batch` 的 `parts` 构造改为严格的「前半全是待抽主图（各带文本锚点）→ 最后一张是参考前格」：

```python
for idx, (path, panel_id) in enumerate(zip(paths, panel_ids), start=1):
    parts.append(ContentPart(type="text", text=(
        f"【待抽取面板 {idx}/{N}：`{panel_id}`（请将此图严格写入 panel_id=\"{panel_id}\"）】"
    )))
    parts.append(image_url)
```

参考前格改为**最后**追加，并带文本 `【仅作参考的前格 \`{prev_id}\`（位于末尾；仅用于认人与延续说话人，严禁写入 panels 输出数组）】`。v4.50 及更早是"前格缩略图排在主图之前"，模型经常把它当成第一批待抽面板。

**`prev_note` 改写。** 明确「第 1~N 张图依次对应待抽面板；每张图上方有 `【待抽取面板 i/N：\`panel_id\`】` 标签；参考前格缩略图位于最后一张」。

**解析期双保险。**

- 新增 `clean_panels`：过滤 `raw_id == prev_id` 的项 —— 模型把参考前格写进输出时直接丢弃；
- `by_id` 映射失败时，**只有** `len(panels) == len(panel_ids)` 才按下标硬对应；否则退化为"只认 item 自带 `panel_id` 且在 `wanted` 集合内"，其余 `continue`（铁律 2）。缺失格由外层逐格补抽兜住。

**prompt `vision_extract_batch.md`：** 改为「第 1~{{PANEL_COUNT}} 张图依次对应待抽面板：`{{TARGET_PANEL_IDS}}`；每张图上方都有 `【待抽取面板 i/N：\`panel_id\`】` 文本标签，必须严格按标签写入」；参考前格说明改为「缩略图位于最后一张…禁止当成某个待抽面板输出（更不能占用 `{{TARGET_PANEL_IDS}}` 里的 id）」。

### 3.2 Part 2 —— S4 抢跑回拉（`s4_scriptwriter.py`）

**新增 `_repair_isolated_lookahead_beats(beats, ordered_panel_ids, scenes=None) -> list[str]`。**

跟踪前驱 `prev_index`（优先同 `scene_id` 的前驱，否则取最近前驱）。判定条件：`cur_first > prev_index`，**且**后续 1~3 条同幕 beat 的 `first_index` **全部**落在 `[prev_index, cur_first - 1]` 区间内 —— 这说明"中间那段图没人用、后面几条又回头用了"，唯一合理的解释就是这一条抢跑了。

修复方式：把该 beat 的 `target_panel_ids` 回拉到 `[prev_index, next_valid_index]` 区间；`next_valid_panel` 优先取后句首格，没有后句则用 `[next_valid_panel]`。日志：

```
第 {n} 条解说抢跑绑定 {original_ids}，已回拉至 {repaired}（后文从 {next_valid_panel} 继续）
```

**只改绑定，不改文本**（铁律 3）。回拉在两条钳制路径上都要先调用——正文钳制前与另一处钳制路径，漏一处就会让钳制算法把抢跑连锁前推（测试里对照组 `naive[2]["target_panel_ids"][0] == "p_003"` 就是这个连锁的复现）。

**prompt `script_narrate.md`：** `{{STORY_FULL}}` 后加「（仅供掌握全话前情与人物关系，**严禁把后幕或后续分镜的剧情写进当前分镜解说**）」；新增「**逐句贴格，严禁抢跑（Patch v4.51）**」铁律：解说必须绑定当前动作/台词那一格；严禁用下一格结果图配当前铺垫句；说话引导句锚定"开口那一格"。

### 3.3 Part 3 —— S4 章节级并发（`s4_scriptwriter.py`）

**`write_episode_script` 新增形参 `chapter_concurrency: int | None = None`。**

```python
effective_concurrency = max(1, int(chapter_concurrency) if chapter_concurrency is not None else ConcurrencyConfig().s4_chapters)
```

**并发下衔接改用「上一章定稿正文尾巴」，而不是「上一幕的返回值」。** 新增 `_chapter_handoff_tail(prev_chapter, *, max_chars=120)`：取 `story_prose` 末尾，超长取 `prose[-limit:]` 再往 `。！？\n` 句界切。这一条是并发化的**必要条件**——如果衔接依赖上一幕刚生成的结果，`gather` 就会退化成串行。

**`_run_plan(plan_index)`** 返回 `(plan_index, raw_beats, plan_error)`；`_guarded` 用 `asyncio.Semaphore` 包裹并捕获异常，返回 `f"第 {chapter.chapter_index} 章（{title}）生成失败：{exc}"`——**单幕异常不炸整话**。

**结果归位用深拷贝：**

```python
beats_by_plan[i] = copy.deepcopy(raw_beats)
```

防重试轮对同一对象原地修改，污染上一轮结果。合并严格按 `plan_index` 升序 extend。

### 3.4 Part 4 —— S4B 并发与局部重试

**并发。** `ConcurrencyConfig.s4_chapters`（默认 4）之外，4B 侧同样用 `Semaphore` + `gather`，批次内的 `on_progress` 协议遵循 v4.49 的单调契约。

**精确归因：`_map_alignment_errors_to_plans(errors, beats, chapter_plan) -> set[int]`。** 三路兜底：

1. 错误文本里的「第 N 条解说」→ 该 beat 的 `scene_id` → 幕序号；失败则用 `_beat_target_panel_ids` 反查候选窗口；
2. 「第 N 章」→ `chapter_index` → 幕序号；
3. 错误文本里出现的任一 `panel_id` ∈ 某窗口。

**任何一条错误无法定位 → 返回 `set(range(plan_count))` 全量重跑**（铁律 4）。

**重试轮只跑出错幕：**

```python
retry_plans = sorted(_map_alignment_errors_to_plans(...))
pending_plans = retry_plans or 全量
```

日志「第 {attempt+2} 轮只重跑第 {[...]} 幕（并发上限 {n}）」。

### 3.5 Part 5 —— S7 硬件编码器探测（`s7_renderer.py`）

**常量。** `_ENCODER_AUTO_CANDIDATES = ("h264_videotoolbox", "h264_nvenc")`、`_ENCODER_FALLBACK = "libx264"`、`_ENCODER_PROBE_TIMEOUT_S = 5`、`_ENCODER_LIST_TIMEOUT_S = 30`。

**三级探测。**

```python
def detect_video_encoder(ffmpeg_bin="ffmpeg", preferred="auto") -> str
```

- 结果按 `(ffmpeg_bin, preferred)` 缓存进 `_ENCODER_CACHE`；编码器列表另缓存进 `_ENCODER_LISTING_CACHE`（`None` = 探测机制失败，空串 = 跑通但无列表）；
- `preferred == "libx264"` 直接返回，**不做任何探测**；
- 探测机制本身失败（ffmpeg 不可用）→ 打印 `[s7] 警告：ffmpeg 编码器探测失败（ffmpeg={bin} 不可用），回退 libx264` 并返回 libx264（不抛异常）；
- `auto` 逐个候选探测，首个成功即采用，打印 `[s7] 使用硬件编码器：{candidate}`；
- 显式硬件失败 → `[s7] 警告：编码器 {preferred} 不可用，回退 libx264`；
- 最后若 libx264 探测结果不是 `False` 则返回它，否则 `raise RuntimeError(f"ffmpeg 编码器探测失败：{preferred} 与 {_ENCODER_FALLBACK} 都不可用（ffmpeg={ffmpeg_bin}）")`。

**`_ffmpeg_encoder_listing` 有意不走 `run_ffmpeg`** —— 渲染单测把 `run_ffmpeg` 换桩，走它会误伤探测。`_encoder_probe(ffmpeg_bin, encoder) -> bool | None` 先查列表全词匹配，再跑 1 帧空测。`reset_video_encoder_cache()` 清两张表，测试替换 `_encoder_probe` 后必须调。

**参数拼装 `_build_video_encode_args(...)`：**

| 编码器 | 关键参数 |
| :--- | :--- |
| `h264_videotoolbox` | `-pix_fmt yuv420p -profile:v high -allow_sw 1`；有码率加 `-b:v/-maxrate/-bufsize`，无码率 `-q:v 65`；**严禁** `-preset` / `-x264-params` / `-crf` |
| `h264_nvenc` | `-pix_fmt yuv420p -preset p4 -rc vbr -cq 19` |
| `libx264`（含未知编码器） | `-pix_fmt yuv420p -preset {video_preset}`；有码率时 `-b:v/-minrate {_VIDEO_MINRATE}/-maxrate/-bufsize/-x264-params aq-mode=3`，无码率 `-crf {video_crf or 17}` |

libx264 分支必须与 v4.50 的既有参数**逐项一致**（有测试守着），否则历史成片的画质会随升级漂移。

**整轮降级（铁律 7）：** `except RenderError` 且当前编码器 ≠ libx264 时打印 `[s7] 警告：编码器 {x} 分段渲染失败，整轮降级 libx264 重跑` 并整轮重跑。

**配置。** `RenderConfig` 新增 `video_encoder: Literal["auto","libx264","h264_videotoolbox","h264_nvenc"] = "auto"`、`enable_segment_cache: bool = True`；`render_episode` 用 `getattr(settings.render, "video_encoder", "auto")` 安全读取，兼容老配置对象。

### 3.6 Part 6 —— S7 分段缓存

**目录与常量。** `_SEG_CACHE_DIR_NAME = "_seg_cache"`、`_SEG_CACHE_PREFIX = "seg_v_"`、`_SEG_CACHE_MAX_FILES = 160`、`_SEG_HASH_VERSION = "s7-seg-cache-v1"`。缓存路径 `_segment_cache_dir(out_path) = Path(out_path).parent / "_seg_cache"`（铁律 5）。

**缓存键 `_compute_segment_hash(...)` 的组成（铁律 6）：**

| 分类 | 纳入项 |
| :--- | :--- |
| 版本/画幅 | `v=s7-seg-cache-v1`、`canvas=WxH@fps`、`bg=`、`shift=` |
| 编码参数 | `enc=`、`preset=`、`crf=`、`br=`、`max=`、`buf=` |
| 每场景 | `scene\|index\|图片SHA\|duration_ms\|motion\|focus_region\|focus_band\|pan_start\|pan_end\|start_ms-seg_begin_ms` |
| 每字幕 | `sub\|index\|start-seg_begin\|end-seg_begin\|offset_x\|offset_y\|PNG SHA` |
| 封面/片尾 | 各自 PNG SHA + 时长 + 淡入淡出 |
| 画质档 | 本补丁尚无；`quality=`、`draft=0/1` 由 v4.52 追加 |

最终 `hashlib.sha256(";".join(parts).encode("utf-8"))`；`_sha256_file` 遇 `OSError` 返回 `"-"`（图片被删时不崩，只是退化为不复用）。

**渲染流程改造：**

- `_render_segment(...)` 新增 `video_only: bool = False`：为 `True` 时不加音频输入、不建音频链、`-map [video_label]` + `-an` 且不带 `-c:a`；
- `render_timeline(...)` 新增 `video_encoder="auto"`、`enable_segment_cache=True`；
- `_encode_segments(encoder)` 内每段算 `seg_hash`：命中则 `os.utime(cache_file, None)`（刷新访问时间给 LRU 用）且**零编码**；未命中写 `{seg_hash}.tmp.mp4` 后 `os.replace` 原子落盘，异常时 unlink tmp 再 raise；
- `_link_or_copy(cache_file, seg_out)` 在 `work_dir` 留一份硬链接（跨文件系统自动退化为复制）；
- `_finalize(produced)`：缓存链路写 `cache_dir/v_list.txt`（相对文件名 `seg_v_{name}.mp4`）→ concat + `-i master_audio_path` → `-map 0:v -map 1:a -c:v copy -c:a aac -b:a 192k -ar/-ac -t total_s -movflags +faststart`。**音轨母带一次性编码**，不逐段编码音频——这是缓存能跨段复用的前提；
- 关闭缓存时走老链路（段自带音频，`-c copy` concat），行为与 v4.50 一致；
- 结束后 `_prune_segment_cache(cache_dir, keep=segment_paths)`：按 `st_atime` 升序淘汰，`keep` 集合永不删，`len <= limit` 直接返回 `[]`；
- 成片为空 → `raise RenderError(f"成片未生成或为空文件：{out_path}")`。

**母带与音频链未变**：`amix` + `alimiter` 仍在草稿/正式共用（v4.52 才对草稿单独优化 loudnorm）。

### 3.7 Part 7 —— 收尾 commit `0a91868`

**① 归档清理补上分段缓存。** `core/manifest.py` 新增 `SEG_CACHE_DIR_NAME = "_seg_cache"`（与 `stages.s7_renderer._SEG_CACHE_DIR_NAME` 字面量一致，core 不反向依赖 stages）；`archive_episode_keep_video` 在 `shutil.rmtree(out_dir / "_work")` 之后追加 `shutil.rmtree(out_dir / SEG_CACHE_DIR_NAME, ignore_errors=True)`。不收的话，归档后每话还留几十 MB 分段。

**② 可回收口径对齐。** `web/server.py` 的 `episode_disk_metrics` 增加 `reclaimable += dir_size(episode_dir / "07_out" / SEG_CACHE_DIR_NAME)`，docstring 从「不算可回收」改为「计入可回收字节，与前后端口径一致」——归档会删它，那它在归档前就是可回收的，磁盘面板的数字必须与归档行为说同一件事。

**③ 章节并发接入配置页。** `ConcurrencyConfig.s4_chapters` 加约束 `Field(default=4, ge=1, le=16)`；`ConfigUpdateRequest` 新增 `s4Chapters`，PUT 时 `if not 1 <= chapters <= 16: raise HTTPException(400, detail="s4Chapters 必须在 1~16 之间（默认 4）")`；`_config_payload` 回显。链路：`GET/PUT /api/config` → `App.tsx` 的 `FALLBACK_CONFIG.s4Chapters = 4` → `types/studio.ts` → `ConfigDictView.tsx` 新增「并发设置（Stage 4B）」分组 + 1~16 输入框 → `job_runner._resolve_chapter_concurrency(runner)`（`getattr` 逐层取，异常返回 `None` 走默认）→ `run_stage4(..., chapter_concurrency=...)` → `write_episode_script`。

## 四、验收与测试覆盖

### 4.1 `backend/tests/test_patch_v451_s7_encoder_cache.py`（22 例）

模块 docstring 声明三块：探测/回退/缓存、`_build_video_encode_args` 三编码器形状、真跑 ffmpeg 的增量缓存；并明确「测试机无硬件编码器也能跑」——所有硬件分支都靠替换 `_encoder_probe` 模拟。

**探测与回退（8 例）**

- `test_auto_falls_back_to_libx264_when_all_probes_fail`：返回 `libx264`，`probed == ["h264_videotoolbox","h264_nvenc","libx264"]`（候选顺序固定）。
- `test_explicit_hardware_encoder_falls_back_with_warning`：`resolved == "libx264"`，stderr 含「警告」与 `h264_videotoolbox`。
- `test_explicit_libx264_skips_probe`：直接返回，不探测。
- `test_auto_prefers_videotoolbox_when_probe_passes`：`probed == ["h264_videotoolbox"]`（首个成功即停）。
- `test_probe_result_is_cached_per_ffmpeg_and_preferred`：第二次同参数不再探测。
- `test_probe_mechanism_failure_falls_back_without_raising`：探测机制失效时不抛异常、回退 + 告警。
- `test_libx264_probe_failure_raises`：`RuntimeError`（唯一允许抛的路径）。
- `test_detect_video_encoder_on_real_machine`：结果 ∈ 三种之一。

**参数形状（6 例）**

- `test_libx264_args_match_legacy_parameters`：含 `-c:v libx264 -pix_fmt yuv420p -preset medium -b:v 3500k -minrate 2500k -maxrate 5500k -bufsize 7000k -x264-params aq-mode=3`，**无** `-crf` —— 这条守着"升级不改变历史画质"。
- `test_libx264_args_use_crf_when_no_bitrate`：`-crf 20` 且无 `-b:v`。
- `test_videotoolbox_args_never_carry_x264_only_flags`：含 `-profile:v high -allow_sw 1`，无 `-preset/-x264-params/-crf`（这三者在 videotoolbox 上会直接报错）。
- `test_videotoolbox_uses_qscale_without_bitrate`：`-q:v 65`、无 `-b:v`。
- `test_nvenc_args_use_its_own_preset_and_rate_control`：`-preset p4 -rc vbr -cq 19`。
- `test_unknown_encoder_falls_back_to_libx264`。

**缓存与集成（8 例）**

- `test_prune_segment_cache_removes_least_recently_used`：`removed == files[:3]`。
- `test_prune_keeps_protected_files`：旧文件保留、新文件被删。
- `test_segment_cache_limit_constant`：`_SEG_CACHE_MAX_FILES == 160`。
- `test_second_render_hits_segment_cache_entirely`：6 场景切 2 段；`len(cached) == 2`，第一轮 `first_round_calls == 2`，第二轮 `_count_video_only_segment_calls(calls) == 0`。
- `test_changing_one_scene_motion_reencodes_only_its_segment`：只改第 2 段运镜 → 只重编 1 段；`second_round_hashes[0] != first_round_hashes[1]`，缓存文件 2→3，旧第 2 段缓存仍在；第 1 段 `st_mtime` 被 `os.utime` 刷新（LRU 生效）、第 2 段旧缓存未动（未被误命中）。
- `test_render_episode_keeps_cache_and_clears_work_dir`：`_work` 被清空、`_seg_cache` 留存 2 个分段 —— 这条直接守着铁律 5。
- `test_hardware_encoder_failure_falls_back_to_libx264`：stderr 里「整轮降级」只出现 1 次；`seen` 里 videotoolbox 1 次、libx264 2 次（**不逐段重试**）。
- `test_videotoolbox_render_produces_playable_video`：`abs(duration_ms - timeline.total_duration_ms) <= 300`。

### 4.2 `backend/tests/test_patch_v451_sync_and_throughput.py`（8 例）

四组：S3 批窗、S4 抢跑回拉、S4B 并发与局部重试、S7 编码与缓存。

**S3 批窗**

- `test_batch_window_keeps_main_images_first_with_panel_anchors`：`_image_sizes(message) == [MAIN, MAIN, NEIGHBOR]`（主图在前）、`_panel_anchors(message) == ["p_001","p_002"]`、最后一张图的文本标签 `startswith("【仅作参考的前格")`、模型若误把参考格写进输出则 `"p_000" not in result`、`"p_001" in result`、`"p_002" not in result`（缺失格交外层补抽，不被下标硬塞）。

**S4 抢跑回拉**

- `test_repair_isolated_lookahead_beats_pulls_back_the_single_runner`：对照组钳制后 `naive[2]["target_panel_ids"][0] == "p_003"`（连锁前推）；回拉后 `beats[1]["target_panel_ids"] == ["p_002"]`，`beats[2]` / `beats[3]` 首格仍为 `p_002`（不误伤后续句），日志非空。

**S4B 并发与局部重试**

- `test_stage4b_runs_scenes_concurrently_and_retries_only_failing_scene`：`client.max_active >= 2`（真并发）；`len(client.scene_requests) == 4`（3 幕 + 只重跑第 2 幕）；重跑候选范围 `first <= "panel_021"`、`last >= "panel_011"`；重跑轮**不含**第 1/3 幕的候选分镜。
- `test_stage4b_single_scene_exception_does_not_kill_the_episode`：同样 4 次请求，整话仍产出 `script.beats`。

**S7 编码与缓存**

- `test_hardware_encoder_auto_falls_back_to_libx264_and_args_are_encoder_safe`：`detect_video_encoder("ffmpeg","auto") == "libx264"` 且探测调用含两个硬件名；显式 libx264 时 `probe_calls == []`；显式 videotoolbox 失败 → 回退 + 告警；`crf_args[-2:] == ["-crf","17"]`；videotoolbox 前缀 8 项逐一断言、无 x264 专属参数、`vt_args[-2:] == ["-q:v","65"]`；nvenc 前缀 8 项断言。
- `test_segment_cache_second_pass_is_all_hit`：缓存文件名 `re.fullmatch(r"seg_v_[0-9a-f]{64}\.mp4")`（SHA256 全hex）；第一遍有 `-an` 调用；第二遍 `-an` 调用为 `[]`。
- `test_config_api_exposes_and_persists_s4_chapters`：GET 默认 `s4Chapters == 4`；PUT 8 → 回显且 `saved["concurrency"]["s4_chapters"] == 8`；`0` 与 `17` 均 400 且不写盘。
- `test_stage4b_honors_chapter_concurrency_override`：`chapter_concurrency=1` → `client.max_active == 1`（可退回串行）。

### 4.3 既有测试同步（3 个文件，均为契约变更带来的必然改写）

- `backend/tests/test_patch_v422_qwen37_vision.py`（+38/−11 量级）：新增两个提取辅助 —— `_panel_anchors(message)` 遍历消息 content，对每张 `image_url` 回溯最近的 text 分片，用 `re.search(r"【待抽取面板 \d+/\d+：\`(p_\d{3})\`", prev_text)` 收集锚点；`_last_image_label(message)` 取最后一张图之前紧邻的文本标签。断言从"图的数量/顺序"升级为"每张主图前有正确 panel_id 锚点、最后一张前的标签是参考前格说明"。
- `backend/tests/test_patch_v419_context_and_scenes.py`（+23/−11 量级）：新增 `_chapter_story_section(prompt)`，按 `【已定稿的故事正文（唯一主干，严禁篡改）】` ~ `【本话的故事全文（供上下文参考，禁止从中另起炉灶）】` 切片；原断言 `_PROSE_ONE in scene_one_prompts[0]` / `_PROSE_TWO not in ...` 改为对**切片后**的本章正文段断言。原因写在 docstring 里：v4.51 起 4B 提示词额外带一段「上一句解说的结尾（用于衔接，不要重复）」（并发拆拍时用上一章正文尾部做确定性衔接），那一段**允许**出现上一章正文片段；用例要护的是"本章正文段不被别章串味"，所以必须按段切片，否则会误报。
- `backend/tests/test_s4_scriptwriter.py`：重试粒度的断言收窄为**单幕**（原来断言"整话重跑"，现在断言只重跑出错那一幕）。这是 Part 4 局部重试的直接镜像。

另在收尾 commit `0a91868` 中：

- `backend/tests/test_patch_v411_archive_cleanup.py`：装置里补 `_seg_cache/seg_v_0123456789abcdef.mp4` 残留；`test_archive_clears_intermediates_and_merges_hardlinks` 增加 `assert not (ep_dir / "07_out" / SEG_CACHE_DIR_NAME).exists()`；新增 `test_seg_cache_counts_as_reclaimable_and_disappears_after_archive`（归档前 `reclaimable_bytes >= seg_cache_bytes`；`POST /api/episodes/{id}/cleanup-intermediates` 后目录消失且 `reclaimable_bytes == 0`）。
- `backend/tests/test_patch_v451_sync_and_throughput.py` 追加 55 行：补上 `s4Chapters` 的 GET/PUT/400 边界与 `chapter_concurrency=1` 回退串行两条 —— 即上文 4.2 的后两例。


### 4.4 提交自述的验证结果

`77e084c`：`pytest` 1451 passed、ruff 全过、`npx tsc --noEmit` 0 错、`npm run build` 成功。
`0a91868`：`pytest -n auto --dist loadfile` 1454 passed（+3 条归档/口径用例）、ruff 全过、tsc 0 错、build 成功。

## 五、兼容性与回滚

**后端兼容性**

- `ConcurrencyConfig.s4_chapters` 有默认值 4 且 `ge=1, le=16`；`write_episode_script` / `run_stage4` 的 `chapter_concurrency` 默认 `None`，不传即走 `ConcurrencyConfig()` 默认值。传 1 可完全退回串行的墙钟行为。
- `RenderConfig.video_encoder = "auto"` 与 `enable_segment_cache = True` 均为**带默认值的新字段**；`render_episode` 用 `getattr(..., default)` 读取，老配置对象不炸。要退回 v4.50 行为：`video_encoder="libx264"` + `enable_segment_cache=False`，此时渲染链路与 v4.50 逐条等价（含 `-c copy` concat）。
- 编码器探测结果按 `(ffmpeg_bin, preferred)` 进程内缓存；同一进程内升级 ffmpeg 后需重启服务或调用 `reset_video_encoder_cache()`。
- `_seg_cache` 是**新增目录**，不在任何既有清单里；老话次目录没有它，`_prune_segment_cache` 与 `dir_size` 对不存在路径返回 0/空，无副作用。
- 4B 进度协议沿用 v4.49 的 `batch_index` 单调契约，本补丁只改并发与重试粒度，不改协议。

**数据/磁盘影响**

- 分段缓存上限 160 个文件（`_SEG_CACHE_MAX_FILES`），单话约几十 MB；归档与 `cleanup-intermediates` 都会清它，磁盘面板把它计入可回收。
- 缓存哈希含 `_SEG_HASH_VERSION`，未来若修改哈希构成，升版本号即可让旧缓存自然失效，无需写清理脚本。

**回滚方式**

1. **只回滚画质风险**：`video_encoder` 设 `"libx264"`、`enable_segment_cache` 设 `false`，代码不用动。
2. **回滚 S3 批窗**：把参考前格缩略图移回主图之前、删除 `clean_panels` 过滤 —— 会精确复现痛点 ①。`test_batch_window_keeps_main_images_first_with_panel_anchors` 会红。
3. **回滚 S4 并发**：`s4_chapters` 设 1（配置页或 API），保留 `_chapter_handoff_tail` 仍然正确（串行时它就是"上一幕定稿尾巴"，语义不变）。
4. **回滚 S4B 局部重试**：`_map_alignment_errors_to_plans` 返回全量集合即可退回"整话重跑"。
5. **整体回滚**到 `dd1d53b` 需要同时回滚 2 个 commit 的 25 处改动、新增 2 个测试文件，以及被改写的 4 个既有测试文件（`test_patch_v411_archive_cleanup.py` 的归档断言与 v4.52 的 `_draft` 断言**互相独立**，可单独回滚）。注意 `_seg_cache` 若已在产出目录存在，回滚后不会被清理，需手工删或跑一次归档。
