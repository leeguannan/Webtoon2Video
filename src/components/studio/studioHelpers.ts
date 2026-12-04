/**
 * Studio 纯常量与纯辅助函数（从 EpisodeStudioView.tsx 原样迁出）。
 *
 * 只做剪切，不改任何逻辑；本文件不依赖 React 状态。
 */
import type {
  CalibrationField,
  CameraMotion,
  CharacterCheckWarning,
  CharacterSyncAction,
  EpisodeRenderOptions,
  OutroMode,
  ScriptBeat,
  SeriesTtsConfigResponse,
  StageId,
  StoryboardScene,
  VoiceOption,
} from '../../types/studio';
import { PanelZoomModal } from '../PanelZoomModal';
import type { RoleOption } from '../PanelZoomModal';

/**
 * Patch v4.53：阶段 id → 「Stage N」标签。
 *
 * 重跑横幅（pendingRerunChoice）现在能同时表达「起点」与「终点」，
 * 用固定映射避免把 s5_tts 之类的 id 误写成「Stage 6」。
 */
export const STAGE_NUM_CN: Record<StageId, string> = {
  s0_catalog: 'Stage 0',
  s1_crawler: 'Stage 1',
  s2_segmenter: 'Stage 2',
  s3_vision: 'Stage 3',
  s4_scriptwriter: 'Stage 4',
  s5_tts: 'Stage 5',
  s6_timeline: 'Stage 6',
  s7_renderer: 'Stage 7',
};

/**
 * Patch v4.53：这一轮重跑（起点 fromStage、终点 toStage）会不会重建时间轴（S6）。
 *
 * 只有覆盖了 S6，「停顿已更新」的提示才可以清掉；S5 单步重跑不会重建
 * 时间轴，提示必须留着。toStage 缺省 = 一路跑到流水线末端。
 */
export function rerunRebuildsTimeline(fromStage: StageId, toStage?: StageId): boolean {
  const fromIndex = STAGE_SEQUENCE.indexOf(fromStage);
  const endIndex =
    toStage === undefined
      ? STAGE_SEQUENCE.length - 1
      : STAGE_SEQUENCE.indexOf(toStage);
  const timelineIndex = STAGE_SEQUENCE.indexOf('s6_timeline');
  // fromStage 是 s0_catalog 时 indexOf 返回 -1（它在所有阶段之前），正好成立。
  if (endIndex < 0 || timelineIndex < 0) return false;
  return fromIndex <= timelineIndex && endIndex >= timelineIndex;
}

export const DEFAULT_RENDER_OPTIONS: EpisodeRenderOptions = {
  cover_enabled: true,
  cover_text_override: null,
  outro_mode: 'inherit',
};

export const EPISODE_OUTRO_OPTIONS: Array<{ value: OutroMode; label: string }> = [
  { value: 'inherit', label: '跟随作品默认' },
  { value: 'continue', label: '待续' },
  { value: 'final', label: '完结' },
  { value: 'none', label: '不加结尾' },
];

/**
 * Patch v4.23：角色名写法告警的确认弹窗状态。
 *
 * 用户点了「保存解说稿」「保存并从 Stage 5 重跑」或带脏草稿点「从此步重跑」时，
 * 先做一次**只读**检查；发现写法不一致就停下来，让用户在三个选项里选。
 */
export interface CharacterPrompt {
  /** 后端返回的告警明细。 */
  warnings: CharacterCheckWarning[];
  /** 触发检查时的草稿快照（保存时用它，避免弹窗期间改动错位）。 */
  beats: ScriptBeat[];
  /** 保存后是否顺带从 Stage 5 重跑配音。 */
  triggerFromStage5: boolean;
  /** 保存完成后的后续动作（例如继续「从此步重跑」）。 */
  onDone?: () => void;
  /** 弹窗里的保存动作是否进行中。 */
  busy: boolean;
}

/** 告警字段的中文名（弹窗里显示）。 */
export const CHARACTER_FIELD_LABELS: Record<string, string> = {
  speaker_role: '说话人',
  narration_text: '字幕原文',
  tts_text: '送音文本',
};

/** 告警原因的中文说明（弹窗里显示）。 */
export const CHARACTER_REASON_LABELS: Record<string, string> = {
  alias_variant: '别名写法',
  homophone_variant: '同音异写',
  unregistered_speaker: '未登记的角色',
};

/**
 * Patch v4.25：把角色名告警聚合成「一次档案同步」的粒度。
 *
 * 后端 `sync_character_updates` 是按 (found_name, target_canonical) 落地的，
 * 所以同一个写法在几句里重复出现时，弹窗里只给一个选项组。
 */
export interface CharacterSyncGroup {
  /** 聚合键：found_name + '\u0000' + suggested_canonical。 */
  key: string;
  /** 用户实际写出来的角色名。 */
  found_name: string;
  /** 后端建议的规范名（未登记角色没有建议名）。 */
  suggested_canonical: string | null;
  /** 归一后的告警原因（同一组内取第一条）。 */
  reason: string;
  /** 涉及的第几句（弹窗里做提示用）。 */
  beatIds: string[];
  /** 本组允许的档案同步动作。 */
  actions: CharacterSyncAction[];
}

/** Patch v4.25：档案同步动作的中文名（弹窗里显示）。 */
export const CHARACTER_SYNC_ACTION_LABELS: Record<CharacterSyncAction, string> = {
  promote_canonical: '记为规范名（原名降为别名）',
  add_alias: '记为合法别名（不再提醒）',
  register_character: '登记进作品角色档案',
};

/** Patch v4.25：某条告警允许的档案同步动作。 */
export const characterSyncActionsFor = (
  reason: string,
  suggestedCanonical: string | null
): CharacterSyncAction[] => {
  if (reason === 'unregistered_speaker') return ['register_character'];
  if (reason === 'alias_variant' || reason === 'homophone_variant') {
    // 没有规范名就没法「降级原名 / 挂到规范名下」，只能放行不改档案。
    if (!suggestedCanonical) return [];
    return ['promote_canonical', 'add_alias'];
  }
  return [];
};

/**
 * Patch v4.25：按 (found_name, suggested_canonical) 聚合告警。
 *
 * 同一组里出现多种原因时，取并集（未登记角色只会是 register_character）。
 */
export const buildCharacterSyncGroups = (
  warnings: CharacterCheckWarning[]
): CharacterSyncGroup[] => {
  const groups = new Map<string, CharacterSyncGroup>();
  warnings.forEach((warning) => {
    const found = (warning.found_name ?? '').trim();
    if (!found) return;
    const suggested = warning.suggested_canonical ?? null;
    const key = `${found}\u0000${suggested ?? ''}`;
    const existing = groups.get(key);
    if (existing) {
      if (!existing.beatIds.includes(warning.beat_id)) {
        existing.beatIds.push(warning.beat_id);
      }
      characterSyncActionsFor(warning.reason, suggested).forEach((action) => {
        if (!existing.actions.includes(action)) existing.actions.push(action);
      });
      return;
    }
    groups.set(key, {
      key,
      found_name: found,
      suggested_canonical: suggested,
      reason: warning.reason,
      beatIds: [warning.beat_id],
      actions: characterSyncActionsFor(warning.reason, suggested),
    });
  });
  return Array.from(groups.values());
};

/**
 * Patch v4.42：新增 'sfx' 标签页（音效资源管理器）。
 *
 * 放在 script 之后而不是最末尾，是因为「给这一句加音效」是解说审核的
 * 配套动作，用户在审核台改完字就应该能顺手去曲库里挑一个音效。
 */
export type StudioTab = 'panels' | 'storyboard' | 'script' | 'timeline' | 'preview';

/** 单话流水线顺序（S1 ~ S7）；S0 是作品级，不参与「向后清理」。 */
export const STAGE_SEQUENCE: StageId[] = [
  's1_crawler',
  's2_segmenter',
  's3_vision',
  's4_scriptwriter',
  's5_tts',
  's6_timeline',
  's7_renderer',
];

/**
 * Patch v4.12：用户在审核台可以改的字段。
 *
 * 判定「草稿是否还有未落盘改动」时只看这些字段；`audio_duration_ms`、
 * `resolved_voice` 都是后端派生的，不算用户改动。
 */
export const DRAFT_EDITABLE_FIELDS: Array<keyof ScriptBeat> = [
  'narration_text',
  'tts_text',
  'emotion_instruction',
  'speaker_role',
  'speaker_gender',
  'voice_override',
  'speed_override',
  'pause_after_ms',
  'target_panel_ids',
  'motion',
  'focus_hint',
  'sfx_cue',
  /** Patch v4.40：音效在本句内的落点（首 / 中 / 尾）。 */
  'sfx_position',
  /** Patch v4.13：这条解说归属的镜头组（幕）。 */
  'scene_id',
  /**
   * Patch v4.47c+d（P0）：表现力字段必须纳入脏状态比对，
   * 否则只改情绪/声场/力度/音高/锁定时 hasDraftChanges 识别不到，
   * 保存按钮不亮，还会被后台轮询刷新覆盖。
   */
  'emotion',
  'emotion_source',
  'tts_sound_effect',
  'tts_intensity',
  'tts_pitch',
  'manual_locks',
];

/** 把字段值归一化成可比字符串（null/undefined 视作空，数组按 JSON 比）。 */
export const normDraftField = (value: unknown): string => {
  if (value === null || value === undefined) return '';
  if (Array.isArray(value)) return JSON.stringify(value);
  return String(value);
};

/**
 * Patch v4.12：草稿与已落盘剧本之间是否还有差异。
 *
 * `skipBeatId` 用于单句重配：那一句的改动已经随请求落盘，不该再算作未保存改动。
 */
export const hasDraftChanges = (
  draft: ScriptBeat[],
  saved: ScriptBeat[],
  skipBeatId?: string
): boolean => {
  if (draft.length !== saved.length) return true;
  const savedMap = new Map(saved.map((beat) => [beat.beat_id, beat]));
  for (const beat of draft) {
    if (skipBeatId && beat.beat_id === skipBeatId) continue;
    const other = savedMap.get(beat.beat_id);
    if (!other) return true;
    for (const field of DRAFT_EDITABLE_FIELDS) {
      if (normDraftField(beat[field]) !== normDraftField(other[field])) return true;
    }
  }
  return false;
};

/**
 * Patch v4.14：句中可插停顿标签的标点（取第一个「前后都有文字」的标点）。
 *
 * 停顿标签必须夹在两段可发音文字之间，所以只能落在句中标点之后；
 * 句首 / 句尾的标点不算（前面或后面没有文字）。
 */
export const PAUSE_INSERT_MARKS = ['，', '、', '；', '……', '——'] as const;

export const findSentenceMark = (
  text: string
): { index: number; text: string } | null => {
  let best: { index: number; text: string } | null = null;
  for (const mark of PAUSE_INSERT_MARKS) {
    const index = text.indexOf(mark);
    if (index < 0) continue;
    if (!best || index < best.index) best = { index, text: mark };
  }
  if (!best) return null;
  if (best.index <= 0) return null;
  if (best.index + best.text.length >= text.length) return null;
  return best;
};

export const MOTION_LABELS: Record<CameraMotion, string> = {
  zoom_in: 'ZOOM_IN 缓推',
  zoom_out: 'ZOOM_OUT 缓拉',
  pan_down: 'PAN_DOWN 竖扫',
  pan_up: 'PAN_UP 上移',
  // Patch v4.28：横向扫镜。
  pan_left: 'PAN_LEFT 左横扫',
  pan_right: 'PAN_RIGHT 右横扫',
  shake: 'SHAKE 震动',
  static: 'STATIC 静止',
};

/**
 * Patch v4.40：音效在本句内的落点档位（首 / 中 / 尾）。
 *
 * 这是「整句级」的粗锚点；句中精确落点用送音文本里的 `[sfx:key]` 内联标签。
 */

// Patch v4.31：下拉里**推荐**的动效清单——竖扫（pan_down / pan_up）已从自动
// 链路下线，默认不再展示，避免用户被推荐一个系统不会再自动分配的动作。
// 老剧本里残留的竖扫仍可通过「保留当前值」显示出来（见 motionOptions）。
export const RECOMMENDED_MOTIONS: CameraMotion[] = [
  'static',
  'zoom_in',
  'zoom_out',
  'pan_left',
  'pan_right',
  'shake',
];

/**
 * 审核表运镜下拉的选项：推荐的 6 种 + （仅当该句当前值是已下线的旧版竖扫时）
 * 临时保留当前值，避免 select 找不到匹配项而显示异常。
 */
export const motionOptions = (current: CameraMotion): CameraMotion[] =>
  RECOMMENDED_MOTIONS.includes(current) ? RECOMMENDED_MOTIONS : [current, ...RECOMMENDED_MOTIONS];

// ---------------------------------------------------------------------------
// Patch v4.39：按幕归属排序（与后端 core.panel_scope.order_beats_by_scene 同口径）
// ---------------------------------------------------------------------------

/**
 * 按「幕归属」给解说句排序 —— 成片播放顺序的唯一口径。
 *
 * Stage 4 是逐幕写作的（4B 一章一章生成），合并进全话数组时可能把
 * A 幕的句子落在 B 幕的句子中间。那句话的画面本身是对的（就是 A 幕
 * 那格分镜），可它挂在数组里更靠后的位置，成片按数组顺序播放，于是
 * 那句话的画面会出现在剧情该出现之后 —— 用户报的「画面和配音跑到了
 * 不该在的位置」正是这一类。
 *
 * 规则：幕按镜头编排的顺序，幕内保持原有先后（不破坏叙事顺序）；
 * 没写归属幕的句子按第一张目标分镜反查所属幕；仍认不出的按原序置末。
 * 幂等：连排两次结果相同。
 */
export function orderBeatsByScene(
  beats: ScriptBeat[],
  scenes: StoryboardScene[]
): ScriptBeat[] {
  const enabled = scenes.filter((scene) => scene.enabled !== false);
  if (enabled.length === 0) return beats;
  const sceneIds = new Set(enabled.map((scene) => scene.scene_id));
  const owner = new Map<string, string>();
  for (const scene of enabled) {
    for (const panelId of scene.panel_ids) {
      if (!owner.has(panelId)) owner.set(panelId, scene.scene_id);
    }
  }
  const buckets = new Map<string, ScriptBeat[]>();
  const orphans: ScriptBeat[] = [];
  for (const beat of beats) {
    let sceneId = (beat.scene_id ?? '').trim();
    if (!sceneIds.has(sceneId)) {
      const first = beat.target_panel_ids?.[0];
      const guessed = first ? owner.get(first) : undefined;
      sceneId = guessed ?? '';
    }
    if (sceneIds.has(sceneId)) {
      const bucket = buckets.get(sceneId) ?? [];
      bucket.push(beat);
      buckets.set(sceneId, bucket);
    } else {
      orphans.push(beat);
    }
  }
  const ordered: ScriptBeat[] = [];
  for (const scene of enabled) {
    ordered.push(...(buckets.get(scene.scene_id) ?? []));
  }
  ordered.push(...orphans);
  return ordered;
}

// ---------------------------------------------------------------------------
// Patch v4.35：折叠偏好（localStorage 记忆）
// ---------------------------------------------------------------------------

/**
 * 读取折叠偏好。
 *
 * 流水线 / 封页两块信息密度高，一话 200~300 分镜时会把首屏撑满，
 * 用户要滚很久才看到分镜与审核表。折叠态记在 localStorage 里，跨话次保留。
 * 隐私模式下 localStorage 不可用 → 退化为「不折叠」，不影响功能。
 */
export function readCollapsePref(key: string): boolean {
  try {
    return window.localStorage.getItem(key) === '1';
  } catch {
    return false;
  }
}

/** 写回折叠偏好。 */
export function writeCollapsePref(key: string, collapsed: boolean): void {
  try {
    window.localStorage.setItem(key, collapsed ? '1' : '0');
  } catch {
    /* 忽略：仅影响折叠偏好，不影响任何数据 */
  }
}

/** Patch v4.35：流水线折叠偏好的 localStorage 键。 */
export const PIPELINE_COLLAPSE_KEY = 'w2v.studio.pipelineCollapsed';
/** Patch v4.35：封页折叠偏好的 localStorage 键。 */
export const BRANDING_COLLAPSE_KEY = 'w2v.studio.brandingCollapsed';

// ---------------------------------------------------------------------------
// Patch v4.35：审核台的轻量筛选
// ---------------------------------------------------------------------------

/**
 * 审核台的筛选档位。
 *
 * 搜索 + 筛选是**定位**手段，不是改稿手段：命中的句子照常可编辑可保存，
 * 没命中的句子只是暂时不渲染，内容一条都不会丢。
 */
export type ScriptFilterKey =
  | 'all'
  | 'length'
  | 'multi_panel'
  | 'custom_tts'
  | 'voice_tuned'
  | 'ai_calibrated';

export const SCRIPT_FILTER_LABELS: Record<ScriptFilterKey, string> = {
  all: '全部',
  length: '字数预警',
  multi_panel: '多格轮播',
  custom_tts: '自定义送音',
  voice_tuned: '改过音色/语速',
  ai_calibrated: 'AI 已校正',
};

/**
 * Patch v4.45：批量说话人批改里「未标记」的哨兵值。
 *
 * 用哨兵而不是空字符串，是因为 `<select>` 的空值同时代表「没选」——
 * 两者必须区分开，否则用户选「未标记」会被当成没选择而拒绝执行。
 */
export const BULK_ROLE_UNMARKED = '__unmarked_speaker__';

/**
 * Patch v4.47e：旁白类说话人（与后端 s4b_calibrator._NARRATOR_ROLES 同口径）。
 *
 * 旁白只作客观叙述，禁止配置情绪与声场；空 speaker_role 也按旁白处理。
 */
export const NARRATOR_ROLE_NAMES = ['', 'narrator', '旁白', '解说', '讲解者'];

export const isNarratorRole = (role: string | null | undefined): boolean => {
  const normalized = (role ?? '').trim().toLowerCase();
  return NARRATOR_ROLE_NAMES.includes(normalized);
};

/**
 * Patch v4.47e：句子切回旁白时要清掉的表现力字段。
 *
 * 情绪 / 情绪来源 / 声场 / 力度全部回安全缺省，并从 manual_locks 摘掉
 * emotion 与 voice_effect（旁白上这两把锁没有意义）；音高 tts_pitch 保留 ——
 * 后端旁白护栏只清情绪 / 声场 / 力度，不拦音高。
 */
export const narratorPerformancePatch = (beat: ScriptBeat): Partial<ScriptBeat> => {
  const manualLocks = (beat.manual_locks ?? []).filter(
    (field) => field !== 'emotion' && field !== 'voice_effect'
  );
  return {
    emotion: null,
    emotion_source: 'auto',
    tts_sound_effect: null,
    tts_intensity: null,
    manual_locks: manualLocks,
  };
};

/**
 * Patch v4.47：情绪档位（与后端 `MINIMAX_STABLE_EMOTIONS` 同口径）。
 *
 * 第一项「自动」= 不写 emotion，交给 AI 校正模型或后端默认推断。
 * 这里**不含** `whisper`——MiniMax t2a_v2 的稳定情绪枚举里没有它。
 */
export const EMOTION_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: '默认（跟随台词语气）' },
  { value: 'happy', label: '开心' },
  { value: 'sad', label: '难过' },
  { value: 'angry', label: '愤怒' },
  { value: 'fearful', label: '恐惧' },
  { value: 'disgusted', label: '厌恶' },
  { value: 'surprised', label: '惊讶' },
  { value: 'calm', label: '平静' },
  { value: 'fluent', label: '流畅' },
];

/**
 * Patch v4.47：声场特效（与后端 `MINIMAX_SOUND_EFFECTS` 同口径）。
 *
 * 第一项「正常」= 不写 tts_sound_effect。
 */
export const VOICE_EFFECT_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: '正常' },
  { value: 'lofi_telephone', label: '电话音' },
  { value: 'spacious_echo', label: '回忆回声' },
  { value: 'auditorium_echo', label: '礼堂回声' },
  { value: 'robotic', label: '机械音' },
];

/** Patch v4.47：人工锁定字段的展示名（manual_locks 与后端 MANUAL_LOCK_FIELDS 同口径）。 */
export const MANUAL_LOCK_LABELS: Record<string, string> = {
  emotion: '情绪',
  voice_effect: '声场',
  tts_text: '送音',
  sfx: '音效',
  pause_after_ms: '停顿',
  motion: '运镜',
};

/** Patch v4.47：AI 一键校正可勾选的字段（与后端 CALIBRATION_FIELDS 同口径）。 */
export const CALIBRATION_FIELD_OPTIONS: Array<{ value: CalibrationField; label: string }> = [
  { value: 'emotion', label: '情绪' },
  { value: 'voice_effect', label: '声场/力度' },
  { value: 'tts_text', label: '语气停顿' },
  { value: 'sfx', label: '句中音效' },
  { value: 'pause_after_ms', label: '留白' },
  { value: 'motion', label: '运镜' },
];

/** 筛选档位的展示顺序（与命令栏从左到右一致）。 */
export const SCRIPT_FILTER_ORDER: ScriptFilterKey[] = [
  'all',
  'length',
  'multi_panel',
  'custom_tts',
  'voice_tuned',
  'ai_calibrated',
];

/**
 * Patch v4.49：会改变这一句配音结果的字段。
 *
 * 只要这些字段上有**未保存**的改动，试听就不能直接放旧的成品 WAV ——
 * 那会让人以为「改了没用」。此时走即时试听（后端按草稿现合成一句）。
 */
export const TTS_AFFECTING_FIELDS: ReadonlyArray<keyof ScriptBeat> = [
  'narration_text',
  'tts_text',
  'speaker_role',
  'voice_override',
  'speed_override',
  'emotion',
  'tts_sound_effect',
  'tts_intensity',
  'tts_pitch',
];

// ---------------------------------------------------------------------------
// Patch v4.25：分镜缩略图 / 角色解析工具 / 审核表行组件
// ---------------------------------------------------------------------------

/**
 * Patch v4.25：分镜缩略图 URL。
 *
 * 后端提供 `GET /api/episodes/{id}/panels/{filename}?w=<像素>` 缩略图接口（返回 JPEG），
 * 这里在原图 URL 上追加 / 替换 `w` 查询参数：原图 URL 没有 `?` 时用 `?w=`，
 * 有 `?` 时用 `&w=`；已经带 `w=` 的直接替换，避免出现 `?w=140&w=180` 这种重复键。
 *
 * 大图预览与分镜放大弹窗（PanelZoomModal）继续用原图 URL，不走缩略图。
 */
export const panelThumbUrl = (url: string, width: number): string => {
  if (!url) return url;
  if (/[?&]w=\d+/.test(url)) {
    return url.replace(/([?&])w=\d+/, `$1w=${width}`);
  }
  return `${url}${url.includes('?') ? '&' : '?'}w=${width}`;
};

/**
 * Patch v4.25：角色 → 性别（从组件体内提到模块级，供审核表行组件复用）。
 *
 * 改角色时必须同步 speaker_gender：Stage 4 留下的性别属于**原来那个角色**
 * （男角色改成女角色后仍是 male），不跟着改就会用错音色的兜底槽位。
 */
export const genderForRoleOf = (
  role: string,
  seriesTts: SeriesTtsConfigResponse | null
): 'male' | 'female' | 'unknown' => {
  const lowered = role.trim().toLowerCase();
  if (!lowered) return 'unknown';
  if (lowered === 'male' || lowered.startsWith('male_')) return 'male';
  if (lowered === 'female' || lowered.startsWith('female_')) return 'female';
  const character = (seriesTts?.characters ?? []).find((c) =>
    [c.name, ...(c.aliases ?? [])].some(
      (key) => key.trim().toLowerCase() === lowered
    )
  );
  const gender = (character?.gender ?? '').toLowerCase();
  return gender === 'male' || gender === 'female' ? gender : 'unknown';
};

/**
 * Patch v4.25：说话人候选（模块级版本，参数化以便审核表行组件复用）。
 *
 * 只让用户选**角色**，音色由角色自动带出（讲解者 / 通用男声 / 通用女声 / 角色专属），
 * 避免在一堆音色 ID 里挑花眼。
 */
export const roleOptionsForBeat = (
  beat: ScriptBeat,
  seriesTts: SeriesTtsConfigResponse | null,
  roleNames: string[]
): RoleOption[] => {
  const currentRole = (beat.speaker_role ?? '').trim();
  const options: RoleOption[] = [];
  if (
    currentRole &&
    !['narrator', 'male', 'female'].includes(currentRole) &&
    !roleNames.includes(currentRole)
  ) {
    options.push({
      value: currentRole,
      label: `当前角色 ${currentRole}（旧槽位）`,
    });
  }
  options.push({ value: '', label: '不指定（按性别兜底）' });
  options.push({ value: 'narrator', label: '讲解者（旁白）' });
  options.push({ value: 'male', label: '通用男声' });
  options.push({ value: 'female', label: '通用女声' });
  roleNames.forEach((name) => {
    options.push({
      value: name,
      label: seriesTts?.character_voices?.[name]
        ? name
        : `${name}（未单独配置音色）`,
    });
  });
  return options;
};

/**
 * Patch v4.25：按当前 ``speaker_role`` 从作品级 TTS 配置算出角色默认语速（模块级版本）。
 */
export const roleSpeedForBeatOf = (
  beat: ScriptBeat,
  seriesTts: SeriesTtsConfigResponse | null
): number => {
  const fallback =
    beat.resolved_voice?.role_speed ?? beat.resolved_voice?.speed ?? 1.15;
  if (!seriesTts) return fallback;
  const role = (beat.speaker_role ?? '').trim();
  if (!role) return fallback;
  if (role === 'narrator' || role === '旁白' || role === '解说') {
    return seriesTts.narrator.speed;
  }
  const cast = seriesTts.character_voices[role];
  if (cast) return cast.speed;
  if (role === 'male') return seriesTts.default_male.speed;
  if (role === 'female') return seriesTts.default_female.speed;
  return fallback;
};

/**
 * Patch v4.25：一条 beat 的「本句配音」说明（模块级版本）。
 *
 * 后端已给出权威结果（``resolved_voice``，与 Stage 5 同一套解析）；这里再按当前
 * 下拉选择做一次**本地预览**，改角色后能立刻看到会换成谁，保存重跑后以服务端为准。
 */
export const beatVoiceInfoBase = (
  beat: ScriptBeat,
  seriesTts: SeriesTtsConfigResponse | null,
  roleNames: string[]
): {
  label: string;
  voice: string;
  pending: boolean;
  hint: string;
  speed: number;
  roleSpeed: number;
  speedOverridden: boolean;
} => {
  const roleSpeed = roleSpeedForBeatOf(beat, seriesTts);
  const speedOverridden = beat.speed_override != null;
  const speed = speedOverridden ? (beat.speed_override as number) : roleSpeed;
  const speedFields = { speed, roleSpeed, speedOverridden };
  // Patch v4.2：逐句指定音色（voice_override）优先级最高，与后端 s5_tts 解析保持一致。
  const override = (beat.voice_override ?? '').trim();
  if (override) {
    return {
      label: '指定音色',
      voice: override,
      pending: false,
      hint: '已逐句指定音色，改选角色可恢复按角色解析',
      ...speedFields,
    };
  }
  const resolved = beat.resolved_voice;
  const role = (beat.speaker_role ?? '').trim();
  const base = {
    label: resolved?.label ?? '待解析',
    voice: resolved?.voice ?? '—',
    pending: false,
    hint: '',
    ...speedFields,
  };
  if (!seriesTts) return base;
  if (!role) {
    return {
      label: '不指定 · 按性别兜底',
      voice: base.voice,
      pending: !!resolved,
      hint: '按角色性别选通用男声 / 通用女声',
      ...speedFields,
    };
  }
  if (role === 'narrator' || role === '旁白' || role === '解说') {
    return {
      label: '讲解者（旁白）',
      voice: seriesTts.narrator.voice,
      pending: false,
      hint: '',
      ...speedFields,
    };
  }
  const cast = seriesTts.character_voices[role];
  if (cast) {
    return {
      label: `角色专属 · ${role}`,
      voice: cast.voice,
      pending: false,
      hint: '',
      ...speedFields,
    };
  }
  if (role === 'male') {
    return {
      label: '通用男声',
      voice: seriesTts.default_male.voice,
      pending: false,
      hint: '',
      ...speedFields,
    };
  }
  if (role === 'female') {
    return {
      label: '通用女声',
      voice: seriesTts.default_female.voice,
      pending: false,
      hint: '',
      ...speedFields,
    };
  }
  if (roleNames.includes(role)) {
    // 作品角色表里有这个角色，但没单独配音色 → Stage 5 按性别兜底。
    return {
      label: `角色 ${role} · 按性别兜底`,
      voice: base.voice,
      pending: false,
      hint: '该角色未单独配置音色，可改选通用男声 / 通用女声',
      ...speedFields,
    };
  }
  // 旧槽位角色（male_antagonist 之类）：按后端给出的性别落到作品级通用槽位。
  if (resolved?.gender === 'male') {
    return {
      label: '通用男声',
      voice: seriesTts.default_male.voice,
      pending: false,
      hint: '旧槽位角色，改选角色名可切到专属音色',
      ...speedFields,
    };
  }
  if (resolved?.gender === 'female') {
    return {
      label: '通用女声',
      voice: seriesTts.default_female.voice,
      pending: false,
      hint: '旧槽位角色，改选角色名可切到专属音色',
      ...speedFields,
    };
  }
  return { ...base, hint: '旧槽位角色，改选角色名可切到专属音色' };
};

/** Patch v4.27：一条 beat 的「本句配音」说明（含音色的友好中文名）。 */
export type BeatVoiceInfo = ReturnType<typeof beatVoiceInfoBase> & {
  /** 音色的友好中文名（取不到就回退成音色 ID 本身）。 */
  voiceName: string;
};

/**
 * Patch v4.27：一条 beat 的「本句配音」说明（模块级版本）。
 *
 * 与 `beatVoiceInfoBase` 同口径，只是多带一个 `voiceName`：MiniMax 音色 ID
 * 长且是英文（如 `Chinese (Mandarin)_Radio_Host`），界面上要显示「电台男主播」
 * 这类中文名才认得出来，所以按 voice_id / id 索引查表。
 */
export const beatVoiceInfoOf = (
  beat: ScriptBeat,
  seriesTts: SeriesTtsConfigResponse | null,
  roleNames: string[],
  voiceOptionMap?: Map<string, VoiceOption>
): BeatVoiceInfo => {
  const base = beatVoiceInfoBase(beat, seriesTts, roleNames);
  const friendly = voiceOptionMap?.get(base.voice)?.display_name?.trim();
  return { ...base, voiceName: friendly || base.voice };
};

/**
 * Patch v4.38：音效试听（模块级**单一** Audio 实例）。
 *
 * 一话 120 行、每行一个试听按钮，用 new Audio() 逐个 new 会让多个音效
 * 同时响（点一个响一片）。这里全局只留一个实例，播新的先停掉旧的。
 */
let sfxPreviewAudio: HTMLAudioElement | null = null;

export function playSfxPreview(url: string): void {
  if (!url) return;
  try {
    if (sfxPreviewAudio) {
      sfxPreviewAudio.pause();
      sfxPreviewAudio.currentTime = 0;
    }
    const audio = new Audio(url);
    sfxPreviewAudio = audio;
    void audio.play().catch(() => {
      /* 浏览器自动播放策略拦截时静默失败 */
    });
  } catch {
    /* 素材损坏 / 格式不支持时不影响审核台其余功能 */
  }
}

/**
 * Patch v4.25：改说话人角色时要同步落的字段（模块级版本）。
 *
 * a) speaker_gender 始终跟着角色走，选回「不指定」（空串）时重置为 unknown；
 * b) 清掉历史逐句音色 voice_override，恢复按角色解析，避免界面角色与实际音色不一致；
 * c) 一并清空单句语速微调 speed_override，让新角色自带的默认语速自动生效。
 */
export const speakerRolePatchOf = (
  beat: ScriptBeat,
  nextRole: string,
  seriesTts: SeriesTtsConfigResponse | null
): Partial<ScriptBeat> => {
  const patch: Partial<ScriptBeat> = {
    speaker_role: nextRole,
    speaker_gender: nextRole ? genderForRoleOf(nextRole, seriesTts) : 'unknown',
    speed_override: null,
  };
  if ((beat.voice_override ?? '').trim()) patch.voice_override = '';
  return patch;
};

/**
 * Patch v4.25：空幕列表常量。
 *
 * `sceneStoryboard?.scenes ?? []` 每次渲染都会造一个新数组，会让依赖它的
 * useMemo（幕选项、脏标记）每次都重算；这里给一个稳定的空数组兜底。
 */
export const EMPTY_SCENES: StoryboardScene[] = [];


export const INLINE_SFX_TAG_PATTERN = /\[\s*sfx\s*:\s*([a-zA-Z0-9_-]+)\s*\]/g;

export function inlineSfxKeys(text: string): string[] {
  const keys: string[] = [];
  if (!text) return keys;
  for (const match of text.matchAll(INLINE_SFX_TAG_PATTERN)) {
    const key = match[1]?.trim().toLowerCase() ?? '';
    if (key && !keys.includes(key)) keys.push(key);
  }
  return keys;
}

