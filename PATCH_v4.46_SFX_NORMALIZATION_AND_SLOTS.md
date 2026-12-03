# PATCH v4.46 —— 音效库标准化清洗 + 16 槽位扩充 + Stage 7 时长护栏

- 基线提交：`7839b09`（PATCH v4.45）
- 变更规模：1 个 commit `92ef062`，59 个文件 +2136 / −244（其中 24 个音效素材二进制重写、`SOURCES_CC0.json` 425 行；Python 新增 `sfx_normalizer.py` 595 行 + `normalize_sfx_assets.py` 208 行；后端改动 5 个文件、前端 3 个）
- 验收命令：`cd backend && .venv/bin/python -m pytest -n auto --dist loadfile` · `cd backend && /opt/homebrew/bin/ruff check src tests` · `npx tsc --noEmit` · `npm run build`

---

## 一、为什么做这个补丁

v4.45 前的音效链路有三个各自独立、但都会直接毁掉成片的问题：

| 症状 | 根因 | v4.46 的修法 |
| :--- | :--- | :--- |
| 敲一下桌子的「boom_hit」在成片里响了 6 秒，盖住解说 | 曲库只登记 key 与素材路径，**没有时长上限**；抓下来的 CC0 素材本身是长段录音 | 三档包络（transient / loop_cue / transition）定义裁剪上限，标准化脚本把每条素材裁到上限内 |
| 同一个素材在库里「听着响」、渲进成片却「听着小」，`clock_tick` 只有 −26.8 LUFS | 归一靠 ffmpeg `loudnorm` 单遍线性模式，短素材电平提不上去 | 改为「测量 → 按实测差值补增益 → 逐轮复测收敛」的闭环，配 `alimiter` 防削波 |
| 曲库只有 24 条，新分镜要的「闪回铃」「紧张铺垫」「档案翻页」全落空 | 槽位不足 | 扩到 40 条（旧 24 条 key 与顺序语义不变），每条声明包络档位 + 兜底 key |
| 素材偏长时成片里 SFX 一直响到下一个镜头 | S7 拼接链只做 `adelay`，没有任何 `atrim` | S7 加硬上限：行内 1500ms、Beat 级 2400ms，并带 180ms 淡出 |

---

## 二、铁律

1. **旧 key 不许动**：`SFX_CUE_KEYS` 前 24 条的名称与顺序语义完全不变，新增 16 条只追加在尾部；所有旧工程里的 `[sfx:key]` 与 `sfx_suggestions` 读回后仍能解析。
2. **曲库是唯一权威**：S4 提示词里的候选音效、服务端校验、S7 渲染预热都从 `get_effective_sfx_catalog()` 取，不允许任何一处硬编码音效名。
3. **素材落盘前必须过标准化**：上传 / 新建 / 重算三条入口统一走 `normalize_sfx_audio`，不做「先存原样、以后再说」。
4. **时长护栏是兜底而非唯一防线**：标准化负责把素材裁到上限内，S7 的 `atrim` 负责挡住用户自建或事后替换的长素材。
5. **体检只报不改**：`probe_sfx_health` 只产出 `warnings`（`too_long` / `too_short` / `too_quiet` / `clipping_risk`），不自动改写已入库素材。

---

## 三、实现细节

### Part 1：`backend/src/core/sfx_normalizer.py`（新增，595 行）

**包络档位**（决定裁剪上限、淡入淡出与头部保留）：

| 常量 | 档位 | 时长上限 | 淡出 | 头部 |
| :--- | :--- | ---: | ---: | ---: |
| `ENVELOPE_TRANSIENT = "transient"` | 瞬态打击 | 1400 ms | 120 ms | 3 ms |
| `ENVELOPE_LOOP_CUE = "loop_cue"` | 节奏信号 | 2400 ms | 220 ms | 10 ms |
| `ENVELOPE_TRANSITION = "transition"` | 转场 | 2000 ms | 180 ms | 5 ms |

`ENVELOPE_PROFILES` 以三元组形式持有上述参数，`DEFAULT_ENVELOPE_PROFILE = ENVELOPE_TRANSIENT`。

**目标电平**：`TARGET_LUFS = -16.0`、`TARGET_TRUE_PEAK = -1.5`、`OUTPUT_SAMPLE_RATE = 44100`、`OUTPUT_CHANNELS = 2`；编码参数按后缀分派 `_CODEC_ARGS_BY_SUFFIX`（`.wav → pcm_s16le`、`.mp3 → libmp3lame -b:a 192k`、`.m4a → aac 192k`、`.ogg → libvorbis 160k`）。测量链路固定 `_LOUDNORM_SAMPLE_RATE = 192000`（短素材先升采样再测，避免 EBU R128 门限把 0.4 秒的撞击判成静音）。`_LIMITER_LIMIT = 10 ** (-1.5 / 20)`（≈0.8414）、`_GAIN_CLAMP_DB = 18.0`、`_MIN_SILENCE_TRIM_S = 0.45`。

**体检阈值**：`HEALTH_LONG_MS = 2500`、`HEALTH_SHORT_MS = 350`、`HEALTH_QUIET_DB = -28.0`、`HEALTH_CLIP_DB = -0.3`。

核心函数：

- `_pre_chain(profile: str | None, *, source_duration_s: float | None = None) -> str`
  1. 源时长 ≥ `_MIN_SILENCE_TRIM_S` 时才加 `silenceremove=start_periods=1:start_silence=0.02:start_threshold=-45dB:detection=peak`（短素材加它会把整条吃掉）；
  2. `atrim=0:{cap_s}` + `asetpts=PTS-STARTPTS`；
  3. `afade=t=in:d={head_s}` + `afade=t=out:st={out_start_s}:d={fade_s}`，其中 `source_duration_s` 已知时 `usable_s = min(cap_s, max(0.05, source_duration_s))`、`fade_s = min(fade_s, max(0.03, usable_s * 0.35))`、`out_start_s = max(0.0, usable_s - fade_s)`，未知时退化为 `cap_s - fade_s`。
     这条压制是实测逼出来的：0.35 秒的脚步配 180ms 淡出，归一后 mean 从 −16.5 dB 掉到 −20.8 dB，等于白归一。
  **尾部不单独去静音**：规范只要求去前导静音；真实素材的尾音是衰减而非静音，按 −45 dB 反削会把「冲击 + 长衰减」型素材（拳击 1.32s、剑击 1.17s）削成 0.26~0.32s 的残渣，反被体检判成 `too_short`。尾部长度交给 `atrim` 上限 + `afade` 兜底。
- `_gain_filter(*, target_lufs: float, measured: dict[str, str] | None) -> str | None`：从 `measured` 取 `input_i`，算 `target - input_i` 并钳在 ±`_GAIN_CLAMP_DB` 内，产出 `volume={gain}dB,alimiter=limit=0.8414:attack=5:release=50:level=false`；`measured` 缺失、读不到 `input_i`、值为 `-inf` 或静音素材时返回 `None`，由调用方退回单遍动态 `loudnorm`。
  弃用 `loudnorm` 线性模式的原因：`clock_tick` 实测 `input_i=-26.79`、`input_tp=-2.48`，线性模式最多只能提约 1 dB，归一后仍是 −25.79 LUFS——短素材根本提不上来。
- `_refine_loudness(path, *, target_lufs, passes=2)`：每轮重测、残差 > 1 dB 才继续；实测 `clock_tick` 从 −26.8 收敛到 −20.2，`page_turn` 停在 −18.6（已到淡出与静音裁剪的物理下限，不再追）。
- `normalize_sfx_audio(src, dst, *, category_profile=DEFAULT_ENVELOPE_PROFILE, target_lufs=TARGET_LUFS, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", timeout_s=120.0) -> bool`：
  1. `_probe_duration_s` 取源时长；
  2. `_pre_chain` 生成裁剪链；
  3. `_measure_loudnorm`（第一遍只测不写，`aresample=192000` 后 `loudnorm=...:print_format=json`，从 stderr 解析 JSON）；
  4. `_gain_filter`；测量失败则退 `_measure_mean_volume` 用 `mean_volume` 兜底；
  5. `_write_normalized(src, dst, chain, ...)` 统一 `-ar 44100 -ac 2`；
  6. `_refine_loudness` 收敛。
  任一步失败退「单遍动态 `loudnorm=linear=false` + `alimiter`」的保底链路，保证接口不返回 500。
- `probe_sfx_health(path, *, ffmpeg_bin, ffprobe_bin) -> dict`：返回 `duration_ms` / `mean_volume_db` / `max_volume_db` / `lufs` / `sample_rate` / `warnings`；`warnings` 取值 `missing`（文件不存在）、`probe_failed`、`too_long`、`too_short`、`too_quiet`、`clipping_risk`。
- `ffmpeg_available(ffmpeg_bin) -> bool`：供脚本与接口做前置判断。

### Part 2：`backend/src/core/normalize.py` —— 曲库扩到 40 条

- `SFX_CUE_KEYS`：24 → 40。新增 16 个（顺序固定）：`flashback_chime` / `tension_riser` / `deep_impact` / `record_scratch` / `sparkle_ding` / `heartbeat_fast` / `heel_footstep` / `typing_msg` / `cup_clink` / `door_lock` / `paper_rustle` / `rain_window` / `sword_draw` / `heavy_thud` / `crowd_gasp` / `wind_howl`。
- `SFX_CUE_CATALOG` 每条新增 `envelope_profile` 字段；旧 24 条一并补齐：`heart_thump` / `thunder` / `applause` / `clock_tick` / `car_horn` / `phone_ringing` / `phone_vibrating` / `phone_call` / `phone_unavailable` → `loop_cue`；`door_open` / `footstep` / `cloth_rustle` / `whoosh` → `transition`；其余（`gasp` / `door_slam` / `slap` / `punch` / `sword_clash` / `boom_hit` / `crash` / `glass_shatter` / `page_turn` / `camera_shutter` / `phone_msg`）→ `transient`。
- 新增 16 条全部带 `fallback_key`：`whoosh`（flashback_chime / record_scratch / wind_howl）、`heart_thump`（deep_impact / heartbeat_fast）、`boom_hit`（tension_riser / heavy_thud）、`phone_msg`（sparkle_ding / typing_msg）、`footstep`（heel_footstep）、`door_open`（cup_clink / door_lock）、`page_turn`（paper_rustle）、`thunder`（rain_window）、`sword_clash`（sword_draw）、`gasp`（crowd_gasp）。
- `get_effective_sfx_catalog` 的合并链识别 `overrides` 里的 `envelope_profile`；自定义条目缺省补 `DEFAULT_ENVELOPE_PROFILE`；`from core.sfx_normalizer import DEFAULT_ENVELOPE_PROFILE`（避免循环导入，模块级常量放在文件顶部）。模块文档串改为「内置（v4.46 起 40 条）」。

### Part 3：`backend/src/stages/s7_renderer.py` —— 渲染期时长护栏

```python
_SFX_MAX_PLAY_INLINE_MS = 1500   # 行内 [sfx:key]
_SFX_MAX_PLAY_BEAT_MS   = 2400   # Beat 级 sfx_suggestions
_SFX_PLAY_FADE_OUT_S    = 0.180
```

`sfx_inputs` 元组从 3 元 `(path, start, gain)` 扩为 4 元 `(path, start, gain, source)`；拼接链时 `max_play_ms = 1500 if source == "inline" else 2400`，当素材时长 `> max_play_ms` 追加：

```
atrim=0:{trim_s:.3f},asetpts=PTS-STARTPTS,afade=t=out:st={trim - fade:.3f}:d={min(0.180, trim*0.5):.3f},
```

且必须插在 `alimiter` **之前**——否则淡出后的尾巴会被限幅器重新抬回来。`source` 由调用点区分：行内标签走 `inline`，Beat 级建议走 `beat`。

### Part 4：服务端接口（`backend/src/web/server.py`）

- 模型字段：`SfxUploadRequest.envelope_profile: str = ""`、`SfxCreateRequest` / `SfxUpdateRequest` 同步加该字段。
- `_SFX_HEALTH_CACHE: dict[(path, mtime, size), dict]` + `_sfx_health_report(path, ffmpeg_bin)`：以「路径 + 修改时间 + 文件大小」为键，素材替换后自动失效。
- `_sfx_envelope_profile(sfx_key)`：内置条目读 catalog，自定义条目读 overrides，都没有则 `DEFAULT_ENVELOPE_PROFILE`。
- `_sfx_preprocess_audio(src, dst, *, ffmpeg_bin, profile)`：改为调 `normalize_sfx_audio`（v4.45 前是单遍 loudnorm）。
- `_sfx_store_uploaded_audio(..., profile=None)`、`_remember_sfx_envelope_profile(key, profile)`：自定义写条目、内置写入 `overrides`。
- `_sfx_library_payload` 每条输出 `envelope_profile` / `mean_volume_db` / `max_volume_db` / `lufs` / `warnings`。
- 新建 / 更新接口遇到非法档位返回 400：`不是合法的音效类型：{value}`。
- 新增 `POST /api/sfx-library/{sfx_key}/normalize`：`sfx_key == "all"` 时逐条重整（跳过 missing），逐 key 返回 `normalized: bool` 与 `reason`（`missing` / `ffmpeg_failed` / `write_failed`），成功时清 `_SFX_DURATION_CACHE` 与 `_SFX_HEALTH_CACHE`，顶层返回 `normalized` 明细与 `message`「已标准化 N 条音效」。

### Part 5：`backend/scripts/normalize_sfx_assets.py`（新增，208 行）

一次性把 `backend/assets/sfx/` 下的既有素材全部重整：

- `--dry-run` 只打印计划；`--only page_turn,thunder` 只处理指定 key。
- 按 `SFX_CUE_CATALOG` 的 `envelope_profile` 选档位，按 `.wav → .mp3 → .m4a → .ogg` 的顺序找素材源文件。
- 重整后**删除旧扩展名文件**，回写 `SOURCES_CC0.json`（追加 `normalized: true` 与实测 `duration_ms` / `lufs`），保证 JSON 与磁盘一致。
- 配套 `backend/scripts/fetch_cc0_sfx.py` 的 `footstep` 搜索词改为 `("footsteps walking", "footsteps on floor", "walking steps")`：原来抓到的 0.35 秒单步太短，换 2~3 步连续脚步（约 1.0 秒）后脚步不再像「点一下鼠标」。

实测回写结果：24 条全部 `normalized: true`，时长 531–2400 ms，LUFS −17.87 ~ −15.86（与原 `punch` / `sword_clash` / `footstep` 三条过短素材一起替换）。

### Part 6：前端（`src/`）

`src/components/SfxLibraryView.tsx`：

- `ENVELOPE_PROFILES = ['transient', 'loop_cue', 'transition']`，中文标签「瞬态打击（≤1.4s）/ 节奏信号（≤2.4s）/ 转场（≤2.0s）」。
- `WARNING_LABELS = {too_long: '偏长', too_short: '偏短', too_quiet: '音量偏低', clipping_risk: '削波风险'}`，条目卡片显示体检告警标签。
- 顶部「全部标准化」按钮（Wand2 图标）→ 调 `all` 接口，逐条列出失败原因；单条卡片另有「标准化」按钮。
- 新建 / 编辑表单加「音效类型（决定自动裁剪上限）」下拉，默认随所选 key 的 catalog 档位。

`src/api/studioApi.ts`：新增 `normalizeSfxAsset(sfxKey)`，`uploadSfxAsset(..., envelopeProfile?)`。`src/types/studio.ts`：新增 `SfxEnvelopeProfile` 类型与 `envelope_profile` / `mean_volume_db` / `max_volume_db` / `lufs` / `warnings` 字段。

### 改动文件清单（除素材二进制外）

| 文件 | 规模 | 职责 |
| :--- | ---: | :--- |
| `backend/src/core/sfx_normalizer.py` | 新增 595 | 三档包络 + 测量增益闭环 + 体检 |
| `backend/scripts/normalize_sfx_assets.py` | 新增 208 | 存量素材批量清洗与 JSON 回写 |
| `backend/src/web/server.py` | +253 | 档位字段、体检缓存、标准化接口 |
| `backend/src/core/normalize.py` | +118 | 曲库 24 → 40、档位与兜底 key |
| `backend/src/stages/s7_renderer.py` | +30 | 1500 / 2400ms 护栏与淡出 |
| `backend/scripts/fetch_cc0_sfx.py` | +3 | footstep 搜索词换连续脚步 |
| `src/components/SfxLibraryView.tsx` | +162 | 档位下拉、标准化按钮、告警标签 |
| `src/api/studioApi.ts` / `src/types/studio.ts` | +41 | 接口与类型 |
| `backend/assets/sfx/*` + `SOURCES_CC0.json` | 24 个音效 + 425 行 JSON | 素材重写与实测元数据 |

---

## 四、验收与测试覆盖

测试文件 `backend/tests/test_patch_v446_sfx_normalization.py`（476 行，14 例），四组：

**曲库结构（4 例）**
- `test_catalog_expands_to_40_with_legacy_keys_kept`：`len(SFX_CUE_CATALOG) == len(SFX_CUE_KEYS) == 40`，`LEGACY_24_KEYS` 与 `NEW_16_KEYS` 都是子集。
- `test_every_entry_declares_a_known_envelope_profile`：每条 `envelope_profile in ENVELOPE_PROFILES`。
- `test_new_keys_resolve_to_declared_fallback`：16 个新 key 的 `fallback_key` 存在且本身在 catalog 内。
- `test_effective_keys_expose_new_slots`：`get_effective_sfx_catalog()` 暴露全部 40 个 key。

**标准化（2 例）**
- `test_normalize_audio_caps_long_material`：6 秒素材按 `loop_cue` 档重整后 `_probe_duration_ms <= 2450`，`warnings` 为空，`-18.0 <= lufs <= -14.0`。
- `test_probe_flags_overlong_material`：未标准化的 6 秒素材 `probe_sfx_health` 返回 `too_long`。

**API（4 例）**
- `test_library_items_expose_health_fields`：`/api/sfx-library` 的 items 数 == catalog 长度，每条含 `envelope_profile` / `mean_volume_db` / `max_volume_db` / `warnings`。
- `test_normalize_endpoint_rejects_unknown_key`：未知 key → 400/404。
- `test_normalize_endpoint_all_reports_missing`：`all` 在素材缺失时仍返回 200，逐 key `normalized=False`、`reason="missing"`。
- `test_normalize_endpoint_rewrites_single_asset`：单条 6 秒 `thunder.wav` 重整后 ≤ 2450ms。

**S7 护栏（4 例）**
- `test_inline_sfx_chain_is_trimmed_at_1500ms`：filter_complex 同时出现 `atrim=0:1.500`、`asetpts=PTS-STARTPTS`、`afade=t=out:st=1.320:d=0.180`。
- `test_beat_sfx_chain_is_trimmed_at_2400ms`：`atrim=0:2.400`、`afade=...st=2.220:d=0.180`。
- `test_short_sfx_is_not_trimmed`：短素材链里没有 `atrim`。
- `test_rendered_inline_sfx_silences_after_cap`（slow）：真渲染后 1.8~6.0 秒区间峰值 < −60 dB，0~1 秒区间 > −40 dB——证明护栏在成片里真的生效，不只是滤镜串对。

**交付验证**：`pytest -n auto --dist loadfile` 全绿；`ruff check src tests` → All checks passed；`npx tsc --noEmit` 零错误；`npm run build` 通过。

---

## 五、兼容性与回滚

**兼容性**

- 旧 24 个 key 不变、顺序不变，`[sfx:key]` 旧剧本无需迁移；新增 16 条只影响「可选项」。
- `SFX_CUE_CATALOG` 新增的是**必填字段**：任何外部代码若自行构造 catalog 条目（测试夹具、第三方 overrides），必须补 `envelope_profile`，否则 `get_effective_sfx_catalog` 会用 `DEFAULT_ENVELOPE_PROFILE` 兜底。
- 素材文件被就地替换（mp3 → wav 等）：依赖文件名硬编码的脚本会失效，应统一走 `resolve_sfx_asset_path`。
- `sfx_inputs` 元组多了第 4 个元素 `source`：S6/S7 之间的内部协议变化不影响落盘产物，但任何外部直接构造该元组的代码需要同步。
- 已渲染成片不重跑则不受影响；重跑 S7 会让长音效被截到 1.5s / 2.4s，**这是预期行为**。

**回滚**

```bash
git revert 92ef062 --no-commit
```

局部回滚边界：

- 只要「不裁音效」：删 `s7_renderer.py` 的 `atrim` 追加分支即可，标准化链路与曲库扩充可保留。
- 只要「旧曲库」：把 `SFX_CUE_KEYS` 截回前 24 条并同步 `SFX_CUE_CATALOG`；已上线的 16 个 key 的剧本会落到 `fallback_key`。
- 素材二进制已提交在仓库内，`git revert` 会一并还原；若只想还原素材、保留代码，用 `git checkout 7839b09 -- backend/assets/sfx/`。

**已知限制**

- 标准化后 `clock_tick` 仍只到 −20.2 LUFS：素材本身是极短衰减音，再提会削波；这类「物理上就轻」的素材靠 S7 的 `gain` 参数在混音时单独补。
- 体检阈值（2500 / 350 ms）是经验值，不区分档位；`loop_cue` 档允许到 2400ms，因此 2400~2500ms 的 loop_cue 不会报 `too_long`。
- 包络档位只控制「裁剪上限与淡入淡出」，不控制音色；同一档位内的素材响度一致性靠归一闭环，不保证听感等价。
