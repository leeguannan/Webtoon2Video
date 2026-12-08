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

### 3.3 新增动态同步接口（`backend/src/web/routes/tts_media.py`）

`POST /api/tts/voices/sync`：

1. 调用 `fetch_minimax_account_voices()` 拉取最新音色；
2. 过滤：`category == "cloned"` 的克隆音色全收；`category == "system"` 且 `is_mandarin_system_voice()` 通过的新增普通话系统音色也收（外语 / 粤语一律挡掉）；
3. 写进程内缓存并返回 `minimax_voices` / `synced_count` / `cloned_count` / `extra_system_count` / `degraded` / `reason`；未配置 Key 或网络异常时 `degraded=True` 且保留静态目录，**绝不抛 500**。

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
| 真机 `POST /api/tts/voices/sync` | `200`，`degraded=False`，`synced_count=0`（账户无克隆音色，静态已全收录） |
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

- 同步结果**只存进程内**，后端重启后清空，需重新点击同步；这是「常规 GET 不联网」的必然代价。
- 账户克隆音色没有本地试听样例，`sample_ready=False`，前端只禁用试听按钮。
- 若 MiniMax 上线新的普通话音色，需先加进静态目录（或依赖同步接口的 `extra_system_count`），静态目录仍是默认候选池。
- 58 条以 2026-12-08 真机返回为准；官方上下线时以线上真实可用集合维护。
