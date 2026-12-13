/**
 * 后端响应 → 前端类型的数据适配层（PATCH v4.59 从 ``App.tsx`` 抽离）。
 *
 * 这一层只做纯数据归一化与 HTTP 请求封装，不依赖 React，
 * 便于在 ``App.tsx``、子组件与测试之间复用。
 */

import type {
  ArcSummary,
  CharacterProfile,
  EpisodeDigest,
  EpisodeItem,
  EpisodePublishCopy,
  EpisodeRenderStatus,
  PlotThread,
  VoiceOption,
  PronunciationRule,
  RenderQuality,
  RunMode,
  ScriptBeat,
  SceneTransitionKind,
  SeriesItem,
  StageId,
  StageStatus,
  StudioConfig,
  VideoEncoder,
} from '../types/studio';
import { isFinalReady } from '../types/studio';

export const STAGE_ORDER: StageId[] = [
  's0_catalog',
  's1_crawler',
  's2_segmenter',
  's3_vision',
  's4_scriptwriter',
  's5_tts',
  's6_timeline',
  's7_renderer',
];

export const EPISODE_STATUSES: EpisodeItem['status'][] = [
  'idle',
  'queued',
  'running',
  'done',
  'failed',
];

export const STAGE_STATUSES: StageStatus[] = ['pending', 'running', 'done', 'failed'];

export const API_BASE = '/api';

export const FALLBACK_CONFIG: StudioConfig = {
  bailianBaseUrl: '',
  visionModel: '',
  /** Patch v4.22：后端未就绪时的识图模型下拉兜底。 */
  visionModelOptions: [
    'qwen3.7-plus',
    'qwen-vl-max',
    'qwen3-vl-plus',
    'deepseek-v4.1-flash-1017',
  ],
  scriptModel: '',
  storyModel: '',
  /** Patch v4.47：AI 校正模型（空串 = 沿用脚本模型）。 */
  calibratorModel: '',
  /** Patch v4.47：后端未就绪时的校正模型候选兜底。 */
  calibratorModelOptions: [
    'qwen4-max',
    'qwen3.8-max',
    'qwen3.7-plus',
    'qwen-plus',
    'deepseek-v4.1-flash-1017',
  ],
  /** Patch v4.47c：S4 出稿后默认不自动校正，先人工改稿再手动触发。 */
  autoCalibrateAfterS4: false,
  ttsModel: '',
  ttsVoice: 'Cherry',
  maxImageLongEdge: 1280,
  aspectRatio: '9:16',
  bgmDuckingDb: -18,
  /** Patch v4.51：后端未就绪时的视频编码器兜底（与后端默认值一致）。 */
  videoEncoder: 'auto',
  /** Patch v4.51：后端未就绪时的分段缓存兜底（与后端默认值一致）。 */
  enableSegmentCache: true,
  /** Patch v4.60：FFmpeg 路径兜底（留空 = PATH 里的 ffmpeg；切 ffmpeg-full 才有 libass）。 */
  ffmpegBin: '',
  /** Patch v4.51 收尾：后端未就绪时的章节并发兜底（与后端默认值一致）。 */
  s4Chapters: 4,
  /** Patch v4.57：后端未就绪时按默认开启记忆确认门禁。 */
  requireMemoryConfirmation: true,
  /** Patch v4.60：后端未就绪时的表现力增强兜底（全部关闭 = 历史行为不变）。 */
  enableLocalFaceFocus: false,
  localFaceModelPath: '',
  localTextDetectorModelPath: '',
  enableSceneTransitions: false,
  sceneTransitionDefault: 'fadeblack',
  sceneTransitionDurationMs: 250,
  enableSubpixelMotion: false,
  enableDepthParallax: false,
  depthModelPath: '',
  depthParallaxStrength: 0.012,
  enableDynamicSubtitles: false,
};

export type RawStoryBible = {
  series_id: string;
  narration_style: string;
  characters: CharacterProfile[];
  plot_threads: PlotThread[];
  arc_summaries: ArcSummary[];
  recent_digests: EpisodeDigest[];
  snapshots_ep_nos: number[];
};

export type RawEpisode = {
  episode_no: number;
  episode_id: string;
  title?: string;
  publish_date?: string;
  viewer_url?: string;
  is_locked?: boolean;
  selected?: boolean;
  current_stage?: string;
  status?: string;
  video_duration_ms?: number;
  stages?: EpisodeItem['stages'];
  panels?: EpisodeItem['panels'];
  beats?: EpisodeItem['beats'];
  logs?: string[];
  archived?: boolean;
  disk_bytes?: number;
  reclaimable_bytes?: number;
  /** Patch v4.52：出片画质状态（正式高清 / 审片草稿）。 */
  render_status?: EpisodeRenderStatus;
  /** Patch v4.57：单话记忆确认状态 / 体检摘要 / 闸门阻断话次。 */
  memory_status?: EpisodeItem['memory_status'];
  memory_audit_summary?: EpisodeItem['memory_audit_summary'];
  blocked_by_episode_no?: number | null;
  /** Patch v4.67：单话「AI 发布文案」（尚未生成过时为 null）。 */
  publish_copy?: EpisodePublishCopy | null;
  /** Patch v4.75：人工素材来源（无素材时 source_type 为空串）。 */
  source_type?: string;
  source_origin?: string;
  source_imported_at?: string;
  source_image_count?: number;
};

export type RawSeries = {
  series_id: string;
  series_title: string;
  list_url?: string;
  narration_voice_override?: string | null;
  story_bible: RawStoryBible;
  episodes: RawEpisode[];
};

export type RawConfig = {
  bailianBaseUrl: string;
  visionModel: string;
  /** Patch v4.22：识图模型候选清单。 */
  visionModelOptions?: string[];
  scriptModel: string;
  /** Patch v3.3 Patch 15：Stage 4A 说书体模型与候选清单。 */
  storyModel?: string;
  storyModelOptions?: string[];
  scriptModelOptions?: string[];
  /** Patch v4.47：AI 校正模型（空串 = 沿用脚本模型）与候选清单。 */
  calibratorModel?: string;
  calibratorModelOptions?: string[];
  /** Patch v4.47c：S4 出稿后自动运行 AI 校正（后端默认 false）。 */
  autoCalibrateAfterS4?: boolean;
  ttsModel: string;
  ttsVoice: string;
  /** Patch v3.4 Patch 16：TTS 模型候选 + 两套供应商的音色清单（供下拉与试听）。 */
  ttsModelOptions?: string[];
  ttsVoiceOptions?: VoiceOption[];
  minimaxVoiceOptions?: VoiceOption[];
  maxImageLongEdge: number;
  aspectRatio: string;
  bgmDuckingDb: number;
  timeoutS?: number;
  maxRetries?: number;
  /** Patch v4.51：Stage 7 视频编码器（后端 render.video_encoder，camelCase 下发）。 */
  videoEncoder?: VideoEncoder;
  /** Patch v4.51：Stage 7 分段级内容寻址缓存（后端 render.enable_segment_cache）。 */
  enableSegmentCache?: boolean;
  /** Patch v4.60：FFmpeg 可执行文件路径（后端 render.ffmpeg_bin）。 */
  ffmpegBin?: string;
  /** Patch v4.51 收尾：Stage 4B 章节并发（后端 concurrency.s4_chapters）。 */
  s4Chapters?: number;
  /** Patch v4.57：跨话推进前需人工确认上一话记忆（后端默认 true）。 */
  requireMemoryConfirmation?: boolean;
  /** Patch v4.60：S3 本地面部焦点精修（后端 render.enable_local_face_focus）。 */
  enableLocalFaceFocus?: boolean;
  /** Patch v4.60：本地面部检测 ONNX 权重路径（后端 render.local_face_model_path）。 */
  localFaceModelPath?: string;
  /** Patch v4.60：本地气泡检测 ONNX 权重路径（后端 render.local_text_detector_model_path）。 */
  localTextDetectorModelPath?: string;
  /** Patch v4.60：S7 幕间转场开关（后端 render.enable_scene_transitions）。 */
  enableSceneTransitions?: boolean;
  /** Patch v4.60：跨幕默认转场类型（后端 render.scene_transition_default）。 */
  sceneTransitionDefault?: SceneTransitionKind;
  /** Patch v4.60：默认转场时长毫秒（后端 render.scene_transition_duration_ms）。 */
  sceneTransitionDurationMs?: number;
  /** Patch v4.60：S7 亚像素运镜开关（后端 render.enable_subpixel_motion）。 */
  enableSubpixelMotion?: boolean;
  /** Patch v4.60：S7 2.5D 景深视差开关（后端 render.enable_depth_parallax）。 */
  enableDepthParallax?: boolean;
  /** Patch v4.60：本地深度模型路径（后端 render.depth_model_path）。 */
  depthModelPath?: string;
  /** Patch v4.60：视差错位强度（后端 render.depth_parallax_strength）。 */
  depthParallaxStrength?: number;
  /** Patch v4.60：动态逐字字幕开关（后端 render.enable_dynamic_subtitles）。 */
  enableDynamicSubtitles?: boolean;
};

export type RawRule = {
  id: string;
  series_id?: string | null;
  source: string;
  replacement: string;
  note?: string;
};

export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, message: string, detail: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    let structured: unknown = null;
    try {
      const data = await res.json();
      if (typeof data?.detail === 'string') {
        detail = data.detail;
      } else if (Array.isArray(data?.detail) && data.detail.length > 0) {
        // FastAPI 422 校验错误是对象数组，压成一行人话。
        detail = data.detail
          .map((item: { loc?: unknown[]; msg?: string }) => {
            const field = Array.isArray(item?.loc) ? item.loc.slice(-1)[0] : '';
            return field ? `${field}: ${item?.msg ?? ''}` : String(item?.msg ?? '');
          })
          .join('；');
      } else if (data?.detail && typeof data.detail === 'object') {
        // Patch v4.57：结构化 detail（如 409 MEMORY_CONFIRMATION_REQUIRED）。
        structured = data.detail;
        const maybeMessage = (data.detail as { message?: unknown }).message;
        if (typeof maybeMessage === 'string' && maybeMessage) detail = maybeMessage;
      }
    } catch {
      /* 响应体不是 JSON 时保留状态码 */
    }
    throw new ApiError(res.status, detail, structured);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export function toStageId(value: string | undefined): StageId {
  return STAGE_ORDER.includes(value as StageId) ? (value as StageId) : 's0_catalog';
}

export function toEpisodeStatus(value: string | undefined): EpisodeItem['status'] {
  return EPISODE_STATUSES.includes(value as EpisodeItem['status'])
    ? (value as EpisodeItem['status'])
    : 'idle';
}

export function toStageStatus(value: string | undefined): StageStatus {
  return STAGE_STATUSES.includes(value as StageStatus)
    ? (value as StageStatus)
    : 'pending';
}

export function sameJson(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

export function seriesIdOf(episodeId: string): string {
  const idx = episodeId.lastIndexOf('_ep_');
  return idx > 0 ? episodeId.slice(0, idx) : episodeId;
}

/**
 * Patch v4.67：后端话次里的 ``publish_copy`` 安全归一。
 *
 * 缺档（null / undefined）、坏形状（不是对象、字段类型不对）一律降级成
 * ``null`` 或字段默认值，**绝不抛异常**——发布文案只是发布阶段的附加产物，
 * 不该因为它坏了就把整张话次列表拖垮。
 */
export function toPublishCopy(raw: unknown): EpisodePublishCopy | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const data = raw as Partial<EpisodePublishCopy>;
  const title = typeof data.title === 'string' ? data.title : '';
  const summary = typeof data.summary === 'string' ? data.summary : '';
  const tags = Array.isArray(data.tags)
    ? data.tags.filter((item): item is string => typeof item === 'string')
    : [];
  // 三项内容全空 = 这一话其实还没有文案，按「未生成」处理。
  if (!title && !summary && tags.length === 0) return null;
  return {
    title,
    summary,
    tags,
    generated_at: typeof data.generated_at === 'string' ? data.generated_at : '',
    model: typeof data.model === 'string' ? data.model : '',
    edited_by_user: data.edited_by_user === true,
  };
}

export function toSeriesItem(raw: RawSeries, prev?: SeriesItem): SeriesItem {
  const prevEpisodes = prev?.episodes ?? [];
  const episodes: EpisodeItem[] = (raw.episodes ?? []).map((item) => {
    const next: EpisodeItem = {
      episode_no: item.episode_no,
      episode_id: item.episode_id,
      title: item.title ?? '',
      publish_date: item.publish_date ?? '',
      viewer_url: item.viewer_url ?? '',
      is_locked: !!item.is_locked,
      selected: false,
      current_stage: toStageId(item.current_stage),
      status: toEpisodeStatus(item.status),
      video_duration_ms: item.video_duration_ms ?? 0,
      stages: item.stages ?? [],
      panels: item.panels ?? [],
      beats: item.beats ?? [],
      logs: item.logs ?? [],
      archived: item.archived ?? false,
      disk_bytes: item.disk_bytes ?? 0,
      reclaimable_bytes: item.reclaimable_bytes ?? 0,
      // Patch v4.52：出片画质状态（没有就是老数据，前端按 Stage 7 口径回退）。
      render_status: item.render_status,
      // Patch v4.57：记忆确认状态 / 体检摘要 / 闸门阻断话次原样透传。
      memory_status: item.memory_status,
      memory_audit_summary: item.memory_audit_summary,
      blocked_by_episode_no: item.blocked_by_episode_no,
      // Patch v4.67：发布文案缺档 / 坏档一律降级为 null，绝不抛异常。
      publish_copy: toPublishCopy(item.publish_copy),
      // Patch v4.75：人工素材来源原样透传（只在 is_locked 已被覆盖为 false 时有值）。
      source_type: item.source_type === 'manual' ? 'manual' : '',
      source_origin: item.source_origin ?? '',
      source_imported_at: item.source_imported_at ?? '',
      source_image_count: item.source_image_count ?? 0,
    };
    const old = prevEpisodes.find((ep) => ep.episode_id === next.episode_id);
    if (!old) return next;
    return {
      ...next,
      stages: sameJson(old.stages, next.stages) ? old.stages : next.stages,
      panels: sameJson(old.panels, next.panels) ? old.panels : next.panels,
      beats: sameJson(old.beats, next.beats) ? old.beats : next.beats,
    };
  });

  const bible: RawStoryBible = raw.story_bible ?? {
    series_id: raw.series_id,
    narration_style: '',
    characters: [],
    plot_threads: [],
    arc_summaries: [],
    recent_digests: [],
    snapshots_ep_nos: [],
  };

  return {
    series_id: raw.series_id,
    series_title: raw.series_title || raw.series_id,
    list_url: raw.list_url ?? '',
    narration_voice_override: raw.narration_voice_override ?? undefined,
    story_bible: {
      series_id: bible.series_id ?? raw.series_id,
      narration_style: bible.narration_style ?? '',
      characters: bible.characters ?? [],
      plot_threads: bible.plot_threads ?? [],
      arc_summaries: bible.arc_summaries ?? [],
      recent_digests: bible.recent_digests ?? [],
      snapshots_ep_nos: bible.snapshots_ep_nos ?? [],
    },
    episodes,
  };
}

export const VIDEO_ENCODER_VALUES: readonly VideoEncoder[] = [
  'auto',
  'libx264',
  'h264_videotoolbox',
  'h264_nvenc',
];

/** Patch v4.60：S7 幕间转场类型白名单（与后端 scene_transition_default 取值一致）。 */
export const SCENE_TRANSITION_VALUES: readonly SceneTransitionKind[] = [
  'none',
  'fade',
  'fadeblack',
  'fadewhite',
  'dissolve',
];

export function toStudioConfig(raw: RawConfig): StudioConfig {
  return {
    bailianBaseUrl: raw.bailianBaseUrl,
    visionModel: raw.visionModel,
    visionModelOptions: raw.visionModelOptions,
    scriptModel: raw.scriptModel,
    storyModel: raw.storyModel ?? '',
    storyModelOptions: raw.storyModelOptions,
    scriptModelOptions: raw.scriptModelOptions,
    calibratorModel: raw.calibratorModel ?? '',
    calibratorModelOptions: raw.calibratorModelOptions,
    // Patch v4.47c：后端未回显时按默认关闭处理。
    autoCalibrateAfterS4: raw.autoCalibrateAfterS4 ?? false,
    // Patch v4.57：后端未回显时按默认开启门禁处理。
    requireMemoryConfirmation: raw.requireMemoryConfirmation ?? true,
    ttsModel: raw.ttsModel,
    ttsVoice: raw.ttsVoice,
    ttsModelOptions: raw.ttsModelOptions,
    ttsVoiceOptions: raw.ttsVoiceOptions,
    minimaxVoiceOptions: raw.minimaxVoiceOptions,
    maxImageLongEdge: raw.maxImageLongEdge,
    aspectRatio: '9:16',
    bgmDuckingDb: raw.bgmDuckingDb,
    // Patch v4.51：后端未回显 / 回显非法值时按后端默认值处理（auto / 开启分段缓存）。
    videoEncoder:
      raw.videoEncoder && VIDEO_ENCODER_VALUES.includes(raw.videoEncoder)
        ? raw.videoEncoder
        : 'auto',
    enableSegmentCache: raw.enableSegmentCache ?? true,
    // Patch v4.60：FFmpeg 路径（留空 = PATH 里的 ffmpeg）。
    ffmpegBin: raw.ffmpegBin ?? '',
    // Patch v4.51 收尾：章节并发（后端未回显 / 越界时按默认 4 处理）。
    s4Chapters:
      typeof raw.s4Chapters === 'number' && raw.s4Chapters >= 1 && raw.s4Chapters <= 16
        ? Math.round(raw.s4Chapters)
        : 4,
    // ---- Patch v4.60：表现力增强（后端未回显时全部按关闭 / 默认值处理）----
    enableLocalFaceFocus: raw.enableLocalFaceFocus ?? false,
    localFaceModelPath: raw.localFaceModelPath ?? '',
    localTextDetectorModelPath: raw.localTextDetectorModelPath ?? '',
    enableSceneTransitions: raw.enableSceneTransitions ?? false,
    sceneTransitionDefault:
      raw.sceneTransitionDefault &&
      SCENE_TRANSITION_VALUES.includes(raw.sceneTransitionDefault)
        ? raw.sceneTransitionDefault
        : 'fadeblack',
    sceneTransitionDurationMs:
      typeof raw.sceneTransitionDurationMs === 'number' &&
      raw.sceneTransitionDurationMs >= 0 &&
      raw.sceneTransitionDurationMs <= 5000
        ? Math.round(raw.sceneTransitionDurationMs)
        : 250,
    enableSubpixelMotion: raw.enableSubpixelMotion ?? false,
    enableDepthParallax: raw.enableDepthParallax ?? false,
    depthModelPath: raw.depthModelPath ?? '',
    depthParallaxStrength:
      typeof raw.depthParallaxStrength === 'number' &&
      raw.depthParallaxStrength >= 0 &&
      raw.depthParallaxStrength <= 0.05
        ? raw.depthParallaxStrength
        : 0.012,
    enableDynamicSubtitles: raw.enableDynamicSubtitles ?? false,
  };
}

export function toPronunciationRule(raw: RawRule): PronunciationRule {
  return {
    id: raw.id,
    series_id: raw.series_id ?? undefined,
    source: raw.source,
    replacement: raw.replacement,
    note: raw.note ?? '',
  };
}
