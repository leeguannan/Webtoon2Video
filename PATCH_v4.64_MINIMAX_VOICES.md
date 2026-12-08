# PATCH v4.64 —— MiniMax 普通话 58 音色全量补齐 + 账户克隆音色动态同步

- 基线提交：`59c9aca`（`PATCH v4.63`）
- 涉及范围：`backend/src/providers/tts_minimax.py`、`backend/src/web/server.py`、`backend/src/web/routes/tts_media.py`、`backend/scripts/init_voice_samples.py`（数据）、`backend/assets/voice_samples/minimax/`、前端音色选择器与配置/配音面板、回归测试
- 验收命令：

      cd backend && ruff check src tests scripts/init_voice_samples.py
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

当前系统内 MiniMax TTS 默认合成模型为 `speech-2.8-hd`，但音色库存在两处明显缺口：

| 问题 | 现状 | 本补丁对策 |
| :--- | :--- | :--- |
| **系统音色只收录约一半** | `MINIMAX_VOICES` 仅硬编码 28 条，官方中文普通话系统音色（共 58 条，含大量古风、青年、幼童、播报、反派、长辈声线）缺少 30 条 | 以线上 `POST /v1/get_voice` 实测为准，补齐全部 58 条并配齐中文标签与本地试听样例 |
| **动态拉取与克隆音色未打通** | `tts_minimax.py` 早已实现 `fetch_minimax_voices()`，但 `web/` 与前端从未调用，控制台克隆的音色只能手输 ID | 新增 `POST /api/tts/voices/sync` 与前端「同步账户/克隆音色」按钮，安全合并进音色下拉清单 |

四条硬约束：

1. **严禁凭记忆猜 `voice_id`**：所有新增 ID 均先在本机用真实 `MINIMAX_API_KEY` 请求 `POST /v1/get_voice` 后逐条核验。
2. **默认配置零破坏**：`DEFAULT_MODEL = "speech-2.8-hd"`、`DEFAULT_VOICE = "Chinese (Mandarin)_Radio_Host"` 不变，既有 28 条 `voice_id` 一字不改。
3. **常规 `GET` 接口离线确定性**：同步只走显式 `POST`，结果存进程内缓存，页面加载与离线单测不受影响。
4. **验收确认前不 commit / push**。

---

## 二、真机音色核查流程（先查后写）

用 `backend/.venv/bin/python` 加载仓库根 `.env` 的 `MINIMAX_API_KEY`，直连 `POST https://api.minimaxi.com/v1/get_voice`（body `{"voice_type": "all"}`）。

**实测结果（2026-12-08）**：

- HTTP `200`，`base_resp = {"status_code": 0, "status_msg": "success"}`；
- `system_voice` **327** 条，`voice_cloning = 0`，`voice_generation = 0`；
- 前缀分布：`Portuguese_` 73、`Korean_` 49、`Spanish_` 47、`Japanese_` 15、`Indonesian_` 9、`Russian_` 8、`Cantonese_` 6、`English_` 6……

**58 条普通话口径**：

- `Chinese (Mandarin)_*` —— 26 条；
- 无语言前缀的拼音系 / 中文名音色 —— 32 条；
- **排除**：24 个外语/粤语前缀（`Cantonese_` / `English_` / `Japanese_` / `Korean_` / `Spanish_` / `Portuguese_` / `Russian_` / `French_` / `Italian_` / `Thai_` / `Polish_` / `Romanian_` / `German_` / `czech_` / `finnish_` / `hindi_` / `Dutch_` / `Arabic_` / `Turkish_` / `Ukrainian_` / `Greek_` / `greek_` / `Indonesian_` / `Vietnamese_`），以及 11 条无前缀但实测为英文的彩蛋音色（`Arnold` / `Attractive_Girl` / `Charming_Lady` / `Charming_Santa` / `Cute_Elf` / `Grinch` / `Rudolph` / `Santa_Claus` / `Serene_Woman` / `Sweet_Girl` / `greek_male_1a_v1`）。

> 注意 `Robot_Armor`（机械战甲）`voice_name` 为中文，**属于**普通话音色，已收录。

既有 28 条全部在候选内（`既有 - 候选 = []`），因此**新增 30 条**。

---

## 三、后端改造

### 3.1 静态音色目录扩展（`backend/src/providers/tts_minimax.py`）

- `MINIMAX_VOICES`：28 → **58** 条，每条纹丝合缝补齐 `id` / `name` / `gender` / `style` / `recommended_for`，童声另带 `age_group="child"`。
- 三个分组元组同步扩充，保持**两两互斥、并集等于全集**：

  | 元组 | 条数 |
  | :--- | :--- |
  | `MINIMAX_NARRATOR_VOICE_IDS` | 8 |
  | `MINIMAX_MALE_VOICE_IDS` | 25 |
  | `MINIMAX_FEMALE_VOICE_IDS` | 25 |

- 4 条童声：`clever_boy`（聪明男童）、`cute_boy`（可爱男童）、`cartoon_pig`（卡通猪小琪）、`lovely_girl`（萌萌女童）。
- **重名处理**：新增的 `Chinese (Mandarin)_Sweet_Lady` 与既有 `female-tianmei` 的中文名都是「甜美女声」，下拉会出现两个同名条目；把新增条目改名为「甜美淑女」（`voice_id` 与 `style` 不变，既有 28 条一字不改），`manifest.json` 同步更名。
- 新增 `NON_MANDARIN_VOICE_PREFIXES` 与 `is_mandarin_system_voice(voice_id) -> bool`：`Chinese (Mandarin)_*` 直接放行，命中外语前缀或英文彩蛋例外集则拒绝。
- 新增 `_merge_account_voices(data)`：把静态目录、接口返回的新增 `system_voice`、`voice_cloning` / `voice_generation` 克隆音色按 `id` 去重合并（纯函数，便于单测）。
- 新增 `fetch_minimax_account_voices(...) -> tuple[list[dict], str]`：`reason` 空串表示真拉到线上；非空是可读降级原因（`未配置 MiniMax API Key：…` / `MiniMax get_voice 返回 HTTP …` / `MiniMax get_voice 请求失败：…`）。原 `fetch_minimax_voices()` 变成只取 voices 的薄封装，签名与行为不变。

### 3.2 音色载荷与分类兜底（`backend/src/web/server.py`）

- `minimax_voice_options_payload()` 数据源改为「静态目录 + 进程内已同步音色」，按 `id` 去重且**静态条目元数据永远优先**。
- `category` 优先采用动态条目自带的 `cloned` / `system`，否则回退 `_minimax_voice_category(voice_id)`。
- `age_group` 读取条目自带值，缺省回退 `"adult"`（不再把童声硬编码成 adult）。
- `is_cloned` 正常输出；克隆音色无本地 `.wav` 时 `sample_ready=False`，前端只禁用试听，不报错。
- 新增缓存辅助：`get_synced_minimax_voices()` / `update_synced_minimax_voices()` / `clear_synced_minimax_voices()`：写入时丢弃空 ID、重复 ID 与静态已收录 ID。
- （收口补强见第九节）同步结果由「仅存进程内」升级为工作区落盘 + 启动恢复。

### 3.3 新增动态同步接口（`backend/src/web/routes/tts_media.py`）

`POST /api/tts/voices/sync`：

1. 调用 `fetch_minimax_account_voices()` 拉取最新音色；
2. 过滤：`category == "cloned"` 的克隆音色全收；`category == "system"` 且 `is_mandarin_system_voice()` 通过的新增普通话系统音色也收（外语 / 粤语一律挡掉）；
3. 写缓存并返回 `minimax_voices` / `synced_count` / `cloned_count` / `extra_system_count` / `degraded` / `reason`；未配置 Key 或网络异常时 `degraded=True` 且保留静态目录，**绝不抛 500**。

> **收口修订（第九节）**：这里的「先写缓存」原始实现有缺陷——降级时会用空列表清空上次同步结果，且 `base_resp` 错误码未被识别。第九节给出修正后的顺序（先判降级、成功才写）与工作区落盘。

`GET /api/tts/voices` 保持**零外网请求**（docstring 已注明），只返回静态目录与已缓存同步结果的合并视图。

---

## 四、前端改造

### 4.1 类型与 API

- `src/types/studio.ts`：`VoiceOption` 增加可选 `is_cloned?: boolean`。
- `src/api/studioApi.ts`：新增 `TtsVoicesSyncResponse` 接口与 `syncTtsVoices()`（`POST /tts/voices/sync`）。

### 4.2 分类与性别展示（`src/components/VoicePicker.tsx`）

- `CATEGORY_LABELS` 新增 `cloned: '克隆音色'`、`system: '其他系统音色'`；
- `CATEGORY_ORDER` 更新为 `['narrator', 'character', 'dialect', 'drama', 'male', 'female', 'cloned', 'system', 'other']`；
- 新增导出 `formatVoiceGender()`：`male → 男`、`female → 女`、`neutral → 中性`、其余（含 `unknown`）`→ 未标注`，修掉此前非 `male` 一律显示「女」的失真。

### 4.3 手动同步入口（`src/components/VoicePicker.tsx` / `SeriesTtsPanel.tsx` / `ConfigDictView.tsx`）

- 在 `VoicePicker.tsx` 内实现共用 `VoiceSyncButton`（`RefreshCw` 图标 + 旋转中状态 + 结果提示）。
- 作品配音面板（`SeriesTtsPanel`）与全局配置页（`ConfigDictView`）各挂一个；点击后即时用返回的 `minimax_voices` 刷新当前下拉，**不改变已选音色、不置 dirty**。
- 提示文案覆盖四种情况：降级（「同步未连通，已使用本地预设目录」）、有克隆音色、只有新增系统音色、无变化。
- `SeriesTtsPanel.tsx` 的角色音色标签同步改用 `formatVoiceGender()`，避免未标注性别的克隆音色错显为「女」。

---

## 五、试听样例补齐（`backend/scripts/init_voice_samples.py`）

       cd backend && .venv/bin/python scripts/init_voice_samples.py --provider minimax

增量执行（默认 `force=False` 自动跳过已有 28 条）：

    完成：新生成 30 个，跳过 28 个 → backend/assets/voice_samples/minimax

30 条全部成功、失败 **0**、`manifest.json` 与 58 条静态目录一一对应，`duration_ms` 均落在 1s~20s。新增样例随仓库分发。

---

## 六、测试与验收

### 6.1 更新既有契约测试（`backend/tests/test_patch_v34_minimax_tts.py`）

把写死 `28` / `5` / `11` / `12` 的断言改为引用清单长度（`len(MINIMAX_VOICES)` 等），结构契约（字段齐全、默认音色在列、三组互斥）原样保留，**64 passed**。

### 6.2 新增专项测试（`backend/tests/test_patch_v464_minimax_voices.py`，42 条）

| 分组 | 覆盖点 |
| :--- | :--- |
| 静态目录不变量 | 58 条、ID 唯一、**中文显示名唯一（防下拉重名）**、五必填字段非空、三组互斥且并集等于全集、默认音色不变、4 条童声 `age_group` / 性别正确定位、成年音色不带该字段 |
| 普通话判定 | `Chinese (Mandarin)_*` 收录；粤语 / 英语 / 日语 / 韩语 / 西班牙语 / 葡萄牙语 / 希腊语与英文彩蛋排除；拼音系与 `Robot_Armor` 收录；空串拒绝；静态目录逐条过筛 |
| 同步与降级 | 未配置 Key → `degraded=True` 不崩；网络异常 → `degraded=True` 不崩；克隆音色合并进 `/api/tts/voices` 与作品配音面板（`category=cloned`、`is_cloned=True`、`sample_ready=False`）；外语系统音色被剔除；静态元数据不被同步条目覆盖；`GET` 两次结果一致且**不调用拉取函数**；缓存清空与写入去重 |
| 真机解析（`respx` mock） | 成功时 `reason=""`；HTTP 503 时 `reason` 含状态码并回退静态目录；连接异常时 `reason` 含「请求失败」；无 Key 时离线降级 |
| 样例覆盖 | `manifest.json` 覆盖全部 58 条、每个 `.wav` 真实存在、`duration_ms` 在 1s~20s；`GET /api/tts/samples/minimax/{voice_id}` 能读到新样例（`RIFF` 头） |

全部用例**离线**，不触发任何权重大文件下载，也不联网。

### 6.3 全量验收真实输出

      cd backend && /opt/homebrew/bin/ruff check src tests scripts/init_voice_samples.py
      All checks passed!

      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      1731 passed in 15.97s

      cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
      1773 passed in 40.02s

      npx tsc --noEmit   → 退出码 0
      npm run build      → ✓ built in 241ms

---

## 七、实测记录（2026-12-08）

| 检查 | 结果 |
| :--- | :--- |
| 静态目录核验 | 58 条、ID 唯一、8 / 25 / 25、三组交集全 0、`DEFAULT_VOICE` 在列 |
| 普通话判定 | 线上判 58 条，与静态集合完全一致，误判 0、漏判 0 |
| 真机 `POST /api/tts/voices/sync` | `200`，`degraded=False`，`synced_count=0`（账户无克隆音色，静态已全收录）；收口后的同一接口见第 9.5 节 |
| 真机 `GET /api/tts/voices` | `200`，58 条 |
| 试听样例 | 新生成 30、跳过 28、失败 0 |
| `ruff` | All checks passed! |
| `pytest` 专项 | 41 passed in 0.91s |
| `pytest` 既有 MiniMax | 64 passed in 0.78s |
| `pytest` 快档全量 | **1731 passed in 15.97s**（原 1689 + 新增 42） |
| `pytest` 全量并发 | **1773 passed in 40.02s**（93 个测试文件） |
| `npx tsc --noEmit` | 退出码 0 |
| `npm run build` | ✓ built in 241ms |

---

## 八、回滚边界

1. **只回滚静态目录**：`MINIMAX_VOICES` 与三个分组元组恢复 28 条即可，同步接口继续工作但只收克隆音色。
2. **只回滚同步接口**：删除 `POST /api/tts/voices/sync` 与两个前端按钮，静态 58 条音色照常可用。
3. **只回滚前端展示**：`formatVoiceGender` 与 `CATEGORY_LABELS` / `CATEGORY_ORDER` 回退，音色数据不受影响。
4. **只回滚样例**：删除新增 30 个 `.wav` 与 `manifest.json` 对应条目，音色仍可选但无试听（`sample_ready=False`）。

**已知边界**

- 同步结果落盘在 `workspace_root / "minimax_synced_voices.json"`（见第九节），重启后自动恢复；「常规 GET 不联网」的约束不因此改变，恢复只读本地文件。
- 账户克隆音色没有本地试听样例，`sample_ready=False`，前端只禁用试听按钮。
- 若 MiniMax 上线新的普通话音色，需先加进静态目录（或依赖同步接口的 `extra_system_count`），静态目录仍是默认候选池。
- 58 条以 2026-12-08 真机返回为准；官方上下线时以线上真实可用集合维护。

---

## 九、收口（v4.64 补丁第三轮：同步链路的两个真缺陷）

第三轮验收时在同步链路上发现两处会被用户真机撞到的问题，本补丁一并收口。

### 9.1 问题一：只判 HTTP 状态码，把鉴权失败误报成「账户暂无克隆音色」

`backend/src/providers/tts_minimax.py` 顶部自己写过约定：

> MiniMax 常在 HTTP 200 的 JSON 里返回错误码，必须读 `base_resp.status_code`

但 `fetch_minimax_account_voices()` 此前只判 `response.status_code != 200`，于是 Key 无效 / 触发限流 / GroupId 对不上时，HTTP 仍是 200，代码一路走到 `_merge_account_voices({})`，返回**空列表 + 空 reason**；`POST /api/tts/voices/sync` 于是回 `degraded=False, synced_count=0`，前端显示「已同步：账户暂无克隆音色」——**错误原因被吞掉，用户以为是自己没建克隆音色**。

修法（`fetch_minimax_account_voices()` 解析 JSON 之后、合并之前）：

| 判定 | 返回值 |
| :--- | :--- |
| `data` 不是 dict | `([...MINIMAX_VOICES], "MiniMax get_voice 响应结构异常（期望 JSON 对象，实得 list）")` |
| `base_resp.status_code` 无法转 int | `([...MINIMAX_VOICES], "MiniMax get_voice 返回无法解析的 status_code：'not-a-number'")` |
| `status_code != 0` | `([...MINIMAX_VOICES], _voice_sync_failure_reason(code, status_msg))` |
| `status_code == 0` | `(_merge_account_voices(data), "")` |

新增 `_VOICE_SYNC_CODE_REASONS`：

| 码 | 文案 |
| :--- | :--- |
| `1000` / `1024` / `1039` | 服务繁忙（MiniMax 上游临时故障，请稍后重试） |
| `1002` | 触发限流（RPM 超限，请稍后重试） |
| `1004` | 鉴权失败（API Key 无效或无权访问该接口） |
| `1008` | 账户余额不足（请在 MiniMax 控制台充值，或更换 API Key） |
| `2049` | 鉴权失败（API Key 或 GroupId 不匹配） |
| 其他 | 接口返回未知错误码 |

输出形如 `MiniMax get_voice 返回错误码 1004：鉴权失败（API Key 无效或无权访问该接口）；authentication failed`（尾部保留上游 `status_msg` 原文）。

**刻意不复用 `_FATAL_CODE_REASONS`**：那张合成用的码表含 `2013` / `2054`（voice_id 非法/不存在），一次 `get_voice` 失败若套用它，会显示「当前音色非法」这种与实际原因牛头不对马嘴的提示。

`fetch_minimax_voices()` 签名与行为不变——仍返回 list、降级回退静态目录。

### 9.2 问题二：一次断网就清空上次同步到的克隆音色

原 `sync_tts_voices` 是**先写缓存、后判降级**：

```python
merged_extras = update_synced_minimax_voices(extras)   # extras 在降级时是 []
...
"degraded": bool(reason),
```

降级时 `extras` 是空列表，`update_synced_minimax_voices([])` 等于把上次同步到的克隆音色**整批清掉**；用户临时断个网，重启后克隆音色就消失了，得重新点一次同步（还得当时网络正常）。

修法：

1. 把 `update_synced_minimax_voices()` 移到 `if reason:` 之后——降级分支直接 `get_synced_minimax_voices()` 取保留值返回，`synced_count` 报的是**保留下来的条数**，内存与磁盘都不碰；
2. 成功分支才合并 + `persist_synced_minimax_voices()`。

### 9.3 同步结果持久化到工作区

新增于 `backend/src/web/server.py`：

- `SYNCED_MINIMAX_VOICES_FILENAME = "minimax_synced_voices.json"`
- `synced_minimax_voices_path(workspace_root)` → `workspace_root / "minimax_synced_voices.json"`
- `load_synced_minimax_voices(workspace_root)` → 启动时恢复
- `persist_synced_minimax_voices(workspace_root, voices)` → 原子写盘

落盘位置与容错口径：

- **位置**：运行时工作区 `workspace_root`，不是 `backend/assets/`。`workspace/` 已在 `.gitignore:26` 忽略，`git check-ignore -v workspace/minimax_synced_voices.json` 确认命中；克隆与部署都不会把用户账户的克隆音色带进仓库。
- **写入**：`core.io_utils.write_json_atomic(path, {"version": 1, "voices": [...]}, newline=True)`；`OSError` 只回一行 `stderr` 日志，不让接口 500（同步本身已成功，磁盘只读最多意味着「重启后要再点一次同步」）。
- **加载**：`(OSError, ValueError)`、JSON 非 dict、`voices` 非 list **一律静默**返回当前缓存；条目过滤 `isinstance(item, dict)` 后仍要过 `update_synced_minimax_voices` 白名单（空 ID / 静态已收录丢弃、重复 ID 只留第一条）。
- **生命周期**：`create_app` 在 `workspace_root.mkdir` 之后执行 `clear_synced_minimax_voices()` + `load_synced_minimax_voices(workspace_root)`——文件不存在就保持空缓存，跨测试不互相污染，`clear_synced_minimax_voices()` 仍可用于单测隔离。
- **不变量**：`GET /api/tts/voices`、`GET /api/config`、`GET /api/series/{id}/tts-config` 仍**零外网**，只读内存 + 本地文件。

### 9.4 新增测试（`backend/tests/test_patch_v464_minimax_voices.py` 第 6 段，42 → 60 条）

| 用例 | 覆盖点 |
| :--- | :--- |
| `test_fetch_account_voices_reads_base_resp_code` | 参数化 1004 / 1002 / 2049 / 1008 / 9999：reason 同时含中文提示、码值、上游原文，且回退 58 条 |
| `test_fetch_account_voices_rejects_non_dict_payload` | `[1,2,3]` → reason 含「结构异常」 |
| `test_fetch_account_voices_rejects_unparsable_code` | `status_code="not-a-number"` → reason 含「无法解析」，不抛异常 |
| `test_fetch_minimax_voices_signature_unchanged` | 薄封装仍返回 list、仍是 58 条 |
| `test_sync_endpoint_reports_base_resp_failure` | 接口层 `degraded=True` 且带具体原因，不再误报「暂无克隆音色」 |
| `test_sync_keeps_previous_clones_when_degraded` | 先成功后限流：磁盘文件**字节不变**、`my_clone_keep` 仍在 |
| `test_sync_persists_and_survives_restart` | 成功后 `{"version":1,...}` 落盘；清空内存后重建 `create_app` 自动恢复 |
| `test_cache_file_lives_in_workspace_not_repo` | 路径在 `tmp_path` 下，且不在仓库 `backend/assets` |
| `test_broken_cache_file_is_ignored_on_startup` | 参数化 5 种坏内容（截断 JSON / `[]` / `voices` 为字符串 / 条目非 dict / 空文件）→ 启动成功、只剩静态 58 条 |
| `test_dirty_cache_entries_are_filtered_on_load` | 空 ID 与静态已收录丢弃，重复 ID 只留第一条 |

全部离线，不联网、不下载权重。

### 9.5 收口验收真实输出（2026-12-08）

      cd backend && /opt/homebrew/bin/ruff check src tests scripts/init_voice_samples.py
      All checks passed!

      cd backend && .venv/bin/python -m pytest tests/test_patch_v464_minimax_voices.py
      60 passed in 1.74s

      cd backend && .venv/bin/python -m pytest tests/test_patch_v34_minimax_tts.py tests/test_patch_v42_voice_override.py
      72 passed in 1.36s

      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      1749 passed in 25.91s

      cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
      1791 passed in 79.45s (0:01:19)

      npx tsc --noEmit   → 退出码 0
      npm run build      → ✓ 1690 modules transformed / built in 311ms

改动范围 4 个文件：`tts_minimax.py +56`、`server.py +62`、`tts_media.py +27`、测试 `+258`；`git status` 无未跟踪文件。

### 9.6 收口部分的回滚边界

1. **只回滚持久化**：删掉 `persist_synced_minimax_voices()` 调用与 `create_app` 里的 `load_synced_minimax_voices()`，回到「只存进程内」，`base_resp` 校验不受影响。
2. **只回滚 base_resp 校验**：`fetch_minimax_account_voices()` 尾部恢复 `return _merge_account_voices(data), ""`，持久化不受影响（只是又会误报「暂无克隆音色」）。
3. **清空已同步结果**：删 `workspace_root / "minimax_synced_voices.json"` 并重启，或调 `clear_synced_minimax_voices()`。
