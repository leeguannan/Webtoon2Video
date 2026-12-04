# PATCH v4.63 —— ElevenLabs 官方扩展音包纳入版本分发 + 来源标签修复

- 基线提交：`c00dab0`（音效库重建批次）
- 变更规模：14 个既有文件 + 约 640 / −70，新增 1 个目录（`pack_elevenlabs/`，44 条 wav + 清单）与 1 个测试文件（23 条用例）
- 验收命令：
  ```bash
  cd backend && /opt/homebrew/bin/ruff check src tests scripts/generate_elevenlabs_sfx.py scripts/elevenlabs_sfx_prompts.py
  cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
  cd /Users/gary/Documents/deepseek-harness/webtoon2video.nosync && npx tsc --noEmit && npm run build
  ```

---

## 一、为什么做这个补丁

音效库在 v4.61 / v4.62 两批里被真实素材替换过一遍，但**素材只落在本机**：`backend/assets/sfx/custom/` 与 `custom_sfx.json` 被 `.gitignore` 忽略，44 条 ElevenLabs 扩充音效（14 条精选 + 30 条漫剧高频）跟着一起没进仓库。

这带来三个具体问题：

| 问题 | 现象 |
| :--- | :--- |
| **新克隆环境曲库缩水** | 拉下仓库只有 40 条内置，且 `gasp`/`record_scratch`/`sword_draw` 三条已被删盘面的键还在目录里，与产品口径不一致 |
| **来源标签错报** | 13 条内置音效已用 ElevenLabs 重新生成，UI 仍显示「Freesound CC0」——`/api/sfx-library` 的 `source_type` 只读 `SOURCES_CC0.json` |
| **CC0 溯源残留** | 被 ElevenLabs 覆盖的内置键仍留在 `SOURCES_CC0.json` 里，两套溯源清单互相打架 |

核心设计决策（**不改既有忽略规则**）：`custom/` 与 `custom_sfx.json` 继续专属于「运行时用户本机上传 / 个人开关」，不纳入 git；产品内置资产另开一个**随仓库分发的官方扩展包目录** `backend/assets/sfx/pack_elevenlabs/`。

## 二、三批沿革（v4.61 / v4.62 / v4.63）

本次音效库改造实际跨三个提交，本节把前两批的既成事实一并记账（这两批没有独立规格书）：

| 批次 | 提交 | 内容 |
| :--- | :--- | :--- |
| v4.61 | `10960df` | 新增 `scripts/generate_elevenlabs_sfx.py`（官方 Sound Effects 接口、零硬编码密钥、`--dry-run`/`--sync-manifest`/指数退避）+ `scripts/elevenlabs_sfx_prompts.py` 四要素 Prompt 词典；26 条内置换真实素材、18 条扩展进 custom/ |
| v4.62 | `c00dab0` | 13 条内置按新 Prompt 重建（876 credits，实测 800~2400ms、0 告警）；5 条废用音效清理（2 条自定义彻底移除 + 3 条内置走停用机制）；`sfx_group_of` / `sfx_fallback_key` 回落静态目录、新增 `is_known_sfx_key`，把「目录契约」与「本机停用」解耦 |
| v4.63 | 本补丁 | 44 条扩充音效迁入官方扩展包并纳入 git；`default_hidden` 随仓库生效；来源判定接入 `SOURCES_ELEVENLABS.json`；`--dest pack` |

v4.62 之后又跑过一批「去重 + 4 条 CC0 升级 + 30 条扩充」（约 2732 credits），同样落在工作区、未单独编号，本补丁一并入库。

## 三、官方扩展音包

### 3.1 目录与清单

```
backend/assets/sfx/pack_elevenlabs/
├── pack_manifest.json           # 清单（入库）
├── applause.wav ... zipper_pull.wav   # 44 条（入库，共 11.6 MB）
```

`pack_manifest.json` 结构：

```json
{
  "version": 1,
  "source_type": "elevenlabs",
  "default_hidden": ["gasp", "record_scratch", "sword_draw", "page_turn", "boom_hit"],
  "items": [
    {"key": "footstep", "label": "脚步", "category": "动作", "group": "动作",
     "fallback_key": "", "envelope_profile": "transient"}
  ]
}
```

- `items`：与内置条目同构的 6 个元数据字段，键形状走 `SFX_CUSTOM_KEY_RE`（`^[a-z][a-z0-9_]{1,39}$`），非法键与重复键**静默跳过**。
- `default_hidden`：随仓库生效的默认停用键。新克隆环境不必再手工点五次「停用」，曲库口径（79 条）与整理后的本机完全一致。
- 清单缺失 / 坏 JSON / 结构不符 → `load_elevenlabs_pack_manifest()` 返回空骨架，**绝不抛异常**。这是硬约束：历史单测大量用空 `tmp_path` 当 assets 根。

### 3.2 目录合并（`core/normalize.py`）

`get_effective_sfx_catalog(assets_dir)` 的四段合并顺序：

1. 内置 `SFX_CUE_CATALOG` 40 条（套 `overrides`）—— **40 条定义一字未改**；
2. 官方扩展包 `items`（跳过已被 custom 占用的同名键，即「不覆盖同 key 的用户上传」）；
3. 用户本机 `custom_sfx.json["custom"]`（同名覆盖前两段）；
4. 剔除停用集：`(pack.default_hidden ∪ config.hidden) − config.unhidden`。

`custom_sfx.json` 新增 **`unhidden`** 键：用户在 UI 点「还原启用」时写入，把 `default_hidden` 的条目压回来。语义边界是「随仓库的默认」可被「本机的显式选择」覆盖，且重启后仍生效。

`is_known_sfx_key` 同步纳入扩展包 → 「目录里存在」= 静态 40 条 ∪ 扩展包 ∪ 生效自定义。**停用不算消失**：被停用的键仍然 `is_known_sfx_key=True`，但 `is_valid_sfx_key=False`（不可选用）。这条区分是 v4.62 就立下的，本补丁沿用未改。

注册表缓存从 `(mtime, catalog, keys)` 扩成 `(配置 mtime, pack mtime, catalog, keys)` —— 扩展包随仓库更新时同样要失效。

### 3.3 素材查找链（`stages/s7_parts/s7_audio_mix.py`）

```python
def _lookup(name):
    hit = resolve_audio_asset(sfx_dir / SFX_CUSTOM_AUDIO_DIRNAME, name)  # custom/    最高优先
    if hit: return hit
    hit = resolve_audio_asset(sfx_dir, name)                             # sfx/ 主目录
    if hit: return hit
    return resolve_audio_asset(sfx_dir / SFX_PACK_AUDIO_DIRNAME, name)   # pack_elevenlabs/
```

主键未命中时按 `fallback_key` 重跑同一条三级链。用户上传永远压过官方包——用户把某个 key 换成自己的录音，不必担心被仓库更新覆盖。

## 四、来源判定（`web/server.py`）

`/api/sfx-library` 的 `source_type` 优先级：

| 顺位 | 条件 | 结果 |
| :--- | :--- | :--- |
| 1 | 盘面有 `custom/<key>.*` | `custom_upload` |
| 2 | key 在扩展包，或命中 `SOURCES_ELEVENLABS.json` 且盘面有音频 | `elevenlabs`（同时 `cc0_source = None`） |
| 3 | key 在 `custom_sfx.json["custom"]` | `custom` |
| 4 | `SOURCES_CC0.json` 有记录 | `freesound_cc0` |
| 5 | 其余 | `builtin_cc0` |

新增字段：`elevenlabs_source`（`dest`/`model_id`/`prompt`/`prompt_influence`/`duration_seconds`/`loop`/`generated_at`）、`in_pack`、`pack_audio`；顶层新增 `pack_keys`、`pack_default_hidden`、`unhidden_keys`。

**扩展包条目不进 `custom_keys`**：`custom_keys` 是「用户本机资产」的集合，前端据此显示「未上传」，删除 API 也据此决定能否删。扩展包条目 `is_builtin=True`，直接删会得到 400「不能直接删除」，只能停用。

`SOURCES_CC0.json` 同步清理：与 `SOURCES_ELEVENLABS.json` 重叠的 21 条全部摘除，只剩 `boom_hit` / `page_turn`（这两条音频仍在主目录，只是被停用）。

## 五、生成脚本与前端

- `scripts/generate_elevenlabs_sfx.py`：`--dest` 支持 `builtin | pack | custom`。`--dest pack` 写扩展包目录并只登记 `pack_manifest.json`（**不碰本机 custom 注册表**）；`--dest builtin` 覆盖内置键时自动 `prune_cc0_source()` 摘掉过期 CC0 溯源，从源头防止两套清单打架。
- `src/types/studio.ts`：`source_type` 联合类型加 `'elevenlabs'`，新增 `SfxElevenLabsSourceMeta` 与 `pack_keys` / `pack_default_hidden` / `unhidden_keys`。
- `src/components/SfxLibraryView.tsx`：`SOURCE_LABELS` 加 `elevenlabs: 'ElevenLabs 合成'`。

## 六、测试与验收

新增 `backend/tests/test_patch_v463_sfx_pack.py`，**23 条**用例，全部离线（无网络、无 ffmpeg）：

| 组 | 覆盖 |
| :--- | :--- |
| 清单读取 | 缺失 / 坏 JSON / 非法键与重复键 → 空清单且不抛异常；空盘面曲库仍是 40 条 |
| 目录合并 | pack 追加在内置之后（40+2）；6 字段正确；custom 同名覆盖 pack 且只出现一次；`is_known`/`is_valid` 均认 pack 键 |
| 默认停用 | `default_hidden` 生效（`is_valid=False` 但 `is_known=True`）；`unhidden` 压回；本机 `hidden` 可停 pack 条目 |
| 查找链 | `custom/` > `sfx/` > `pack/` 三级优先；`punch → crash` 的 fallback 也能落到 pack |
| 接口判定 | pack 条目报 `elevenlabs` 且 `cc0_source=None`、不进 `custom_keys`；内置被覆写后即便 CC0 残留仍报 `elevenlabs`；`custom_upload` 优先；普通内置保持 `builtin_cc0` |
| 停用/还原 | pack 条目可停用可还原；pack 不可直删（400 含「不能直接删除」）；`restore` 写 `unhidden`、二次 restore 404；`disable` 清 `unhidden` |
| 脚本 | `--dest pack` 落扩展包且不写 custom 注册表；`--dest builtin` 摘 CC0；`prune_cc0_source` 幂等；`--sync-manifest` 认 pack 目录 |

实测输出：

```
ruff check src tests scripts/generate_elevenlabs_sfx.py scripts/elevenlabs_sfx_prompts.py
→ All checks passed!

pytest -n auto -m "not slow"
→ 1689 passed in 17.65s

pytest 音效相关 10 个文件（v438/v440/v441/v442/v443/v446/v450/v454/generate/v463）
→ 212 passed in 6.16s

npx tsc --noEmit → exit 0
npm run build    → ✓ built in 225ms
```

**新克隆口径模拟**（临时目录只放 `pack_manifest.json`、无 `custom_sfx.json`）：曲库 79 条，分组 动作 32 / 环境 17 / 转场 14 / 道具 16，5 条 `default_hidden` 全部不在库 —— 与整理后的本机完全一致。

## 七、回滚边界

| 回滚点 | 操作 | 影响 |
| :--- | :--- | :--- |
| 整体失效 | 删掉 `backend/assets/sfx/pack_elevenlabs/` | 曲库回到内置 40 条（无 `default_hidden`），`source_type` 回到旧口径；代码侧零改动 |
| 只关默认停用 | 清空 `pack_manifest.json` 的 `default_hidden`，或对每条调 `POST /api/sfx-library/{key}/restore` | 被停用的键重新可选，`hidden_builtin_keys` 相应减少 |
| 单条素材 | 删 `pack_elevenlabs/<key>.wav` | 该键 `available=False`，回退到主目录同名素材（若有）或不可用 |
| 来源标签 | 删除 `SOURCES_ELEVENLABS.json` 对应条目 | 该键退回 `freesound_cc0` / `builtin_cc0` |

## 八、已知边界

1. **`SOURCES_CC0.json` 只剩 2 条**是当前事实，不是遗漏：其余 21 条确实已被 ElevenLabs 覆盖。若将来想恢复某条 CC0 素材，需要同时补回 wav 与溯源记录。
2. **本机 `custom_sfx.json` 的 `hidden` 与 `pack_manifest` 的 `default_hidden` 目前重复**（都是那 5 条）。两份都生效是幂等的；保留本机那份是为了让「本机用户态」显式可见。若确认不再需要，可清空 `hidden` 只留 `default_hidden`。
3. **扩展包 11.6 MB 直接进 git**，未用 LFS。若仓库体积成为问题，后续可改 128 kbps mp3（体积约 1/4）或迁 LFS——两者都要改 `resolve_sfx_asset` 的扩展名探测，属独立补丁。
4. `source_type` 的 `elevenlabs` 分支要求「盘面有音频」才成立。只写清单不落文件会退回 `builtin_cc0`，这是刻意设计，避免空头溯源。
