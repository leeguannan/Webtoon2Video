/**
 * Patch v4.38：审核台用到的后端 API 封装。
 *
 * 说明：仓库里其余接口都直接写在 `src/App.tsx` 的 `apiFetch` 里；这里把
 * **音效曲库**这三只接口单独收成一个模块，方便审核台组件直接引用，
 * 也避免把曲库逻辑塞进体量已经很大的 `App.tsx`。
 */
import type {
  CalibrationField,
  CalibrateProgress,
  CalibrateResponse,
  CompressMontageResponse,
  EpisodeItem,
  EpisodeMemoryDraft,
  EpisodeMemoryDraftResponse,
  EpisodeMemoryDraftUpdate,
  EpisodePublishCopy,
  EpisodeSourceImportResult,
  EpisodeSourceRecord,
  MemoryAuditReport,
  MemoryConfirmPayload,
  PanelNarrationResponse,
  PanelReviewResponse,
  ScriptBeat,
  SeriesStyleProfileResponse,
  SfxEnvelopeProfile,
  SfxLibraryResponse,
  StoryBibleV2,
  StyleProfileSummary,
  VoiceOption,
} from '../types/studio';

const API_BASE = '/api';

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      if (typeof data?.detail === 'string') {
        detail = data.detail;
      }
    } catch {
      /* 响应体不是 JSON 时保留状态码 */
    }
    throw new Error(detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

/** 拉取音效曲库（24 个标准音效键 + 盘面可用情况）。 */
export async function fetchSfxLibrary(): Promise<SfxLibraryResponse> {
  return request<SfxLibraryResponse>('/sfx-library');
}

/** 上传（覆盖）一个音效素材，返回刷新后的曲库。 */
export async function uploadSfxAsset(
  sfxKey: string,
  filename: string,
  contentBase64: string,
  envelopeProfile?: SfxEnvelopeProfile,
): Promise<SfxLibraryResponse> {
  return request<SfxLibraryResponse>('/sfx-library/upload', {
    method: 'POST',
    body: JSON.stringify({
      sfx_key: sfxKey,
      filename,
      content_base64: contentBase64,
      /* Patch v4.46：用户选的「音效类型」决定入库裁剪上限。 */
      envelope_profile: envelopeProfile ?? '',
    }),
  });
}

/**
 * Patch v4.46：按包络档位重新标准化一条（或全部）音效素材。
 *
 * `sfxKey='all'` 时逐条重整整个曲库；返回刷新后的曲库 + 逐 key 明细。
 */
export async function normalizeSfxAsset(
  sfxKey: string,
): Promise<SfxLibraryResponse & { message?: string }> {
  return request<SfxLibraryResponse & { message?: string }>(
    `/sfx-library/${encodeURIComponent(sfxKey)}/normalize`,
    { method: 'POST' },
  );
}

/** 音效试听地址（浏览器 <audio> / new Audio() 直接用）。 */
export function sfxFileUrl(sfxKey: string): string {
  return `${API_BASE}/sfx-file/${encodeURIComponent(sfxKey)}`;
}

/* ------------------------------------------------------------------ */
/* Patch v4.64：MiniMax 账户音色同步                                    */
/* ------------------------------------------------------------------ */

/** `POST /api/tts/voices/sync` 的响应体。 */
export interface TtsVoicesSyncResponse {
  /** 合并后的完整 MiniMax 音色清单（静态 58 条 + 同步到的动态音色）。 */
  minimax_voices: VoiceOption[];
  /** 本次同步合并进缓存的条目数（克隆音色 + 新增系统音色）。 */
  synced_count: number;
  /** 其中账户克隆音色数量。 */
  cloned_count: number;
  /** 其中静态目录尚未收录的普通话音色数量。 */
  extra_system_count: number;
  /** 未配置 API Key / 网络异常时为 true（此时保留静态目录）。 */
  degraded: boolean;
  /** 降级原因（仅 degraded=true 时有值）。 */
  reason: string;
}

/**
 * 同步 MiniMax 账户音色（Patch v4.64）。
 *
 * 只有用户显式点击「同步账户/克隆音色」时才调用——常规 `GET /api/tts/voices`
 * 绝不联网，保证页面加载确定性。
 */
export async function syncTtsVoices(): Promise<TtsVoicesSyncResponse> {
  return request<TtsVoicesSyncResponse>('/tts/voices/sync', { method: 'POST' });
}

/* ------------------------------------------------------------------ */
/* Patch v4.43：全局音效资源库（新增 / 改元数据 / 上传替换 / 删除还原）  */
/* ------------------------------------------------------------------ */

/** 新增自定义音效时提交的内容（音频可为空 = 先只登记元数据）。 */
export interface SfxAssetDraft {
  /** 音效键（后端校验 ^[a-z][a-z0-9_]{1,39}$ 且不与已有条目冲突）。 */
  key: string;
  /** 中文名。 */
  label: string;
  /** 一级大类（动作 / 环境 / 转场 / 道具）。 */
  group: string;
  /** 细分类（自由文本）。 */
  category: string;
  /** 缺素材时的兜底音效键（可空）。 */
  fallback_key?: string;
  /** 原始文件名（可空）。 */
  filename?: string;
  /** 音频内容的 base64（可空）。 */
  content_base64?: string;
  /** Patch v4.46：音效类型（包络档位，决定自动裁剪上限）。 */
  envelope_profile?: SfxEnvelopeProfile;
}

/** 可修改的元数据字段（全部可选，只传要改的）。 */
export interface SfxAssetMetaPatch {
  label?: string;
  group?: string;
  category?: string;
  fallback_key?: string;
  /** Patch v4.46：音效类型（包络档位）。 */
  envelope_profile?: SfxEnvelopeProfile;
}

/** 新增一个自定义音效，返回刷新后的曲库。 */
export async function createSfxAsset(draft: SfxAssetDraft): Promise<SfxLibraryResponse> {
  return request<SfxLibraryResponse>('/sfx-library', {
    method: 'POST',
    body: JSON.stringify(draft),
  });
}

/** 改一个音效的元数据（中文名 / 大类 / 细类 / 兜底），返回刷新后的曲库。 */
export async function updateSfxAsset(
  sfxKey: string,
  patch: SfxAssetMetaPatch,
): Promise<SfxLibraryResponse> {
  return request<SfxLibraryResponse>(`/sfx-library/${encodeURIComponent(sfxKey)}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  });
}

/**
 * 删除一个音效。
 *
 * - 自定义音效：移出曲库并删掉音频文件；
 * - 内置音效：`mode='restore_audio'` 还原成仓库默认素材，
 *   `mode='disable'` 把它停用（不再出现在曲库里）。
 */
export async function deleteSfxAsset(
  sfxKey: string,
  mode?: 'restore_audio' | 'disable',
): Promise<SfxLibraryResponse> {
  const query = mode ? `?mode=${encodeURIComponent(mode)}` : '';
  return request<SfxLibraryResponse>(
    `/sfx-library/${encodeURIComponent(sfxKey)}${query}`,
    { method: 'DELETE' },
  );
}

/** 还原一个被停用的内置音效，返回刷新后的曲库。 */
export async function restoreSfxAsset(sfxKey: string): Promise<SfxLibraryResponse> {
  return request<SfxLibraryResponse>(
    `/sfx-library/${encodeURIComponent(sfxKey)}/restore`,
    { method: 'POST' },
  );
}

/* ------------------------------------------------------------------ */
/* Patch v4.44：漫画风格预设 + 连招蒙太奇                                  */
/* ------------------------------------------------------------------ */

/** 拉取全部漫画风格预设。 */
export async function fetchStyleProfiles(): Promise<StyleProfileSummary[]> {
  const data = await request<{ profiles: StyleProfileSummary[] }>('/style-profiles');
  return data.profiles ?? [];
}

/** 按来源 URL / 类型标签推荐风格预设。 */
export async function suggestStyleProfile(urlOrGenre: string): Promise<string> {
  const data = await request<{ style_profile: string }>(
    `/style-profiles/suggest?url_or_genre=${encodeURIComponent(urlOrGenre)}`,
  );
  return data.style_profile;
}

/** 拉取作品当前生效的风格预设。 */
export async function fetchSeriesStyleProfile(
  seriesId: string,
): Promise<SeriesStyleProfileResponse> {
  return request<SeriesStyleProfileResponse>(
    `/series/${encodeURIComponent(seriesId)}/style-profile`,
  );
}

/** 保存作品级风格预设（未知预设后端返回 400）。 */
export async function updateSeriesStyleProfile(
  seriesId: string,
  payload: { style_profile?: string; style_overrides?: Record<string, unknown> },
): Promise<SeriesStyleProfileResponse> {
  return request<SeriesStyleProfileResponse>(
    `/series/${encodeURIComponent(seriesId)}/style-profile`,
    { method: 'PUT', body: JSON.stringify(payload) },
  );
}

/** 把某一幕内连续的动作解说压成多镜蒙太奇。 */
export async function compressSceneMontage(
  episodeId: string,
  sceneId: string,
): Promise<CompressMontageResponse> {
  return request<CompressMontageResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/scenes/${encodeURIComponent(sceneId)}/compress-montage`,
    { method: 'POST' },
  );
}

/* ------------------------------------------------------------------ */
/* Patch v4.47：AI 校正（情绪 / 声场 / 强度 / 音高 / 音效 / 节奏 / 动效） */
/* ------------------------------------------------------------------ */

/**
 * 对某一话做一次 AI 校正。
 *
 * - `fields`：要校正的字段；省略 = 全部字段；
 * - `respect_locks`：true = 保留人工锁定（`manual_locks`）的字段不被覆盖；
 * - `model`：临时指定校正模型；空串 = 用配置里的「AI 校正模型」。
 */
export async function calibrateEpisode(
  episodeId: string,
  body: { fields?: CalibrationField[]; respect_locks?: boolean; model?: string },
): Promise<CalibrateResponse> {
  return request<CalibrateResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/calibrate`,
    { method: 'POST', body: JSON.stringify(body) },
  );
}

/**
 * 轮询 AI 校正的分幕进度（Patch v4.47c+d）。
 *
 * 从未发起过校正时后端返回空进度（running=false、total_batches=0），
 * 调用方据此自然停轮询，不做 404 特殊处理。
 */
export async function fetchCalibrateProgress(
  episodeId: string,
): Promise<CalibrateProgress> {
  return request<CalibrateProgress>(
    `/episodes/${encodeURIComponent(episodeId)}/calibrate/progress`,
  );
}

/**
 * Stage 5 之前的单句即时试听（Patch v4.49）。
 *
 * 后端把合成好的音频**直接回传**（不是一个可回访的 URL），这里转成 blob URL
 * 交给 <audio> 播放。缓存命中时后端会带 `X-W2V-Cache-Hit: 1` ——
 * 命中意味着这一句没花钱、也没等合成。
 *
 * `beat` 是表格上的当前草稿（可选）：给了就用它覆盖那一句来试听，
 * 但**不会**写回磁盘上的 script.json。
 */
export async function auditionBeatTts(
  episodeId: string,
  beatId: string,
  beat?: ScriptBeat,
): Promise<{ blobUrl: string; durationMs: number; cacheHit: boolean }> {
  const res = await fetch(
    `${API_BASE}/episodes/${encodeURIComponent(episodeId)}/beats/${encodeURIComponent(
      beatId
    )}/audition`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ beat: beat ?? null }),
    },
  );
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      if (typeof data?.detail === 'string') {
        detail = data.detail;
      }
    } catch {
      /* 响应体不是 JSON 时保留状态码 */
    }
    throw new Error(detail);
  }
  const blob = await res.blob();
  return {
    blobUrl: URL.createObjectURL(blob),
    durationMs: Number(res.headers.get('X-W2V-Duration-Ms') || 0),
    cacheHit: res.headers.get('X-W2V-Cache-Hit') === '1',
  };
}

// ---------------------------------------------------------------------------
// Patch v4.57：单话记忆确认卡 / 跨话推进闸门
// ---------------------------------------------------------------------------
/** 记忆接口的结构化错误：带 HTTP 状态码与后端 detail（409 闸门 / 422 体检阻断）。 */
export class MemoryRequestError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, message: string, detail: unknown) {
    super(message);
    this.name = 'MemoryRequestError';
    this.status = status;
    this.detail = detail;
  }
}

async function requestMemory<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  });
  if (!res.ok) {
    let detail: unknown = null;
    try {
      detail = (await res.json())?.detail ?? null;
    } catch {
      /* 响应体不是 JSON 时保留状态码 */
    }
    const message =
      detail && typeof detail === 'object' && 'message' in detail
        ? String((detail as { message: unknown }).message)
        : typeof detail === 'string'
          ? detail
          : `${res.status} ${res.statusText}`;
    throw new MemoryRequestError(res.status, message, detail);
  }
  return (await res.json()) as T;
}

/** 读取单话记忆确认卡数据（草稿缺失时后端按 script.json 即时构建）。 */
export async function fetchEpisodeMemoryDraft(
  episodeId: string,
): Promise<EpisodeMemoryDraftResponse> {
  return requestMemory<EpisodeMemoryDraftResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/memory-draft`,
  );
}

/** 暂存草稿的人工编辑并重算体检（不动 script.json / story_bible / 快照）。 */
export async function saveEpisodeMemoryDraft(
  episodeId: string,
  payload: EpisodeMemoryDraftUpdate,
): Promise<{ draft: EpisodeMemoryDraft; memory_audit: MemoryAuditReport }> {
  return requestMemory(`/episodes/${encodeURIComponent(episodeId)}/memory-draft`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export interface EpisodeMemoryRefreshResponse {
  episode_id: string;
  script: unknown;
  story_bible: StoryBibleV2;
  memory_audit: MemoryAuditReport;
  memory_draft?: EpisodeMemoryDraft;
}

/** 从已改剧本重新归纳记忆（默认只更新待确认草稿，不绕过门禁直接写库）。 */
export async function refreshEpisodeMemory(
  episodeId: string,
  payload: { use_llm?: boolean; apply_to_bible?: boolean } = {},
): Promise<EpisodeMemoryRefreshResponse> {
  return requestMemory(`/episodes/${encodeURIComponent(episodeId)}/memory/refresh`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export interface EpisodeMemoryConfirmResponse {
  draft: EpisodeMemoryDraft;
  memory_audit: MemoryAuditReport;
  story_bible: StoryBibleV2;
  episode: EpisodeItem;
}

/** 确认记忆并正式入库；体检 error 未放行时后端返回 422（MemoryRequestError）。 */
export async function confirmEpisodeMemory(
  episodeId: string,
  payload: MemoryConfirmPayload = {},
): Promise<EpisodeMemoryConfirmResponse> {
  return requestMemory(`/episodes/${encodeURIComponent(episodeId)}/memory/confirm`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

/** Patch v4.67：单话「AI 发布文案」的接口响应（三个端点共用同一形状）。 */
export interface EpisodePublishCopyResponse {
  episode_id: string;
  /** 尚未生成过时为 null。 */
  publish_copy: EpisodePublishCopy | null;
}

/** 读取单话已保存的发布文案（没生成过时 publish_copy 为 null）。 */
export async function fetchEpisodePublishCopy(
  episodeId: string,
): Promise<EpisodePublishCopyResponse> {
  return request<EpisodePublishCopyResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/publish-copy`,
  );
}

/**
 * 触发 AI 生成发布文案。
 *
 * 缺 Stage 4 剧本时后端返回 400，上游模型不可用返回 503，模型调用失败返回 502，
 * 错误文案都在响应体 ``detail`` 里（由 ``request`` 统一抛出为 Error.message）。
 */
export async function generateEpisodePublishCopy(
  episodeId: string,
): Promise<EpisodePublishCopyResponse> {
  return request<EpisodePublishCopyResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/publish-copy/generate`,
    { method: 'POST' },
  );
}

/** 保存人工编辑后的发布文案；标签清洗后不足 4 个时后端返回 400。 */
export async function saveEpisodePublishCopy(
  episodeId: string,
  payload: { title: string; summary: string; tags: string[] },
): Promise<EpisodePublishCopyResponse> {
  return request<EpisodePublishCopyResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/publish-copy`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  );
}

// ---------------------------------------------------------------------------
// Patch v4.71：发布成品封面（竖屏 1080×1920 / 横屏 1920×1080）
// ---------------------------------------------------------------------------
/** 某一画幅的成品封面信息；未生成过为 null。 */
export interface PublishCoverVariant {
  url: string;
  width: number;
  height: number;
  generated_at: string;
}

export type PublishCoverOrientation = 'portrait' | 'landscape';

export interface EpisodePublishCoversResponse {
  episode_id: string;
  /** 生成时使用的已确认发布标题。 */
  title: string;
  covers: {
    portrait: PublishCoverVariant | null;
    landscape: PublishCoverVariant | null;
  };
  /** 某画幅缺底图被跳过时的说明；全部成功为 null。 */
  warning?: string | null;
  /** Patch v4.74：作品级封面文字排版改过，但当前 PNG 还是旧排版。 */
  layout_stale?: boolean;
}

/**
 * 用已确认的发布标题生成成品封面图。
 *
 * 标题未保存时后端返回 400；两版底图都缺时返回 404；渲染失败返回 502，
 * 错误文案在响应体 ``detail`` 里（由 ``request`` 抛成 Error.message）。
 */
export async function generateEpisodePublishCovers(
  episodeId: string,
  payload: { orientation?: PublishCoverOrientation | 'both' } = {},
): Promise<EpisodePublishCoversResponse> {
  return request<EpisodePublishCoversResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/publish-covers/generate`,
    { method: 'POST', body: JSON.stringify(payload) },
  );
}

/** 查询该话两版封面是否已生成（含防缓存 URL）。 */
export async function fetchEpisodePublishCovers(
  episodeId: string,
): Promise<Omit<EpisodePublishCoversResponse, 'warning'>> {
  return request<Omit<EpisodePublishCoversResponse, 'warning'>>(
    `/episodes/${encodeURIComponent(episodeId)}/publish-covers/status`,
  );
}

/** 成品封面下载地址（后端以 Content-Disposition 附文件名返回 PNG）。 */
export function episodePublishCoverDownloadUrl(
  episodeId: string,
  orientation: PublishCoverOrientation,
): string {
  return `${API_BASE}/episodes/${encodeURIComponent(episodeId)}/publish-covers/${orientation}`;
}

// ---------------------------------------------------------------------------
// Patch v4.70：Stage 2 审图期的单格改图（框选裁剪 / 还原 / 横向拆分 / 撤销）
// ---------------------------------------------------------------------------
/** 改图后回传的单格最新状态（与 ``02_panels/panels.json`` 同步）。 */
export interface PanelEditPanelState {
  panel_id: string;
  width: number;
  height: number;
  source_slice_range: [number, number];
  is_tall_panel: boolean;
  is_transition_blank: boolean;
  has_original_backup: boolean;
  has_vision: boolean;
}

/**
 * 改图响应。
 *
 * ``reset_downstream`` 为真表示后端已经把本话的 ``03_vision`` 及下游产物清掉
 * ——原图变了，旧识图结果不再对得上，必须重跑 Stage 3。
 */
export interface PanelEditResponse {
  panel: PanelEditPanelState;
  reset_downstream: boolean;
}

/** 横向拆分响应：拆完会整目录重排编号，前端要按新 ID 重新拉取面板列表。 */
export interface PanelSplitResponse {
  panel_ids: string[];
  panel_count: number;
  split_y: number;
  can_undo: boolean;
  reset_downstream: boolean;
}

/** 撤销拆分响应。 */
export interface PanelUndoSplitResponse {
  panel_count: number;
  restored_files: number;
  can_undo: boolean;
  reset_downstream: boolean;
}

/**
 * 框选裁剪某一格的主体，覆盖 ``02_panels`` 原图（首次裁剪会备份原图）。
 *
 * ``box`` 是归一化坐标 ``[x1, y1, x2, y2]``（相对当前图片宽高）。
 * 坐标越界或裁完不足 32px 时后端返回 400。
 */
export async function cropPanelImage(
  episodeId: string,
  panelId: string,
  box: [number, number, number, number],
): Promise<PanelEditResponse> {
  return request<PanelEditResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(panelId)}/crop`,
    {
      method: 'POST',
      body: JSON.stringify({ box }),
    },
  );
}

/** 把某一格还原成首次裁剪前的原图；没有备份时后端返回 400。 */
export async function restorePanelImage(
  episodeId: string,
  panelId: string,
): Promise<PanelEditResponse> {
  return request<PanelEditResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(panelId)}/restore`,
    { method: 'POST' },
  );
}

/**
 * 横向一刀把粘连格切成上下两格；切完整目录重新编号为 ``p_001..p_N``。
 *
 * ``splitY`` 是归一化切分点（0 = 顶边，1 = 底边），允许 0.03~0.97。
 */
export async function splitPanelImage(
  episodeId: string,
  panelId: string,
  splitY: number,
): Promise<PanelSplitResponse> {
  return request<PanelSplitResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(panelId)}/split`,
    {
      method: 'POST',
      body: JSON.stringify({ split_y: splitY }),
    },
  );
}

/**
 * 标记 / 取消「这一格已经人工逐格核对过」（Patch v4.76）。
 *
 * 只写话次根目录的 ``panel_review_marks.json``，不动识图结果，因此重跑
 * Stage 3 也不会把核对进度冲掉；进度落盘所以换浏览器、重开页面都还在。
 */
export async function setPanelReviewed(
  episodeId: string,
  panelId: string,
  reviewed: boolean,
): Promise<PanelReviewResponse> {
  return request<PanelReviewResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(panelId)}/review`,
    {
      method: 'PATCH',
      body: JSON.stringify({ reviewed }),
    },
  );
}

/**
 * 写入「这一格必须有旁白」的人工标注（Patch v4.79）。
 *
 * 纯字卡按 v3.2 契约不进画面池，模型不会给它写句子；在这里写一句，Stage 4
 * 定稿时会原样生成一条 beat，并让这一格作为画面出镜。传空串表示「要讲，
 * 但话由 AI 来写」。
 */
export async function setPanelNarration(
  episodeId: string,
  panelId: string,
  text: string,
): Promise<PanelNarrationResponse> {
  return request<PanelNarrationResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(panelId)}/narration`,
    {
      method: 'PUT',
      body: JSON.stringify({ text }),
    },
  );
}

/** 撤销本格旁白标注（该格回到「按 AI 判断」）。（Patch v4.79） */
export async function clearPanelNarration(
  episodeId: string,
  panelId: string,
): Promise<PanelNarrationResponse> {
  return request<PanelNarrationResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/${encodeURIComponent(panelId)}/narration`,
    { method: 'DELETE' },
  );
}

/** 撤销最近一次横向拆分，整目录回滚到拆分前（含原图与编号）。 */
export async function undoSplitPanels(
  episodeId: string,
): Promise<PanelUndoSplitResponse> {
  return request<PanelUndoSplitResponse>(
    `/episodes/${encodeURIComponent(episodeId)}/panels/undo-split`,
    { method: 'POST' },
  );
}

/* --------------------------------------------------------------------------
 * Patch v4.75：单话「人工素材」导入（锁定话次的人工来源覆盖层）
 * ------------------------------------------------------------------------ */

/**
 * 预检 / 导入某话素材（本地目录或本机 ZIP 路径）。
 *
 * ``dryRun`` 为真时只回报张数、格式、分辨率与失败项，不落任何文件；
 * 用户确认后再以 ``dryRun: false`` 调一次真正导入。
 */
export async function importEpisodeSource(
  seriesId: string,
  episodeNo: number,
  payload: { path: string; dryRun?: boolean; overwrite?: boolean },
): Promise<EpisodeSourceImportResult> {
  return request<EpisodeSourceImportResult>(
    `/series/${encodeURIComponent(seriesId)}/episodes/${episodeNo}/source`,
    {
      method: 'POST',
      body: JSON.stringify({
        path: payload.path,
        dry_run: payload.dryRun ?? true,
        overwrite: payload.overwrite ?? false,
      }),
    },
  );
}

/** 从浏览器选中的 ZIP 导入某话素材（base64 上传，后端只用一次即删临时文件）。 */
export async function uploadEpisodeSourceZip(
  seriesId: string,
  episodeNo: number,
  payload: { filename: string; contentBase64: string; dryRun?: boolean; overwrite?: boolean },
): Promise<EpisodeSourceImportResult> {
  return request<EpisodeSourceImportResult>(
    `/series/${encodeURIComponent(seriesId)}/episodes/${episodeNo}/source/upload`,
    {
      method: 'POST',
      body: JSON.stringify({
        filename: payload.filename,
        content_base64: payload.contentBase64,
        dry_run: payload.dryRun ?? true,
        overwrite: payload.overwrite ?? false,
      }),
    },
  );
}

/** 列出某部作品已导入素材的话次。 */
export async function fetchEpisodeSources(
  seriesId: string,
): Promise<{ series_id: string; sources: EpisodeSourceRecord[] }> {
  return request<{ series_id: string; sources: EpisodeSourceRecord[] }>(
    `/series/${encodeURIComponent(seriesId)}/sources`,
  );
}

/** 删除某话的人工素材（该话回到「完全按站点目录判断」的状态）。 */
export async function deleteEpisodeSource(
  seriesId: string,
  episodeNo: number,
): Promise<{ series_id: string; episode_no: number; removed: boolean }> {
  return request<{ series_id: string; episode_no: number; removed: boolean }>(
    `/series/${encodeURIComponent(seriesId)}/episodes/${episodeNo}/source`,
    { method: 'DELETE' },
  );
}
