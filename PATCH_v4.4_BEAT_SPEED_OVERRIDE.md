# PATCH v4.4 —— 单句 TTS 语速微调（`speed_override`）

- 基线提交：`abcddaf`（fix(studio)：切话次草稿隔离、统一角色切换规则与调度微瑕）
- 变更规模：8 个文件、**+602 / −39**；新增 1 个文件（`backend/tests/test_patch_v44_beat_speed.py` 387 行）。后端 5 个（`core/schemas.py` 改 3 行、`stages/s5_tts.py` 42、`web/server.py` 23、`tests/test_schemas.py` 2、新增测试 387 行），前端 3 个（`src/components/EpisodeStudioView.tsx` 83、`src/components/PanelZoomModal.tsx` 97、`src/types/studio.ts` 4）——按文件数字是 `git show --stat` 的改动行数（含增删），不等于纯新增行
- 验收命令：`cd backend && .venv/bin/python -m pytest tests/test_patch_v44_beat_speed.py tests/test_schemas.py -q`

---

## 一、为什么做这个补丁

v4.2 解决了「这句话用谁的嗓子」，但没解决「这句话说多快」。语速此前只有两个来源：

| 层级 | 来源 | 粒度 |
| :--- | :--- | :--- |
| 角色级 | `SeriesTTSConfig.narrator/default_male/default_female/character_voices[*].speed` | 一个角色一个值 |
| 全局 | `tts.default_voice` 的 `VoiceSpec.speed` | 整部作品一个值 |

于是审核台遇到这类需求只能改全局配置、然后**整话重配**：

- 「这一句是心里默念，要慢 0.2」——改角色速度会把该角色其他 30 句一起拖慢；
- 「这句是喊出来的，快一点」——`emotion_instruction` 只能影响语气，不影响时长，而时长直接决定后续时间轴与字幕对位；
- 某句字数特别多、按角色速度会撑爆该格停留时长——只能删字。

v4.4 的答案：给 `ScriptBeat` 加一个**逐句**的 `speed_override`，与 `voice_override` 正交（音色归音色、语速归语速，可同时存在），并且**不改变音频以外的任何契约**——字幕文本、时间轴计算、成片渲染全都只读最终 `AudioClipMeta`，与语速怎么来的无关。

## 二、铁律

1. **只管语速，不改来源**：`speed_override` 生效后 `source` / `label` / `role` / `gender` 原样保留。界面上的「角色专属 · 恩彗」「指定音色」不会因为调了语速而变成别的标签。
2. **与 `voice_override` 正交且可叠加**：两句覆盖互不感知，先后顺序是「先定音色来源，再叠语速」。
3. **三条送音分支口径一致**：显式 `voice`、`series_tts is None` 的旧契约分支、四级角色解析分支，只要 `speed_override` 存在就必须把同一语速送进 provider。旧契约分支原本语速恒为 `1.0`，不能成为漏网之鱼。
4. **区间收敛唯一出口**：一律经 `normalize_speed()`，schema 层同时用 `ge=0.5 / le=2.0` 兜底，两层一致。
5. **清空语义明确**：`null` 表示「恢复该角色默认语速」，不是「0 倍速」也不是「沿用上一次」。

---

## 三、实现细节

### Part 1 数据契约：`ScriptBeat.speed_override`

`backend/src/core/schemas.py`：

```python
class ScriptBeat(BaseModel):
    ...
    speed_override: float | None = Field(default=None, ge=0.5, le=2.0)
```

- 类型是 `float | None`，**默认 `None`** 而不是 `1.0`：`None` = 「没微调，跟随角色」，这样「角色默认语速被改了」能自动传导到未微调的句子；
- 上下界与既有 `MIN_SPEED_OVERRIDE = 0.5` / `MAX_SPEED_OVERRIDE = 2.0` 对齐（见 v4.12 文档同名字段），pydantic 层先拒掉越界请求，`normalize_speed` 再做一次收敛；
- `backend/tests/test_schemas.py::FIELD_LOCKS` 的 `ScriptBeat` 字段锁追加 `"speed_override"`——该测试用集合比对锁死字段清单，任何 schema 增删字段都必须同步登记，防止「悄悄加字段」。

### Part 2 解析层：先音色，后语速

`backend/src/stages/s5_tts.py::resolve_beat_voice_assignment` 由「命中 override 就 `return`」改为「两级叠加」：

```python
def resolve_beat_voice_assignment(beat, ...) -> BeatVoiceAssignment:
    assignment = _resolve_beat_voice_assignment_base(beat, ...)

    override = (getattr(beat, "voice_override", "") or "").strip()
    if override:
        assignment = BeatVoiceAssignment(
            spec=VoiceSpec(voice=override, speed=assignment.spec.speed),
            source="voice_override", label="指定音色",
            role=assignment.role, gender=assignment.gender,
        )

    speed_override = getattr(beat, "speed_override", None)
    if speed_override is not None:
        # 单句语速微调与音色解析正交：只换 spec.speed，来源标记保持角色 / 指定音色原样。
        assignment = BeatVoiceAssignment(
            spec=VoiceSpec(voice=assignment.spec.voice,
                           speed=normalize_speed(speed_override)),
            source=assignment.source, label=assignment.label,
            role=assignment.role, gender=assignment.gender,
        )
    return assignment
```

这个顺序很重要：如果先叠语速再判 override，v4.2 的 `VoiceSpec(voice=override, speed=assignment.spec.speed)` 会用旧语速把微调值覆盖回去。把语速叠加放到**最后一步**，两代补丁的语义就不会互相打架。

`resolve_beat_voice_assignment_without_override(...)` **不叠加** `speed_override`，始终返回角色默认语速——它存在的意义就是「如果这句不微调，速度该是多少」，界面要用它来显示「默认 1.18x」。

### Part 3 送音层：三条分支统一覆写

`_synthesize_beat` 里，原本三条路径各自决定 `speed`：

| 分支 | 改动前语速来源 | 改动后 |
| :--- | :--- | :--- |
| 显式 `--voice` | 恒 `1.0` | 先按原逻辑，再被 `speed_override` 覆写 |
| `series_tts is None`（旧契约 / 只有 `voice_cast`） | 恒 `1.0` | 同上 |
| 四级角色解析 | `resolve_beat_voice_spec(...).speed` | 已在解析层叠加过一次，这里再赋同值（`normalize_speed` 对区间内的值幂等） |

实现是一段**放在三条分支之后**的收口代码：

```python
# Patch v4.4：单句语速微调对三条分支一视同仁——显式 ``--voice`` 与
# ``series_tts is None`` 的旧契约分支原本语速恒为 1.0，这里同样覆盖；
# 四级解析分支里 ``resolve_beat_voice_spec`` 已应用过一次，再赋同值
# （``normalize_speed`` 对区间内值幂等），保证三条路径行为一致。
beat_speed_override = getattr(beat, "speed_override", None)
if beat_speed_override is not None:
    speed = normalize_speed(beat_speed_override)
```

「再赋同值」这个设计是刻意的：分支内完全不需要知道 `speed_override` 的存在，收口点只有一处，后续再加第四条送音分支也不会漏。

### Part 4 Web 层：可清空字段 + `role_speed` 对照

`backend/src/web/server.py` 三处：

```python
PRESERVED_BEAT_FIELDS = (..., "speed_override")   # 只改字幕时不丢字段
NULLABLE_BEAT_FIELDS: frozenset[str] = frozenset({"sfx_cue", "speed_override"})
```

- `NULLABLE_BEAT_FIELDS` 是 v4.4 的**关键契约变化**：之前只有 `sfx_cue` 允许前端传 `null`。`speed_override` 加入后，「恢复默认」有了明确的协议表达——传 `null` 就是清空；传了字段但没值（缺省）则视为「没改，继承旧值」。二者必须区分，否则前端一次全量 PUT 就会把所有微调清零。
- `beats()` 下发 `"speed_override": getattr(beat, "speed_override", None)`。

`_beat_voice_payload` 改为**始终**先算一次无覆写解析：

```python
base = s5_tts.resolve_beat_voice_assignment_without_override(
    beat, series_tts=series_tts, characters=characters,
    default_voice=self.config.tts.default_voice, voice_cast=voice_cast,
)
payload["role_speed"] = base.spec.speed
```

于是 `resolved_voice` 同时带两个语速：

| 字段 | 含义 | 未微调 | 微调后 |
| :--- | :--- | :--- | :--- |
| `speed` | 本句**实际生效**语速 | = 角色默认 | = `speed_override` |
| `role_speed` | 按角色解析出的**默认**语速 | = `speed` | 仍是角色值 |

v4.2 的 `role_voice`（「改角色后会变成什么音色」）复用同一个 `base`，不再重复解析——两份提示必须同源，否则会给出互相矛盾的建议。

### Part 5 前端：语速三件套 + 角色切换即清空

#### 5.1 `beatVoiceInfo` 扩成三件套

`src/components/EpisodeStudioView.tsx`：

```ts
roleSpeedForBeat(beat: ScriptBeat): number
// 返回值同时携带 roleSpeed（角色默认语速）、speed（当前生效语速）、speedOverridden
```

`roleSpeedForBeat` 的取值顺序（纯前端推算，无需再请求后端）：

1. 本地 `seriesTts` 存在时按 `speaker_role` 取槽位：`narrator` / `旁白` / `解说` → `seriesTts.narrator.speed`；`seriesTts.character_voices[role]`；`male` / `female` → `default_male` / `default_female`；
2. 本地配置里找不到（角色不在 cast、或 `seriesTts` 未加载）→ 回落 `beat.resolved_voice?.role_speed ?? beat.resolved_voice?.speed ?? 1.15`；
3. 兜底常量 **1.15**，与后端默认语速一致。

`beatVoiceInfo` 的所有返回分支统一带 `speedFields = { speed, roleSpeed, speedOverridden }`，其中 `speedOverridden = beat.speed_override != null`、`speed = 微调值 ?? roleSpeed`——避免出现「标签是角色、语速却是别处来的」这类不一致。

#### 5.2 弹窗

`src/components/PanelZoomModal.tsx`：

- `voiceInfo` 展示行从 `本句配音：{label} · {voice}` 扩为 `… · {speed.toFixed(2)}x`，微调时追加灰色小字「（已微调，默认 {roleSpeed.toFixed(2)}x）」；
- 新增 `onChangeSpeed(beatId, speed: number | null)` 与 `handleZoomSpeedChange`：

```ts
const handleZoomSpeedChange = (beatId: string, speed: number | null) => {
  updateZoomBeat(beatId, 'speed_override', speed);
};
```

- 语速改动**只写本地草稿**，落盘时机与其他弹窗字段一致（切格 / 关闭弹窗时统一保存），并在 `saveStatus` 置 `dirty`、提示「切换分镜或关闭弹窗时自动保存」；
- 「待解析」兜底值显式给 `speed: 1.15, roleSpeed: 1.15, speedOverridden: false`，不显示 `NaN x`。

#### 5.3 改角色 = 恢复角色语速

`speakerRolePatch` 在 v4.2 的基础上多清一个字段：

```ts
// b) 清掉历史逐句音色 voice_override，恢复按角色解析；
// c) Patch v4.4：一并清空单句语速微调 speed_override，让新角色自带的默认语速自动生效。
{ speaker_role: nextRole, speaker_gender: ..., voice_override: '', speed_override: null }
```

如果不清，会出现「从 A 角色切到 B 角色，声音变了但语速还是 A 的微调值」的鬼故事。

#### 5.4 类型

`src/types/studio.ts`（+4）：`ScriptBeat.speed_override?: number | null`、`BeatVoiceAssignment` 补 `role_speed?` 与 `speed`。

---

## 四、验收与测试覆盖

### 4.1 `backend/tests/test_patch_v44_beat_speed.py`（8 项）

文件头把覆盖范围写成四件事：解析层只换 `spec.speed` 且与 `voice_override` 正交；`_synthesize_beat` 三分支送同一语速；`_merge_script_beats` 的「缺省继承 / null 清空 / 数值更新」三态；`WorkspaceView` 同时下发 `speed_override` 与 `role_speed`。

| 用例 | 断言要点 |
| :--- | :--- |
| `test_speed_override_replaces_role_speed_but_keeps_source` | `spec.speed` = 微调值；`source` / `label` / `role` / `gender` 与未微调时完全一致 |
| `test_speed_override_stacks_with_voice_override` | 同时指定音色与语速：`voice` = 指定值、`speed` = 微调值、`source == 'voice_override'` |
| `test_without_override_always_returns_role_default_speed` | `resolve_beat_voice_assignment_without_override` 在 beat 带 `speed_override` 时仍返回角色默认语速 |
| `test_speed_override_is_normalized_into_supported_range` | 越界值经 `normalize_speed` 收敛到 `[0.5, 2.0]` |
| `test_merge_preserves_speed_override_when_field_missing` | 前端不回传该字段 → 继承旧值（`PUT /script` 全量替换不误伤） |
| `test_merge_clears_speed_override_on_explicit_null` | 显式 `null` → 真正清空，回到角色默认 |
| `test_merge_updates_speed_override_value` | 传数值 → 正常更新 |
| `test_workspace_view_exposes_speed_override_and_role_speed` | `WorkspaceView` 同时下发两个语速字段（`tmp_path` 级集成） |

### 4.2 契约测试

`backend/tests/test_schemas.py` —— `FIELD_LOCKS` 里 `ScriptBeat` 已登记 `speed_override`，字段清单被锁死。

### 4.3 前端验收

```bash
npx tsc --noEmit
npm run build
```

人工回归四点：

1. 表格里给某句调 0.8x → 表格徽标显示「0.8x（已微调，默认 1.18x）」，S5 重跑后该句明显变慢；
2. 该句再改角色 → 语速回到新角色默认值，徽标不再显示「已微调」；
3. 只改字幕、不改语速 → `speed_override` 不丢（走 `PRESERVED_BEAT_FIELDS`）；
4. 关弹窗时保存成功、`tableDirty` 归位，无残留「有未保存的改动」徽标。

---

## 五、兼容性与回滚

**兼容性**

| 维度 | 影响 |
| :--- | :--- |
| 老 `script.json` | 无 `speed_override` 键 → `None` → 语速完全按角色，行为与 v4.3 一致 |
| 老 `PUT /script` 客户端 | 不回传该字段 → 继承旧值，不会被清空 |
| `voice_override`（v4.2） | 叠加顺序保证语速不被音色覆盖；两者可同时使用 |
| `NULLABLE_BEAT_FIELDS` | 由 `{"sfx_cue"}` 扩为 `{"sfx_cue", "speed_override"}`：只有新增字段获得 `null` 语义，`sfx_cue` 行为不变 |
| 时间轴 / 渲染 | 不感知语速来源，只读 `AudioClipMeta`，无契约变化 |

**回滚**

- 整体回滚：`git revert 23f0010`。schema 字段消失后，带 `speed_override` 的 `script.json` 会在 pydantic 校验阶段报 `extra` 错误——`ScriptBeat` 是否 `extra="forbid"`，回滚前请先确认；若为 forbid，需先把该字段从存量剧本中剥掉再回滚。
- 局部关闭：把已有 `speed_override` 逐条置 `null`（或 `PUT /script` 时对该字段传 `null`），行为等于回到「全按角色语速」，无需改代码。
- 前端单独回滚：旧前端不认该字段，`beats()` 多下发的键会被忽略，仅失去「已微调」提示，不影响出片。
