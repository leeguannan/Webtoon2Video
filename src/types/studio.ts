export type CameraMotion =
  | 'static'
  | 'zoom_in'
  | 'zoom_out'
  | 'pan_down'
  | 'pan_up'
  /** Patch v4.28：横向扫镜（左右横扫）。 */
  | 'pan_left'
  | 'pan_right'
  | 'shake';

export type StageId =
  | 's0_catalog'
  | 's1_crawler'
  | 's2_segmenter'
  | 's3_vision'
  | 's4_scriptwriter'
  | 's5_tts'
  | 's6_timeline'
  | 's7_renderer';

export type StageStatus = 'pending' | 'running' | 'done' | 'failed';

/**
 * 流水线任务模式（Patch v4.36 新增 ``storyboard_prep``）。
 *
 * - ``storyboard_prep``：只跑 S1~S3 并顺带做语义切幕，等人工确认镜头编排后
 *   再单独跑一次 S4（S4 只跑一遍）；
 * - ``phase1_only``：跑到 S4 写稿为止；
 * - ``full_video``：一直跑到 S7 成片。
 */
export type RunMode = 'storyboard_prep' | 'phase1_only' | 'full_video';

/**
 * Patch v4.52：出片画质。
 *
 * - ``final``：正式高清（1920×1080 · 30fps），写入 ``exports/`` 正式目录；
 * - ``draft``：审片草稿（540×960 · 15fps），只落 ``07_out/_draft/``，
 *   **绝不写入正式 exports/**，只供人工审片用。
 */
export type RenderQuality = 'final' | 'draft';

/**
 * Patch v4.53：从指定阶段重跑（可指定出片画质与**重跑终点阶段**）。
 *
 * - ``toStage`` 缺省 = 沿用既有 mode 逻辑（从 ``stageId`` 一路跑到流水线末端）；
 * - ``toStage`` 指定 = 只跑 ``[stageId, toStage]`` 这一段（后端会校验
 *   ``index(from_stage) <= index(to_stage)``，否则 400）。
 */
export type RerunFromStageHandler = (
  episodeId: string,
  stageId: StageId,
  quality?: RenderQuality,
  toStage?: StageId
) => Promise<void> | void;

export interface StageProgress {
  id: StageId;
  code: string;
  label: string;
  phase: 1 | 2;
  status: StageStatus;
  durationSec?: number;
  summary?: string;
}

export interface DialogueBubble {
  speaker_guess: string;
  text: string;
  emotion: 'calm' | 'happy' | 'angry' | 'sad' | 'shocked' | 'whisper' | 'tense';
  /**
   * Patch v4.76：气泡**原文**（原文语种逐字照录，不意译、不繁简转换）。
   *
   * 只给「逐格检视器」把原句与译文并排显示，供人工核对；字幕与配音一律
   * 只读 `text`。旧话次没有采集原文时为空串/undefined，界面显示
   * 「原文未采集」。
   */
  original_text?: string;
}

export interface PanelItem {
  panel_id: string;
  image_url: string;
  width: number;
  height: number;
  source_slice_range: [number, number];
  is_tall_panel: boolean;
  is_transition_blank: boolean;
  scene_summary: string;
  dialogues: DialogueBubble[];
  sfx_list: string[];
  focus_region: [number, number, number, number];
  /** Patch v4.58：时空类型（回忆/闪回/梦境），旧数据缺省为 present。 */
  timeline_type?: 'present' | 'flashback' | 'dream' | 'unknown';
  /** Patch v4.58：Stage 3 后置核查告警（性别/外貌冲突、未出场说话人等）。 */
  vision_warnings?: string[];
  /** Patch v4.70：该格有「裁剪前原图」备份，可一键还原。 */
  has_original_backup?: boolean;
  /** Patch v4.70：该格已经过 Stage 3 识图（否则前端显示「待识图」空态）。 */
  has_vision?: boolean;
}

/** 一条 beat 的配音落点（后端 Stage 5 解析结果，Patch v3.4）。 */
export interface BeatVoiceAssignment {
  /** 实际使用的音色 ID。 */
  voice: string;
  /** 语速倍率。 */
  speed: number;
  /** 来源代号：narrator / character / default_male / default_female / legacy_*。 */
  source: string;
  /** 人类可读来源说明，例如「讲解者（旁白）」「角色专属 · 恩彗」。 */
  label: string;
  /** 命中的角色名。 */
  role: string;
  /** 解析出的说话人性别。 */
  gender: string;
  /** 逐句指定音色（voice_override）时，附上「清空指定后按角色会用哪个音色」。 */
  role_voice?: BeatVoiceAssignment;
  /** Patch v4.4：按角色解析的默认语速（未微调时等于 speed；微调后 speed 是本句生效语速）。 */
  role_speed?: number;
}

// ---------------------------------------------------------------------------
// Patch v4.47：AI 校正（emotion / 声场 / 强度 / 音高 / 锁字段）
// ---------------------------------------------------------------------------
/**
 * MiniMax TTS 支持的情绪枚举（Patch v4.47）。
 *
 * - `fluent`：平铺直叙（默认叙述口吻）；
 * - 其余为带情绪色彩的发声方式。
 */
export type MiniMaxEmotion =
  | 'happy'
  | 'sad'
  | 'angry'
  | 'fearful'
  | 'disgusted'
  | 'surprised'
  | 'calm'
  | 'fluent';

/**
 * MiniMax TTS 支持的声场效果（Patch v4.47）。
 *
 * null 表示不干预（正常声场）。
 */
export type MiniMaxVoiceEffect =
  | 'lofi_telephone'
  | 'spacious_echo'
  | 'auditorium_echo'
  | 'robotic';

/**
 * AI 校正可干预的字段集合（Patch v4.47）。
 *
 * 同时也是「人工锁定字段」`manual_locks` 的取值域。
 */
export type CalibrationField =
  | 'emotion'
  | 'voice_effect'
  | 'tts_text'
  | 'sfx'
  | 'pause_after_ms'
  | 'motion';

export interface ScriptBeat {
  beat_id: string;
  narration_text: string;
  tts_text: string;
  emotion_instruction: string;
  target_panel_ids: string[];
  motion: CameraMotion;
  pause_after_ms: number;
  audio_duration_ms: number;
  /** Stage 4 产出的角色标注（narrator / female_lead / male_lead / female_mature / male_antagonist，或具体人名）。 */
  speaker_role?: string;
  /** Stage 4 产出的说话人性别（male / female / unknown），Patch v3.2 Patch 12。 */
  speaker_gender?: 'male' | 'female' | 'unknown';
  /** Stage 4 产出的可选音效提示（24 个标准 key，见 SfxLibraryItem）。 */
  sfx_cue?: string | null;
  /** 取景提示（full / top / bottom / center）。 */
  focus_hint?: string;
  /** Patch v3.4：后端解析出的「本句配音」（音色 + 来源），审核台直接展示。 */
  resolved_voice?: BeatVoiceAssignment;
  /** Patch v4.2：逐句指定音色（空串 / 缺省 = 跟随角色解析）。 */
  voice_override?: string;
  /** Patch v4.4：单句语速微调（null / 缺省 = 跟随角色默认语速）。 */
  speed_override?: number | null;
  /** Patch v4.13：这条解说归属的镜头组（幕）scene_id；缺省表示尚未归属。 */
  scene_id?: string | null;
  /** Patch v4.40：音效在本句内的落点（默认句首）。 */
  sfx_position?: SfxPosition;
  /** Patch v4.43：本句的音效建议（模型给的 + 后端上下文规则补的）。 */
  sfx_suggestions?: SfxSuggestion[];
  /** Patch v4.47：AI 校正后的情绪（null / 缺省 = 不干预）。 */
  emotion?: MiniMaxEmotion | null;
  /** Patch v4.47：情绪来源（auto = 规则推断 / llm = 模型校正 / manual = 人工指定）。 */
  emotion_source?: 'auto' | 'llm' | 'manual';
  /** Patch v4.47：AI 校正后的声场效果（null / 缺省 = 正常声场）。 */
  tts_sound_effect?: MiniMaxVoiceEffect | null;
  /** Patch v4.47：AI 校正后的情绪强度（-100~100；null / 缺省 = 不干预）。 */
  tts_intensity?: number | null;
  /** Patch v4.47：AI 校正后的音高（-12~12；null / 缺省 = 不干预）。 */
  tts_pitch?: number | null;
  /** Patch v4.47：人工锁定字段（校正时保留原值，不被模型覆盖；去重保序）。 */
  manual_locks?: CalibrationField[];
}

// ---------------------------------------------------------------------------
// Patch v4.40：句内音效（tts_text 内联 [sfx:key] 标签 + 整句级落点锚点）
// ---------------------------------------------------------------------------
/**
 * 音效在本句内的落点。
 *
 * - `start`：句首（默认，与 Patch v3.1 的 beat 级 sfx_cue 行为一致）；
 * - `mid`：句中（该句音频时长的一半处）；
 * - `end`：句尾（该句音频结束前 150ms）。
 *
 * 与句内内联标签 `[sfx:key]`（写在 tts_text 里）互补：内联标签的落点是
 * 按真实子段耗时算出来的（精确到毫秒），本字段是「整句级」的粗锚点。
 */
export type SfxPosition = 'start' | 'mid' | 'end';

// ---------------------------------------------------------------------------
// Patch v4.38：音效曲库（24 个标准音效键）
// ---------------------------------------------------------------------------
/**
 * Patch v4.42：音效的一级筛选大类。
 *
 * `category`（生理 / 门 / 击打 / 爆炸 / 通讯 …）是细粒度标签，共 13 类；
 * `group` 是它上面的一层粗筛，固定四个取值，对应资源管理器顶部的分段按钮。
 */
export type SfxGroupCategory = '动作' | '环境' | '转场' | '道具';

/**
 * Patch v4.42：CC0 素材的溯源明细。
 *
 * 命中 `backend/assets/sfx/SOURCES_CC0.json` 时由后端带出；
 * 仓库内置的 CC0 资产没有这条记录，`cc0_source` 为 `null`。
 */
export interface SfxCc0SourceMeta {
  /** Freesound 素材 ID。 */
  sound_id?: string;
  /** 素材原始文件名。 */
  name?: string;
  /** 上传者。 */
  author?: string;
  /** 许可证名（采编工具只收 Creative Commons 0）。 */
  license?: string;
  /** 许可证链接。 */
  license_url?: string;
  /** Freesound 素材页链接。 */
  freesound_url?: string;
  /** 采编时间（ISO 字符串）。 */
  fetched_at?: string;
  /** 采编时允许的最长时长（秒）。 */
  max_duration_s?: number | null;
}

/** 音效曲库里的一条（对应后端 core.normalize.SFX_CUE_CATALOG）。 */
export interface SfxLibraryItem {
  /** 标准音效键（如 heart_thump / door_slam / phone_ringing）。 */
  key: string;
  /** 中文名（前端展示）。 */
  label: string;
  /** 分类（生理 / 门 / 击打 / 通讯 …），前端按分类分组。 */
  category: string;
  /** 盘面是否已有该音效的可用素材（可能靠 fallback 回源）。 */
  available: boolean;
  /** 实际会用到的文件名（空串 = 盘面完全没有）。 */
  resolved_filename: string;
  /** 缺素材时的兜底音效键（空串 = 没有兜底）。 */
  fallback_key: string;
  /** 试听地址。 */
  url: string;
  /** Patch v4.42：一级大类（旧后端可能不返回 → 视为未归类）。 */
  group?: SfxGroupCategory;
  /** Patch v4.42：生效素材的实测时长（毫秒；探测不到为 null）。 */
  duration_ms?: number | null;
  /** Patch v4.42/4.43/4.63：素材来源（freesound_cc0 = 采编工具下载；builtin_cc0 = 仓库内置；custom_upload = 用户上传覆盖；custom = 已登记但尚未上传音频的自定义条目；elevenlabs = 官方扩展音包或 ElevenLabs 覆写内置素材）。 */
  source_type?: 'freesound_cc0' | 'builtin_cc0' | 'custom_upload' | 'custom' | 'elevenlabs';
  /** Patch v4.42：CC0 溯源明细（未命中溯源清单时为 null）。 */
  cc0_source?: SfxCc0SourceMeta | null;
  /** Patch v4.63：ElevenLabs 生成参数溯源（非 ElevenLabs 素材为 null）。 */
  elevenlabs_source?: SfxElevenLabsSourceMeta | null;
  /** Patch v4.63：是否来自官方扩展音包（随仓库分发的 pack_elevenlabs/）。 */
  in_pack?: boolean;
  /** Patch v4.63：扩展包内的实际文件名（空串 = 不在扩展包）。 */
  pack_audio?: string;
  /** Patch v4.43：是否内置音效键（false = 用户自定义的新音效）。 */
  is_builtin?: boolean;
  /** Patch v4.43：用户是否上传过自定义音频（true = 覆盖了仓库默认素材）。 */
  has_custom_audio?: boolean;
  /** Patch v4.46：包络档位（决定入库裁剪上限与渲染期兜底时长）。 */
  envelope_profile?: SfxEnvelopeProfile;
  /** Patch v4.46：实测平均响度（dB；探测失败为 null）。 */
  mean_volume_db?: number | null;
  /** Patch v4.46：实测峰值电平（dB；探测失败为 null）。 */
  max_volume_db?: number | null;
  /** Patch v4.46：实测积分响度（LUFS；探测失败为 null）。 */
  lufs?: number | null;
  /** Patch v4.46：体检告警（too_long / too_short / too_quiet / clipping_risk）。 */
  warnings?: string[];
}

/**
 * Patch v4.46：音效包络档位——决定入库标准化的裁剪上限与淡出长度。
 *
 * - `transient`：瞬态打击（slap / punch / door_slam …），≤1.4s；
 * - `loop_cue`：节奏信号（phone_* / heart_thump / clock_tick …），≤2.4s；
 * - `transition`：转场（whoosh / flashback_chime …），≤2.0s。
 */
export type SfxEnvelopeProfile = 'transient' | 'loop_cue' | 'transition';

/**
 * Patch v4.43：一句解说的**音效建议**（审核台「AI 音效建议栏」）。
 *
 * 建议只是候选项：用户在审核台点一下才会把 `[sfx:key]` 真正插进 `tts_text`。
 * - `source`：模型自己给的（llm）还是后端上下文规则补的（context_rule）；
 * - `anchor_text`：建议插入位置对应的触发词片段（取自本句字幕）。
 */
export interface SfxSuggestion {
  /** 音效键（内置 24 个或用户自定义）。 */
  key: string;
  /** 一句话说明为什么建议这个音效。 */
  reason?: string;
  /** 建议来源。 */
  source?: 'llm' | 'context_rule';
  /** 触发词片段：点击建议时插在这段文字之前。 */
  anchor_text?: string;
}

/** 音效曲库响应体。 */
export interface SfxLibraryResponse {
  items: SfxLibraryItem[];
  aliases: Record<string, string>;
  allowed_suffixes: string[];
  /** Patch v4.43：被停用的内置音效键（删除时选了「停用」而不是「还原默认」）。 */
  hidden_builtin_keys?: string[];
  /** Patch v4.43：用户自定义的音效键。 */
  custom_keys?: string[];
  /** Patch v4.63：官方扩展音包（pack_elevenlabs）里的音效键。 */
  pack_keys?: string[];
  /** Patch v4.63：扩展包随仓库生效的默认停用键。 */
  pack_default_hidden?: string[];
  /** Patch v4.63：用户显式「还原启用」的键（压过 pack_default_hidden）。 */
  unhidden_keys?: string[];
}

/** Patch v4.63：ElevenLabs 音效的生成参数溯源。 */
export interface SfxElevenLabsSourceMeta {
  /** 入库位置：builtin / pack / custom。 */
  dest?: string;
  model_id?: string;
  prompt?: string;
  prompt_influence?: number | null;
  duration_seconds?: number | null;
  loop?: boolean;
  generated_at?: string;
}

/** 百炼官方音色的一条配音规格（Patch v3.2 Patch 13）。 */
export interface VoiceSpec {
  voice: string;
  speed: number;
}

// ---------------------------------------------------------------------------
// Patch v4.23：人工保存前的角色名写法检查
// ---------------------------------------------------------------------------
/** 角色名写法的告警原因。 */
export type CharacterWarningReason =
  /** 别名写法（例如「南道振」应写成「道振」）。 */
  | 'alias_variant'
  /** 同音异写（例如「恩慧」应写成「恩彗」）。 */
  | 'homophone_variant'
  /** 说话人不在作品角色表里，没有建议名。 */
  | 'unregistered_speaker';

/** 一条角色名写法告警（与后端 CharacterCheckWarning 一一对应）。 */
export interface CharacterCheckWarning {
  /** 所属解说句的 ID。 */
  beat_id: string;
  /** 所属解说句在本话中的序号（0-based）。 */
  beat_index: number;
  /** 出问题的字段。 */
  field: 'speaker_role' | 'narration_text' | 'tts_text';
  /** 当前写法。 */
  found_name: string;
  /** 建议的规范名；null 表示没有建议。 */
  suggested_canonical: string | null;
  /** 告警原因。 */
  reason: CharacterWarningReason;
  /** 给人看的一句话说明。 */
  message: string;
  /** 上下文片段（出错位置前后各若干字）。 */
  snippet: string;
}

/** POST /script/check-characters 的响应。 */
export interface CharacterCheckResponse {
  has_warnings: boolean;
  warnings: CharacterCheckWarning[];
}

/**
 * Patch v4.32：一次「分镜引用超出镜头编排范围」的收口记录。
 *
 * 成片里出现了用户从没在镜头编排里选过的画面 —— 根因就是剧本里存在
 * 编排范围外的 target_panel_ids。后端保存时会把它们收口回编排范围，
 * 并把收口明细回传，前端据此提示用户「已自动改回编排范围内」。
 */
export interface PanelScopeViolation {
  /** 出问题的解说句 ID。 */
  beat_id: string;
  /** 被剔除的编排外分镜。 */
  removed: string[];
  /** 整体替换时用到的替代分镜（null 表示只剔除、未整体替换）。 */
  replacement: string | null;
}

/**
 * Patch v4.39：一次「画面回退」的顺位告警。
 *
 * 成片严格按剧本数组顺序渲染。若某句解说指向的分镜比上一句更靠前，
 * 成片就会「回头看」前面的画面 —— 用户的说法是「画面和配音跑到了
 * 不该在的位置」。后端保存时会先按镜头编排的幕顺序重排一次，
 * 重排后仍有残留就把明细回传，前端据此提示。
 */
export interface OrderViolation {
  /** 出问题的解说句 ID。 */
  beat_id: string;
  /** 上一句解说句 ID（回退的参照点）。 */
  previous_beat_id: string;
  /** 出问题这句的目标分镜。 */
  panel_ids: string[];
  /** 给人看的一句话说明。 */
  message: string;
}

/** PUT /script 的响应（Patch v4.23 起带角色名告警）。 */
export interface ScriptUpdateResponse {
  script: { beats: ScriptBeat[] } & Record<string, unknown>;
  job: Record<string, unknown> | null;
  character_warnings: CharacterCheckWarning[];
  /** Patch v4.32：被收口的编排外分镜引用（空数组＝没有越界）。 */
  panel_scope_violations?: PanelScopeViolation[];
  /** Patch v4.39：重排后仍存在的画面回退（空数组＝顺序没问题）。 */
  order_violations?: OrderViolation[];
}

/** 前端保存解说稿后的结果（用于刷新本地数据与温和提示）。 */
export interface ScriptSaveOutcome {
  /** 是否落盘成功。 */
  ok: boolean;
  /** 后端返回的角色名写法告警（默认保存时通常为空）。 */
  warnings: CharacterCheckWarning[];
  /** Patch v4.32：被后端收口的编排外分镜引用（默认保存时通常为空）。 */
  scope_violations?: PanelScopeViolation[];
  /** Patch v4.39：重排后仍存在的画面回退（默认保存时通常为空）。 */
  order_violations?: OrderViolation[];
}

// ---------------------------------------------------------------------------
// Patch v4.25：把角色名写法同步回作品角色档案
// ---------------------------------------------------------------------------
/**
 * 角色档案同步动作（与后端 ``sync_character_updates`` 的 ``action`` 一一对应）。
 *
 * - `add_alias`：把 found_name 记为 target_canonical 的合法别名（以后不再提醒）。
 * - `promote_canonical`：把 found_name 提升为规范名，原 target_canonical 降为别名。
 * - `register_character`：把 found_name 登记进作品角色档案（新建角色）。
 */
export type CharacterSyncAction =
  | 'add_alias'
  | 'promote_canonical'
  | 'register_character';

/** 一条角色档案同步指令（PUT /script 请求体 sync_character_updates 的一项）。 */
export interface CharacterSyncUpdate {
  /** 要执行的动作。 */
  action: CharacterSyncAction;
  /** 用户当前写的角色名。 */
  found_name: string;
  /** 作品里的规范名；登记新角色时为 null。 */
  target_canonical?: string | null;
}

/** 作品级配音设置（讲解者 / 通用男声 / 通用女声 / 角色专属音色）。 */
export interface SeriesTtsConfig {
  narrator: VoiceSpec;
  default_male: VoiceSpec;
  default_female: VoiceSpec;
  character_voices: Record<string, VoiceSpec>;
}

/** GET /api/tts/voices 返回的单个音色元数据（Patch v3.3：34 音色结构）。 */
export interface VoiceOption {
  // 规范字段
  voice_id: string;
  display_name: string;
  gender: string;
  age_group: 'child' | 'youth' | 'middle' | 'elder' | string;
  category: 'narrator' | 'character' | 'dialect' | 'drama' | string;
  description: string;
  /** Patch v3.4 Patch 16：供应商标记（qwen / minimax），前端据此分组下拉。 */
  provider?: 'qwen' | 'minimax' | string;
  // 后端同时返回的兼容别名
  id: string;
  name: string;
  label: string;
  sample_url: string;
  sample_ready: boolean;
  /** Patch v4.64：MiniMax 账户克隆音色（`POST /api/tts/voices/sync` 同步而来）。 */
  is_cloned?: boolean;
}

/** GET /api/series/{id}/tts-config 的完整响应。 */
export interface SeriesTtsConfigResponse extends SeriesTtsConfig {
  series_id: string;
  characters: Array<{
    name: string;
    aliases: string[];
    gender: 'male' | 'female' | 'unknown';
    traits: string;
  }>;
  voices: VoiceOption[];
  /** Patch v3.4 Patch 16：MiniMax 音色（与百炼清单分开，避免混用）。 */
  minimax_voices?: VoiceOption[];
}

// ---------------------------------------------------------------------------
// Patch v4.5：作品级通用封页写字 + 双结尾图片包
// ---------------------------------------------------------------------------
/** 单话结尾图策略：inherit=跟随作品默认，none=不加结尾，continue=待续，final=完结。 */
export type OutroMode = 'inherit' | 'none' | 'continue' | 'final';

/** 作品级默认结尾策略（单话的 inherit 会解析成它）。 */
export type SeriesDefaultOutroMode = 'none' | 'continue' | 'final';

/** 封页话次文字的排版规格（与后端 CoverTextSpec 字段一致）。 */
export interface CoverTextSpec {
  enabled: boolean;
  /** 文字锚点的归一化横坐标（0.05~0.95）。 */
  x_ratio: number;
  /** 文字锚点的归一化纵坐标（0.05~0.95）。 */
  y_ratio: number;
  font_size: number;
  color: string;
  stroke_color: string;
  stroke_width: number;
  font_name: string;
  /** 文案模板，占位符：{ep}=中文/阿拉伯话次、{ep_no}=恒阿拉伯数字。 */
  template: string;
  use_chinese_numeral: boolean;
}

/**
 * Patch v4.74：发布成品封面「标题」排版规格（与话次文字各自独立定位）。
 *
 * `x_ratio` / `y_ratio` 为 `null` 时自动跟随话次文字（X 同锚点，Y 排在下方，
 * 放不下翻到上方），所以旧作品配置也能得到不重叠的默认排版。
 */
export interface CoverTitleSpec {
  enabled: boolean;
  x_ratio: number | null;
  y_ratio: number | null;
  font_size: number;
  color: string;
  stroke_color: string;
  stroke_width: number;
  font_name: string;
  /** 最多折几行（超出按比例缩字号）。 */
  max_lines: number;
}

/** 作品级片包配置（series_config.yaml 的 branding 键）。 */
export interface SeriesBrandingConfig {
  cover_image: string | null;
  outro_continue_image: string | null;
  outro_final_image: string | null;
  /** Patch v4.71：16:9 横屏三张片包图（与竖屏各自独立，互不借用）。 */
  cover_landscape_image: string | null;
  outro_continue_landscape_image: string | null;
  outro_final_landscape_image: string | null;
  cover_duration_ms: number;
  cover_fade_in_ms: number;
  cover_fade_out_ms: number;
  outro_duration_ms: number;
  outro_fade_in_ms: number;
  outro_fade_out_ms: number;
  default_outro_mode: SeriesDefaultOutroMode;
  cover_text: CoverTextSpec;
  /** 横屏封页文字规格（1920×1080 标定，字号基准更大）。 */
  cover_landscape_text: CoverTextSpec;
  /** Patch v4.74：发布成品封面「标题」排版（竖屏 1080×1920 标定）。 */
  cover_title: CoverTitleSpec;
  /** Patch v4.74：横屏发布成品封面「标题」排版（1920×1080 标定）。 */
  cover_landscape_title: CoverTitleSpec;
}

/** GET /api/series/{id}/branding 的完整响应（配置 + 图片 URL + 字体清单）。 */
export interface SeriesBrandingResponse extends SeriesBrandingConfig {
  series_id: string;
  cover_url: string | null;
  outro_continue_url: string | null;
  outro_final_url: string | null;
  cover_landscape_url: string | null;
  outro_continue_landscape_url: string | null;
  outro_final_landscape_url: string | null;
  font_options: Array<{ name: string; path: string }>;
}

/** 单话片包选项（episodes/ep_XXX/render_options.json）。 */
export interface EpisodeRenderOptions {
  cover_enabled: boolean;
  /** 单话封面文字覆盖；null/空串 = 按模板自动生成「第一话」。 */
  cover_text_override: string | null;
  outro_mode: OutroMode;
}

/**
 * Patch v4.52：单话出片画质状态（后端 ``episode_render_status``）。
 *
 * 正式高清与审片草稿分开统计：草稿就绪**不代表**这一话已交付，
 * 所以「打包导出成片」「一键清理已出片过程文件」都只认 ``final_ready``。
 */
export interface EpisodeRenderStatus {
  /** 审片草稿（540×960 · 15fps）已就绪。 */
  draft_ready: boolean;
  /** 正式高清（1920×1080 · 30fps）已就绪（已同步至 exports/）。 */
  final_ready: boolean;
  /** 最近出的一版是哪一档；空串 = 还没出过片。 */
  latest_quality: 'draft' | 'final' | '';
  draft_info: {
    width: number;
    height: number;
    fps: number;
    size_bytes: number;
    rendered_at: string;
    path?: string;
  } | null;
  final_info: {
    width: number;
    height: number;
    fps: number;
    size_bytes: number;
    rendered_at: string;
    path?: string;
  } | null;
}

/**
 * Patch v4.67：单话「AI 发布文案」（发布标题 / 介绍文案 / 发布标签）。
 *
 * 这是**发布阶段**的交付物，**不参与渲染链路**：Stage 4~7 的任何产物都不依赖它。
 * 缺档 / 坏档一律安全降级为 ``null``，绝不阻断话次列表与详情读取。
 *
 * 字段：
 *
 * * ``title`` —— 发布标题（12~26 字）；
 * * ``summary`` —— 含开头钩子与结尾关注钩子的介绍文案；
 * * ``tags`` —— 发布标签（纯词条、不含前导 ``#``），**严格不少于 4 个**；
 * * ``generated_at`` —— 生成时间（ISO 8601 字符串）；
 * * ``model`` —— 生成时实际使用的模型名；
 * * ``edited_by_user`` —— 人工在前端编辑并保存后置 ``True``；
 *   后端自动生成遇到它就跳过，**绝不覆盖人工稿**。
 */
export interface EpisodePublishCopy {
  /** 发布标题。 */
  title: string;
  /** 介绍文案（含开头钩子 + 结尾关注钩子）。 */
  summary: string;
  /** 发布标签：纯词条、不含前导 ``#``。 */
  tags: string[];
  /** 生成时间（ISO 8601 字符串）。 */
  generated_at: string;
  /** 生成时使用的模型名。 */
  model: string;
  /** 人工保存过 = true；后端自动生成不会覆盖人工稿。 */
  edited_by_user: boolean;
}

export interface EpisodeItem {
  episode_no: number;
  episode_id: string;
  title: string;
  publish_date: string;
  viewer_url: string;
  is_locked: boolean;
  selected: boolean;
  current_stage: StageId;
  status: 'idle' | 'queued' | 'running' | 'done' | 'failed';
  video_duration_ms: number;
  stages: StageProgress[];
  panels: PanelItem[];
  beats: ScriptBeat[];
  /** Patch v4.5：单话封页/结尾片包选项（后端缺省返回全默认值）。 */
  render_options?: EpisodeRenderOptions;
  logs: string[];
  /** Patch v4.11：是否已清理过程文件（仅留成片）。 */
  archived?: boolean;
  /** Patch v4.11：话次目录当前占用字节。 */
  disk_bytes?: number;
  /** Patch v4.11：一键清理可回收字节（已归档话次为 0）。 */
  reclaimable_bytes?: number;
  /** Patch v4.52：出片画质状态（正式高清 / 审片草稿）。 */
  render_status?: EpisodeRenderStatus;
  /** Patch v4.57：单话记忆确认状态（none / pending / confirmed）。 */
  memory_status?: MemoryStatus;
  /** Patch v4.57：记忆体检轻量摘要（无报告时为 null）。 */
  memory_audit_summary?: MemoryAuditSummary | null;
  /** Patch v4.57：被记忆闸门拦截时的阻断话次（否则为 null）。 */
  blocked_by_episode_no?: number | null;
  /** Patch v4.67：单话「AI 发布文案」（尚未生成过时为 null）。 */
  publish_copy: EpisodePublishCopy | null;
  /** Patch v4.70：存在可撤销的横向拆分快照（审图台显示「撤销上次拆分」）。 */
  has_split_backup?: boolean;
  /**
   * Patch v4.75：人工素材来源。``'manual'`` 表示这一话的图来自用户自己导入，
   * 站点目录里即便标着锁定（``is_locked``）也已被覆盖为可操作。
   */
  source_type?: 'manual' | '';
  /** Patch v4.75：导入时的原始路径（目录绝对路径或 ZIP 文件名）。 */
  source_origin?: string;
  /** Patch v4.75：导入时间（ISO 8601）。 */
  source_imported_at?: string;
  /** Patch v4.75：导入的图片张数。 */
  source_image_count?: number;
}

/** Patch v4.75：一话人工素材的落盘元数据（后端 ``sources/ep_XXX/source.json``）。 */
export interface EpisodeSourceRecord {
  episode_no: number;
  episode_id: string;
  source_type: string;
  origin: string;
  imported_at: string;
  image_count: number;
  total_bytes: number;
  formats: string[];
}

/** Patch v4.75：导入 / 预检的返回结果。 */
export interface EpisodeSourceImportResult {
  episode_no: number;
  dry_run: boolean;
  image_count: number;
  total_bytes: number;
  formats: string[];
  sample_names: string[];
  sample_width: number;
  sample_height: number;
  failures: Array<{ name: string; error: string }>;
  warnings: string[];
  overwritten: boolean;
  record: EpisodeSourceRecord | null;
  raw_dir: string;
  /** 导入后该话的最新状态（前端可直接刷新整部作品）。 */
  episode?: EpisodeItem;
}

/**
 * Patch v4.52：这一话是否已有**正式高清**成片（可交付）。
 *
 * 统计口径收口到这一个函数：「打包导出成片」与「一键清理已出片过程文件」
 * 都用它，避免同一件事在两处各写一遍口径而出现偏差。
 *
 * 后端给了 ``render_status`` 就以它为准（只有草稿的话次不算已交付）；
 * 后端没给（旧数据 / 接口未升级）时回退到「Stage 7 已完成」的旧口径。
 */
export const isFinalReady = (ep: EpisodeItem): boolean =>
  ep.render_status?.final_ready ??
  (ep.stages?.find((s) => s.id === 's7_renderer')?.status === 'done');

/**
 * Patch v4.86：判断剧集快切列表里的话次是否可视为「已完成（可默认隐藏）」。
 *
 * 口径与快切行右侧进度数字（X/8）严格一致：
 * 1. 正在后台排队或运行中的话次（queued / running）永不隐藏；
 * 2. 所有阶段均为 done（如 8/8）才算完成。
 *    - 像 7/8（含已归档但前置/某阶段未全部 done，或已部分 reset）的话次继续保留显示；
 *    - 若仅跑了前几步（如 3/8 停在切幕/识图），保留显示。
 *
 * 为什么不用 `isFinalReady(ep)` 或 `ep.archived` 当唯一判据：
 * 侧边栏每一行右侧直观展示的就是 `doneCount/8`，按 `stages` 全 done（8/8）隐藏，
 * 用户眼睛看到的逻辑与实际过滤行为完全一致。
 */
export const isQuickSwitcherEpisodeCompleted = (ep: EpisodeItem): boolean => {
  if (ep.status === 'running' || ep.status === 'queued') {
    return false;
  }
  return (
    Array.isArray(ep.stages) &&
    ep.stages.length > 0 &&
    ep.stages.every((stage) => stage.status === 'done')
  );
};

/**
 * Patch v4.86：快切列表的过滤结果。
 *
 * - ``hideCompleted`` 为 false 时原样返回（用户主动展开全部）；
 * - 为 true 时隐藏「已完成」话次，但**保留当前选中的那一话**：
 *   防止用户正看着某话审核台时它刚跑完变成 8/8，按钮突然从侧边栏消失、
 *   导致找不到自己在哪；切到别的未完成话次后，原话次自动收起。
 *
 * ``exemptEpisodeId`` 传当前正在看的那一话（审核台正在渲染的话次，
 * 找不到时传空串）；它豁免隐藏，保证用户永远找得到自己在哪。
 */
export const filterQuickSwitcherEpisodes = (
  episodes: EpisodeItem[],
  hideCompleted: boolean,
  exemptEpisodeId: string,
): EpisodeItem[] => {
  if (!hideCompleted) return episodes;
  return episodes.filter(
    (ep) =>
      ep.episode_id === exemptEpisodeId ||
      !isQuickSwitcherEpisodeCompleted(ep),
  );
};

/**
 * Patch v4.86：判断一部作品是否**所有话次都已完成**。
 *
 * 侧边栏收起时用它决定给哪种收口提示：
 * - 全部完成 → 「本作品 N 话已全部完成 / 显示全部话次」引导块；
 * - 否则 → 列表末尾一行「已隐藏 N 个已完成话次 · 点击展开」次级按钮。
 *
 * 空作品（没有话次）不算「全部完成」，避免出现「本作品 0 话已全部完成」。
 */
export const areAllQuickSwitcherEpisodesCompleted = (
  episodes: EpisodeItem[],
): boolean =>
  episodes.length > 0 && episodes.every(isQuickSwitcherEpisodeCompleted);

/** Patch v4.52：出片画质选择的本地持久化键。 */
export const RENDER_QUALITY_STORAGE_KEY = 'w2v.renderQuality';

/** 读取本地保存的出片画质；缺省或非法值一律回落 'final'。 */
export const readStoredRenderQuality = (): RenderQuality => {
  try {
    if (typeof window === 'undefined') return 'final';
    return window.localStorage.getItem(RENDER_QUALITY_STORAGE_KEY) === 'draft'
      ? 'draft'
      : 'final';
  } catch {
    return 'final';
  }
};

/** 写入本地保存的出片画质（隐私模式 / 配额异常时静默忽略）。 */
export const storeRenderQuality = (quality: RenderQuality): void => {
  try {
    if (typeof window === 'undefined') return;
    window.localStorage.setItem(RENDER_QUALITY_STORAGE_KEY, quality);
  } catch {
    /* 忽略：存不下不影响本次会话 */
  }
};

export interface CharacterProfile {
  name: string;
  aliases: string[];
  visual_traits: string;
  current_status: string;
  first_seen_ep: number;
  last_seen_ep: number;
  /** 角色性别（male / female / unknown），Patch v3.2 Patch 12。 */
  gender?: 'male' | 'female' | 'unknown';
}

/**
 * Patch v4.26：角色主名改名同步。
 *
 * 后端会把 `series_config.yaml` 里 `tts.character_voices` 的旧键迁移到新名，
 * 否则改主名会让专属音色静默失效。
 */
export interface CharacterRenameSync {
  from_name: string;
  to_name: string;
}

/** Patch v4.26：角色档案批量保存的附带动作。 */
export interface CharacterSaveOptions {
  character_renames?: CharacterRenameSync[];
  deleted_character_names?: string[];
}

export interface PlotThread {
  thread_id: string;
  title: string;
  description: string;
  introduced_ep: number;
  status: 'open' | 'resolved';
  resolved_ep?: number;
}

export interface ArcSummary {
  arc_name: string;
  ep_range: [number, number];
  summary: string;
}

export interface EpisodeDigest {
  episode_no: number;
  one_line_hook: string;
  summary: string;
  keywords: string[];
  characters_present: string[];
}

// ---------------------------------------------------------------------------
// Patch v4.57：单话记忆确认卡 + 跨话推进闸门
// ---------------------------------------------------------------------------
/** 单话记忆确认状态：none=无产物 / pending=待人工确认 / confirmed=已入库。 */
export type MemoryStatus = 'none' | 'pending' | 'confirmed';

export interface MemoryAuditIssue {
  code: string;
  severity: 'error' | 'warning' | string;
  message: string;
  target?: string;
  suggestion?: string;
  auto_fixed?: boolean;
}

export interface MemoryAuditReport {
  episode_no: number;
  passed: boolean;
  error_count: number;
  warning_count: number;
  issues: MemoryAuditIssue[];
}

/** 话次列表里的轻量体检摘要（无报告时后端给 null）。 */
export interface MemoryAuditSummary {
  passed: boolean;
  error_count: number;
  warning_count: number;
}

export interface EpisodeMemoryDraft {
  episode_id: string;
  episode_no: number;
  status: 'pending' | 'confirmed';
  hook_title: string;
  episode_digest: EpisodeDigest;
  character_updates: CharacterProfile[];
  new_plot_threads: PlotThread[];
  resolved_thread_ids: string[];
  base_source: string;
  script_hash: string;
  updated_at: string;
  confirmed_at: string;
  confirmed_by: '' | 'human' | 'auto' | 'legacy';
}

/** GET /memory-draft 的完整响应。 */
export interface EpisodeMemoryDraftResponse {
  memory_status: MemoryStatus;
  draft: EpisodeMemoryDraft;
  script_modified_since_draft: boolean;
  memory_audit: MemoryAuditReport;
  open_threads: PlotThread[];
  next_episode_id: string | null;
}

/** PUT /memory-draft 的内联微调字段（均可选）。 */
export interface EpisodeMemoryDraftUpdate {
  hook_title?: string;
  episode_digest?: EpisodeDigest;
  character_updates?: CharacterProfile[];
  new_plot_threads?: PlotThread[];
  resolved_thread_ids?: string[];
}

/** POST /memory/confirm 请求体：草稿编辑字段 + 是否忽略错误强制入库。 */
export interface MemoryConfirmPayload extends EpisodeMemoryDraftUpdate {
  force_ignore_errors?: boolean;
}

export interface StoryBibleV2 {
  series_id: string;
  narration_style: string;
  characters: CharacterProfile[];
  plot_threads: PlotThread[];
  arc_summaries: ArcSummary[];
  recent_digests: EpisodeDigest[];
  snapshots_ep_nos: number[];
}

export interface SeriesItem {
  series_id: string;
  series_title: string;
  list_url: string;
  narration_voice_override?: string;
  story_bible: StoryBibleV2;
  episodes: EpisodeItem[];
}

// ---------------------------------------------------------------------------
// Patch v4.51：Stage 7 渲染参数（视频编码器 / 分段缓存）
// ---------------------------------------------------------------------------
/**
 * Patch v4.51：Stage 7 视频编码器（与后端 ``RenderConfig.video_encoder`` 对齐）。
 *
 * - `auto`：自动探测 `h264_videotoolbox` / `h264_nvenc`，两者都不可用时回退 `libx264`；
 * - `libx264`：软编码，兼容性最好；
 * - `h264_videotoolbox`：Apple 硬件加速；
 * - `h264_nvenc`：NVIDIA 硬件加速。
 */
export type VideoEncoder = 'auto' | 'libx264' | 'h264_videotoolbox' | 'h264_nvenc';

/**
 * Patch v4.60：S7 幕间转场类型。
 *
 * - `none`：不加转场（直接硬切）；
 * - `fade`：交叉淡入淡出；
 * - `fadeblack`：淡出到黑再淡入（默认，遮住幕与幕之间的硬接缝）；
 * - `fadewhite`：淡出到白（用于回忆 / 独白的时间跳跃）；
 * - `dissolve`：溶解。
 */
export type SceneTransitionKind =
  | 'none'
  | 'fade'
  | 'fadeblack'
  | 'fadewhite'
  | 'dissolve';

export interface StudioConfig {
  bailianBaseUrl: string;
  visionModel: string;
  /** Patch v4.22：识图（视觉抽取）模型下拉。 */
  visionModelOptions?: string[];
  scriptModel: string;
  /** Patch v3.3 Patch 15：Stage 4A 说书体模型（qwen4-max / qwen3.8-max …）。 */
  storyModel?: string;
  storyModelOptions?: string[];
  scriptModelOptions?: string[];
  /** Patch v4.47：AI 校正模型（空串 = 沿用脚本模型）。 */
  calibratorModel?: string;
  /** Patch v4.47：AI 校正模型候选清单（后端下发）。 */
  calibratorModelOptions?: string[];
  /** Patch v4.47c：S4 出稿后自动运行 AI 校正（默认 false：先人工改稿再手动校正）。 */
  autoCalibrateAfterS4?: boolean;
  ttsModel: string;
  ttsVoice: string;
  /** Patch v3.4 Patch 16：TTS 模型下拉（百炼 / MiniMax / Edge）。 */
  ttsModelOptions?: string[];
  /** Patch v3.4 Patch 16：可选音色清单（百炼 34 / MiniMax 28），供下拉 + 试听。 */
  ttsVoiceOptions?: VoiceOption[];
  minimaxVoiceOptions?: VoiceOption[];
  maxImageLongEdge: number;
  aspectRatio: '9:16';
  bgmDuckingDb: number;
  /** Patch v4.51：Stage 7 视频编码器（缺省 auto：自动探测硬件加速，不可用时回退软编码）。 */
  videoEncoder?: VideoEncoder;
  /** Patch v4.51：Stage 7 分段级内容寻址缓存（缺省 true；缓存目录 07_out/_seg_cache/）。 */
  enableSegmentCache?: boolean;
  /** Patch v4.60：FFmpeg 可执行文件路径（留空 = PATH 里的 ffmpeg）。
   *  Homebrew 的 ffmpeg 与 ffmpeg-full 是两套 formula：默认的 ffmpeg 不带 libass，
   *  要用 ass= 滤镜烧录动态字幕需指向 /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg。 */
  ffmpegBin?: string;
  /** Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发拆拍上限（缺省 4，范围 1~16）。 */
  s4Chapters?: number;
  /** Patch v4.57：跨话推进前需先人工确认上一话记忆（缺省 true，false=全自动入库）。 */
  requireMemoryConfirmation?: boolean;

  // -------------------------------------------------------------------------
  // Patch v4.60：画面 / 运镜 / 字幕表现力增强（后端默认全部关闭 = 历史行为不变）
  // -------------------------------------------------------------------------
  /**
   * Patch v4.60：S3 本地面部焦点精修（缺省 false）。
   * 用本地 ONNX 漫画面部检测给 VLM 给出的 `focus_region` 做兜底纠偏；
   * 需要本地权重文件，未安装 `onnxruntime` 时后端静默跳过。
   */
  enableLocalFaceFocus?: boolean;
  /** Patch v4.60：本地 `yolov8n_animeface.onnx` 权重路径（缺省空串 = 不启用面部检测）。 */
  localFaceModelPath?: string;
  /** Patch v4.60：本地 `comic-text-detector.onnx` 权重路径（缺省空串 = 不做气泡检测）。 */
  localTextDetectorModelPath?: string;
  /** Patch v4.60：S7 自动幕间转场开关（缺省 false）。 */
  enableSceneTransitions?: boolean;
  /** Patch v4.60：跨幕默认转场类型（缺省 `fadeblack`）。 */
  sceneTransitionDefault?: SceneTransitionKind;
  /** Patch v4.60：默认转场时长（毫秒，缺省 250，范围 0~5000）。 */
  sceneTransitionDurationMs?: number;
  /** Patch v4.60：S7 亚像素平滑运镜开关（缺省 false）。 */
  enableSubpixelMotion?: boolean;
  /** Patch v4.60：S7 2.5D 景深视差开关（缺省 false，需本地深度模型）。 */
  enableDepthParallax?: boolean;
  /** Patch v4.60：本地 `depth_anything_v2_small.onnx` 权重路径（缺省空串 = 不启用视差）。 */
  depthModelPath?: string;
  /** Patch v4.60：视差错位强度（归一化画面比例，缺省 0.012，范围 0~0.05）。 */
  depthParallaxStrength?: number;
  /** Patch v4.60：动态逐字扫色高亮字幕开关（缺省 false）。 */
  enableDynamicSubtitles?: boolean;
}

export interface PronunciationRule {
  id: string;
  series_id?: string; // undefined = global rule; string = per-series rule
  source: string;
  replacement: string;
  note: string;
}

// ---------------------------------------------------------------------------
// Patch v4.47：AI 校正（POST /api/episodes/{id}/calibrate）
// ---------------------------------------------------------------------------
/**
 * 一次 AI 校正的执行报告（与后端 CalibrateReport 对齐）。
 */
export interface CalibrateReport {
  /** 被校正过的 beat id 列表。 */
  updated_beats: string[];
  /** 各字段被改写的条数（缺省字段视为 0）。 */
  field_counts: Partial<Record<CalibrationField, number>>;
  /** 新插入的音效条数。 */
  sfx_inserted: number;
  /** 因人工锁定而跳过的字段条数。 */
  skipped_locked: number;
  /** 实际使用的校正模型（空 = 回退脚本模型）。 */
  model: string;
  /** 分批校正的批次数。 */
  batches: number;
  /** Patch v4.53：校正失败的批次数（>0 = 有幕没校正成功，需要人工复核）。 */
  failed_batches?: number;
  /** Patch v4.53：失败原因摘要（后端最多给 5 条）。 */
  batch_errors?: string[];
}

/**
 * POST /api/episodes/{id}/calibrate 的完整响应。
 */
export interface CalibrateResponse {
  /** 校正后的完整剧本。 */
  script: { beats: ScriptBeat[] } & Record<string, unknown>;
  /** 校正报告。 */
  report: CalibrateReport;
}

/**
 * GET /api/episodes/{id}/calibrate/progress 的分幕进度（Patch v4.47c+d）。
 *
 * 内存态：后端进程重启后记录消失，前端轮询拿到空进度即停止。
 */
export interface CalibrateProgress {
  /** 是否仍有校正任务在跑。 */
  running: boolean;
  /** 整个校正是否已正常结束（POST 返回时同步置 true）。 */
  finished: boolean;
  /** 当前（1-based）/ 总批次数；总批数为 0 表示尚未开始。 */
  batch_index: number;
  total_batches: number;
  scene_id: string;
  scene_title: string;
  /** 当前批次是否刚完成（用于幕间推进动画）。 */
  done: boolean;
  /** 失败原因；正常为 null。 */
  error: string | null;
}

// ---------------------------------------------------------------------------
// Patch v4.0 Patch 20：镜头编排（Storyboard）
// ---------------------------------------------------------------------------
/** 一幕（镜头组）的人工编排，落盘于 04_script/storyboard.json。 */
export interface StoryboardScene {
  scene_id: string;
  scene_index: number;
  title: string;
  location: string;
  panel_ids: string[];
  /** 参与讲述：false 时 Stage 4 跳过本幕。 */
  enabled: boolean;
  /** 必讲不可漏：true 时覆盖率硬校验会拦截漏讲。 */
  must_cover: boolean;
  /** 编导必讲要点（纠正识图误差 / 补因果）。 */
  user_note: string;
  /** 必保原话：命中本幕的解说必须包含这些台词片段。 */
  locked_quotes: string[];
  /** Stage 3b 整幕视觉联看摘要（AI 生成，只读参考）。 */
  visual_recap?: string;
  // ---- Patch v4.7：按幕 BGM ----
  /** AI 配乐情绪档位（五档之一），空串表示尚未生成。 */
  bgm_mood?: string;
  /** AI 配乐建议（乐器/BPM/氛围 + 英文搜歌关键词）。 */
  bgm_suggestion?: string;
  /** 本幕曲目文件名；null/undefined=自动，'none'=显式静音。 */
  bgm?: string | null;
  /** 本幕独立增益（dB），null=跟随作品默认。 */
  bgm_gain_db?: number | null;
}

/** panels_index 中单格的精简信息（后端 Storyboard 接口下发）。 */
export interface StoryboardPanelInfo {
  panel_id: string;
  image_url: string;
  scene_summary: string;
  dialogues: DialogueBubble[];
  /** Patch v4.58：识图存疑告警（逐格标黄，人工可一键纠偏）。 */
  vision_warnings?: string[];
  // ---- Patch v4.76：逐格检视器所需字段（缺图时 width/height 为 null）----
  /** 原图像素宽（用于按真实长宽比渲染，不再裁切）。 */
  width?: number | null;
  /** 原图像素高。 */
  height?: number | null;
  /** 条漫超长格子标记。 */
  is_tall_panel?: boolean;
  /** 该格是否已有 Stage 3 识图结果。 */
  has_vision?: boolean;
  /** 过渡空页（纯白/版权页等），下游会跳过。 */
  is_transition_blank?: boolean;
  /** 纯字卡（只有文字框，没有人物动作）。 */
  is_pure_text_card?: boolean;
  /** 非剧情页类型，据此解释「这格为什么被跳过」。 */
  non_story_type?: 'none' | 'transition_blank' | 'copyright_notice' | 'promo_banner' | 'sfx_only';
  /** 拟声词/音效（已本地化为中文）。 */
  sfx_list?: string[];
  /** 时空类型（回忆/闪回/梦境）。 */
  timeline_type?: 'present' | 'flashback' | 'dream' | 'unknown';
  /** 该格在原始切图中的纵向切片区间。 */
  source_slice_range?: number[];
  /** 人工是否已逐格核对过这一格（Patch v4.76）。 */
  reviewed?: boolean;
  /**
   * Patch v4.77：人工在检视器里标记的「画面出镜人物」（作品角色档案里的主名）。
   *
   * 视觉模型不产出该字段，旧话次为空。Stage 4 撰稿 Prompt 会给有标记的格
   * 打 `[出镜：A、B]`，`s4_memory_sync` 也用它判定角色在场。
   */
  characters?: string[];
  /**
   * Patch v4.79：人工标注的「本格旁白」。
   *
   * - `undefined`：没标注，S4 按 AI 判断走（纯字卡默认没有旁白）；
   * - 空串：只标记「这一格要讲」，句子由 S4 调小模型补；
   * - 有文字：S4 原样生成一条 beat，并让这一格作为画面出镜。
   */
  manual_narration?: string;
}

/** PATCH /episodes/{id}/panels/{panel_id}/review 的响应体（Patch v4.76）。 */
export interface PanelReviewResponse {
  panel_id: string;
  reviewed: boolean;
  /** 本话当前已核对的格数。 */
  reviewed_count: number;
}

/** PUT / DELETE /episodes/{id}/panels/{panel_id}/narration 的响应体（Patch v4.79）。 */
export interface PanelNarrationResponse {
  panel_id: string;
  /** 保存后的标注文本（空串 = 只标记让 AI 补）。 */
  text: string;
  /** 本话当前被标注的格数。 */
  marked_count: number;
}

/** PATCH /episodes/{id}/panels/{panel_id} 的请求体（Patch v4.58）。 */
export interface PanelVisionUpdatePayload {
  is_transition_blank?: boolean;
  scene_summary?: string;
  dialogues?: DialogueBubble[];
  /**
   * Patch v4.77：人工标记的出镜人物。不传 = 保持原值，传空数组 = 显式清空。
   */
  characters?: string[];
  clear_warnings?: boolean;
}

/** PATCH /episodes/{id}/panels/{panel_id} 的响应体（Patch v4.58）。 */
export interface PanelVisionUpdateResponse {
  panel_id: string;
  is_transition_blank: boolean;
  scene_summary: string;
  dialogues: DialogueBubble[];
  vision_warnings: string[];
  /** Patch v4.77：人工标记的出镜人物（旧后端没有该键时为 undefined）。 */
  characters?: string[];
}

/** POST /episodes/{id}/vision/replace-speaker 的响应体（Patch v4.58）。 */
export interface ReplaceVisionSpeakerResponse {
  episode_id: string;
  updated_panels: PanelVisionUpdateResponse[];
  replaced_dialogues: number;
  replaced_summaries: number;
}

/** GET /api/episodes/{id}/storyboard 的完整响应。 */
export interface EpisodeStoryboard {
  episode_id: string;
  source: 'auto' | 'human';
  scenes: StoryboardScene[];
  panels_index?: Record<string, StoryboardPanelInfo>;
}

/** POST /storyboard/generate 的响应。 */
export interface StoryboardGenerateResponse {
  job: {
    job_id: string;
    episode_id: string;
    series_id: string;
    episode_no: number;
    status: string;
  };
  storyboard: EpisodeStoryboard;
}

/** POST /api/episodes/{id}/reset 的响应（按步向后级联清理）。 */
export interface EpisodeResetResponse {
  episode_id: string;
  from_stage: StageId;
  cleared_stages: StageId[];
  removed_count: number;
  preserved_human_storyboard: boolean;
  stages: StageProgress[];
  logs?: string[];
}

/** POST /api/episodes/{id}/cleanup-intermediates 的响应（Patch v4.11）。 */
export interface EpisodeCleanupResponse {
  episode_id: string;
  freed_bytes: number;
  kept_bytes: number;
  archived: boolean;
  episode: EpisodeItem;
}

/** POST /api/series/{id}/cleanup-intermediates 的批量响应（Patch v4.11）。 */
export interface SeriesCleanupResponse {
  cleaned_count: number;
  freed_bytes: number;
  skipped_episode_ids: string[];
}

/** 单句配音清单项（对应后端 AudioClipMeta，Patch v4.12）。 */
export interface AudioClipMetaItem {
  beat_id: string;
  audio_path: string;
  duration_ms: number;
  pause_after_ms: number;
  word_timestamps: unknown[];
}

/** POST /api/episodes/{id}/beats/{bid}/regenerate-tts 的响应（Patch v4.12）。 */
export interface BeatRegenerateTTSResponse {
  episode_id: string;
  beat_id: string;
  clip: AudioClipMetaItem;
  duration_ms: number;
  /** 重配后最新的整话 beats（含新的 audio_duration_ms），直接替换本地基准。 */
  beats: ScriptBeat[];
  /** rerun_from_s6=true 时返回的后台任务，否则为 null。 */
  job: {
    job_id: string;
    episode_id: string;
    series_id: string;
    episode_no: number;
    status: string;
  } | null;
}

// ---------------------------------------------------------------------------
// Patch v4.6：叙事节奏自动留白（auto-pacing）
// ---------------------------------------------------------------------------
/** 自动节奏留白的执行明细（与后端 PacingReport + manifest 同步数对齐）。 */
export interface AutoPacingSummary {
  updated_count: number;
  scene_end_count: number;
  turn_count: number;
  breath_count: number;
  /** Patch v4.9：跨分镜切换底线留白命中次数。 */
  panel_switch_count?: number;
  changed_beat_ids: string[];
  /** 同步进 05_audio/audio_manifest.json 的条目数。 */
  audio_manifest_synced: number;
}

/** POST /api/episodes/{id}/script/auto-pacing 的完整响应。 */
export interface AutoPacingResponse {
  beats: ScriptBeat[];
  summary: AutoPacingSummary;
}

// ---------------------------------------------------------------------------
// Patch v4.28：全自动分配画面动效（auto-motions）
// ---------------------------------------------------------------------------
/** 自动分配画面动效的执行明细（与后端 MotionAssignReport 对齐）。 */
export interface AutoMotionSummary {
  /** 被改动的分句数。 */
  updated_count: number;
  /** 竖扫（pan_down / pan_up）处数。 */
  tall_pan_count: number;
  /** 横扫（pan_left / pan_right）处数。 */
  wide_pan_count: number;
  /** 震动（shake）处数。 */
  shake_count: number;
  /** 推拉（zoom_in / zoom_out）处数。 */
  push_pull_count: number;
  /** 静止（static）处数。 */
  static_count: number;
  changed_beat_ids: string[];
  /** 参与判定的分镜尺寸条目数。 */
  panel_meta_count?: number;
}

/** POST /api/episodes/{id}/auto-motions 的完整响应。 */
export interface AutoMotionResponse {
  beats: ScriptBeat[];
  summary: AutoMotionSummary;
}

// ---------------------------------------------------------------------------
// Patch v4.7：按幕 AI 配乐与曲库管理
// ---------------------------------------------------------------------------
/** 五档配乐情绪预设（与后端 s3b_scenes.BGM_MOOD_PRESETS 对齐）。 */
export interface BgmMoodPreset {
  mood: string;
  label: string;
  description: string;
  search_keywords: string[];
  default_suggestion: string;
}

/** 曲库中的一首曲目（作品级 scope='series' / 全局 scope='global'）。 */
export interface BgmTrackItem {
  filename: string;
  scope: 'series' | 'global';
  size_bytes: number;
  /** 经后端的流式试听地址。 */
  url: string;
}

/** GET /api/series/{id}/bgm-library 的完整响应。 */
export interface BgmLibraryResponse {
  series_id: string;
  moods: BgmMoodPreset[];
  tracks: BgmTrackItem[];
}

// ---------------------------------------------------------------------------
// Patch v4.44：漫画风格预设（多风格引擎）
// ---------------------------------------------------------------------------

/** 一个风格预设的摘要（前端下拉用）。 */
export interface StyleProfileSummary {
  id: string;
  label: string;
  description: string;
  recommended_for: string;
}

/** 风格预设的五个正交维度（数值全部由后端下发，前端只读）。 */
export interface StyleProfileSpec {
  id: string;
  label: string;
  description: string;
  recommended_for: string;
  segment: Record<string, unknown>;
  montage: Record<string, unknown>;
  narrative: Record<string, unknown>;
  motion: Record<string, unknown>;
  pacing: Record<string, unknown>;
}

/** GET /api/series/{id}/style-profile 的响应。 */
export interface SeriesStyleProfileResponse {
  /** 当前生效的预设 id。 */
  style_profile: string;
  /** 解析后的完整数值（预设 ← 作品覆盖 ← 临时覆盖三层合并）。 */
  profile: StyleProfileSpec;
  /** 作品级覆盖字典。 */
  style_overrides: Record<string, unknown>;
  /** 全部可选预设。 */
  available: StyleProfileSummary[];
}

/** POST /api/episodes/{id}/scenes/{scene_id}/compress-montage 的响应。 */
export interface CompressMontageResponse {
  /** 该幕压缩后的 Beat（字典数组）。 */
  beats: Record<string, unknown>[];
  /** 压缩报告。 */
  report: {
    scene_id: string;
    changed: boolean;
    merged_count: number;
    removed_beat_ids: string[];
    runs: { beat_ids: string[]; panel_ids: string[]; text: string }[];
    reason: string;
  };
}
