import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Archive,
  Bell,
  BellOff,
  BookOpen,
  Brain,
  CheckCircle2,
  Download,
  HardDrive,
  Library,
  Play,
  Plus,
  Sliders,
  Video,
  Volume2,
  VolumeX,
  X,
} from 'lucide-react';
import type {
  ArcSummary,
  AutoMotionResponse,
  AutoPacingResponse,
  BeatRegenerateTTSResponse,
  CharacterCheckResponse,
  CharacterProfile,
  CharacterSaveOptions,
  CharacterSyncUpdate,
  EpisodeCleanupResponse,
  EpisodeDigest,
  EpisodeItem,
  EpisodeRenderOptions,
  EpisodeRenderStatus,
  EpisodeResetResponse,
  PlotThread,
  PronunciationRule,
  PanelVisionUpdatePayload,
  PanelVisionUpdateResponse,
  ReplaceVisionSpeakerResponse,
  RenderQuality,
  RunMode,
  ScriptBeat,
  ScriptSaveOutcome,
  ScriptUpdateResponse,
  SeriesCleanupResponse,
  SeriesItem,
  SfxLibraryResponse,
  StyleProfileSummary,
  StageId,
  StageStatus,
  StudioConfig,
  VideoEncoder,
  VoiceOption,
} from './types/studio';
import {
  isFinalReady,
  readStoredRenderQuality,
  storeRenderQuality,
} from './types/studio';
import { CatalogView } from './components/CatalogView';
import { EpisodeStudioView } from './components/EpisodeStudioView';
import { ConfigDictView } from './components/ConfigDictView';
import { MemoryView } from './components/MemoryView';
import { SfxLibraryView } from './components/SfxLibraryView';
import {
  fetchSfxLibrary,
  fetchStyleProfiles,
  fetchSeriesStyleProfile,
  suggestStyleProfile,
  updateSeriesStyleProfile,
} from './api/studioApi';
import {
  getDesktopNotificationPermission,
  loadRenderNotifyPrefs,
  playRenderCompleteChime,
  playRenderFailedTone,
  primeNotificationAudio,
  requestDesktopNotificationPermission,
  saveRenderNotifyPrefs,
  showDesktopNotification,
  type RenderNotifyPrefs,
} from './utils/notifications';
import { formatBytes } from './utils/format';

type NavView = 'catalog' | 'studio' | 'memory' | 'config' | 'sfx';

const STAGE_ORDER: StageId[] = [
  's0_catalog',
  's1_crawler',
  's2_segmenter',
  's3_vision',
  's4_scriptwriter',
  's5_tts',
  's6_timeline',
  's7_renderer',
];

/** 任务模式的中文名（Patch v4.36：三档模式）。 */
const RUN_MODE_LABELS: Record<RunMode, string> = {
  storyboard_prep: '切幕预备',
  phase1_only: '出稿止步',
  full_video: '全流程',
};

const EPISODE_STATUSES: EpisodeItem['status'][] = [
  'idle',
  'queued',
  'running',
  'done',
  'failed',
];

const STAGE_STATUSES: StageStatus[] = ['pending', 'running', 'done', 'failed'];

const API_BASE = '/api';

/** 后端未就绪时的兜底配置（仅用于渲染，不回写后端）。 */
const FALLBACK_CONFIG: StudioConfig = {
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
  /** Patch v4.51 收尾：后端未就绪时的章节并发兜底（与后端默认值一致）。 */
  s4Chapters: 4,
  /** Patch v4.57：后端未就绪时按默认开启记忆确认门禁。 */
  requireMemoryConfirmation: true,
};

/* ------------------------------------------------------------------ *
 * 后端 REST 契约（backend/src/web/server.py）
 * ------------------------------------------------------------------ */

type RawStoryBible = {
  series_id: string;
  narration_style: string;
  characters: CharacterProfile[];
  plot_threads: PlotThread[];
  arc_summaries: ArcSummary[];
  recent_digests: EpisodeDigest[];
  snapshots_ep_nos: number[];
};

type RawEpisode = {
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
};

type RawSeries = {
  series_id: string;
  series_title: string;
  list_url?: string;
  narration_voice_override?: string | null;
  story_bible: RawStoryBible;
  episodes: RawEpisode[];
};

type RawConfig = {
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
  /** Patch v4.51 收尾：Stage 4B 章节并发（后端 concurrency.s4_chapters）。 */
  s4Chapters?: number;
  /** Patch v4.57：跨话推进前需人工确认上一话记忆（后端默认 true）。 */
  requireMemoryConfirmation?: boolean;
};

type RawRule = {
  id: string;
  series_id?: string | null;
  source: string;
  replacement: string;
  note?: string;
};

/**
 * Patch v4.57：带 HTTP 状态码与结构化 detail 的接口错误。
 *
 * 普通调用仍读 ``err.message``（保持旧契约）；记忆闸门 409 / 体检 422 这类
 * 需要程序化分支的场景，可判 ``err.status`` 与 ``err.detail``。
 */
class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, message: string, detail: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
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

async function downloadFromApi(path: string, fallbackName: string): Promise<void> {
  const res = await fetch(`${API_BASE}${path}`);
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      if (data && typeof data.detail === 'string') detail = data.detail;
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  const blob = await res.blob();
  const disposition = res.headers.get('content-disposition') ?? '';
  const matched = /filename="?([^";]+)"?/i.exec(disposition);
  const filename = matched ? decodeURIComponent(matched[1]) : fallbackName;
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(objectUrl);
}

/* ------------------------------------------------------------------ *
 * 后端响应 → 前端类型
 * ------------------------------------------------------------------ */

function toStageId(value: string | undefined): StageId {
  return STAGE_ORDER.includes(value as StageId) ? (value as StageId) : 's0_catalog';
}

function toEpisodeStatus(value: string | undefined): EpisodeItem['status'] {
  return EPISODE_STATUSES.includes(value as EpisodeItem['status'])
    ? (value as EpisodeItem['status'])
    : 'idle';
}

function toStageStatus(value: string | undefined): StageStatus {
  return STAGE_STATUSES.includes(value as StageStatus)
    ? (value as StageStatus)
    : 'pending';
}

function sameJson(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/** 从 episode_id（`{series_id}_ep_001`）反推 series_id。 */
function seriesIdOf(episodeId: string): string {
  const idx = episodeId.lastIndexOf('_ep_');
  return idx > 0 ? episodeId.slice(0, idx) : episodeId;
}

/**
 * 把后端 series_item 转成前端 SeriesItem。
 * `prev` 用于保持数组引用稳定，避免轮询时打断审核台里正在编辑的草稿。
 */
function toSeriesItem(raw: RawSeries, prev?: SeriesItem): SeriesItem {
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

/**
 * Patch v4.51：视频编码器白名单（后端回显非法值时回落到 auto）。
 */
const VIDEO_ENCODER_VALUES: readonly VideoEncoder[] = [
  'auto',
  'libx264',
  'h264_videotoolbox',
  'h264_nvenc',
];

function toStudioConfig(raw: RawConfig): StudioConfig {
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
    // Patch v4.51 收尾：章节并发（后端未回显 / 越界时按默认 4 处理）。
    s4Chapters:
      typeof raw.s4Chapters === 'number' && raw.s4Chapters >= 1 && raw.s4Chapters <= 16
        ? Math.round(raw.s4Chapters)
        : 4,
  };
}

function toPronunciationRule(raw: RawRule): PronunciationRule {
  return {
    id: raw.id,
    series_id: raw.series_id ?? undefined,
    source: raw.source,
    replacement: raw.replacement,
    note: raw.note ?? '',
  };
}

/* ------------------------------------------------------------------ */

export default function App() {
  const [navView, setNavView] = useState<NavView>('catalog');
  const [seriesList, setSeriesList] = useState<SeriesItem[]>([]);
  const [activeSeriesId, setActiveSeriesId] = useState<string>('');
  const [activeEpisodeId, setActiveEpisodeId] = useState<string>('');
  const [runMode, setRunMode] = useState<RunMode>(() => {
    // Patch v4.36：记住用户上次选的模式；默认「切幕预备」，让用户先调镜头
    // 编排再写稿（S4 只跑一遍）。
    try {
      const saved = window.localStorage.getItem('w2v.runMode');
      if (saved === 'storyboard_prep' || saved === 'phase1_only' || saved === 'full_video') {
        return saved;
      }
    } catch {
      /* localStorage 不可用时用默认值 */
    }
    return 'storyboard_prep';
  });
  /** Patch v4.36：切换模式时顺手记住，下次进来还是同一档。 */
  const handleRunModeChange = (mode: RunMode) => {
    setRunMode(mode);
    try {
      window.localStorage.setItem('w2v.runMode', mode);
    } catch {
      /* localStorage 不可用时不影响本次会话 */
    }
  };
  /**
   * Patch v4.52：出片画质（正式高清 1080p / 审片草稿 540p）。
   * 目录页顶部的分段开关改它；批量出片与「重跑本话全流程」按它下发。
   */
  const [renderQuality, setRenderQuality] = useState<RenderQuality>(() =>
    readStoredRenderQuality()
  );
  /** 目录页切换出片画质时上抛，顺手落盘记住。 */
  const handleRenderQualityChange = (quality: RenderQuality) => {
    setRenderQuality(quality);
    storeRenderQuality(quality);
  };
  const [config, setConfig] = useState<StudioConfig | null>(null);
  const [rules, setRules] = useState<PronunciationRule[]>([]);
  /**
   * Patch v4.43：全局音效曲库。
   *
   * 由 App 统一持有，「音效资源库」页增删改后回传最新曲库，
   * 审核台与送音标签浮层共用这一份，避免各处各拉一次导致不同步。
   */
  const [sfxLibrary, setSfxLibrary] = useState<SfxLibraryResponse | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [showAddSeries, setShowAddSeries] = useState(false);
  const [newSeriesTitle, setNewSeriesTitle] = useState('');
  const [newSeriesUrl, setNewSeriesUrl] = useState('');
  /** Patch v4.44：漫画风格预设（新建作品时选，之后仍可在作品列表里切换）。 */
  const [styleProfiles, setStyleProfiles] = useState<StyleProfileSummary[]>([]);
  const [newSeriesStyle, setNewSeriesStyle] = useState('drama_suspense');
  /** 用户手动动过下拉 → 不再用 URL 自动推荐覆盖。 */
  const [newSeriesStyleTouched, setNewSeriesStyleTouched] = useState(false);
  /** 当前作品生效的风格预设 id。 */
  const [seriesStyleId, setSeriesStyleId] = useState('');
  const [booted, setBooted] = useState(false);
  /** 后端不保存勾选态，这里单独维护。 */
  const [selectedMap, setSelectedMap] = useState<Record<string, boolean>>({});
  /** Patch v4.10：成片完成的声音/桌面通知偏好（localStorage 持久化）。 */
  const [notifyPrefs, setNotifyPrefs] = useState<RenderNotifyPrefs>(() => loadRenderNotifyPrefs());
  /** Patch v4.10：当前浏览器的桌面通知权限。 */
  const [desktopPermission, setDesktopPermission] = useState<NotificationPermission | 'unsupported'>(
    () => getDesktopNotificationPermission()
  );

  const timersRef = useRef<number[]>([]);
  const seriesRef = useRef<SeriesItem[]>([]);
  const pollTickRef = useRef(0);
  /**
   * Patch v4.10：通知偏好的实时快照。
   * 状态跃迁检测的 effect 只依赖 [booted, seriesList]，
   * 用 ref 读取最新偏好，避免用户开关提醒时把 effect 重新触发一遍。
   */
  const notifyPrefsRef = useRef<RenderNotifyPrefs>(notifyPrefs);
  /** Patch v4.10：各话次 s7_renderer 的上一次状态，用于检测跃迁。 */
  const prevS7StatusRef = useRef<Map<string, StageStatus>>(new Map());
  /** Patch v4.10：是否已经建立过基线（首次建立基线时不发任何通知）。 */
  const s7BaselineReadyRef = useRef(false);
  /** Patch v4.10：标签页标题闪烁定时器与原始标题。 */
  const titleFlashTimerRef = useRef<number | null>(null);
  const originalTitleRef = useRef<string>('');

  useEffect(() => {
    seriesRef.current = seriesList;
  }, [seriesList]);

  useEffect(() => {
    return () => {
      timersRef.current.forEach((t) => window.clearTimeout(t));
    };
  }, []);

  // 用 useCallback 固定引用：showToast → reportError → 首屏加载 effect 的依赖链，
  // 若每次渲染都换新引用会导致首屏 effect 反复触发、无限重渲染。
  const showToast = useCallback((msg: string) => {
    setToast(msg);
    const id = window.setTimeout(() => {
      setToast((cur) => (cur === msg ? null : cur));
    }, 3600);
    timersRef.current.push(id);
  }, []);

  const reportError = useCallback(
    (prefix: string, err: unknown) => {
      const message = err instanceof Error ? err.message : String(err);
      showToast(`${prefix}：${message}`);
    },
    [showToast]
  );

  /**
   * Patch v4.57：记忆闸门 409 拦截时，自动跳到阻断话次的审核台确认卡。
   * 命中并已处理返回 true；否则返回 false 交回通用报错。
   */
  const handleMemoryGateError = useCallback(
    (err: unknown): boolean => {
      if (!(err instanceof ApiError) || err.status !== 409) return false;
      const detail = err.detail as
        | {
            code?: string;
            message?: string;
            blocking_episode_id?: string;
          }
        | null;
      if (detail?.code !== 'MEMORY_CONFIRMATION_REQUIRED') return false;
      if (detail.blocking_episode_id) {
        setActiveEpisodeId(detail.blocking_episode_id);
        setNavView('studio');
      }
      showToast(detail.message ?? err.message);
      return true;
    },
    [showToast]
  );

  /* -------------------- 数据加载 -------------------- */

  const applySeries = useCallback((raw: RawSeries) => {
    setSeriesList((prev) => {
      const item = toSeriesItem(raw, prev.find((s) => s.series_id === raw.series_id));
      const index = prev.findIndex((s) => s.series_id === item.series_id);
      if (index === -1) return [...prev, item];
      const next = prev.slice();
      next[index] = item;
      return next;
    });
  }, []);

  const refreshSeries = useCallback(
    async (seriesId: string) => {
      if (!seriesId) return;
      try {
        const raw = await apiFetch<RawSeries>(`/series/${encodeURIComponent(seriesId)}`);
        applySeries(raw);
      } catch {
        /* 轮询失败不打扰用户 */
      }
    },
    [applySeries]
  );

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [seriesRaw, configRaw, rulesRaw] = await Promise.all([
          apiFetch<RawSeries[]>('/series'),
          apiFetch<RawConfig>('/config'),
          apiFetch<{ rules: RawRule[] }>('/pronunciation-rules'),
        ]);
        if (cancelled) return;
        const items = (seriesRaw ?? []).map((raw) => toSeriesItem(raw));
        setSeriesList(items);
        setConfig(toStudioConfig(configRaw));
        setRules((rulesRaw?.rules ?? []).map(toPronunciationRule));
        if (items.length > 0) {
          setActiveSeriesId((current) =>
            items.some((s) => s.series_id === current) ? current : items[0].series_id
          );
          setActiveEpisodeId((current) =>
            items.some((s) => s.episodes.some((e) => e.episode_id === current))
              ? current
              : items[0].episodes[0]?.episode_id ?? ''
          );
        }
      } catch (err) {
        if (!cancelled) reportError('加载工作区失败', err);
      } finally {
        if (!cancelled) setBooted(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [reportError]);

  /* 轮询：仅在有任务在跑时高频刷新，空闲时每 20 秒兜底一次 */
  useEffect(() => {
    const id = window.setInterval(() => {
      const seriesId = activeSeriesId;
      if (!seriesId) return;
      pollTickRef.current += 1;
      const busy = seriesRef.current.some(
        (s) =>
          s.series_id === seriesId &&
          s.episodes.some((e) => e.status === 'running' || e.status === 'queued')
      );
      if (busy || pollTickRef.current % 4 === 0) {
        void refreshSeries(seriesId);
      }
    }, 5000);
    return () => window.clearInterval(id);
  }, [activeSeriesId, refreshSeries]);

  /* -------------------- 本地选中态（后端不保存） -------------------- */

  const viewSeriesList = useMemo(
    () =>
      seriesList.map((s) => ({
        ...s,
        episodes: s.episodes.map((ep) => ({
          ...ep,
          selected: !!selectedMap[ep.episode_id],
        })),
      })),
    [seriesList, selectedMap]
  );

  const activeSeries =
    viewSeriesList.find((s) => s.series_id === activeSeriesId) ?? viewSeriesList[0];
  const activeEpisode =
    activeSeries?.episodes.find((e) => e.episode_id === activeEpisodeId) ??
    activeSeries?.episodes[0];

  const patchEpisode = useCallback(
    (episodeId: string, updater: (ep: EpisodeItem) => EpisodeItem) => {
      setSeriesList((prev) =>
        prev.map((series) => ({
          ...series,
          episodes: series.episodes.map((ep) =>
            ep.episode_id === episodeId ? updater(ep) : ep
          ),
        }))
      );
    },
    []
  );

  /**
   * Patch v4.5：保存单话封页/结尾片包选项并同步本地状态。
   * 后端写入 episodes/ep_XXX/render_options.json，重跑 S7 即生效。
   */
  const handleUpdateEpisodeRenderOptions = useCallback(
    async (episodeId: string, options: EpisodeRenderOptions) => {
      const result = await apiFetch<{
        episode_id: string;
        render_options: EpisodeRenderOptions;
      }>(`/episodes/${encodeURIComponent(episodeId)}/render-options`, {
        method: 'PUT',
        body: JSON.stringify(options),
      });
      patchEpisode(episodeId, (ep) => ({ ...ep, render_options: result.render_options }));
    },
    [patchEpisode]
  );

  /* -------------------- SSE 实时日志与状态 -------------------- */

  useEffect(() => {
    if (!activeEpisodeId) return;
    const source = new EventSource(
      `${API_BASE}/episodes/${encodeURIComponent(activeEpisodeId)}/events`
    );

    source.addEventListener('log', (event) => {
      try {
        const payload = JSON.parse((event as MessageEvent).data);
        const message = String(payload.message ?? '');
        const episodeId = String(payload.episode_id ?? activeEpisodeId);
        if (!message) return;
        patchEpisode(episodeId, (ep) =>
          ep.logs.includes(message) ? ep : { ...ep, logs: [...ep.logs, message] }
        );
      } catch {
        /* 忽略非法事件 */
      }
    });

    source.addEventListener('state', (event) => {
      try {
        const payload = JSON.parse((event as MessageEvent).data);
        const episodeId = String(payload.episode_id ?? activeEpisodeId);
        patchEpisode(episodeId, (ep) => {
          const stageStates = (payload.stages ?? {}) as Record<
            string,
            { status?: string; duration_sec?: number }
          >;
          return {
            ...ep,
            status: toEpisodeStatus(payload.status),
            current_stage: toStageId(payload.current_stage),
            stages: ep.stages.map((st) => {
              const info = stageStates[st.id];
              if (!info) return st;
              return {
                ...st,
                status: toStageStatus(info.status),
                durationSec: info.duration_sec ?? st.durationSec,
              };
            }),
          };
        });
        if (payload.status === 'done' || payload.status === 'failed') {
          void refreshSeries(seriesIdOf(episodeId));
        }
      } catch {
        /* 忽略非法事件 */
      }
    });

    return () => source.close();
  }, [activeEpisodeId, patchEpisode, refreshSeries]);

  /* -------------------- Patch v4.10：成片完成提醒 -------------------- */

  /** 通知偏好变更：state + ref + localStorage 三处同步。 */
  const updateNotifyPrefs = useCallback((patch: Partial<RenderNotifyPrefs>) => {
    const next = { ...notifyPrefsRef.current, ...patch };
    notifyPrefsRef.current = next;
    setNotifyPrefs(next);
    saveRenderNotifyPrefs(next);
  }, []);

  /** 停止标签页标题闪烁并还原原标题。 */
  const stopTitleFlash = useCallback(() => {
    if (titleFlashTimerRef.current === null) return;
    window.clearInterval(titleFlashTimerRef.current);
    titleFlashTimerRef.current = null;
    document.title = originalTitleRef.current;
    originalTitleRef.current = '';
  }, []);

  /** 在标签页标题上轮播闪烁提示（页面在后台时用户看不见 toast）。 */
  const startTitleFlash = useCallback(
    (message: string) => {
      stopTitleFlash();
      originalTitleRef.current = document.title;
      document.title = message;
      let showMessage = false;
      titleFlashTimerRef.current = window.setInterval(() => {
        showMessage = !showMessage;
        document.title = showMessage ? message : originalTitleRef.current;
      }, 700);
    },
    [stopTitleFlash]
  );

  /* 偏好 state → ref 同步（切换开关时立即生效，且不触发状态跃迁 effect）。 */
  useEffect(() => {
    notifyPrefsRef.current = notifyPrefs;
  }, [notifyPrefs]);

  /* 首次交互解锁音频：浏览器要求音频必须在用户手势之后才能播放。 */
  useEffect(() => {
    const unlock = () => {
      primeNotificationAudio();
    };
    window.addEventListener('pointerdown', unlock, { once: true, capture: true });
    window.addEventListener('keydown', unlock, { once: true, capture: true });
    return () => {
      window.removeEventListener('pointerdown', unlock, true);
      window.removeEventListener('keydown', unlock, true);
    };
  }, []);

  /* Patch v4.43：拉一次全局音效曲库，审核台与标签浮层共用。 */
  useEffect(() => {
    let cancelled = false;
    fetchSfxLibrary()
      .then((next) => {
        if (!cancelled) setSfxLibrary(next);
      })
      .catch(() => {
        /* 后端没起来时静默降级：审核台自己会再拉一次 */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  /* Patch v4.44：拉一次漫画风格预设列表（新建作品下拉用）。 */
  useEffect(() => {
    let cancelled = false;
    fetchStyleProfiles()
      .then((items) => {
        if (!cancelled) setStyleProfiles(items);
      })
      .catch(() => {
        /* 后端没起来时静默降级：下拉只留默认项 */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  /* Patch v4.44：切换作品时同步该作品生效的风格预设。 */
  useEffect(() => {
    const seriesId = activeSeries?.series_id ?? '';
    if (!seriesId) {
      setSeriesStyleId('');
      return;
    }
    let cancelled = false;
    fetchSeriesStyleProfile(seriesId)
      .then((data) => {
        if (!cancelled) setSeriesStyleId(data.style_profile);
      })
      .catch(() => {
        /* 作品还没落盘配置时按默认处理 */
      });
    return () => {
      cancelled = true;
    };
  }, [activeSeries?.series_id]);

  /* 切回前台时停止标题闪烁；组件卸载时同样清理。 */
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        stopTitleFlash();
        /* 用户可能在浏览器设置里改过通知权限，回到前台时同步一次。 */
        setDesktopPermission(getDesktopNotificationPermission());
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      stopTitleFlash();
    };
  }, [stopTitleFlash]);

  /* S7 状态跃迁检测：只认「本次会话里从非 done 变成 done」的跃迁。 */
  useEffect(() => {
    if (!booted) return;

    const current = new Map<string, StageStatus>();
    seriesList.forEach((series) => {
      series.episodes.forEach((ep) => {
        const stage = ep.stages.find((s) => s.id === 's7_renderer');
        if (stage) current.set(ep.episode_id, stage.status);
      });
    });

    /* 首次就绪：只建立基线，绝不对历史已完成的话次发通知。 */
    if (!s7BaselineReadyRef.current) {
      prevS7StatusRef.current = current;
      s7BaselineReadyRef.current = true;
      return;
    }

    const prefs = notifyPrefsRef.current;
    seriesList.forEach((series) => {
      series.episodes.forEach((ep) => {
        const stage = ep.stages.find((s) => s.id === 's7_renderer');
        if (!stage) return;
        const prev = prevS7StatusRef.current.get(ep.episode_id);
        const now = stage.status;

        const finished = prev !== undefined && prev !== 'done' && now === 'done';
        const failed = prev === 'running' && now === 'failed';
        if (!finished && !failed) return;

        if (prefs.soundEnabled) {
          if (finished) playRenderCompleteChime();
          else playRenderFailedTone();
        }

        const label = `${series.series_title} · ${ep.title}`;
        if (finished) {
          showToast(`成片已生成：${label}，可试看或导出`);
        } else {
          showToast(`成片合成失败：${label}，请到审核台查看日志`);
        }

        if (prefs.desktopEnabled && getDesktopNotificationPermission() === 'granted') {
          showDesktopNotification({
            title: finished ? '成片已生成' : '成片合成失败',
            body: finished
              ? `${label}，可试看或导出`
              : `${label}，请到审核台查看日志`,
            tag: `w2v-s7-${ep.episode_id}`,
            onClick: () => {
              setActiveSeriesId(series.series_id);
              setActiveEpisodeId(ep.episode_id);
              setNavView('studio');
            },
          });
        }

        if (document.hidden) {
          startTitleFlash(
            finished ? `【成片完成】${ep.title}` : `【合成失败】${ep.title}`
          );
        }
      });
    });

    prevS7StatusRef.current = current;
  }, [booted, seriesList, showToast, startTitleFlash]);

  /** 声音提醒开关：打开时当场播一声确认音，让用户确认音量正常。 */
  const handleToggleSound = useCallback(() => {
    const nextOn = !notifyPrefsRef.current.soundEnabled;
    updateNotifyPrefs({ soundEnabled: nextOn });
    if (nextOn) {
      primeNotificationAudio();
      playRenderCompleteChime();
      showToast('已开启成片完成提示音');
    } else {
      showToast('已关闭成片完成提示音');
    }
  }, [updateNotifyPrefs, showToast]);

  /** 桌面通知开关：首次点击需要向浏览器申请权限。 */
  const handleToggleDesktop = useCallback(async () => {
    const permission = getDesktopNotificationPermission();
    setDesktopPermission(permission);

    if (permission === 'unsupported') {
      showToast('当前浏览器不支持桌面通知，可改用提示音与页内提醒');
      return;
    }
    if (permission === 'denied') {
      showToast('浏览器已拒绝通知权限，请在地址栏站点设置中允许通知后重试');
      return;
    }
    if (permission === 'default') {
      const result = await requestDesktopNotificationPermission();
      setDesktopPermission(result);
      if (result === 'granted') {
        updateNotifyPrefs({ desktopEnabled: true });
        primeNotificationAudio();
        playRenderCompleteChime();
        showToast('桌面通知已开启，成片完成时会提醒你');
      } else {
        updateNotifyPrefs({ desktopEnabled: false });
        showToast('未获得通知权限，成片完成时仍会用页内提示与提示音提醒');
      }
      return;
    }
    /* 已授权：在开/关之间切换。 */
    const nextOn = !notifyPrefsRef.current.desktopEnabled;
    updateNotifyPrefs({ desktopEnabled: nextOn });
    showToast(nextOn ? '已开启桌面通知' : '已关闭桌面通知');
  }, [updateNotifyPrefs, showToast]);

  /* -------------------- 操作回调 -------------------- */

  const handleSelectSeries = (seriesId: string) => {
    setActiveSeriesId(seriesId);
    const target = seriesList.find((s) => s.series_id === seriesId);
    if (target && target.episodes[0]) {
      setActiveEpisodeId(target.episodes[0].episode_id);
    }
  };

  const handleCreateSeries = async (e: React.FormEvent) => {
    e.preventDefault();
    const source = newSeriesUrl.trim();
    if (!source) {
      showToast('请填写 WEBTOON 列表 URL 或本地目录路径');
      return;
    }
    // Patch v4.44：用户没手动选过时，按来源 URL 自动推荐风格（/action/ → 动作连招）。
    let styleId = newSeriesStyle;
    if (!newSeriesStyleTouched) {
      try {
        styleId = await suggestStyleProfile(source);
      } catch {
        /* 推荐失败就沿用当前选择 */
      }
    }
    try {
      const raw = await apiFetch<RawSeries>('/series', {
        method: 'POST',
        body: JSON.stringify({
          url: source,
          title: newSeriesTitle.trim(),
          style_profile: styleId,
        }),
      });
      const item = toSeriesItem(raw);
      applySeries(raw);
      setActiveSeriesId(item.series_id);
      setActiveEpisodeId(item.episodes[0]?.episode_id ?? '');
      setNewSeriesTitle('');
      setNewSeriesUrl('');
      setShowAddSeries(false);
      setNavView('catalog');
      showToast(`已创建独立漫画工作区：${item.series_title} (${item.series_id})`);
    } catch (err) {
      reportError('导入漫画失败', err);
    }
  };

  /** Patch v4.44：切换作品生效的漫画风格预设。 */
  const handleChangeSeriesStyle = async (styleId: string) => {
    const seriesId = activeSeries?.series_id;
    if (!seriesId) return;
    const previous = seriesStyleId;
    setSeriesStyleId(styleId);
    try {
      await updateSeriesStyleProfile(seriesId, { style_profile: styleId });
      showToast(`已切换风格预设：${styleProfiles.find((p) => p.id === styleId)?.label ?? styleId}`);
    } catch (err) {
      setSeriesStyleId(previous);
      reportError('切换漫画风格预设失败', err);
    }
  };

  const handleParseCatalogUrl = async (url: string) => {
    const source = url.trim();
    if (!source) {
      showToast('请填写 WEBTOON 列表 URL 或本地目录路径');
      return;
    }
    showToast('正在重新索引目录…');
    try {
      const raw = await apiFetch<RawSeries>('/series', {
        method: 'POST',
        body: JSON.stringify({ url: source }),
      });
      applySeries(raw);
      const item = toSeriesItem(raw);
      setActiveSeriesId(item.series_id);
      setActiveEpisodeId(item.episodes[0]?.episode_id ?? '');
      const count = raw.episodes?.length ?? 0;
      showToast(`Stage 0 已重新索引目录：共发现 ${count} 话`);
    } catch (err) {
      reportError('目录索引失败', err);
    }
  };

  const handleToggleEpisode = (episodeId: string) => {
    setSelectedMap((prev) => ({ ...prev, [episodeId]: !prev[episodeId] }));
  };

  const handleApplyRangeSelection = (epNos: number[]) => {
    if (!activeSeries) return;
    const noSet = new Set(epNos);
    setSelectedMap((prev) => {
      const next = { ...prev };
      activeSeries.episodes.forEach((ep) => {
        next[ep.episode_id] = !ep.is_locked && noSet.has(ep.episode_no);
      });
      return next;
    });
    showToast(`已按区间勾选 ${epNos.join(', ')} 话（自动排除锁定话次）`);
  };

  const handleStartBatch = async () => {
    if (!activeSeries) return;
    const targets = activeSeries.episodes
      .filter((e) => e.selected && !e.is_locked)
      .sort((a, b) => a.episode_no - b.episode_no);

    if (targets.length === 0) return;

    /* 触发流水线运行：借这次点击手势把音频上下文解锁并保持 running，
       否则成片完成提示音会在自动播放策略下被拦掉。 */
    primeNotificationAudio();

    try {
      await apiFetch<{ jobs: unknown[] }>('/jobs/batch', {
        method: 'POST',
        body: JSON.stringify({
          items: targets.map((ep) => ({
            series_id: activeSeries.series_id,
            episode_no: ep.episode_no,
          })),
          mode: runMode,
          // Patch v4.52：批量出片画质跟随目录页顶部的「出片画质」开关。
          quality: renderQuality,
        }),
      });
      showToast(
        `已将《${activeSeries.series_title}》${targets.length} 话加入本作品调度队列` +
          `（${renderQuality === 'draft' ? '审片草稿 540p' : '正式高清 1080p'}）`
      );
      void refreshSeries(activeSeries.series_id);
    } catch (err) {
      if (!handleMemoryGateError(err)) reportError('下发批量任务失败', err);
    }
  };

  const rerunEpisode = async (
    episodeId: string,
    fromStage: StageId,
    mode: RunMode,
    quality?: RenderQuality,
    toStage?: StageId
  ) => {
    /* 阶段重跑同样在用户手势里解锁音频上下文：S7 跑完时（往往已经离开
       了这次点击）提示音才播，提前解锁才不会静音。 */
    primeNotificationAudio();
    try {
      await apiFetch(`/episodes/${encodeURIComponent(episodeId)}/rerun`, {
        method: 'POST',
        // Patch v4.52：quality 决定这一版是正式高清还是审片草稿；缺省按正式。
        body: JSON.stringify({
          from_stage: fromStage,
          mode,
          quality: quality ?? 'final',
          // Patch v4.53：to_stage 把重跑截断在指定阶段（只跑这一段）。
          // 不传 = 沿用既有 mode 逻辑（从 from_stage 一路跑到流水线末端）。
          ...(toStage ? { to_stage: toStage } : {}),
        }),
      });
      showToast(
        `${episodeId} 已从 ${fromStage} 重新排队（${RUN_MODE_LABELS[mode] ?? mode}${
          quality === 'draft' ? ' · 审片草稿 540p' : ''
        }${toStage ? ` · 跑到 ${toStage}` : ''}）`
      );
      void refreshSeries(seriesIdOf(episodeId));
    } catch (err) {
      if (!handleMemoryGateError(err)) reportError('重跑失败', err);
    }
  };

  const handleRerunFromStage = (
    episodeId: string,
    stageId: StageId,
    quality?: RenderQuality,
    toStage?: StageId
  ) => {
    const idx = STAGE_ORDER.indexOf(stageId);
    // Patch v4.53：单独重跑 S7（目录页「转高清」、审核台「一键正式高清出片」）
    // 时把终点显式钉死成 s7_renderer —— 与「从 S7 跑到底」等价，
    // 但请求体更明确，后端不会因为 mode 逻辑多跑别的阶段。
    const effectiveToStage =
      toStage ?? (stageId === 's7_renderer' ? 's7_renderer' : undefined);
    // Patch v4.36：
    // - 点 S5 及之后 → 一路跑到成片；
    // - 点「S4 从此步重跑」且当前是「切幕预备」模式 → 提升为「出稿止步」，
    //   否则 S4 会被切幕预备模式挡在门外（只跑一次 S4 的承诺就落空了）；
    // - 点 S1~S3 → 沿用当前模式。
    // Patch v4.53：显式给了 to_stage（或起点在 S5 之后）→ 一律 full_video，
    // 不被「切幕预备 / 出稿止步」截断。
    let mode: RunMode = runMode;
    if (effectiveToStage || idx >= 5) {
      mode = 'full_video';
    } else if (mode === 'storyboard_prep' && stageId === 's4_scriptwriter') {
      mode = 'phase1_only';
    }
    // Patch v4.8：把 Promise 交回给审核台，便于它在重跑前先保存草稿 / 提示升级起点。
    // Patch v4.52：quality 原样透传给后端（正式高清 / 审片草稿）。
    // Patch v4.53：to_stage 原样透传给后端（只跑 [from_stage, to_stage] 这一段）。
    return rerunEpisode(episodeId, stageId, mode, quality, effectiveToStage);
  };

  /** 按步向后级联清理：清空该步及下游的旧产物与完成标记，状态回到「待执行」。 */
  const handleResetFromStage = async (
    episodeId: string,
    stageId: StageId,
    includeHumanStoryboard = false
  ) => {
    try {
      const result = await apiFetch<EpisodeResetResponse>(
        `/episodes/${encodeURIComponent(episodeId)}/reset`,
        {
          method: 'POST',
          body: JSON.stringify({
            from_stage: stageId,
            include_human_storyboard: includeHumanStoryboard,
          }),
        }
      );
      patchEpisode(episodeId, (ep) => ({
        ...ep,
        stages: result.stages ?? ep.stages,
        panels: [],
        beats: [],
        video_duration_ms: 0,
        logs: result.logs ?? ep.logs,
      }));
      showToast(`已清理 ${stageId} 起的旧产物并重置为待执行`);
      void refreshSeries(seriesIdOf(episodeId));
    } catch (err) {
      reportError('清理重置失败', err);
    }
  };

  /** Patch v4.11：一键清理本话过程文件，只保留最终成片。 */
  const handleCleanupIntermediates = async (
    episodeId: string
  ): Promise<boolean> => {
    try {
      const result = await apiFetch<EpisodeCleanupResponse>(
        `/episodes/${encodeURIComponent(episodeId)}/cleanup-intermediates`,
        { method: 'POST' }
      );
      // 乐观更新：完整数据由随后的 refreshSeries 重新映射覆盖。
      patchEpisode(episodeId, (ep) => ({
        ...ep,
        archived: true,
        reclaimable_bytes: 0,
        disk_bytes: result.kept_bytes,
        status: 'done',
      }));
      showToast(
        `已清理过程文件，释放约 ${formatBytes(result.freed_bytes)}，仅保留成片`
      );
      void refreshSeries(seriesIdOf(episodeId));
      return true;
    } catch (err) {
      reportError('清理过程文件失败', err);
      return false;
    }
  };

  /** Patch v4.12：单句重配 TTS（可选顺带从 S6 重新出片），返回后端响应，失败返回 null。 */
  const handleRegenerateBeatTts = useCallback(
    async (
      episodeId: string,
      beatId: string,
      beat: ScriptBeat,
      rerunFromS6: boolean
    ): Promise<BeatRegenerateTTSResponse | null> => {
      try {
        const result = await apiFetch<BeatRegenerateTTSResponse>(
          `/episodes/${encodeURIComponent(episodeId)}/beats/${encodeURIComponent(
            beatId
          )}/regenerate-tts`,
          {
            method: 'POST',
            body: JSON.stringify({ beat, rerun_from_s6: rerunFromS6 }),
          }
        );
        // Patch v4.12：只刷新该句的基准状态（含新的 audio_duration_ms），
        // 其余句子保持原样，避免冲掉用户在其它句子上的未保存草稿。
        patchEpisode(episodeId, (ep) => ({
          ...ep,
          beats: ep.beats.map((beat) => {
            if (beat.beat_id !== beatId) return beat;
            const updated = result.beats.find((b) => b.beat_id === beatId);
            return updated ? { ...beat, ...updated } : beat;
          }),
        }));
        if (result.job) {
          showToast(`已重配 ${beatId}，并提交从 Stage 6 重新出片任务`);
        } else {
          showToast(`已重配 ${beatId} 的配音，可试听后从 Stage 6 重跑出新成片`);
        }
        void refreshSeries(seriesIdOf(episodeId));
        return result;
      } catch (err) {
        reportError('单句重配失败', err);
        return null;
      }
    },
    [patchEpisode]
  );

  /** Patch v4.11：作品级批量清理所有已出片话次的过程文件。 */
  const handleCleanupSeriesIntermediates = async (
    seriesId: string
  ): Promise<boolean> => {
    try {
      const result = await apiFetch<SeriesCleanupResponse>(
        `/series/${encodeURIComponent(seriesId)}/cleanup-intermediates`,
        { method: 'POST' }
      );
      if (result.cleaned_count === 0) {
        showToast('没有可清理的已出片话次');
      } else {
        showToast(
          `已清理 ${result.cleaned_count} 话过程文件，释放约 ${formatBytes(
            result.freed_bytes
          )}`
        );
      }
      void refreshSeries(seriesId);
      return result.cleaned_count > 0;
    } catch (err) {
      reportError('批量清理过程文件失败', err);
      return false;
    }
  };

  const handleTogglePanelBlank = async (episodeId: string, panelId: string) => {
    const episode = seriesRef.current
      .flatMap((s) => s.episodes)
      .find((ep) => ep.episode_id === episodeId);
    const panel = episode?.panels.find((p) => p.panel_id === panelId);
    if (!panel) return;
    const next = !panel.is_transition_blank;
    try {
      await apiFetch(
        `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(
          panelId
        )}`,
        {
          method: 'PATCH',
          body: JSON.stringify({ is_transition_blank: next }),
        }
      );
      patchEpisode(episodeId, (ep) => ({
        ...ep,
        panels: ep.panels.map((p) =>
          p.panel_id === panelId ? { ...p, is_transition_blank: next } : p
        ),
      }));
      showToast(`已更新分镜 ${panelId} 剪辑状态`);
    } catch (err) {
      reportError('更新分镜状态失败', err);
    }
  };

  /**
   * Patch v4.58：单格识图修正（画面摘要 / 对白说话人 / 清除存疑告警）。
   *
   * 保存成功后只做局部状态同步（更新该格的 scene_summary / dialogues /
   * vision_warnings），不整页刷新；父级 EpisodeStudioView 通过
   * onVisionPanelsPatched 回调把最新面板快照同步回本地索引。
   */
  const handleUpdatePanelVision = async (
    episodeId: string,
    panelId: string,
    payload: PanelVisionUpdatePayload
  ): Promise<PanelVisionUpdateResponse | null> => {
    try {
      const res = await apiFetch<PanelVisionUpdateResponse>(
        `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(
          panelId
        )}`,
        {
          method: 'PATCH',
          body: JSON.stringify(payload),
        }
      );
      patchEpisode(episodeId, (ep) => ({
        ...ep,
        panels: ep.panels.map((p) =>
          p.panel_id === res.panel_id
            ? {
                ...p,
                scene_summary: res.scene_summary,
                dialogues: res.dialogues,
                vision_warnings: res.vision_warnings,
                is_transition_blank: res.is_transition_blank,
              }
            : p
        ),
      }));
      showToast(`已保存分镜 ${panelId} 识图修正`);
      return res;
    } catch (err) {
      reportError('保存分镜识图修正失败', err);
      return null;
    }
  };

  /**
   * Patch v4.58：本幕 / 整话一键批量替换错认名字。
   *
   * panelIds 为空表示整话；非空表示只处理指定格（例如当前幕）。
   * 返回后把后端给出的受影响面板快照一次性同步回本地状态。
   */
  const handleReplaceVisionSpeaker = async (
    episodeId: string,
    fromName: string,
    toName: string,
    panelIds: string[] = [],
    replaceInSummary = true
  ): Promise<ReplaceVisionSpeakerResponse | null> => {
    try {
      const res = await apiFetch<ReplaceVisionSpeakerResponse>(
        `/episodes/${encodeURIComponent(episodeId)}/vision/replace-speaker`,
        {
          method: 'POST',
          body: JSON.stringify({
            from_name: fromName,
            to_name: toName,
            panel_ids: panelIds,
            replace_in_summary: replaceInSummary,
          }),
        }
      );
      if (res.updated_panels.length > 0) {
        const byId = new Map(res.updated_panels.map((p) => [p.panel_id, p]));
        patchEpisode(episodeId, (ep) => ({
          ...ep,
          panels: ep.panels.map((p) => {
            const upd = byId.get(p.panel_id);
            if (!upd) return p;
            return {
              ...p,
              scene_summary: upd.scene_summary,
              dialogues: upd.dialogues,
              vision_warnings: upd.vision_warnings,
              is_transition_blank: upd.is_transition_blank,
            };
          }),
        }));
      }
      showToast(
        `已替换 ${res.replaced_dialogues} 条对白、${res.replaced_summaries} 处画面描述`
      );
      return res;
    } catch (err) {
      reportError('批量替换角色名失败', err);
      return null;
    }
  };

  /**
   * 保存解说稿。
   *
   * 返回落盘结果：审核台据此决定要不要清掉「有未保存改动」标记，
   * 保存失败时必须保留草稿与标记，别让用户以为改好了其实没存上。
   *
   * Patch v4.23：默认**不**强制恢复角色名（用户改的写法原样落盘），
   * 只有 autoUnifyCharacters=true 才让后端按规范名归一。
   *
   * Patch v4.25：新增可选参数 syncCharacterUpdates —— 用户在告警弹窗里勾选的
   * 「把这次写法同步进作品角色档案」动作，原样透传给后端的
   * `sync_character_updates` 字段，由后端去改 story_bible.json / series_config.yaml。
   */
  const handleUpdateBeats = async (
    episodeId: string,
    beats: ScriptBeat[],
    triggerFromStage5: boolean,
    autoUnifyCharacters = false,
    syncCharacterUpdates?: CharacterSyncUpdate[]
  ): Promise<ScriptSaveOutcome> => {
    try {
      const res = await apiFetch<ScriptUpdateResponse>(
        `/episodes/${encodeURIComponent(episodeId)}/script`,
        {
          method: 'PUT',
          body: JSON.stringify({
            beats,
            from_stage: triggerFromStage5 ? 's5_tts' : undefined,
            mode: 'full_video',
            auto_unify_characters: autoUnifyCharacters,
            // Patch v4.25：角色档案同步指令（空数组＝不改档案）。
            sync_character_updates: syncCharacterUpdates ?? [],
          }),
        }
      );
      // Patch v4.23：以**后端返回的** beats 为准（可能经过简体化 / 归一）。
      const savedBeats = (res?.script?.beats as ScriptBeat[]) ?? beats;
      patchEpisode(episodeId, (ep) => ({
        ...ep,
        beats: savedBeats,
        logs: [
          ...ep.logs,
          `[人工审核] 已保存 ${savedBeats.length} 条解说与多音字纠偏配置`,
        ],
      }));
      showToast(
        triggerFromStage5 ? '已保存脚本修改，并从 Stage 5 重新出片' : '已保存脚本修改'
      );
      return {
        ok: true,
        warnings: res?.character_warnings ?? [],
        // Patch v4.32：后端把编排范围外的分镜引用收口了，这里如实回传给审核台提示。
        scope_violations: res?.panel_scope_violations ?? [],
        // Patch v4.39：按幕顺序重排后仍有残留的画面回退，如实回传提示。
        order_violations: res?.order_violations ?? [],
      };
    } catch (err) {
      reportError('保存脚本失败', err);
      return { ok: false, warnings: [] };
    }
  };

  // 分镜大图弹窗的字幕原文自动保存：静默落盘（不弹 toast、不重跑配音），失败抛给弹窗展示
  const handleAutoSaveBeats = async (
    episodeId: string,
    beats: ScriptBeat[]
  ): Promise<ScriptSaveOutcome> => {
    const res = await apiFetch<ScriptUpdateResponse>(
      `/episodes/${encodeURIComponent(episodeId)}/script`,
      {
        method: 'PUT',
        body: JSON.stringify({
          beats,
          mode: 'full_video',
          // Patch v4.23：弹窗里的逐字微调一律原样落盘，不做角色名归一。
          auto_unify_characters: false,
        }),
      }
    );
    const savedBeats = (res?.script?.beats as ScriptBeat[]) ?? beats;
    patchEpisode(episodeId, (ep) => ({
      ...ep,
      beats: savedBeats,
    }));
    return {
      ok: true,
      warnings: res?.character_warnings ?? [],
      scope_violations: res?.panel_scope_violations ?? [],
      // Patch v4.39：按幕顺序重排后仍有残留的画面回退，如实回传提示。
      order_violations: res?.order_violations ?? [],
    };
  };

  /**
   * Patch v4.23：保存前的角色名写法**只读**检查。
   *
   * 后端不改写任何文本，只回传结构化告警；前端据此弹应用内确认框，
   * 让用户决定「仍按我的修改保存」还是「统一成规范名再保存」。
   */
  const handleCheckCharacters = async (
    episodeId: string,
    beats: ScriptBeat[]
  ): Promise<CharacterCheckResponse> => {
    const res = await apiFetch<CharacterCheckResponse>(
      `/episodes/${encodeURIComponent(episodeId)}/script/check-characters`,
      {
        method: 'POST',
        body: JSON.stringify({ beats }),
      }
    );
    return res ?? { has_warnings: false, warnings: [] };
  };

  /**
   * Patch v4.6：一键叙事节奏留白。后端按确定性规则改写 pause_after_ms，
   * 同步 script.json 与 audio_manifest.json，返回最新 beats 与调整明细；
   * 成功后本地不可变更新该话 beats，调用方据此刷新草稿并提示只重跑 S6→S7。
   * 失败时上报错误并返回 null，由组件展示内联错误，不使用浏览器弹窗。
   */
  const handleAutoPacing = useCallback(
    async (episodeId: string): Promise<AutoPacingResponse | null> => {
      try {
        const result = await apiFetch<AutoPacingResponse>(
          `/episodes/${encodeURIComponent(episodeId)}/script/auto-pacing`,
          { method: 'POST' }
        );
        patchEpisode(episodeId, (ep) => ({
          ...ep,
          beats: result.beats as ScriptBeat[],
        }));
        return result;
      } catch (err) {
        reportError('自动节奏留白失败', err);
        return null;
      }
    },
    [patchEpisode]
  );

  /* Patch v4.28：一键自动分配画面动效（后端按分镜几何 / 情绪改写 motion）。 */
  const handleAutoMotions = useCallback(
    async (episodeId: string): Promise<AutoMotionResponse | null> => {
      try {
        const result = await apiFetch<AutoMotionResponse>(
          `/episodes/${encodeURIComponent(episodeId)}/auto-motions`,
          { method: 'POST' }
        );
        patchEpisode(episodeId, (ep) => ({
          ...ep,
          beats: result.beats as ScriptBeat[],
        }));
        return result;
      } catch (err) {
        reportError('自动分配动效失败', err);
        return null;
      }
    },
    [patchEpisode]
  );

  const handleExportEpisode = async (
    episodeId: string,
    format: 'mp4' | 'ass' | 'script',
    quality?: RenderQuality | 'auto'
  ) => {
    const fallback =
      format === 'mp4'
        ? `${episodeId}.mp4`
        : format === 'ass'
        ? `${episodeId}.ass`
        : `${episodeId}_script.md`;
    // Patch v4.52：quality 决定下载正式版还是审片草稿版（auto = 后端挑最新一版）。
    const qualityParam = quality ?? 'auto';
    try {
      await downloadFromApi(
        `/episodes/${encodeURIComponent(episodeId)}/export?format=${format}&quality=${qualityParam}`,
        fallback
      );
      showToast(`已导出 ${format.toUpperCase()}：${fallback}`);
    } catch (err) {
      reportError('导出失败', err);
    }
  };

  const handleExportSeriesZip = async (seriesId: string) => {
    const target = seriesList.find((s) => s.series_id === seriesId);
    if (!target) return;
    // Patch v4.52：只有正式高清成片才算可交付（审片草稿不进包）。
    const readyEps = target.episodes.filter((e) => isFinalReady(e));
    try {
      await downloadFromApi(
        `/series/${encodeURIComponent(seriesId)}/export-zip`,
        `${seriesId}_videos.zip`
      );
      showToast(`已打包下载《${target.series_title}》${readyEps.length} 话 9:16 成片`);
    } catch (err) {
      reportError('批量导出失败', err);
    }
  };

  /* -------------------- 记忆体 -------------------- */

  const saveMemory = async (
    seriesId: string,
    payload: Record<string, unknown>,
    successMessage: string
  ) => {
    try {
      const bible = await apiFetch<RawStoryBible>(
        `/series/${encodeURIComponent(seriesId)}/memory`,
        { method: 'PUT', body: JSON.stringify(payload) }
      );
      setSeriesList((prev) =>
        prev.map((s) =>
          s.series_id === seriesId
            ? { ...s, story_bible: { ...s.story_bible, ...bible } }
            : s
        )
      );
      showToast(successMessage);
    } catch (err) {
      reportError('更新记忆体失败', err);
    }
  };

  const handleAddCharacter = (sid: string, character: CharacterProfile) => {
    const current = seriesList.find((s) => s.series_id === sid);
    if (!current) return;
    void saveMemory(
      sid,
      { characters: [...current.story_bible.characters, character] },
      `已收录角色「${character.name}」至 ${sid} 记忆体`
    );
  };

  /**
   * Patch v4.48：从已生成剧本补扫漏记的新具名角色。
   *
   * Stage 4A 的概览产出**早于** 4B 的剧本，4B 才冒出来的新说话人永远没进过
   * 记忆库（第 2 话起持续漏记）。这个接口零 LLM 成本地重扫已落盘的
   * `script.json`，把漏记的具名角色补进档案并对齐按话快照。
   */
  const handleBackfillCharacters = async (seriesId: string) => {
    try {
      const result = await apiFetch<{
        story_bible: RawStoryBible;
        added_characters: string[];
        updated_snapshots: string[];
      }>(`/series/${encodeURIComponent(seriesId)}/memory/backfill-characters`, {
        method: 'POST',
      });
      setSeriesList((prev) =>
        prev.map((s) =>
          s.series_id === seriesId
            ? { ...s, story_bible: { ...s.story_bible, ...result.story_bible } }
            : s
        )
      );
      const added = result.added_characters ?? [];
      showToast(
        added.length > 0
          ? `补扫完成：新增 ${added.length} 名角色（${added.join('、')}）`
          : '各话剧本中的具名角色均已在档案中'
      );
    } catch (err) {
      reportError('补扫角色失败', err);
    }
  };

  /**
   * Patch v4.26：人物实体图谱可编辑（改名 / 改字段 / 合并 / 删除）。
   *
   * 后端会按 `character_renames` 迁移专属音色键，并按 `deleted_character_names`
   * 清理快照；`sync_snapshots` 默认开启，保证重跑某话时读到的是最新档案。
   */
  const handleSaveCharacters = (
    sid: string,
    characters: CharacterProfile[],
    options: CharacterSaveOptions = {}
  ) => {
    const payload: Record<string, unknown> = { characters };
    if (options.character_renames && options.character_renames.length > 0) {
      payload.character_renames = options.character_renames;
    }
    if (options.deleted_character_names && options.deleted_character_names.length > 0) {
      payload.deleted_character_names = options.deleted_character_names;
    }
    payload.sync_snapshots = true;
    void saveMemory(sid, payload, '已更新人物实体图谱（并同步按话快照与专属音色）');
  };

  const handleAddPlotThread = (sid: string, thread: Omit<PlotThread, 'thread_id'>) => {
    const current = seriesList.find((s) => s.series_id === sid);
    if (!current) return;
    const next: PlotThread = { ...thread, thread_id: `pt_${Date.now()}` };
    void saveMemory(
      sid,
      { plot_threads: [...current.story_bible.plot_threads, next] },
      `已记录伏笔「${thread.title}」`
    );
  };

  const handleToggleThreadStatus = (sid: string, threadId: string) => {
    const current = seriesList.find((s) => s.series_id === sid);
    if (!current) return;
    // 回收伏笔时记录当前话次号（取本作品已索引的最大话次）。
    const resolvedAt =
      current.episodes.length > 0
        ? current.episodes[current.episodes.length - 1].episode_no
        : 0;
    const plotThreads = current.story_bible.plot_threads.map((t) =>
      t.thread_id === threadId
        ? {
            ...t,
            status: t.status === 'open' ? 'resolved' : 'open',
            resolved_ep:
              t.status === 'open' ? resolvedAt : (undefined as number | undefined),
          }
        : t
    );
    void saveMemory(sid, { plot_threads: plotThreads }, '已更新伏笔状态');
  };

  const handleUpdateStyle = (sid: string, style: string) => {
    void saveMemory(
      sid,
      { narration_style: style },
      '已更新本作品专属叙事基调'
    );
  };

  /* -------------------- 配置与词典 -------------------- */

  const handleSaveConfig = async (next: StudioConfig) => {
    try {
      const raw = await apiFetch<RawConfig>('/config', {
        method: 'PUT',
        body: JSON.stringify({
          bailianBaseUrl: next.bailianBaseUrl,
          visionModel: next.visionModel,
          scriptModel: next.scriptModel,
          storyModel: next.storyModel,
          /** Patch v4.47：AI 校正模型（空串 = 沿用脚本模型）。 */
          calibratorModel: next.calibratorModel ?? '',
          /** Patch v4.47c：S4 出稿后自动校正开关。 */
          autoCalibrateAfterS4: next.autoCalibrateAfterS4 ?? false,
          /** Patch v4.57：跨话记忆确认门禁开关。 */
          requireMemoryConfirmation: next.requireMemoryConfirmation ?? true,
          ttsModel: next.ttsModel,
          ttsVoice: next.ttsVoice,
          maxImageLongEdge: next.maxImageLongEdge,
          aspectRatio: next.aspectRatio,
          bgmDuckingDb: next.bgmDuckingDb,
          /** Patch v4.51：Stage 7 视频编码器（缺省 auto = 自动探测硬件加速）。 */
          videoEncoder: next.videoEncoder ?? 'auto',
          /** Patch v4.51：Stage 7 分段级内容寻址缓存（缺省开启）。 */
          enableSegmentCache: next.enableSegmentCache ?? true,
          /** Patch v4.51 收尾：Stage 4B 章节并发上限（1~16，默认 4）。 */
          s4Chapters: next.s4Chapters ?? 4,
        }),
      });
      setConfig(toStudioConfig(raw));
      showToast('百炼模型与合成参数已保存');
    } catch (err) {
      reportError('保存配置失败', err);
    }
  };

  const pushRules = async (scope: string, nextRules: PronunciationRule[]) => {
    try {
      const raw = await apiFetch<{ rules: RawRule[] }>('/pronunciation-rules', {
        method: 'PUT',
        body: JSON.stringify({
          scope,
          rules: nextRules.map((r) => ({
            source: r.source,
            replacement: r.replacement,
          })),
        }),
      });
      setRules((raw?.rules ?? []).map(toPronunciationRule));
    } catch (err) {
      reportError('更新多音字词典失败', err);
    }
  };

  const handleAddRule = (rule: Omit<PronunciationRule, 'id'>) => {
    const scope = rule.series_id ?? 'global';
    // 后端按 scope 整体覆盖，所以只提交该作用域内的规则 + 新规则。
    const scoped = rules.filter((r) => (r.series_id ?? 'global') === scope);
    const nextRules = [
      ...scoped,
      { ...rule, id: `r_${Date.now()}` } as PronunciationRule,
    ];
    void pushRules(scope, nextRules);
    showToast(`已添加多音字纠偏：${rule.source} → ${rule.replacement}`);
  };

  const handleDeleteRule = (id: string) => {
    const target = rules.find((r) => r.id === id);
    if (!target) return;
    const scope = target.series_id ?? 'global';
    const nextRules = rules.filter(
      (r) => r.id !== id && (r.series_id ?? 'global') === scope
    );
    void pushRules(scope, nextRules);
  };

  const activeSeriesRules = useMemo(() => {
    if (!activeSeries) return rules;
    return rules.filter(
      (r) => !r.series_id || r.series_id === activeSeries.series_id
    );
  }, [rules, activeSeries]);

  return (
    <div className="min-h-screen flex flex-col lg:flex-row bg-slate-50 text-slate-900">
      {/* Left Sidebar (264px) */}
      <aside className="w-full lg:w-[264px] bg-white border-b lg:border-b-0 lg:border-r border-slate-200 flex flex-col shrink-0">
        <div className="px-5 py-4 border-b border-slate-200 flex items-center justify-between">
          <span className="text-base font-bold tracking-tight text-slate-900 whitespace-nowrap">
            Webtoon2Video
          </span>
          <span className="text-xs font-mono-tabular text-slate-400">多作品控制台</span>
        </div>

        {/* Multi-Series Bookshelf */}
        <div className="p-3 border-b border-slate-200">
          <div className="flex items-center justify-between px-2 mb-2">
            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-500">
              <Library className="w-3.5 h-3.5" />
              漫画作品库 ({seriesList.length})
            </span>
            <button
              type="button"
              onClick={() => setShowAddSeries((v) => !v)}
              className="inline-flex items-center gap-1 text-xs font-medium text-blue-600 hover:text-blue-700 cursor-pointer"
            >
              <Plus className="w-3.5 h-3.5" />
              导入新漫
            </button>
          </div>

          {showAddSeries && (
            <form onSubmit={handleCreateSeries} className="mb-2.5 p-2.5 bg-slate-50 border border-slate-200 rounded-lg space-y-2">
              <input
                type="text"
                value={newSeriesTitle}
                onChange={(e) => setNewSeriesTitle(e.target.value)}
                placeholder="漫画标题（可选）"
                className="w-full px-2.5 py-1.5 text-xs bg-white border border-slate-200 rounded"
              />
              <input
                type="text"
                value={newSeriesUrl}
                onChange={(e) => setNewSeriesUrl(e.target.value)}
                placeholder="WEBTOON 列表 URL 或本地目录（必填）"
                className="w-full px-2.5 py-1.5 text-xs bg-white border border-slate-200 rounded font-mono-tabular"
              />
              {/* Patch v4.44：漫画风格预设（没手动选时按 URL 自动推荐） */}
              <select
                value={newSeriesStyle}
                onChange={(e) => {
                  setNewSeriesStyle(e.target.value);
                  setNewSeriesStyleTouched(true);
                }}
                title="漫画风格预设：决定切图策略、分幕密度、解说写法与运镜节奏"
                className="w-full px-2.5 py-1.5 text-xs bg-white border border-slate-200 rounded"
              >
                {styleProfiles.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
                {styleProfiles.length === 0 && <option value="drama_suspense">标准剧情</option>}
              </select>
              <div className="flex justify-end gap-1.5">
                <button
                  type="button"
                  onClick={() => setShowAddSeries(false)}
                  className="px-2 py-1 text-[11px] text-slate-600 hover:text-slate-900 cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="px-2.5 py-1 text-[11px] font-medium text-white bg-blue-600 rounded hover:bg-blue-700 cursor-pointer"
                >
                  创建工作区
                </button>
              </div>
            </form>
          )}

          <div className="space-y-1">
            {viewSeriesList.map((s) => {
              const isSelected = s.series_id === activeSeries?.series_id;
              const runningCount = s.episodes.filter((e) => e.status === 'running').length;
              return (
                <button
                  key={s.series_id}
                  type="button"
                  onClick={() => handleSelectSeries(s.series_id)}
                  className={`w-full text-left px-3 py-2 rounded-lg text-xs transition-colors flex items-center justify-between gap-2 cursor-pointer ${
                    isSelected
                      ? 'bg-blue-50 text-blue-800 font-semibold border border-blue-200'
                      : 'text-slate-700 hover:bg-slate-50 border border-transparent'
                  }`}
                >
                  <div className="min-w-0">
                    <div className="truncate">{s.series_title}</div>
                    <div className="text-[11px] font-mono-tabular text-slate-400">
                      {s.series_id} · {s.episodes.length} 话
                    </div>
                  </div>
                  {runningCount > 0 && (
                    <span className="text-[11px] font-mono-tabular text-blue-600 shrink-0">
                      {runningCount} 运行中
                    </span>
                  )}
                </button>
              );
            })}
            {booted && viewSeriesList.length === 0 && (
              <p className="px-2 py-3 text-[11px] leading-relaxed text-slate-400">
                工作区还没有作品。点右上「导入新漫」，填入 WEBTOON 列表页 URL 或本地图片目录即可建立独立工作区。
              </p>
            )}
          </div>
        </div>

        {/* Patch v4.44：当前作品的漫画风格预设切换 */}
        {booted && activeSeries && (
          <div className="px-3 pb-2">
            <label className="block text-[11px] text-slate-500 mb-1" htmlFor="series-style-profile">
              漫画风格预设
            </label>
            <select
              id="series-style-profile"
              value={seriesStyleId}
              onChange={(e) => void handleChangeSeriesStyle(e.target.value)}
              title="切换后需要重跑 Stage 2~4 才会按新风格出片"
              className="w-full px-2 py-1 text-xs bg-white border border-slate-200 rounded"
            >
              {styleProfiles.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
              {styleProfiles.length === 0 && <option value={seriesStyleId}>{seriesStyleId}</option>}
            </select>
          </div>
        )}

        {/* Navigation */}
        <nav className="p-3 space-y-1">
          <button
            type="button"
            onClick={() => setNavView('catalog')}
            className={`w-full flex items-center gap-2.5 px-3 py-2 text-sm font-medium rounded-lg transition-colors cursor-pointer ${
              navView === 'catalog'
                ? 'bg-slate-900 text-white'
                : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900'
            }`}
          >
            <BookOpen className="w-4 h-4 shrink-0" />
            <span className="whitespace-nowrap">剧集目录与调度</span>
          </button>

          <button
            type="button"
            onClick={() => setNavView('studio')}
            className={`w-full flex items-center gap-2.5 px-3 py-2 text-sm font-medium rounded-lg transition-colors cursor-pointer ${
              navView === 'studio'
                ? 'bg-slate-900 text-white'
                : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900'
            }`}
          >
            <Video className="w-4 h-4 shrink-0" />
            <span className="whitespace-nowrap">单话监控与审核台</span>
          </button>

          <button
            type="button"
            onClick={() => setNavView('memory')}
            className={`w-full flex items-center gap-2.5 px-3 py-2 text-sm font-medium rounded-lg transition-colors cursor-pointer ${
              navView === 'memory'
                ? 'bg-slate-900 text-white'
                : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900'
            }`}
          >
            <Brain className="w-4 h-4 shrink-0" />
            <span className="whitespace-nowrap">跨话记忆库与伏笔</span>
          </button>

          <button
            type="button"
            onClick={() => setNavView('config')}
            className={`w-full flex items-center gap-2.5 px-3 py-2 text-sm font-medium rounded-lg transition-colors cursor-pointer ${
              navView === 'config'
                ? 'bg-slate-900 text-white'
                : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900'
            }`}
          >
            <Sliders className="w-4 h-4 shrink-0" />
            <span className="whitespace-nowrap">百炼配置与多音字</span>
          </button>

          {/* Patch v4.43：音效资源库提升为全局页，不再塞在单话审核台里。 */}
          <button
            type="button"
            onClick={() => setNavView('sfx')}
            className={`w-full flex items-center gap-2.5 px-3 py-2 text-sm font-medium rounded-lg transition-colors cursor-pointer ${
              navView === 'sfx'
                ? 'bg-slate-900 text-white'
                : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900'
            }`}
          >
            <Volume2 className="w-4 h-4 shrink-0" />
            <span className="whitespace-nowrap">音效资源库</span>
          </button>
        </nav>

        {/* Quick Episode Switcher */}
        <div className="px-4 py-3 mt-1 border-t border-slate-100 flex-1 overflow-y-auto hidden lg:block">
          <div className="text-xs font-medium text-slate-400 mb-2">
            当前作品剧集快切
          </div>
          <div className="space-y-1">
            {(activeSeries?.episodes ?? []).map((ep) => {
              const isCurrent = ep.episode_id === activeEpisode?.episode_id;
              return (
                <button
                  key={ep.episode_id}
                  type="button"
                  disabled={ep.is_locked}
                  onClick={() => {
                    setActiveEpisodeId(ep.episode_id);
                    setNavView('studio');
                  }}
                  className={`w-full text-left px-2.5 py-2 rounded-lg text-xs transition-colors flex items-center justify-between gap-2 cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed ${
                    isCurrent && navView === 'studio'
                      ? 'bg-blue-50 text-blue-700 font-medium'
                      : 'text-slate-600 hover:bg-slate-50'
                  }`}
                >
                  <span className="truncate font-mono-tabular">
                    EP.{String(ep.episode_no).padStart(3, '0')}{' '}
                    {ep.title.replace(/^第 \d+ 话：/, '')}
                  </span>
                  <span className="flex items-center gap-1 shrink-0">
                    {ep.archived && (
                      <Archive
                        className="w-3.5 h-3.5 text-emerald-600"
                        aria-label="已归档（仅留成片）"
                      />
                    )}
                    <span className="text-[11px] font-mono-tabular text-slate-400">
                      {ep.stages.filter((s) => s.status === 'done').length}/8
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="flex-1 min-w-0 flex flex-col">
        {/* Contextual Top Bar */}
        <header className="bg-white border-b border-slate-200 px-6 py-3.5 flex items-center justify-between gap-8">
          <div className="flex items-center gap-2 text-sm min-w-0">
            <span className="text-slate-500 whitespace-nowrap shrink-0">
              {activeSeries?.series_title ?? '未选择作品'}
            </span>
            <span className="text-slate-300" aria-hidden="true">
              /
            </span>
            <span className="font-semibold text-slate-900 truncate">
              {navView === 'catalog'
                ? '剧集目录与按话调度'
                : navView === 'memory'
                ? '四层跨话记忆库（StoryBible v2）'
                : navView === 'config'
                ? '阿里云百炼模型与多音字词典'
                : navView === 'sfx'
                ? '全局音效资源库'
                : activeEpisode?.title ?? '未选择话次'}
            </span>
            {navView === 'studio' && activeEpisode?.archived && (
              <span
                className="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700 whitespace-nowrap shrink-0"
                title="过程文件已清理，仅保留最终成片"
              >
                <Archive className="w-3 h-3" />
                已归档（仅留成片）
              </span>
            )}
            {navView === 'studio' &&
              activeEpisode &&
              (activeEpisode.disk_bytes ?? 0) > 0 && (
                <span className="hidden md:inline-flex items-center gap-1 text-[11px] font-mono-tabular text-slate-400 whitespace-nowrap shrink-0">
                  <HardDrive className="w-3 h-3" />
                  {formatBytes(activeEpisode.disk_bytes)}
                </span>
              )}
          </div>

          <div className="flex items-center gap-3 shrink-0">
            {/* Patch v4.10：成片完成提醒开关（声音 + 桌面通知） */}
            <div className="flex items-center gap-1 pr-3 border-r border-slate-200">
              <button
                type="button"
                onClick={handleToggleSound}
                title={
                  notifyPrefs.soundEnabled
                    ? '成片完成提示音：已开启（点击关闭）'
                    : '成片完成提示音：已关闭（点击开启）'
                }
                aria-label={
                  notifyPrefs.soundEnabled
                    ? '关闭成片完成提示音'
                    : '开启成片完成提示音'
                }
                aria-pressed={notifyPrefs.soundEnabled}
                className={`inline-flex items-center justify-center w-8 h-8 rounded-lg border transition-colors cursor-pointer ${
                  notifyPrefs.soundEnabled
                    ? 'text-blue-600 bg-blue-50 border-blue-200 hover:bg-blue-100'
                    : 'text-slate-400 bg-white border-slate-200 hover:bg-slate-100'
                }`}
              >
                {notifyPrefs.soundEnabled ? (
                  <Volume2 className="w-4 h-4" />
                ) : (
                  <VolumeX className="w-4 h-4" />
                )}
              </button>
              <button
                type="button"
                onClick={() => void handleToggleDesktop()}
                title={
                  desktopPermission === 'denied'
                    ? '桌面通知：浏览器已拒绝授权，请在地址栏站点设置中允许'
                    : desktopPermission === 'default'
                    ? '桌面通知：未授权（点击授权）'
                    : notifyPrefs.desktopEnabled
                    ? '桌面通知：已开启（点击关闭）'
                    : '桌面通知：已关闭（点击开启）'
                }
                aria-label={
                  desktopPermission === 'denied'
                    ? '桌面通知已被浏览器拒绝'
                    : notifyPrefs.desktopEnabled
                    ? '关闭成片完成桌面通知'
                    : '开启成片完成桌面通知'
                }
                aria-pressed={notifyPrefs.desktopEnabled && desktopPermission === 'granted'}
                className={`inline-flex items-center justify-center w-8 h-8 rounded-lg border transition-colors cursor-pointer ${
                  notifyPrefs.desktopEnabled && desktopPermission === 'granted'
                    ? 'text-blue-600 bg-blue-50 border-blue-200 hover:bg-blue-100'
                    : 'text-slate-400 bg-white border-slate-200 hover:bg-slate-100'
                }`}
              >
                {notifyPrefs.desktopEnabled && desktopPermission === 'granted' ? (
                  <Bell className="w-4 h-4" />
                ) : (
                  <BellOff className="w-4 h-4" />
                )}
              </button>
            </div>
            {navView === 'studio' ? (
              <>
                {activeEpisode &&
                  (activeEpisode.render_status?.draft_ready ||
                    activeEpisode.render_status?.final_ready ||
                    activeEpisode.stages.find((s) => s.id === 's7_renderer')
                      ?.status === 'done') && (
                    <button
                      type="button"
                      onClick={() =>
                        void handleExportEpisode(
                          activeEpisode.episode_id,
                          'mp4',
                          // Patch v4.52：正式版优先；只有草稿时交给后端 auto（会回落到草稿）。
                          isFinalReady(activeEpisode) ? 'final' : 'auto'
                        )
                      }
                      className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-medium text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg hover:bg-emerald-100 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      <Download className="w-3.5 h-3.5" />
                      {isFinalReady(activeEpisode)
                        ? '导出 9:16 成片'
                        : '导出审片草稿'}
                    </button>
                  )}
                <button
                  type="button"
                  disabled={!activeEpisode}
                  onClick={() => {
                    if (!activeEpisode) return;
                    void rerunEpisode(
                      activeEpisode.episode_id,
                      's1_crawler',
                      'full_video',
                      // Patch v4.52：全流程重跑沿用当前出片画质开关。
                      renderQuality
                    );
                  }}
                  className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-50"
                >
                  <Play className="w-3.5 h-3.5" />
                  重跑本话全流程
                </button>
              </>
            ) : (
              <button
                type="button"
                onClick={() => setNavView('studio')}
                className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-medium text-slate-900 bg-slate-100 rounded-lg hover:bg-slate-200 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
              >
                打开审核台
              </button>
            )}
          </div>
        </header>

        {/* Main Viewport */}
        <main className="flex-1 p-6 max-w-[1400px] w-full mx-auto">
          {!booted && (
            <p className="text-sm text-slate-500">正在连接后端工作区…</p>
          )}

          {booted && !activeSeries && (
            <div className="rounded-xl border border-dashed border-slate-300 bg-white p-8 text-center">
              <p className="text-sm font-semibold text-slate-700">工作区还没有漫画作品</p>
              <p className="mt-1.5 text-xs text-slate-500">
                左侧「导入新漫」填入 WEBTOON 列表页 URL 或本地图片目录，后端会建立独立工作区并抓取目录。
              </p>
            </div>
          )}

          {booted && activeSeries && navView === 'catalog' && (
            <CatalogView
              series={activeSeries}
              runMode={runMode}
              onChangeRunMode={handleRunModeChange}
              onParseCatalogUrl={handleParseCatalogUrl}
              onToggleEpisode={handleToggleEpisode}
              onApplyRangeSelection={handleApplyRangeSelection}
              onStartBatch={handleStartBatch}
              onRerunFromStage={handleRerunFromStage}
              renderQuality={renderQuality}
              onChangeRenderQuality={handleRenderQualityChange}
              onOpenEpisode={(epId) => {
                setActiveEpisodeId(epId);
                setNavView('studio');
              }}
              onExportEpisode={handleExportEpisode}
              onExportSeriesZip={handleExportSeriesZip}
              onUpdateEpisodeRenderOptions={handleUpdateEpisodeRenderOptions}
              onCleanupSeriesIntermediates={handleCleanupSeriesIntermediates}
            />
          )}

          {booted && activeSeries && navView === 'studio' && activeEpisode && (
            <EpisodeStudioView
              key={activeEpisode.episode_id}
              episode={activeEpisode}
              seriesId={activeSeries.series_id}
              config={config ?? FALLBACK_CONFIG}
              rules={activeSeriesRules}
              onAddRule={handleAddRule}
              onRerunFromStage={handleRerunFromStage}
              onResetFromStage={handleResetFromStage}
              onTogglePanelBlank={handleTogglePanelBlank}
              onUpdatePanelVision={handleUpdatePanelVision}
              onReplaceVisionSpeaker={handleReplaceVisionSpeaker}
              onUpdateBeats={handleUpdateBeats}
              onAutoSaveBeats={handleAutoSaveBeats}
              onCheckCharacters={handleCheckCharacters}
              onAutoPacing={handleAutoPacing}
              onAutoMotions={handleAutoMotions}
              onUpdateEpisodeRenderOptions={handleUpdateEpisodeRenderOptions}
              onExportEpisode={handleExportEpisode}
              onCleanupIntermediates={handleCleanupIntermediates}
              onRegenerateBeatTts={handleRegenerateBeatTts}
              sfxLibraryItems={sfxLibrary?.items ?? []}
              onMemoryCommitted={() => void refreshSeries(activeSeries.series_id)}
              onNavigateEpisode={setActiveEpisodeId}
            />
          )}

          {booted && navView === 'sfx' && (
            <SfxLibraryView library={sfxLibrary} onLibraryChange={setSfxLibrary} />
          )}

          {booted && activeSeries && navView === 'memory' && (
            <MemoryView
              series={activeSeries}
              onAddCharacter={handleAddCharacter}
              onSaveCharacters={handleSaveCharacters}
              onAddPlotThread={handleAddPlotThread}
              onToggleThreadStatus={handleToggleThreadStatus}
              onUpdateStyle={handleUpdateStyle}
              onBackfillCharacters={handleBackfillCharacters}
              onOpenEpisode={(epId) => {
                setActiveEpisodeId(epId);
                setNavView('studio');
              }}
              onSaveDigests={(digests) => {
                void saveMemory(
                  activeSeries.series_id,
                  { episodes_index: digests, sync_snapshots: true },
                  '已更新分集详摘并同步快照'
                );
              }}
            />
          )}

          {booted && config && navView === 'config' && (
            <ConfigDictView
              config={config}
              rules={rules}
              onSaveConfig={handleSaveConfig}
              onAddRule={handleAddRule}
              onDeleteRule={handleDeleteRule}
            />
          )}
        </main>
      </div>

      {/* Transient Completion Toast */}
      {toast && (
        <div className="fixed bottom-5 right-5 z-50 flex items-center gap-2.5 bg-slate-900 text-white px-4 py-2.5 rounded-lg shadow-lg text-xs">
          <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
          <span>{toast}</span>
          <button
            type="button"
            onClick={() => setToast(null)}
            aria-label="关闭提示"
            className="text-slate-400 hover:text-white ml-1 cursor-pointer"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  );
}
