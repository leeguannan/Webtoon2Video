import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCalibrationPolling } from './useCalibrationPolling';
import {
  Film,
  Loader2,
  Volume2,
  X,
} from 'lucide-react';
import type {
  AutoMotionResponse,
  AutoMotionSummary,
  AutoPacingResponse,
  AutoPacingSummary,
  BeatRegenerateTTSResponse,
  BgmLibraryResponse,
  CalibrationField,
  CalibrateProgress,
  CameraMotion,
  CharacterCheckResponse,
  CharacterCheckWarning,
  CharacterSyncAction,
  CharacterSyncUpdate,
  EpisodeItem,
  EpisodeRenderOptions,
  EpisodeStoryboard,
  MiniMaxEmotion,
  MiniMaxVoiceEffect,
  OrderViolation,
  OutroMode,
  PanelItem,
  PanelVisionUpdatePayload,
  PanelVisionUpdateResponse,
  PronunciationRule,
  RenderQuality,
  ReplaceVisionSpeakerResponse,
  RerunFromStageHandler,
  ScriptBeat,
  ScriptSaveOutcome,
  SeriesTtsConfigResponse,
  SfxLibraryItem,
  StageId,
  StoryboardScene,
  StudioConfig,
  VoiceOption,
} from '../../types/studio';
import { playPreviewTone, resolveSpokenText } from '../../utils/pronunciation';
import { auditionBeatTts, calibrateEpisode, compressSceneMontage, fetchCalibrateProgress, fetchSfxLibrary } from '../../api/studioApi';
import type {
  PanelEditResponse,
  PanelSplitResponse,
  PanelUndoSplitResponse,
} from '../../api/studioApi';
import { PanelZoomModal } from '../PanelZoomModal';
import type { RoleOption, SaveStatus } from '../PanelZoomModal';
import { groupVoices, useVoicePreview } from '../VoicePicker';
import {
  rerunRebuildsTimeline,
  DEFAULT_RENDER_OPTIONS,
  CharacterPrompt,
  buildCharacterSyncGroups,
  StudioTab,
  STAGE_SEQUENCE,
  DRAFT_EDITABLE_FIELDS,
  normDraftField,
  hasDraftChanges,
  findSentenceMark,
  orderBeatsByScene,
  readCollapsePref,
  writeCollapsePref,
  PIPELINE_COLLAPSE_KEY,
  BRANDING_COLLAPSE_KEY,
  ScriptFilterKey,
  BULK_ROLE_UNMARKED,
  isNarratorRole,
  narratorPerformancePatch,
  CALIBRATION_FIELD_OPTIONS,
  TTS_AFFECTING_FIELDS,
  genderForRoleOf,
  roleOptionsForBeat,
  roleSpeedForBeatOf,
  beatVoiceInfoOf,
  speakerRolePatchOf,
  EMPTY_SCENES,
} from './studioHelpers';


export interface EpisodeStudioViewProps {
  episode: EpisodeItem;
  /**
   * Patch v4.43：全局音效资源库的最新曲库（由 App 统一下发）。
   *
   * 用户在「音效资源库」页新增 / 改名 / 删除音效后，审核台里的
   * 音效建议栏与标签浮层要立刻用上新曲库，不必刷新页面。
   */
  sfxLibraryItems?: SfxLibraryItem[];
  seriesId: string;
  config: StudioConfig;
  rules: PronunciationRule[];
  /**
   * Patch v4.52：阶段重跑（可指定出片画质）。
   * quality='draft' 走审片草稿（540×960 · 15fps，不写 exports/），
   * quality='final' 或缺省走正式高清（1080×1920）。
   *
   * Patch v4.53：新增可选 toStage —— 只跑 [stageId, toStage] 这一段；
   * 不传 = 沿用既有 mode 逻辑（从 stageId 一路跑到流水线末端）。
   */
  onRerunFromStage: RerunFromStageHandler;
  /** 按步向后级联清理（Patch v4.1 Patch 21）：清空该步及下游旧产物与完成标记。 */
  onResetFromStage?: (
    episodeId: string,
    stageId: StageId,
    includeHumanStoryboard?: boolean
  ) => Promise<void> | void;
  onTogglePanelBlank: (episodeId: string, panelId: string) => void;
  /**
   * Patch v4.58：单格识图修正（画面摘要 / 对白说话人 / 清除存疑告警）。
   */
  onUpdatePanelVision?: (
    episodeId: string,
    panelId: string,
    payload: PanelVisionUpdatePayload
  ) => Promise<PanelVisionUpdateResponse | null>;
  /**
   * Patch v4.58：本幕 / 整话一键替换错认名字。
   */
  onReplaceVisionSpeaker?: (
    episodeId: string,
    fromName: string,
    toName: string,
    panelIds?: string[],
    replaceInSummary?: boolean
  ) => Promise<ReplaceVisionSpeakerResponse | null>;
  /**
   * Patch v4.70：Stage 2 审图期的单格改图。
   *
   * 四个回调都返回后端响应（`reset_downstream` 表示 Stage 3 及下游已被清掉）；
   * 缺省时前端只做本地提示，不阻断审图。
   */
  onCropPanelImage?: (
    episodeId: string,
    panelId: string,
    box: [number, number, number, number]
  ) => Promise<PanelEditResponse | null>;
  onRestorePanelImage?: (
    episodeId: string,
    panelId: string
  ) => Promise<PanelEditResponse | null>;
  onSplitPanelImage?: (
    episodeId: string,
    panelId: string,
    splitY: number
  ) => Promise<PanelSplitResponse | null>;
  onUndoSplitPanels?: (
    episodeId: string
  ) => Promise<PanelUndoSplitResponse | null>;
  /**
   * 保存解说稿。返回落盘结果（审核台据此决定是否清掉「未保存改动」标记）。
   * triggerFromStage5=true 表示保存后顺带从 Stage 5 重跑配音与出片。
   * autoUnifyCharacters=true 表示按规范名归一角色名（Patch v4.23；默认不归一）。
   * syncCharacterUpdates 是 Patch v4.25 的可选「角色档案同步」清单；
   * 不传（或空数组）表示只放行这一次保存，不改作品角色档案。
   */
  onUpdateBeats: (
    episodeId: string,
    beats: ScriptBeat[],
    triggerFromStage5: boolean,
    autoUnifyCharacters?: boolean,
    syncCharacterUpdates?: CharacterSyncUpdate[]
  ) => Promise<ScriptSaveOutcome> | ScriptSaveOutcome;
  /** 分镜大图弹窗里的字幕原文自动保存（不触发重跑配音）。缺省时退化为本地草稿保存。 */
  onAutoSaveBeats?: (
    episodeId: string,
    beats: ScriptBeat[]
  ) => Promise<ScriptSaveOutcome | void>;
  /**
   * Patch v4.23：保存前的角色名写法**只读**检查（后端不改写任何文本）。
   * 缺省时跳过预检，直接保存。
   */
  onCheckCharacters?: (
    episodeId: string,
    beats: ScriptBeat[]
  ) => Promise<CharacterCheckResponse | null>;
  /** Patch v4.6：一键叙事节奏留白（后端改写 pause_after_ms 并同步 audio_manifest）。 */
  onAutoPacing?: (episodeId: string) => Promise<AutoPacingResponse | null>;
  /** Patch v4.28：一键自动分配画面动效（后端改写 motion；不碰配音）。 */
  onAutoMotions?: (episodeId: string) => Promise<AutoMotionResponse | null>;
  /**
   * Patch v4.35：就地新增一条多音字词典规则。
   *
   * 审核台命令栏的「+ 多音字规则」弹层用它落库；
   * 父组件负责写盘并刷新 rules 列表（缺省时该入口隐藏）。
   */
  onAddRule?: (rule: Omit<PronunciationRule, 'id'>) => void;
  /** Patch v4.5：保存本话封页/结尾片包选项（写入 render_options.json，仅重跑 S7 生效）。 */
  onUpdateEpisodeRenderOptions?: (
    episodeId: string,
    options: EpisodeRenderOptions
  ) => Promise<void> | void;
  /**
   * Patch v4.52：导出成片（可指定画质）。
   * quality='draft' 下载审片草稿，'final' 下载正式成片，'auto' 由后端挑最新一版。
   */
  onExportEpisode: (
    episodeId: string,
    format: 'mp4' | 'ass' | 'script' | 'publish',
    quality?: RenderQuality | 'auto'
  ) => void;
  /** Patch v4.11：一键清理过程文件（只留成片），返回是否成功。 */
  onCleanupIntermediates?: (episodeId: string) => Promise<boolean>;
  /** Patch v4.12：单句重配 TTS，rerunFromS6=true 时顺带从 S6 提交出片任务。 */
  onRegenerateBeatTts?: (
    episodeId: string,
    beatId: string,
    beat: ScriptBeat,
    rerunFromS6: boolean
  ) => Promise<BeatRegenerateTTSResponse | null>;
  /** Patch v4.57：记忆确认入库 / 重新归纳后刷新系列与话次数据。 */
  onMemoryCommitted?: () => void;
  /** Patch v4.67：发布文案生成 / 保存后刷新系列与话次数据。 */
  onPublishCopyCommitted?: () => void;
  /** Patch v4.57：确认卡「下一话」快捷跳转。 */
  onNavigateEpisode?: (episodeId: string) => void;
}

/**
 * 从 EpisodeStudioView 原样迁出的状态、派生数据与全部事件处理器。
 *
 * 仅做剪切：所有 useState/useEffect/useCallback 的声明顺序、依赖数组与
 * 函数体保持原样，由容器组件通过返回值使用。
 */
export function useStudioController(props: EpisodeStudioViewProps) {
  const {
    episode,
    sfxLibraryItems,
    seriesId,
    config,
    rules,
    onRerunFromStage,
    onResetFromStage,
    onTogglePanelBlank,
    onUpdatePanelVision,
    onReplaceVisionSpeaker,
    onCropPanelImage,
    onRestorePanelImage,
    onSplitPanelImage,
    onUndoSplitPanels,
    onUpdateBeats,
    onAutoSaveBeats,
    onCheckCharacters,
    onAutoPacing,
    onAutoMotions,
    onAddRule,
    onUpdateEpisodeRenderOptions,
    onExportEpisode,
    onCleanupIntermediates,
    onRegenerateBeatTts,
    onMemoryCommitted,
    onPublishCopyCommitted,
    onNavigateEpisode,
  } = props;

  const [activeTab, setActiveTab] = useState<StudioTab>('script');
  // Patch v4.36：切幕预备模式下，用户先看到的是「镜头编排」而不是解说审核台
  // （此刻还没有解说稿）。有分镜但一句稿都没有时自动切过去——每个话次只
  // 自动切一次，之后用户手动选 tab 不会被抢回来。
  const storyboardDefaultAppliedRef = useRef<string>('');
  useEffect(() => {
    if (!episode.episode_id) return;
    if (storyboardDefaultAppliedRef.current === episode.episode_id) return;
    storyboardDefaultAppliedRef.current = episode.episode_id;
    if (episode.panels.length > 0 && episode.beats.length === 0) {
      setActiveTab('storyboard');
    }
  }, [episode.episode_id, episode.panels.length, episode.beats.length]);

  // ---- Patch v4.5：本话封页与结尾片包（render_options.json，仅重跑 S7 生效） ----
  const brandingOptions: EpisodeRenderOptions = episode.render_options ?? DEFAULT_RENDER_OPTIONS;
  const [coverOverrideDraft, setCoverOverrideDraft] = useState(
    brandingOptions.cover_text_override ?? ''
  );
  const [brandingSaving, setBrandingSaving] = useState(false);
  const [brandingSavedAt, setBrandingSavedAt] = useState<string | null>(null);
  const [brandingError, setBrandingError] = useState<string | null>(null);

  // ---- Patch v4.6：叙事节奏自动留白（后端规则改写停顿并同步 audio_manifest） ----
  const [autoPacingLoading, setAutoPacingLoading] = useState(false);
  const [autoPacingSummary, setAutoPacingSummary] = useState<AutoPacingSummary | null>(null);
  const [autoPacingError, setAutoPacingError] = useState<string | null>(null);

  // ---- Patch v4.28：全自动分配画面动效（后端按分镜几何 / 情绪改写 motion） ----
  const [autoMotionLoading, setAutoMotionLoading] = useState(false);
  const [autoMotionSummary, setAutoMotionSummary] = useState<AutoMotionSummary | null>(null);
  const [autoMotionError, setAutoMotionError] = useState<string | null>(null);

  // 外部数据刷新（如切换话次、保存回包）后同步本地草稿。
  useEffect(() => {
    setCoverOverrideDraft(episode.render_options?.cover_text_override ?? '');
  }, [episode.episode_id, episode.render_options?.cover_text_override]);

  const persistRenderOptions = useCallback(
    async (next: EpisodeRenderOptions) => {
      if (!onUpdateEpisodeRenderOptions) return;
      setBrandingSaving(true);
      setBrandingError(null);
      try {
        await onUpdateEpisodeRenderOptions(episode.episode_id, next);
        setBrandingSavedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }));
      } catch (err) {
        setBrandingError(err instanceof Error ? err.message : String(err));
      } finally {
        setBrandingSaving(false);
      }
    },
    [episode.episode_id, onUpdateEpisodeRenderOptions]
  );

  /**
   * Patch v4.6：一键自动节奏留白。表格有未保存改动时拒绝执行并内联提示，
   * 避免后端基于旧稿计算、再被本地草稿覆盖。成功后后端已同时回写
   * script.json 与 audio_manifest.json，本地草稿与落盘值对齐并清掉脏标记，
   * 用户只需从 S6 重跑时间轴与成片，无需重跑 S5 配音。
   */
  const handleRunAutoPacing = useCallback(async () => {
    if (!onAutoPacing || autoPacingLoading) return;
    if (tableDirtyRef.current) {
      setSaveHint('请先保存解说稿再执行自动节奏留白');
      return;
    }
    setAutoPacingLoading(true);
    setAutoPacingError(null);
    try {
      const result = await onAutoPacing(episode.episode_id);
      if (!result) {
        setAutoPacingError('自动节奏留白执行失败，请查看后端日志后重试');
        return;
      }
      draftBeatsRef.current = result.beats;
      setDraftBeats(result.beats);
      tableDirtyRef.current = false;
      setTableDirty(false);
      setSaveHint('');
      setAutoPacingSummary(result.summary);
      // Patch v4.8：停顿被后端改写过 → 必须重建时间轴，跳过 S6 会吃到旧停顿。
      if (result.summary.updated_count > 0) {
        setNeedsTimelineRebuild(true);
      }
    } catch (err) {
      setAutoPacingError(err instanceof Error ? err.message : String(err));
    } finally {
      setAutoPacingLoading(false);
    }
  }, [autoPacingLoading, episode.episode_id, onAutoPacing]);

  /* ------------------------------------------------------------------
   * Patch v4.28：一键自动分配画面动效
   * 后端按分镜几何（超长竖格 / 横向宽格）与情绪（冲击 / 紧张）改写
   * 每句的 motion；只改运镜，不动配音，因此用户只需重跑 S6~S7。
   * ---------------------------------------------------------------- */
  const handleRunAutoMotions = useCallback(async () => {
    if (!onAutoMotions || autoMotionLoading) return;
    if (tableDirtyRef.current) {
      setSaveHint('请先保存解说稿再执行自动分配动效');
      return;
    }
    setAutoMotionLoading(true);
    setAutoMotionError(null);
    try {
      const result = await onAutoMotions(episode.episode_id);
      if (!result) {
        setAutoMotionError('自动分配动效执行失败，请查看后端日志后重试');
        return;
      }
      draftBeatsRef.current = result.beats;
      setDraftBeats(result.beats);
      tableDirtyRef.current = false;
      setTableDirty(false);
      setSaveHint('');
      setAutoMotionSummary(result.summary);
      // Patch v4.28：运镜被后端改写过 → 必须重建时间轴与成片（S6~S7）。
      if (result.summary.updated_count > 0) {
        setNeedsTimelineRebuild(true);
      }
    } catch (err) {
      setAutoMotionError(err instanceof Error ? err.message : String(err));
    } finally {
      setAutoMotionLoading(false);
    }
  }, [autoMotionLoading, episode.episode_id, onAutoMotions]);

  // ---- Patch v4.7：按幕 BGM（storyboard 幕配乐 + 作品曲库） ----
  const [sceneStoryboard, setSceneStoryboard] = useState<EpisodeStoryboard | null>(null);
  const [bgmLibrary, setBgmLibrary] = useState<BgmLibraryResponse | null>(null);
  const [bgmDrawerOpen, setBgmDrawerOpen] = useState(false);
  const [suggestBgmLoading, setSuggestBgmLoading] = useState(false);
  const [sceneBgmSavingId, setSceneBgmSavingId] = useState<string | null>(null);
  const [bgmHint, setBgmHint] = useState('');
  const [bgmError, setBgmError] = useState('');

  // 只在解说审核 Tab 加载幕编排与曲库；storyboard 不存在（未做 S3b）时静默回退。
  useEffect(() => {
    if (activeTab !== 'script') return;
    let cancelled = false;
    const episodeBase = `/api/episodes/${encodeURIComponent(episode.episode_id)}`;
    void (async () => {
      const [storyboardRes, libraryRes] = await Promise.all([
        fetch(`${episodeBase}/storyboard`),
        fetch(`/api/series/${encodeURIComponent(seriesId)}/bgm-library`),
      ]);
      if (cancelled) return;
      if (storyboardRes.ok) {
        setSceneStoryboard((await storyboardRes.json()) as EpisodeStoryboard);
      } else {
        setSceneStoryboard(null);
      }
      if (libraryRes.ok) {
        setBgmLibrary((await libraryRes.json()) as BgmLibraryResponse);
      } else {
        setBgmLibrary(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTab, episode.episode_id, seriesId]);

  useEffect(() => {
    if (!bgmHint) return;
    const timer = window.setTimeout(() => setBgmHint(''), 3600);
    return () => window.clearTimeout(timer);
  }, [bgmHint]);

  /** 把解说句按 storyboard 启用幕的 panel_ids 归组；未命中进末尾兜底组（memo 本体在 draftBeats 声明后）。 */

  /** 保存单幕配乐（全量 PUT storyboard，后端按 scene_id 继承未提交字段）。 */
  const persistSceneBgm = useCallback(
    async (sceneId: string, patch: Partial<StoryboardScene>) => {
      if (!sceneStoryboard) return;
      const nextScenes = sceneStoryboard.scenes.map((scene) =>
        scene.scene_id === sceneId ? { ...scene, ...patch } : scene
      );
      setSceneBgmSavingId(sceneId);
      setBgmError('');
      try {
        const res = await fetch(
          `/api/episodes/${encodeURIComponent(episode.episode_id)}/storyboard`,
          {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ scenes: nextScenes }),
          }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(body.detail || `保存失败（HTTP ${res.status}）`);
        }
        setSceneStoryboard(body as EpisodeStoryboard);
        setBgmHint('已保存本幕配乐，点击上方 S7 从此步重跑即可出片');
      } catch (err) {
        setBgmError(err instanceof Error ? err.message : '本幕配乐保存失败');
      } finally {
        setSceneBgmSavingId(null);
      }
    },
    [sceneStoryboard, episode.episode_id]
  );

  /** 一键补全各幕 AI 配乐建议（只写 mood/suggestion，不动人工选择的曲目）。 */
  const handleSuggestBgm = useCallback(async () => {
    if (suggestBgmLoading) return;
    setSuggestBgmLoading(true);
    setBgmError('');
    try {
      const res = await fetch(
        `/api/episodes/${encodeURIComponent(episode.episode_id)}/storyboard/suggest-bgm`,
        { method: 'POST' }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail || `配乐建议生成失败（HTTP ${res.status}）`);
      }
      setSceneStoryboard(body as EpisodeStoryboard);
      const count = (body as EpisodeStoryboard).scenes.filter(
        (scene) => scene.enabled !== false
      ).length;
      setBgmHint(`已补全 ${count} 幕的 AI 配乐建议，可在各幕卡片选择具体曲目`);
    } catch (err) {
      setBgmError(err instanceof Error ? err.message : '配乐建议生成失败');
    } finally {
      setSuggestBgmLoading(false);
    }
  }, [suggestBgmLoading, episode.episode_id]);

  // 封面文字覆盖：输入防抖 500ms 自动保存；空白归一为 null（后端同样会兜底）。
  useEffect(() => {
    const normalized = coverOverrideDraft.trim() ? coverOverrideDraft.trim() : null;
    if ((episode.render_options?.cover_text_override ?? null) === normalized) return;
    const timer = setTimeout(() => {
      void persistRenderOptions({ ...brandingOptions, cover_text_override: normalized });
    }, 500);
    return () => clearTimeout(timer);
    // brandingOptions 每次渲染都是新对象，只依赖草稿与当前落盘值，避免重复触发。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [coverOverrideDraft, episode.render_options?.cover_text_override]);
  /** Patch v4.0 Patch 20：镜头编排 Tab 的幕数（由 StoryboardEditor 加载后回传）。 */
  const [storyboardSceneCount, setStoryboardSceneCount] = useState<number | null>(null);
  const [selectedPanelId, setSelectedPanelId] = useState<string>(
    episode.panels[0]?.panel_id ?? ''
  );
  const [showFocusOverlay, setShowFocusOverlay] = useState(true);
  // Patch v4.58：视觉抽检 Tab 的该格识图就地编辑。
  const [visionEditOpen, setVisionEditOpen] = useState(false);
  const [visionDraftSummary, setVisionDraftSummary] = useState('');
  const [visionDraftDialogues, setVisionDraftDialogues] = useState<
    { speaker_guess: string; text: string; emotion: PanelItem['dialogues'][number]['emotion'] }[]
  >([]);
  const [visionSaving, setVisionSaving] = useState(false);
  const [draftBeats, setDraftBeats] = useState<ScriptBeat[]>(episode.beats);
  /** Patch v4.44：某一幕正在做连招蒙太奇压缩。 */
  const [compressingSceneId, setCompressingSceneId] = useState<string | null>(null);

  /**
   * Patch v4.44：把这一幕里连续的动作解说压成多镜蒙太奇。
   *
   * 后端只动这一幕的 Beat（绝不跨幕），写回 script.json；这里把返回的
   * 该幕 Beat 换进本地草稿，标记为未保存，由用户决定何时保存并从 S5 重跑配音。
   */
  const handleCompressMontage = useCallback(
    async (sceneId: string) => {
      if (!sceneId) return;
      setCompressingSceneId(sceneId);
      try {
        const data = await compressSceneMontage(episode.episode_id, sceneId);
        const incoming = (data.beats ?? []) as unknown as ScriptBeat[];
        setDraftBeats((prev) => {
          const firstIndex = prev.findIndex((beat) => (beat.scene_id ?? '') === sceneId);
          const rest = prev.filter((beat) => (beat.scene_id ?? '') !== sceneId);
          if (firstIndex < 0) return [...rest, ...incoming];
          return [...prev.slice(0, firstIndex), ...incoming, ...rest];
        });
        const merged = data.report?.merged_count ?? 0;
        setSaveHint(
          merged > 0
            ? `已压缩 ${merged} 段连招（合并 ${data.report?.removed_beat_ids?.length ?? 0} 句），保存后从 Stage 5 重跑配音生效`
            : data.report?.reason || '这一幕没有可压缩的连续动作解说',
        );
      } catch (err) {
        setSaveHint(`连招蒙太奇压缩失败：${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setCompressingSceneId(null);
      }
    },
    [episode.episode_id]
  );


  /** Patch v4.13：本话的镜头组（幕），供「归属幕」下拉选择。 */
  const storyboardScenes = sceneStoryboard?.scenes ?? EMPTY_SCENES;
  /** Patch v4.7：解说句按 storyboard 启用幕归组，未命中分镜进末尾兜底组。 */
  const beatSceneGroups = useMemo(() => {
    const scenes = (sceneStoryboard?.scenes ?? []).filter(
      (scene) => scene.enabled !== false
    );
    if (scenes.length === 0) {
      return [{ key: '__all__', scene: null as StoryboardScene | null, beats: draftBeats }];
    }
    const groups = scenes.map((scene) => ({
      key: scene.scene_id,
      scene,
      beats: [] as ScriptBeat[],
    }));
    const orphan = {
      key: '__orphan__',
      scene: null as StoryboardScene | null,
      beats: [] as ScriptBeat[],
    };
    for (const beat of draftBeats) {
      // Patch v4.13：幕归属优先用剧本里显式记录的 scene_id（幕与分句画面已解耦，
      // 同一格漫画可以被多句复用）；没有 scene_id 时才回退按第一张分镜反查。
      const sceneId = (beat.scene_id ?? '').trim();
      const owner = sceneId
        ? scenes.find((scene) => scene.scene_id === sceneId)
        : scenes.find((scene) => scene.panel_ids.includes(beat.target_panel_ids[0]));
      if (owner) {
        groups.find((group) => group.key === owner.scene_id)?.beats.push(beat);
      } else {
        orphan.beats.push(beat);
      }
    }
    return orphan.beats.length > 0 ? [...groups, orphan] : groups;
  }, [sceneStoryboard, draftBeats]);
  /** 表格内是否有未落盘的改动（改字 / 改角色 / 增删句）。 */
  const [tableDirty, setTableDirty] = useState(false);
  /**
   * Patch v4.25：哪些幕在审核表里处于展开状态。
   *
   * 默认空集 = **全部幕默认折叠**（一话 200~300 分镜时全表渲染太重）；
   * 折叠态不挂载 `<table>` / `<tr>` DOM，只渲染一行幕头部。
   */
  const [expandedSceneKeys, setExpandedSceneKeys] = useState<Set<string>>(
    () => new Set<string>()
  );
  /** 保存中状态，避免重复点击。 */
  const [savingBeats, setSavingBeats] = useState(false);
  /** Patch v4.25：角色名预检进行中（预检期间禁用保存按钮，避免双击重复提交）。 */
  const [characterCheckBusy, setCharacterCheckBusy] = useState(false);
  /** 表格保存失败或校验失败时的提示文案。 */
  const [saveHint, setSaveHint] = useState('');
  /**
   * Patch v4.33：「全部按主画面」的处理结果提示。
   *
   * Stage 4 会给一句解说配多格分镜（Stage 6 按格数均分时长轮播），
   * 用户没有逐格确认过 —— 成片里就会播到用户没参与决策的画面。
   * 这个提示把「改了几句、保存后要重跑什么」一次说清。
   */
  const [multiPanelHint, setMultiPanelHint] = useState('');
  /* Patch v4.38：音效曲库（24 个标准键 + 盘面可用情况）。
     Patch v4.43：曲库改为全局统一管理（App 持有），这里只保留一份兜底自取，
     外部没给时自己拉一次；外部给了就以外部为准（资源库改完立刻同步）。 */
  const [ownSfxLibrary, setOwnSfxLibrary] = useState<SfxLibraryItem[]>([]);
  useEffect(() => {
    if (sfxLibraryItems && sfxLibraryItems.length > 0) return;
    let cancelled = false;
    fetchSfxLibrary()
      .then((data) => {
        if (!cancelled) setOwnSfxLibrary(data.items ?? []);
      })
      .catch(() => {
        /* 音效曲库拉不到不阻塞审核台：建议栏退化成空 */
      });
    return () => {
      cancelled = true;
    };
  }, [sfxLibraryItems]);
  const sfxLibrary =
    sfxLibraryItems && sfxLibraryItems.length > 0 ? sfxLibraryItems : ownSfxLibrary;
  // ---- Patch v4.35：审核台命令栏的本地派生状态 ----
  /** 即时搜索框的关键词（beat_id / 字幕 / 角色 / 目标分镜）。 */
  const [scriptQuery, setScriptQuery] = useState('');
  /** 审核台的轻量筛选档位。 */
  const [scriptFilter, setScriptFilter] = useState<ScriptFilterKey>('all');
  /** 「批量处理」下拉菜单是否展开。 */
  const [batchMenuOpen, setBatchMenuOpen] = useState(false);
  /** 「+ 多音字规则」快捷弹层是否展开。 */
  const [rulePopoverOpen, setRulePopoverOpen] = useState(false);
  /** 多音字规则弹层里的待新增词条草稿。 */
  const [ruleDraft, setRuleDraft] = useState({ source: '', replacement: '' });
  /** 已被用户手动关掉的结果条 key（同一 key 不再重复弹出）。 */
  const [dismissedNotices, setDismissedNotices] = useState<string[]>([]);
  /** Patch v4.23：角色名写法告警的确认弹窗（null = 不显示）。 */
  const [charPrompt, setCharPrompt] = useState<CharacterPrompt | null>(null);
  /**
   * Patch v4.25：角色档案同步选项。
   *
   * key = (found_name, suggested_canonical) 聚合键；value = 用户勾选的同步动作。
   * 缺省（没有 key）表示「仅本次放行，不改档案」——这是默认行为。
   */
  const [charSyncChoices, setCharSyncChoices] = useState<
    Record<string, CharacterSyncAction>
  >({});
  const [playingBeatId, setPlayingBeatId] = useState<string | null>(null);
  /**
   * Patch v4.49：本轮 AI 校正改动过的句子 id 集合。
   *
   * 页面刷新后这个集合会丢，所以判定时同时看 `emotion_source === 'llm'`——
   * 后者是**持久化**的判据（写进了 script.json），重开页面照样能筛出来。
   */
  const [aiCalibratedBeatIds, setAiCalibratedBeatIds] = useState<Set<string>>(
    () => new Set()
  );
  /**
   * Patch v4.49：正在合成试听音频的句子（后端现合成要等几秒，按钮显示忙碌态）。
   */
  const [auditionBusyBeatId, setAuditionBusyBeatId] = useState<string | null>(null);
  /**
   * Patch v4.49：即时试听返回的 blob URL（用完必须 revoke，否则反复试听会漏内存）。
   */
  const previewBlobUrlRef = useRef<string | null>(null);
  /** 作品级配音设置（角色清单 + 各角色音色），用于「本句配音」的角色下拉。 */
  const [seriesTts, setSeriesTts] = useState<SeriesTtsConfigResponse | null>(null);
  /** Patch v4.2：全部可选音色（百炼 + MiniMax），供弹窗逐句指定音色。 */
  const [voiceOptions, setVoiceOptions] = useState<VoiceOption[]>([]);
  /** Patch v4.1 Patch 21：待确认的「清理重置」目标阶段（内联确认横幅）。 */
  const [resetTarget, setResetTarget] = useState<StageId | null>(null);
  const [resetIncludeHuman, setResetIncludeHuman] = useState(false);
  const [resetBusy, setResetBusy] = useState(false);
  /** Patch v4.11：一键清理过程文件的内联二次确认条与忙碌态。 */
  const [cleanupConfirm, setCleanupConfirm] = useState(false);
  const [cleanupBusy, setCleanupBusy] = useState(false);

  // ---- Patch v4.35：顶部「流水线」与「封页」两块可折叠，首屏空间还给分镜与审核表 ----
  /**
   * 折叠态（localStorage 记忆，跨话次保留偏好）。
   *
   * 但**有 running / failed 阶段时必须自动展开**——那正是用户此刻要看的东西，
   * 折叠起来等于把故障藏起来。
   */
  const [pipelineCollapsed, setPipelineCollapsed] = useState(() =>
    readCollapsePref(PIPELINE_COLLAPSE_KEY)
  );
  const [brandingCollapsed, setBrandingCollapsed] = useState(() =>
    readCollapsePref(BRANDING_COLLAPSE_KEY)
  );

  // ---- Patch v4.12：单句重配 TTS + 真实试听 ----
  /** 重配确认条当前指向的 beat_id；非空时显示内联确认条（禁用 window.confirm）。 */
  const [regenerateTarget, setRegenerateTarget] = useState<string | null>(null);
  const [regenerateBusy, setRegenerateBusy] = useState(false);
  /** 音频 URL 的防缓存版本号：每次重配成功后自增，强制 <audio> 拉新文件。 */
  const [audioRevision, setAudioRevision] = useState(0);
  /** 全局只保留一个正在播放的 audio 元素，便于停止 / 切换。 */
  const audioElRef = useRef<HTMLAudioElement | null>(null);

  // ---- Patch v4.14：MiniMax 语气词 / 句中停顿标签 ----
  /** 标签浮层当前作用的 beat_id（非空即展开浮层）。 */
  const [tagPickerBeatId, setTagPickerBeatId] = useState<string | null>(null);
  /** 每条分镜的送音文本 textarea 引用（插入后要还焦、光标停在标签后）。 */
  const ttsTextareaRefs = useRef<Record<string, HTMLTextAreaElement | null>>({});
  /** 每条分镜最近一次的选区 {start, end}。 */
  const ttsSelections = useRef<Record<string, { start: number; end: number }>>({});

  // ---- Patch v4.8：重跑前草稿防残留保护 ----
  /** 句间停顿被改动过：必须先重建时间轴（S6）再出片，跳过 S6 会吃到旧停顿。 */
  const [needsTimelineRebuild, setNeedsTimelineRebuild] = useState(false);
  /** 正在发起的重跑阶段（非空时禁用步骤条按钮，避免重复提交）。 */
  const [rerunningStage, setRerunningStage] = useState<StageId | null>(null);
  /**
   * 待用户裁决的重跑（草稿改了送音内容，但用户想从 S6/S7 直接跑）。
   * Patch v4.52：连同出片画质一起记——草稿出片被横幅打断时也不会把画质丢掉。
   */
  const [pendingRerunChoice, setPendingRerunChoice] = useState<{
    stageId: StageId;
    quality?: RenderQuality;
    /**
     * Patch v4.53：这次重跑的**终点阶段**（后端 to_stage）。
     * 缺省 = 沿用既有 mode 逻辑（从 stageId 跑到流水线末端）。
     * 用户选「改为从 Stage 5 重跑配音」时起点换成 s5_tts，终点保持不变。
     */
    toStage?: StageId;
  } | null>(null);
  /**
   * Patch v4.53：正在「出片」的运行类型（S7 卡片的两个按钮）。
   * 'final' = 生成正片 (1080p)；'draft' = 生成草稿 (540p)。
   * null = 当前没有出片运行（纯 S5 / S6 重跑时按钮不显示「正在出…」）。
   */
  const [outRerunKind, setOutRerunKind] = useState<'final' | 'draft' | null>(null);
  /** 重跑相关的内联说明（例如停顿已更新、自动升级到 S6）。 */
  const [rerunNotice, setRerunNotice] = useState('');

  // 分镜大图弹窗 + 字幕原文保存（切换分镜 / 关闭弹窗时落盘，编辑过程中不写库）
  const [zoomBeatId, setZoomBeatId] = useState<string | null>(null);
  /** 当前弹窗打开的那一条解说（弹窗里的角色候选与配音预览都基于它）。 */
  const zoomBeat = useMemo(
    () => draftBeats.find((b) => b.beat_id === zoomBeatId),
    [draftBeats, zoomBeatId]
  );
  const [saveStatus, setSaveStatus] = useState<SaveStatus>('idle');
  const [saveMessage, setSaveMessage] = useState('');
  const draftBeatsRef = useRef<ScriptBeat[]>(episode.beats);
  /** 待保存的草稿：{ episode_id, beats }；只在弹窗里改字时写入，落盘后清空 */
  const pendingRef = useRef<{ episodeId: string; beats: ScriptBeat[] } | null>(null);
  /** 表格未保存标记的 ref 副本：后台回填 effect 里读它，避免把 dirty 塞进依赖导致回填反复触发。 */
  const tableDirtyRef = useRef(false);
  /**
   * 未保存草稿所属的话次。
   *
   * 双保险：即便组件没有因 key 变化而重挂载，切到另一话时也能识别出
   * 「这份 dirty 属于上一话」，拒绝把上一话的草稿套到新话数据上。
   */
  const tableDirtyEpisodeRef = useRef<string>('');

  // Video simulator state (9:16 standard)
  const [isPlayingVideo, setIsPlayingVideo] = useState(false);
  const [videoTimeMs, setVideoTimeMs] = useState(0);
  const isVideoReady = episode.stages.find((s) => s.id === 's7_renderer')?.status === 'done';
  const epFolderName = `ep_${String(episode.episode_no).padStart(3, '0')}`;
  const localOutputPath = `workspace/${seriesId}/episodes/${epFolderName}/07_out/${episode.episode_id}.mp4`;

  // ---- Patch v4.52：出片画质状态（正式高清 / 审片草稿）与真片审核台 ----
  /** 后端给的出片状态；没有这一字段说明是旧数据，按 Stage 7 完成标记兜底。 */
  const renderStatus = episode.render_status;
  /** 正式高清是否就绪（可交付）。 */
  const hasFinalVideo = renderStatus ? renderStatus.final_ready : isVideoReady;
  /** 审片草稿是否就绪（只落在 07_out/_draft/，不是交付物）。 */
  const hasDraftVideo = renderStatus?.draft_ready ?? false;
  /** 最新一版的画质；'' = 还没出片。 */
  const latestRenderQuality: RenderQuality | '' = renderStatus
    ? renderStatus.latest_quality
    : hasFinalVideo
      ? 'final'
      : '';
  /** 真实成片试看要播哪一版。 */
  const playableQuality: RenderQuality | 'auto' = latestRenderQuality || 'auto';
  /** 草稿态：只有审片草稿、正式版还没出。 */
  const isDraftStage = !hasFinalVideo || latestRenderQuality === 'draft';

  /**
   * Patch v4.52：preview Tab 的两种视图。
   * 'real' = 真实成片试看（播后端出好的 mp4）；'sim' = 分镜实时模拟（既有模拟器）。
   */
  const [previewMode, setPreviewMode] = useState<'real' | 'sim'>('sim');
  /** 用户手动切过视图后就不再自动切换（出片完成后不把用户从模拟视图抢走）。 */
  const previewModeTouchedRef = useRef(false);
  /**
   * Patch v4.52：真实成片试看的缓存绕过时间戳。
   * 只在成片版本变化时刷新，避免每次重渲染都把 <video> 重新加载一遍。
   */
  const [videoCacheKey, setVideoCacheKey] = useState(() => Date.now());

  useEffect(() => {
    setVideoCacheKey(Date.now());
  }, [
    episode.render_status?.latest_quality,
    episode.render_status?.final_ready,
    episode.render_status?.draft_ready,
  ]);

  // 有可播放的成片时默认进「真实成片试看」；用户手动切过就不抢。
  useEffect(() => {
    if (previewModeTouchedRef.current) return;
    setPreviewMode(hasFinalVideo || hasDraftVideo ? 'real' : 'sim');
  }, [hasFinalVideo, hasDraftVideo]);

  useEffect(() => {
    // 后台会定时刷新剧集数据并回填 episode.beats；只要本话还有未保存的改动
    // （表格内编辑或弹窗改字），就保留本地草稿，别让用户正在改的内容被服务端数据冲掉。
    const pending = pendingRef.current;
    const dirty = tableDirtyRef.current;
    // dirty 只在「属于当前话」时才保护草稿；切话次后旧 dirty 必须作废。
    const dirtyBelongsHere = dirty && tableDirtyEpisodeRef.current === episode.episode_id;
    if ((!pending || pending.episodeId !== episode.episode_id) && !dirtyBelongsHere) {
      setDraftBeats(episode.beats);
      draftBeatsRef.current = episode.beats;
    }
    if (dirty && !dirtyBelongsHere) {
      // 话次切换：清掉上一话遗留的未保存标记与确认横幅，避免草稿串话。
      tableDirtyRef.current = false;
      setTableDirty(false);
      setSaveHint('');
      setResetTarget(null);
      tableDirtyEpisodeRef.current = '';
    }
    setSelectedPanelId(episode.panels[0]?.panel_id ?? '');
    setVideoTimeMs(0);
    setIsPlayingVideo(false);
  }, [episode.episode_id, episode.beats, episode.panels]);

  /**
   * Patch v4.42.1：话次切换 → 清掉音效资源管理器的目标句与光标。
   *
   * `ttsSelections` 记的是「解说台里用户最后碰过的那一句与光标」，
   * 语义上**只对当前话次成立**。不清理的话，换话后会把上一话的选区带过来，
   * 插入音效标签时落点全错。
   */
  useEffect(() => {
    ttsSelections.current = {};
  }, [episode.episode_id]);

  /**
   * Patch v4.49：话次切换 → 清掉「本轮 AI 校正改动过的句子」集合。
   *
   * 这个集合只对当前话次成立（下一话重新校正会整体覆盖）。
   * 落盘判据 `emotion_source === 'llm'` 不受影响，跨话次依然有效。
   */
  useEffect(() => {
    setAiCalibratedBeatIds(new Set());
  }, [episode.episode_id]);

  /**
   * Patch v4.39：镜头编排到位后，把草稿按「幕归属」排一次。
   *
   * 成片严格按剧本数组顺序播放。Stage 4 是逐幕写作的（4B 一章一章生成），
   * 合并进全话数组时可能把 A 幕的句子落在 B 幕的句子中间 —— 那句话的
   * 画面本身没错（就是 A 幕那格分镜），可它挂在数组里更靠后的位置，
   * 成片看上去就成了「画面和配音跑到了不该在的位置」。
   *
   * 审核台按幕分组展示，所以「草稿顺序 = 展示顺序 = 成片顺序」必须成立。
   * 用户有未保存改动时不动草稿（不打断正在编辑的内容）。
   */
  useEffect(() => {
    if (!sceneStoryboard || sceneStoryboard.episode_id !== episode.episode_id) return;
    if (
      tableDirtyRef.current &&
      tableDirtyEpisodeRef.current === episode.episode_id
    ) {
      return;
    }
    const current = draftBeatsRef.current;
    const ordered = orderBeatsByScene(current, sceneStoryboard.scenes);
    if (
      ordered.length === current.length &&
      ordered.every((beat, index) => beat.beat_id === current[index]?.beat_id)
    ) {
      return;
    }
    draftBeatsRef.current = ordered;
    setDraftBeats(ordered);
  }, [sceneStoryboard, episode.episode_id, episode.beats]);

  /**
   * Patch v4.29：重跑 Stage 4 后本话的 beats 会整体换一批（编排重组后
   * 解说跟着重排）。若幕编排还是重组前的那份，按幕分组渲染就会把新剧本
   * 挂到旧幕上——审核页看到的就是「分镜头乱序、内容与画面对不上」。
   * 这里在 beats 变化时同步补拉一次最新的 storyboard，保证分组依据与
   * 新剧本一致（与上面按 Tab 加载的 effect 互相独立，互为兜底）。
   */
  useEffect(() => {
    if (activeTab !== 'script') return;
    if (!episode.beats || episode.beats.length === 0) return;
    let cancelled = false;
    const episodeBase = `/api/episodes/${encodeURIComponent(episode.episode_id)}`;
    void (async () => {
      const res = await fetch(`${episodeBase}/storyboard`);
      if (cancelled) return;
      if (res.ok) {
        setSceneStoryboard((await res.json()) as EpisodeStoryboard);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTab, episode.episode_id, episode.beats]);

  // Patch v4.8：换话次时清掉「停顿已改 / 待裁决重跑」的跨话残留状态。
  useEffect(() => {
    setNeedsTimelineRebuild(false);
    setPendingRerunChoice(null);
    setRerunNotice('');
    // Patch v4.25：换话次时幕的折叠状态重置为「全部折叠」。
    setExpandedSceneKeys(new Set<string>());
  }, [episode.episode_id]);

  // Patch v3.4：拉作品级配音设置——审核台要显示「本句配音用哪个角色 / 哪个音色」，
  // 并允许就地改角色（改完保存并重跑 Stage 5 生效）。
  /** Patch v4.25：同步完角色档案后要重新拉一次，让「本句配音」下拉立刻反映新档案。 */
  const reloadSeriesTts = useCallback(async () => {
    try {
      const res = await fetch(`/api/series/${encodeURIComponent(seriesId)}/tts-config`);
      if (!res.ok) return;
      const data = (await res.json()) as SeriesTtsConfigResponse;
      setSeriesTts(data);
    } catch {
      // 拉不到就退回「只显示后端已解析结果」的降级模式，不影响审核台其他功能。
    }
  }, [seriesId]);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const res = await fetch(`/api/series/${encodeURIComponent(seriesId)}/tts-config`);
        if (!res.ok) return;
        const data = (await res.json()) as SeriesTtsConfigResponse;
        if (!cancelled) setSeriesTts(data);
      } catch {
        // 拉不到就退回「只显示后端已解析结果」的降级模式，不影响审核台其他功能。
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [seriesId]);

  /** Patch v4.2：拉全部可选音色（百炼 + MiniMax），弹窗里可逐句指定音色。 */
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const res = await fetch('/api/tts/voices');
        if (!res.ok) return;
        const data = (await res.json()) as {
          voices?: VoiceOption[];
          minimax_voices?: VoiceOption[];
        };
        if (cancelled) return;
        // Patch v4.15：音色选择仅保留 MiniMax（剔除百炼 / 阿里音色）。
        setVoiceOptions([...(data.minimax_voices ?? [])]);
      } catch {
        // 拉不到就退回「只显示后端已解析结果」的降级模式。
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  /** 可选角色名（作品角色表 + 已单独配置音色的角色）。 */
  const roleNames = useMemo(() => {
    const names = new Set<string>();
    seriesTts?.characters?.forEach((c) => names.add(c.name));
    Object.keys(seriesTts?.character_voices ?? {}).forEach((n) => names.add(n));
    return Array.from(names);
  }, [seriesTts]);

  /**
   * Patch v4.27：MiniMax 音色分组（供应商 · 分类）。
   *
   * 一话 200~300 句时每行都渲染一份音色下拉，分组必须**只算一次**：
   * 顶层算好后把引用稳定的数组传给每个 memo 行，行内不再重复 groupVoices。
   */
  const voiceGroups = useMemo(() => groupVoices(voiceOptions), [voiceOptions]);

  /**
   * Patch v4.27：音色 ID → 音色条目。
   *
   * 后端给的是 voice_id（个别条目只有 id），两个键都索引一份，查表 O(1)。
   */
  const voiceOptionMap = useMemo(() => {
    const map = new Map<string, VoiceOption>();
    voiceOptions.forEach((option) => {
      if (option.voice_id) map.set(option.voice_id, option);
      if (option.id) map.set(option.id, option);
    });
    return map;
  }, [voiceOptions]);

  /**
   * Patch v4.27：全表共享的音色试听器。
   *
   * 只在顶层挂一个（一个 <audio> 实例），行内按钮都调它，避免 300 行各挂一个。
   * 换话次或组件卸载时停掉正在播放的样例。
   */
  const { preview: previewVoiceSample, stop: stopVoiceSample } = useVoicePreview();
  useEffect(() => {
    stopVoiceSample();
  }, [episode.episode_id, stopVoiceSample]);
  useEffect(() => () => stopVoiceSample(), [stopVoiceSample]);

  /** Patch v4.27：试听某一句的音色样例（静态样例，不消耗 API 额度）。 */
  const handlePreviewBeatVoice = useCallback(
    (beatId: string, voiceId: string, speed: number) => {
      previewVoiceSample(`beat:${beatId}`, { voice: voiceId, speed }, voiceOptions);
    },
    [previewVoiceSample, voiceOptions]
  );

  /**
   * 角色 → 性别。
   *
   * 改角色时必须同步 speaker_gender：Stage 4 留下的性别属于**原来那个角色**
   * （男角色改成女角色后仍是 male），不跟着改就会用错音色的兜底槽位。
   */
  const genderForRole = (role: string): 'male' | 'female' | 'unknown' =>
    genderForRoleOf(role, seriesTts);

  /**
   * 改说话人角色时要同步落的字段（表格行内 select 与分镜弹窗共用同一套规则）：
   * a) speaker_gender 始终跟着角色走，选回「不指定」（空串）时重置为 unknown；
   * b) 清掉历史逐句音色 voice_override，恢复按角色解析，避免界面角色与实际音色不一致；
   * c) Patch v4.4：一并清空单句语速微调 speed_override，让新角色自带的默认语速自动生效。
   */
  const speakerRolePatch = (
    beat: ScriptBeat,
    nextRole: string
  ): Partial<ScriptBeat> => speakerRolePatchOf(beat, nextRole, seriesTts);

  /**
   * 说话人候选（审核台表格与分镜弹窗共用同一份）。
   *
   * 只让用户选**角色**，音色由角色自动带出（讲解者 / 通用男声 / 通用女声 / 角色专属），
   * 避免在一堆音色 ID 里挑花眼。当前角色可能是旧槽位代号（如 male_antagonist），
   * 不在候选里时补一条，免得下拉显示空白、用户看不出这一句到底是谁在念。
   */
  const roleOptionsFor = (beat: ScriptBeat): RoleOption[] =>
    roleOptionsForBeat(beat, seriesTts, roleNames);

  /**
   * Patch v4.4：按当前 ``speaker_role`` 从作品级 TTS 配置算出角色默认语速。
   *
   * 讲解者 / 角色专属 / 通用男女声各取对应槽位的 ``speed``；本地配置找不到时，
   * 依次回落后端下发的 ``role_speed``、当前生效 ``speed``，最后兜底 1.15。
   */
  const roleSpeedForBeat = (beat: ScriptBeat): number =>
    roleSpeedForBeatOf(beat, seriesTts);

  /**
   * 一条 beat 的「本句配音」说明。
   *
   * 后端已给出权威结果（``resolved_voice``，与 Stage 5 同一套解析）；这里再按当前
   * 下拉选择做一次**本地预览**，改角色后能立刻看到会换成谁，保存重跑后以服务端为准。
   *
   * Patch v4.4：返回值同时携带语速三件套——``roleSpeed``（角色默认语速）、
   * ``speed``（当前生效语速，微调后等于 ``speed_override``）、``speedOverridden``。
   */
  const beatVoiceInfo = (beat: ScriptBeat) =>
    beatVoiceInfoOf(beat, seriesTts, roleNames, voiceOptionMap);

  /**
   * Patch v4.25：分镜 ID → 分镜 的查找表。
   *
   * 原来审核表每一行都在 `episode.panels.find(...)` 里线性扫一遍（O(N×M)），
   * 一话 200~300 分镜时整表要扫 6 万次；改成 Map 之后每行只查一次哈希。
   */
  const panelMap = useMemo(() => {
    const map = new Map<string, PanelItem>();
    episode.panels.forEach((panel) => map.set(panel.panel_id, panel));
    return map;
  }, [episode.panels]);

  /** Patch v4.25：分镜下拉的选项数组预计算（引用稳定，编辑单句不会重建整表）。 */
  const panelOptions = useMemo(
    () =>
      episode.panels.map((panel) => ({
        value: panel.panel_id,
        label: panel.panel_id,
      })),
    [episode.panels]
  );

  /**
   * Patch v4.32：镜头编排（启用幕）覆盖的分镜集合 —— 「用户在分镜里选过的画面」
   * 的唯一权威口径。
   *
   * 审核台的分镜下拉只列这批分镜，避免用户在这里挑到编排范围外的画面
   * （那批画面从没进过镜头编排，成片里出现就是「我没选过的画面」）。
   * 编排为空（还没编排 / 没有启用幕）时返回空集合 = 不限制，与后端口径一致。
   */
  const scopePanelIds = useMemo(() => {
    const ids = new Set<string>();
    storyboardScenes.forEach((scene) => {
      if (scene.enabled === false) return;
      scene.panel_ids.forEach((pid) => ids.add(pid));
    });
    return ids;
  }, [storyboardScenes]);

  /** Patch v4.25：归属幕下拉的选项数组预计算（引用稳定）。 */
  const sceneOptions = useMemo(
    () =>
      storyboardScenes.map((scene) => ({
        value: scene.scene_id,
        label: `${scene.scene_index}. ${scene.title || scene.scene_id}`,
      })),
    [storyboardScenes]
  );

  /**
   * Patch v4.25：某条 beat 属于哪一幕（与 ``beatSceneGroups`` 同一口径）。
   *
   * 优先用 beat.scene_id；没写就按它指向的分镜反查幕；都没有则落到「未归幕」兜底组。
   */
  const sceneKeyOfBeat = useCallback(
    (beat: ScriptBeat, scenes: StoryboardScene[]): string => {
      if (scenes.length === 0) return '__all__';
      const explicit = (beat.scene_id ?? '').trim();
      if (explicit && scenes.some((scene) => scene.scene_id === explicit)) {
        return explicit;
      }
      const panelId = beat.target_panel_ids[0];
      const matched = scenes.find((scene) => scene.panel_ids.includes(panelId));
      return matched ? matched.scene_id : '__orphan__';
    },
    []
  );

  /**
   * Patch v4.25：哪些幕里还有没落盘的草稿改动。
   *
   * 折叠态的幕头部要显示一个「未保存」小圆点，提示用户这一幕改了还没存。
   * 判定口径与 ``hasDraftChanges`` 一致：只比对用户可编辑字段，
   * 后端派生的 audio_duration_ms / resolved_voice 不算改动。
   */
  const dirtySceneKeys = useMemo(() => {
    const savedMap = new Map(episode.beats.map((beat) => [beat.beat_id, beat]));
    const draftIds = new Set(draftBeats.map((beat) => beat.beat_id));
    const scenes = storyboardScenes.filter((scene) => scene.enabled !== false);
    const keys = new Set<string>();
    draftBeats.forEach((beat) => {
      const other = savedMap.get(beat.beat_id);
      const changed =
        !other ||
        DRAFT_EDITABLE_FIELDS.some(
          (field) => normDraftField(beat[field]) !== normDraftField(other[field])
        );
      if (changed) keys.add(sceneKeyOfBeat(beat, scenes));
    });
    // 被删掉的句子要在它原来那一幕上留下脏标记。
    episode.beats.forEach((beat) => {
      if (!draftIds.has(beat.beat_id)) keys.add(sceneKeyOfBeat(beat, scenes));
    });
    return keys;
  }, [draftBeats, episode.beats, storyboardScenes, sceneKeyOfBeat]);

  /**
   * Patch v4.35：流水线里有没有「正在跑」或「失败」的阶段。
   *
   * 有的话强制展开折叠块——用户点开这一页就是想看谁卡住了。
   */
  const pipelineNeedsAttention = useMemo(
    () =>
      episode.stages.some(
        (st) => st.status === 'running' || st.status === 'failed'
      ),
    [episode.stages]
  );

  useEffect(() => {
    if (pipelineNeedsAttention) setPipelineCollapsed(false);
  }, [pipelineNeedsAttention]);

  /**
   * Patch v4.35：这些情况下流水线块**不允许折叠**。
   *
   * 有阶段在跑 / 跑挂了、或者用户正处在「清理重置 / 清理过程文件」的确认流程里，
   * 这时把整块折起来等于把问题或半完成的操作藏起来。
   */
  const pipelineForceOpen =
    pipelineNeedsAttention || resetTarget !== null || cleanupConfirm;

  /**
   * Patch v4.35：封页块在「正在保存 / 保存出错」时不折叠——
   * 用户要立刻看到保存结果，折叠起来会把反馈吞掉。
   */
  const brandingForceOpen = brandingSaving || !!brandingError;

  /** Patch v4.35：折叠 / 展开流水线块（偏好落 localStorage）。 */
  const togglePipelineCollapsed = useCallback(() => {
    setPipelineCollapsed((prev) => {
      const next = !prev;
      writeCollapsePref(PIPELINE_COLLAPSE_KEY, next);
      return next;
    });
  }, []);

  /** Patch v4.35：折叠 / 展开封页块（偏好落 localStorage）。 */
  const toggleBrandingCollapsed = useCallback(() => {
    setBrandingCollapsed((prev) => {
      const next = !prev;
      writeCollapsePref(BRANDING_COLLAPSE_KEY, next);
      return next;
    });
  }, []);

  /**
   * Patch v4.35：流水线摘要条用的阶段概览（已完成 / 总数 + 各阶段状态短记）。
   */
  const pipelineSummary = useMemo(() => {
    const total = episode.stages.length;
    const done = episode.stages.filter((st) => st.status === 'done').length;
    const running = episode.stages.filter((st) => st.status === 'running').length;
    const failed = episode.stages.filter((st) => st.status === 'failed').length;
    return { total, done, running, failed };
  }, [episode.stages]);

  /**
   * Patch v4.49：这一句是否算「被 AI 校正过」。
   *
   * 两个判据取并集：
   * - 本轮校正返回的 `report.updated_beats`（精确到句子，含只改了停顿/运镜/音效的情况）；
   * - `emotion_source === 'llm'`（写进了 script.json，重开页面也还在）。
   */
  const isBeatAiCalibrated = useCallback(
    (beat: ScriptBeat) =>
      aiCalibratedBeatIds.has(beat.beat_id) || beat.emotion_source === 'llm',
    [aiCalibratedBeatIds]
  );

  /**
   * Patch v4.50：某条分句是否命中指定筛选档位（与搜索词分开判定）。
   *
   * 抽成共用纯函数：命令栏的「命中计数」、表格渲染的可见集合、
   * 切换档位时的「自动展开命中幕」三处必须用同一套口径，
   * 否则会出现「计数说 3 句、表格却一条都不显示」的静默不一致。
   */
  const isBeatMatchingFilter = useCallback(
    (beat: ScriptBeat, key: ScriptFilterKey): boolean => {
      if (key === 'all') return true;
      const charLen = beat.narration_text.trim().length;
      const isLengthWarn = charLen < 8 || charLen > 30;
      const isMultiPanel = (beat.target_panel_ids?.length ?? 0) > 1;
      const { matchedRules } = resolveSpokenText(beat, rules);
      const isCustomTts = !!beat.tts_text?.trim() || matchedRules.length > 0;
      const isVoiceTuned =
        !!beat.voice_override?.trim() ||
        (beat.speed_override !== null && beat.speed_override !== undefined);
      const isAiCalibrated = isBeatAiCalibrated(beat);
      return (
        (key === 'length' && isLengthWarn) ||
        (key === 'multi_panel' && isMultiPanel) ||
        (key === 'custom_tts' && isCustomTts) ||
        (key === 'voice_tuned' && isVoiceTuned) ||
        (key === 'ai_calibrated' && isAiCalibrated)
      );
    },
    [rules, isBeatAiCalibrated]
  );

  /**
   * Patch v4.50：搜索词命中口径（beat_id / 字幕原文 / 角色 / 目标分镜 id）。
   */
  const isBeatMatchingQuery = useCallback((beat: ScriptBeat, query: string): boolean => {
    if (!query) return true;
    const haystack = [
      beat.beat_id,
      beat.narration_text,
      beat.speaker_role ?? '',
      (beat.target_panel_ids ?? []).join(' '),
    ]
      .join(' ')
      .toLowerCase();
    return haystack.includes(query);
  }, []);

  /**
   * Patch v4.35：审核台的搜索 + 筛选命中集合（各档位计数）。
   *
   * 搜索口径：beat_id / 字幕原文 / 角色 / 目标分镜 id（任一命中即算命中）。
   * 筛选档位与命令栏上的切换按钮一一对应。
   */
  const scriptFilterState = useMemo(() => {
    const query = scriptQuery.trim().toLowerCase();
    const counts: Record<ScriptFilterKey, number> = {
      all: 0,
      length: 0,
      multi_panel: 0,
      custom_tts: 0,
      voice_tuned: 0,
      ai_calibrated: 0,
    };
    const matched = new Set<string>();
    for (const beat of draftBeats) {
      const charLen = beat.narration_text.trim().length;
      const isLengthWarn = charLen < 8 || charLen > 30;
      const isMultiPanel = (beat.target_panel_ids?.length ?? 0) > 1;
      const { matchedRules } = resolveSpokenText(beat, rules);
      const isCustomTts = !!beat.tts_text?.trim() || matchedRules.length > 0;
      const isVoiceTuned =
        !!beat.voice_override?.trim() || beat.speed_override !== null && beat.speed_override !== undefined;
      // Patch v4.49：AI 校正过的句子单独计数（不受搜索词影响，便于一眼看规模）。
      const isAiCalibrated = isBeatAiCalibrated(beat);
      counts.all += 1;
      if (isLengthWarn) counts.length += 1;
      if (isMultiPanel) counts.multi_panel += 1;
      if (isCustomTts) counts.custom_tts += 1;
      if (isVoiceTuned) counts.voice_tuned += 1;
      if (isAiCalibrated) counts.ai_calibrated += 1;
      if (!isBeatMatchingQuery(beat, query)) continue;
      if (isBeatMatchingFilter(beat, scriptFilter)) matched.add(beat.beat_id);
    }
    return { counts, matched };
  }, [
    draftBeats,
    rules,
    scriptQuery,
    scriptFilter,
    isBeatAiCalibrated,
    isBeatMatchingFilter,
    isBeatMatchingQuery,
  ]);

  /**
   * Patch v4.50：是否处于「筛选 / 搜索」状态（决定表格是否只显示命中分句）。
   */
  const isFilteringBeats = scriptFilter !== 'all' || scriptQuery.trim().length > 0;

  /**
   * Patch v4.50：表格实际渲染的幕分组。
   *
   * 之前 `scriptFilterState.matched` 算了半天却没接进渲染——点「字数异常」
   * 只变计数、表格一动不动。现在真正过滤：非过滤态显示全部分镜与全部幕；
   * 过滤态每幕只留命中的分句，0 命中的空幕自动隐藏。
   * 注意：保存、AI 校正、字数统计仍读完整的 draftBeats，筛选只影响显示。
   */
  const visibleSceneGroups = useMemo(() => {
    if (!isFilteringBeats) return beatSceneGroups;
    return beatSceneGroups
      .map((group) => ({
        ...group,
        beats: group.beats.filter((beat) => scriptFilterState.matched.has(beat.beat_id)),
      }))
      .filter((group) => group.beats.length > 0);
  }, [beatSceneGroups, isFilteringBeats, scriptFilterState.matched]);

  /**
   * Patch v4.50：切换筛选档位 —— 自动展开含命中分句的幕。
   */
  const handleSelectScriptFilter = useCallback(
    (key: ScriptFilterKey) => {
      setScriptFilter(key);
      if (key === 'all') return;
      const query = scriptQuery.trim().toLowerCase();
      const matchedKeys = new Set<string>();
      for (const group of beatSceneGroups) {
        const hasMatch = group.beats.some(
          (beat) =>
            isBeatMatchingFilter(beat, key) && isBeatMatchingQuery(beat, query)
        );
        if (hasMatch) matchedKeys.add(group.key);
      }
      if (matchedKeys.size > 0) {
        setExpandedSceneKeys((prev) => new Set([...prev, ...matchedKeys]));
      }
    },
    [beatSceneGroups, isBeatMatchingFilter, isBeatMatchingQuery, scriptQuery]
  );

  /**
   * Patch v4.35：未保存的句子条数。
   *
   * 命令栏右上角显示「N 处未保存」——比一个模糊的圆点徽标更能说明「还剩多少活没落盘」。
   * 口径与 dirtySceneKeys 一致：只比对用户可编辑字段。
   */
  const dirtyBeatCount = useMemo(() => {
    const savedMap = new Map(episode.beats.map((beat) => [beat.beat_id, beat]));
    const draftIds = new Set(draftBeats.map((beat) => beat.beat_id));
    let count = 0;
    draftBeats.forEach((beat) => {
      const other = savedMap.get(beat.beat_id);
      const changed =
        !other ||
        DRAFT_EDITABLE_FIELDS.some(
          (field) => normDraftField(beat[field]) !== normDraftField(other[field])
        );
      if (changed) count += 1;
    });
    // 被删掉的句子也算一处未保存。
    episode.beats.forEach((beat) => {
      if (!draftIds.has(beat.beat_id)) count += 1;
    });
    return count;
  }, [draftBeats, episode.beats]);

  /**
   * Patch v4.35：分镜列表的搜索与筛选。
   *
   * 一话 200~300 张分镜时，「翻列表找那一格」全靠滚。这里给搜索 + 四态筛选，
   * 再加 ↑/↓ 键盘切换，找格子的成本从「滚动 + 辨认」降到「输入 + 方向键」。
   */
  const [panelQuery, setPanelQuery] = useState('');
  const [panelFilter, setPanelFilter] = useState<'all' | 'dialogue' | 'skipped' | 'tall'>(
    'all'
  );
  /** Patch v4.35：从分镜详情跳到审核台要高亮的句子。 */
  const [highlightBeatId, setHighlightBeatId] = useState<string | null>(null);
  /** Patch v4.35：分镜列表容器（键盘 ↑/↓ 切换时用来 scrollIntoView）。 */
  const panelListRef = useRef<HTMLDivElement | null>(null);
  /** Patch v4.35：分镜 → 所属幕（按编排页的幕顺序取第一个命中的）。 */
  const panelSceneOwner = useMemo(() => {
    const map = new Map<string, { sceneId: string; sceneIndex: number; title: string }>();
    (sceneStoryboard?.scenes ?? []).forEach((scene, index) => {
      scene.panel_ids.forEach((panelId) => {
        if (!map.has(panelId)) {
          map.set(panelId, { sceneId: scene.scene_id, sceneIndex: index, title: scene.title });
        }
      });
    });
    return map;
  }, [sceneStoryboard]);

  /** Patch v4.35：分镜 → 关联解说句（target_panel_ids 命中即算关联）。 */
  const panelBeatsByPanel = useMemo(() => {
    const map = new Map<string, ScriptBeat[]>();
    draftBeats.forEach((beat) => {
      (beat.target_panel_ids ?? []).forEach((panelId) => {
        const list = map.get(panelId) ?? [];
        list.push(beat);
        map.set(panelId, list);
      });
    });
    return map;
  }, [draftBeats]);

  /** Patch v4.35：按搜索 + 筛选过滤后的分镜列表。 */
  const filteredPanels = useMemo(() => {
    const query = panelQuery.trim().toLowerCase();
    return episode.panels.filter((panel) => {
      if (panelFilter === 'skipped' && !panel.is_transition_blank) return false;
      if (panelFilter === 'dialogue' && !(panel.dialogues?.length ?? 0)) return false;
      // Patch v4.35：长竖格判定与后端 TALL_PANEL_RATIO（1.5）同口径。
      if (panelFilter === 'tall' && !(panel.height > panel.width * 1.5)) return false;
      if (!query) return true;
      const dialoguesText = (panel.dialogues ?? []).map((d) => d.text).join(' ');
      const haystack = `${panel.panel_id} ${panel.scene_summary ?? ''} ${dialoguesText}`.toLowerCase();
      return haystack.includes(query);
    });
  }, [episode.panels, panelFilter, panelQuery]);

  /** Patch v4.35：↑/↓ 切换分镜并把选中项滚进可视区。 */
  const movePanelSelection = useCallback(
    (delta: number) => {
      const list = filteredPanels;
      if (list.length === 0) return;
      const current = list.findIndex((p) => p.panel_id === selectedPanelId);
      const nextIndex =
        current < 0 ? 0 : Math.min(list.length - 1, Math.max(0, current + delta));
      const next = list[nextIndex];
      if (!next) return;
      setSelectedPanelId(next.panel_id);
      requestAnimationFrame(() => {
        const node = panelListRef.current?.querySelector<HTMLElement>(
          `[data-panel-id="${next.panel_id}"]`
        );
        node?.scrollIntoView({ block: 'nearest' });
      });
    },
    [filteredPanels, selectedPanelId]
  );

  /** Patch v4.35：从分镜详情跳到审核台——展开对应幕并高亮该句。 */
  const jumpToBeatInScript = useCallback(
    (beatId: string) => {
      const group = beatSceneGroups.find((g) => g.beats.some((b) => b.beat_id === beatId));
      if (group) setExpandedSceneKeys((prev) => new Set(prev).add(group.key));
      setHighlightBeatId(beatId);
      setActiveTab('script');
    },
    [beatSceneGroups]
  );

  /** Patch v4.35：从分镜跳到审核台后，把目标行滚到屏幕中央。 */
  useEffect(() => {
    if (activeTab !== 'script' || !highlightBeatId) return;
    const scrollTimer = window.setTimeout(() => {
      const node = document.querySelector<HTMLElement>(`[data-beat-id="${highlightBeatId}"]`);
      node?.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }, 150);
    const clearTimer = window.setTimeout(() => setHighlightBeatId(null), 6000);
    return () => {
      window.clearTimeout(scrollTimer);
      window.clearTimeout(clearTimer);
    };
  }, [activeTab, expandedSceneKeys, highlightBeatId]);
  const activePanel = useMemo(
    () => panelMap.get(selectedPanelId) ?? episode.panels[0],
    [panelMap, episode.panels, selectedPanelId]
  );

  // Patch v4.58：切换分镜时同步该格的识图草稿。
  useEffect(() => {
    if (!activePanel) return;
    setVisionDraftSummary(activePanel.scene_summary ?? '');
    setVisionDraftDialogues(
      (activePanel.dialogues ?? []).map((d) => ({
        speaker_guess: d.speaker_guess,
        text: d.text,
        emotion: d.emotion,
      }))
    );
    setVisionEditOpen(false);
  }, [activePanel]);

  /**
   * Patch v4.58：保存该格识图修正。
   *
   * 落盘后把返回的最新面板快照合并进本地 panels，避免整页刷新才能看到效果。
   */
  const saveVisionEdit = useCallback(async () => {
    if (!onUpdatePanelVision || !activePanel) return;
    setVisionSaving(true);
    try {
      const res = await onUpdatePanelVision(episode.episode_id, activePanel.panel_id, {
        scene_summary: visionDraftSummary,
        dialogues: visionDraftDialogues,
        clear_warnings: true,
      });
      if (res) {
        // App 层 handleUpdatePanelVision 已把最新面板同步进 episode.panels，
        // 这里只需收起编辑框即可看到新内容。
        setVisionEditOpen(false);
      }
    } finally {
      setVisionSaving(false);
    }
  }, [
    activePanel,
    episode.episode_id,
    onUpdatePanelVision,
    visionDraftDialogues,
    visionDraftSummary,
  ]);

  // Compute simulated Audio-First timeline from draftBeats
  const timelineSegments = useMemo(() => {
    let cursor = 0;
    return draftBeats.map((beat) => {
      const startMs = cursor;
      const speechEndMs = startMs + beat.audio_duration_ms;
      const totalBeatMs = beat.audio_duration_ms + beat.pause_after_ms;
      const endMs = startMs + totalBeatMs;
      cursor = endMs;
      const panel = panelMap.get(beat.target_panel_ids[0]) ?? episode.panels[0];
      return {
        beat,
        panel,
        startMs,
        speechEndMs,
        endMs,
        totalBeatMs,
      };
    });
  }, [draftBeats, panelMap, episode.panels]);

  const totalSimDurationMs = useMemo(
    () =>
      timelineSegments.length > 0
        ? timelineSegments[timelineSegments.length - 1].endMs
        : 0,
    [timelineSegments]
  );

  /** Patch v4.13：原漫链接（后端已做 catalog → episodes_catalog → episode.json 回退）。 */
  const viewerUrl = (episode.viewer_url ?? '').trim();
  /** 只有 http/https 才渲染成可点外链；local:// 之类只显示「本地目录导入」标签。 */
  const isHttpViewerUrl = /^https?:\/\//i.test(viewerUrl);

  useEffect(() => {
    if (!isPlayingVideo || totalSimDurationMs === 0) return;
    let rafId = 0;
    let last = performance.now();
    const tick = (now: number) => {
      const dt = now - last;
      last = now;
      setVideoTimeMs((prev) => {
        const next = prev + dt;
        if (next >= totalSimDurationMs) {
          setIsPlayingVideo(false);
          return totalSimDurationMs;
        }
        return next;
      });
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [isPlayingVideo, totalSimDurationMs]);

  const currentVideoSegment = useMemo(() => {
    return (
      timelineSegments.find(
        (seg) => videoTimeMs >= seg.startMs && videoTimeMs <= seg.endMs
      ) ?? timelineSegments[0]
    );
  }, [timelineSegments, videoTimeMs]);

  const activeSubtitle = useMemo(() => {
    if (!currentVideoSegment) return '';
    if (videoTimeMs <= currentVideoSegment.speechEndMs) {
      return currentVideoSegment.beat.narration_text;
    }
    return '';
  }, [currentVideoSegment, videoTimeMs]);

  /** 标记表格里有未落盘的改动。 */
  const markTableDirty = useCallback(() => {
    tableDirtyRef.current = true;
    tableDirtyEpisodeRef.current = episode.episode_id;
    setTableDirty(true);
  }, [episode.episode_id]);

  /**
   * 表格里改一个字段。
   *
   * 统一以 draftBeatsRef 为单一数据源：ref 与 state 必须同步更新，
   * 否则「表格改字 → 再开弹窗改字」会拿旧的 ref 当基线，把表格的改动整份覆盖掉。
   *
   * Patch v4.25：改成 useCallback，审核表每一行（memo 子组件）才能拿到引用稳定的回调，
   * 编辑一句时其余行不会被连带重绘。
   */
  const updateBeatField = useCallback(
    <K extends keyof ScriptBeat>(beatId: string, key: K, value: ScriptBeat[K]) => {
      const next = draftBeatsRef.current.map((b) =>
        b.beat_id === beatId ? { ...b, [key]: value } : b
      );
      draftBeatsRef.current = next;
      setDraftBeats(next);
      // Patch v4.8：改了句间停顿就必须重建时间轴，否则从 S7 重跑会吃到旧停顿。
      // Patch v4.38：改了音效提示同理——S6 排音效事件、S7 取素材，
      // 不重跑 S6~S7 就还是旧的音效。
      // Patch v4.40：改了音效落点（sfx_position）同理——落点由 S6 排事件时算。
      if (key === 'pause_after_ms' || key === 'sfx_cue' || key === 'sfx_position') {
        setNeedsTimelineRebuild(true);
      }
      markTableDirty();
    },
    [markTableDirty]
  );

  /**
   * Patch v4.47：给某句追加人工锁定字段（不改值，只记"这条我改过"）。
   *
   * AI 一键校正尊重 ``manual_locks``：被锁的字段整项不被模型覆盖。
   * 字幕原文（narration_text）不在校正范围内，**不锁**。
   */
  const lockBeatFields = useCallback(
    (beatId: string, fields: CalibrationField[]) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const locks = new Set<CalibrationField>(beat.manual_locks ?? []);
      const before = locks.size;
      fields.forEach((field) => locks.add(field));
      if (locks.size === before) return;
      const next = draftBeatsRef.current.map((b) =>
        b.beat_id === beatId ? { ...b, manual_locks: Array.from(locks) } : b
      );
      draftBeatsRef.current = next;
      setDraftBeats(next);
      markTableDirty();
    },
    [markTableDirty]
  );

  /**
   * Patch v4.45：全话批量核查与替换的状态。
   *
   * 一话两三百句时，逐行改错词、改误标角色是纯体力活。这里给三件事：
   * ① 多音字命中概览（多少句命中 / 命中几条规则 / 一键跳到第一处）；
   * ② 全话字面量查找替换（作用域：仅字幕 / 仅送音 / 字幕+送音）；
   * ③ 全话说话人批改（把误标的角色一次改对）。
   *
   * 作用范围只有 draftBeats：只改草稿、不落盘，也不碰 [sfx:key] 编辑器的
   * 其它交互；保存与从 S5 重跑配音仍走命令栏既有的「保存并重配」流程。
   */
  const [bulkBarOpen, setBulkBarOpen] = useState(false);
  const [bulkFind, setBulkFind] = useState('');
  const [bulkReplace, setBulkReplace] = useState('');
  const [bulkScope, setBulkScope] = useState<'narration' | 'tts' | 'both'>('narration');
  const [bulkRoleFrom, setBulkRoleFrom] = useState('');
  const [bulkRoleTo, setBulkRoleTo] = useState('');
  const [bulkNotice, setBulkNotice] = useState('');

  /**
   * Patch v4.47：AI 一键校正（统一上下文精修）的状态。
   *
   * 校正由后端云端模型一次性给出情绪 / 声场 / 语气停顿 / 句中音效 / 留白 / 运镜，
   * 前端只负责「勾哪几项 + 要不要保留人工锁定」，然后把结果原地刷回审核台。
   */
  const [calibratePanelOpen, setCalibratePanelOpen] = useState(false);
  const [calibrateFields, setCalibrateFields] = useState<CalibrationField[]>(
    CALIBRATION_FIELD_OPTIONS.map((option) => option.value)
  );
  const [calibrateRespectLocks, setCalibrateRespectLocks] = useState(true);
  const [calibrateBusy, setCalibrateBusy] = useState(false);
  const [calibrateNotice, setCalibrateNotice] = useState('');
  /** Patch v4.47：校正完成后的全局提示（走既有 scriptNotices 结果条）。 */
  const [calibrateSummary, setCalibrateSummary] = useState('');
  /**
   * Patch v4.47b：校正结果条的重跑起点。
   * 动过情绪 / 声场 / 送音 → 从 S5 重跑配音；只动停顿 / 运镜 / 音效 → 从 S6 重跑（0 TTS 费用）；
   * 两者都没动 → null，结果条不渲染重跑按钮。
   */
  const [calibrateRerunStage, setCalibrateRerunStage] = useState<StageId | null>(null);
  /**
   * Patch v4.53：校正失败批次（部分幕没校正成功）。
   * 后端 report.failed_batches / report.batch_errors —— 结果条要显式告警，
   * 否则用户会以为「全部校好了」。
   */
  const [calibrateFailures, setCalibrateFailures] = useState<{
    count: number;
    errors: string[];
  } | null>(null);
  /**
   * Patch v4.47c+d：校正分幕进度（驱动居中遮罩弹窗）。
   * null = 不显示遮罩；校正进行中由 500ms 轮询持续刷新。
   */
  const [calibrateProgress, setCalibrateProgress] = useState<CalibrateProgress | null>(null);
  const {
    pollRef: calibratePollRef,
    startPolling: startCalibrationPolling,
    stopPolling: stopCalibrationPolling,
  } = useCalibrationPolling(episode.episode_id, setCalibrateProgress);

  /**
   * Patch v4.45：全话多音字命中概览。
   *
   * 与行内的 resolveSpokenText 同一口径（送音文本按同一套全局规则替换），
   * 统计「命中句数 / 命中的规则条数 / 第一处命中的句子」，供一键定位。
   */
  const pronunciationHits = useMemo(() => {
    const ruleKeys = new Set<string>();
    let beatCount = 0;
    let firstBeatId: string | null = null;
    for (const beat of draftBeats) {
      const { matchedRules } = resolveSpokenText(beat, rules);
      if (matchedRules.length === 0) continue;
      beatCount += 1;
      matchedRules.forEach((rule) => {
        ruleKeys.add(`${rule.source}\u0000${rule.replacement}`);
      });
      if (firstBeatId === null) firstBeatId = beat.beat_id;
    }
    return { beatCount, ruleCount: ruleKeys.size, firstBeatId };
  }, [draftBeats, rules]);

  /**
   * Patch v4.45：全话字面量查找替换。
   *
   * 字幕与送音必须分离：选「仅字幕」时绝不改 tts_text，选「仅送音」时绝不改
   * narration_text。替换按字面量（split/join），不需要转义正则元字符。
   */
  const applyBulkReplace = useCallback(() => {
    const find = bulkFind;
    if (!find) {
      setBulkNotice('请先输入要查找的文字');
      return;
    }
    const fields: Array<'narration_text' | 'tts_text'> =
      bulkScope === 'narration'
        ? ['narration_text']
        : bulkScope === 'tts'
          ? ['tts_text']
          : ['narration_text', 'tts_text'];
    let changed = 0;
    const next = draftBeatsRef.current.map((beat) => {
      let patch: Partial<ScriptBeat> | null = null;
      let touchedTts = false;
      for (const field of fields) {
        const value = field === 'narration_text' ? beat.narration_text : (beat.tts_text ?? '');
        if (!value.includes(find)) continue;
        patch = patch ?? {};
        patch[field] = value.split(find).join(bulkReplace);
        if (field === 'tts_text') touchedTts = true;
      }
      if (!patch) return beat;
      changed += 1;
      if (!touchedTts) return { ...beat, ...patch };
      // Patch v4.47：人工批量改过送音文本 → 锁住 tts_text，AI 一键校正不再覆盖这些句子。
      const locks = new Set<CalibrationField>(beat.manual_locks ?? []);
      locks.add('tts_text');
      return { ...beat, ...patch, manual_locks: Array.from(locks) };
    });
    if (changed === 0) {
      setBulkNotice(`全话没有找到「${find}」`);
      return;
    }
    draftBeatsRef.current = next;
    setDraftBeats(next);
    markTableDirty();
    const scopeLabel =
      bulkScope === 'narration' ? '字幕' : bulkScope === 'tts' ? '送音' : '字幕与送音';
    setBulkNotice(
      `已替换 ${changed} 句的${scopeLabel}；点命令栏「保存并重配」从 S5 重跑配音后生效。`
    );
  }, [bulkFind, bulkReplace, bulkScope, markTableDirty]);

  /**
   * Patch v4.45：全话说话人批改。
   *
   * 把 speaker_role 等于「原角色」的句子一次改成「新角色」（原角色可留空，
   * 表示批改所有没标说话人的句子）。角色换了，逐句音色是照着旧角色挑的，
   * 一并清掉，避免串味。
   */
  const applyBulkSpeaker = useCallback(() => {
    const to = bulkRoleTo.trim();
    if (!bulkRoleFrom) {
      setBulkNotice('请先选择要批改的原角色（可选「未标记」）');
      return;
    }
    if (!to) {
      setBulkNotice('请填写批改后的说话角色');
      return;
    }
    const from = bulkRoleFrom === BULK_ROLE_UNMARKED ? '' : bulkRoleFrom;
    // Patch v4.47e：批量批改到旁白时，同步清情绪 / 声场残留并摘锁。
    const toNarrator = isNarratorRole(to);
    let changed = 0;
    let voicesCleared = 0;
    const next = draftBeatsRef.current.map((beat) => {
      if ((beat.speaker_role ?? '') !== from) return beat;
      changed += 1;
      if ((beat.voice_override ?? '').trim()) voicesCleared += 1;
      const retargeted: ScriptBeat = { ...beat, speaker_role: to, voice_override: '' };
      return toNarrator
        ? { ...retargeted, ...narratorPerformancePatch(beat) }
        : retargeted;
    });
    if (changed === 0) {
      setBulkNotice(`没有说话人是「${from || '未标记'}」的句子`);
      return;
    }
    draftBeatsRef.current = next;
    setDraftBeats(next);
    markTableDirty();
    setBulkNotice(
      `已批改 ${changed} 句说话人${voicesCleared > 0 ? `（顺带清掉 ${voicesCleared} 句逐句音色）` : ''}；点「保存并重配」从 S5 重跑配音后生效。`
    );
  }, [bulkRoleFrom, bulkRoleTo, markTableDirty]);

  /**
   * Patch v4.13：表格行里的紧凑语速微调（-/+ 步进）。
   *
   * 只改这一句的 speed_override，不动角色默认语速；「恢复默认」写回 null。
   */
  const nudgeBeatSpeed = (beat: ScriptBeat, delta: number) => {
    const base = beat.speed_override ?? roleSpeedForBeat(beat);
    const next = Math.min(2, Math.max(0.5, Math.round((base + delta) * 100) / 100));
    updateBeatField(beat.beat_id, 'speed_override', next);
  };

  /** 插入标签后还焦，并把光标停在插入内容正后方。 */
  const focusAfterTag = useCallback((beatId: string, caret: number) => {
    requestAnimationFrame(() => {
      const el = ttsTextareaRefs.current[beatId];
      if (!el) return;
      el.focus();
      const pos = Math.max(0, Math.min(caret, el.value.length));
      el.setSelectionRange(pos, pos);
    });
  }, []);

  /**
   * Patch v4.14：把选中的语气词 / 停顿标签写进这句的送音文本。
   *
   * 规则（与后端 tts_tags.py 对齐）：
   * - 送音文本为空 → 用字幕原文铺底；
   *   · 语气词插句首（`{tag} {narration_text}`），光标停在标签之后；
   *   · 停顿标签：字幕原文里有「前后都有文字」的句中标点时，插在该标点之后
   *     （如「别怕，<#0.5#>有我在。」）；没有句中标点时先把字幕原文铺底、
   *     光标停到句中，提示用户确认位置后再点一次插入（绝不空手返回）；
   * - 送音文本非空 → 按最近选区替换（无选区则按光标处插入）；
   * - 相邻已有停顿标签 → 替换掉旧的那个，避免连用（后端也会合并，这里先一步收敛）。
   */
  const insertTtsTag = useCallback((beat: ScriptBeat, snippet: string) => {
    const isPauseTag = /^<#/.test(snippet);
    const current = beat.tts_text ?? '';
    const trimmed = current.trim();
    if (trimmed === '') {
      const base = (beat.narration_text ?? '').trim();
      if (!base) {
        setSaveHint('这句还没有字幕原文，无法铺底插入标签。');
        return;
      }
      if (!isPauseTag) {
        const next = `${snippet} ${base}`;
        updateBeatField(beat.beat_id, 'tts_text', next);
        lockBeatFields(beat.beat_id, ['tts_text']);
        focusAfterTag(beat.beat_id, snippet.length + 1);
        return;
      }
      // 停顿标签：插在句中标点之后（停顿必须夹在两段文字之间）。
      const mark = findSentenceMark(base);
      if (mark) {
        const insertAt = mark.index + mark.text.length;
        const next = `${base.slice(0, insertAt)}${snippet}${base.slice(insertAt)}`;
        updateBeatField(beat.beat_id, 'tts_text', next);
        lockBeatFields(beat.beat_id, ['tts_text']);
        focusAfterTag(beat.beat_id, insertAt + snippet.length);
        setSaveHint(`已把停顿标签插在「${mark.text}」后面，可继续微调位置。`);
        return;
      }
      // 没有句中标点：先把字幕原文铺底，光标停在句中，等用户确认位置后再点一次插入。
      const mid = Math.floor(base.length / 2);
      updateBeatField(beat.beat_id, 'tts_text', base);
      lockBeatFields(beat.beat_id, ['tts_text']);
      ttsSelections.current[beat.beat_id] = { start: mid, end: mid };
      focusAfterTag(beat.beat_id, mid);
      setSaveHint(
        '已把字幕原文铺底为送音文本，光标放在句中；确认位置后再点一次「插入停顿」。'
      );
      return;
    }

    // 选区：优先用最近一次记录的选区；没有记录时回退读文本框当前的
    // selectionStart / selectionEnd（失焦后浏览器仍会保留光标位置）。
    const saved = ttsSelections.current[beat.beat_id];
    const el = ttsTextareaRefs.current[beat.beat_id];
    const live = el
      ? { start: el.selectionStart ?? current.length, end: el.selectionEnd ?? el.selectionStart ?? current.length }
      : null;
    const picked = saved ?? live;
    const length = current.length;
    const start = Math.max(0, Math.min(picked ? picked.start : length, length));
    const end = Math.max(start, Math.min(picked ? picked.end : start, length));
    let head = current.slice(0, start);
    let tail = current.slice(end);
    if (isPauseTag) {
      // 相邻停顿标签：把紧邻的旧标签摘掉，避免写成 <#0.5#><#0.8#>。
      // 标签格式与后端 tts_tags.py 的 MINIMAX_PAUSE_TAG_PATTERN 保持一致。
      head = head.replace(/<#\d+(?:\.\d+)?#>\s*$/, '');
      tail = tail.replace(/^\s*<#\d+(?:\.\d+)?#>/, '');
    }
    const next = `${head}${snippet}${tail}`;
    updateBeatField(beat.beat_id, 'tts_text', next);
    lockBeatFields(beat.beat_id, ['tts_text']);
    focusAfterTag(beat.beat_id, head.length + snippet.length);
  }, [updateBeatField, focusAfterTag, lockBeatFields]);

  /** 浮层打开时，点面板外部即关闭（Esc 由 TtsTagPicker 内部处理）。 */
  useEffect(() => {
    if (!tagPickerBeatId) return;
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && target.closest('[data-tts-tag-popover]')) return;
      setTagPickerBeatId(null);
    };
    document.addEventListener('mousedown', onPointerDown);
    return () => document.removeEventListener('mousedown', onPointerDown);
  }, [tagPickerBeatId]);

  // ── 分镜大图弹窗：字幕原文改完，在切换分镜 / 关闭弹窗时落盘 ────────────
  /**
   * 把待保存的草稿写回后端；没有待保存内容就不发请求。
   * 返回是否保存成功（失败时保留弹窗，让用户看到错误并可重试）。
   *
   * Patch v4.23：大图弹窗里的逐字微调**一律原样落盘**，不做角色名归一；
   * 后端回传的角色名告警只做温和提示，不阻断输入。
   */
  const flushSave = useCallback(async (): Promise<boolean> => {
    const pending = pendingRef.current;
    if (!pending) return true;
    const { episodeId } = pending;
    // 提交当前**最新**草稿而不是 pending 里的快照：弹窗打开期间表格可能又改了字，
    // 用旧快照落盘会把表格里的改动整份丢掉。
    // Patch v4.39：提交前按幕归属排一次 —— 提交的数组顺序就是成片的播放顺序，
    // 审核台看到的行顺序与成片顺序必须一致。
    const beats = orderBeatsByScene(
      draftBeatsRef.current,
      sceneStoryboard?.scenes ?? []
    );
    setSaveStatus('saving');
    try {
      let warnings: CharacterCheckWarning[] = [];
      let orderViolations: OrderViolation[] = [];
      if (!onAutoSaveBeats) {
        // 没有独立通道时退化为普通保存（不触发重跑配音）
        const outcome = await onUpdateBeats(episodeId, beats, false);
        if (!outcome || outcome.ok === false) {
          throw new Error('保存失败，请检查后端服务后重试');
        }
        warnings = outcome.warnings ?? [];
        orderViolations = outcome.order_violations ?? [];
      } else {
        const outcome = await onAutoSaveBeats(episodeId, beats);
        if (outcome && outcome.ok === false) {
          throw new Error('保存失败，请检查后端服务后重试');
        }
        warnings = outcome?.warnings ?? [];
        orderViolations = outcome?.order_violations ?? [];
      }
      pendingRef.current = null;
      tableDirtyRef.current = false;
      tableDirtyEpisodeRef.current = '';
      setTableDirty(false);
      setSaveStatus('saved');
      setSaveMessage(new Date().toLocaleTimeString('zh-CN', { hour12: false }));
      if (orderViolations.length > 0) {
        // Patch v4.39：后端已按镜头编排的幕顺序重排过，仍有残留说明是用户
        // 主动把某句挂到了更早的画面上，成片会「回头看」，必须提示。
        setSaveHint(
          `已保存，但仍有 ${orderViolations.length} 处画面顺序回退`
          + '（成片会回头看前面的画面），请改一下该句对应的画面。'
        );
      } else if (warnings.length > 0) {
        setSaveHint(
          `已保存，但有 ${warnings.length} 处角色名写法与规范名不一致（点「保存解说稿」可查看详情）。`
        );
      } else {
        // Patch v4.25：这次没有角色名告警，就把上一轮遗留的告警条清掉，
        // 免得用户以为还有没处理的写法问题。
        setSaveHint((prev) => (prev.includes('角色名写法') ? '' : prev));
      }
      return true;
    } catch (err) {
      setSaveStatus('error');
      setSaveMessage(err instanceof Error ? err.message : String(err));
      return false;
    }
  }, [onAutoSaveBeats, onUpdateBeats, sceneStoryboard]);

  /** 弹窗内改一个字段：只改本地草稿，落盘交给切格 / 关闭时统一做 */
  const updateZoomBeat = <K extends keyof ScriptBeat>(
    beatId: string,
    key: K,
    value: ScriptBeat[K]
  ) => {
    const next = draftBeatsRef.current.map((b) =>
      b.beat_id === beatId ? { ...b, [key]: value } : b
    );
    draftBeatsRef.current = next;
    setDraftBeats(next);
    pendingRef.current = { episodeId: episode.episode_id, beats: next };
    markTableDirty();
    setSaveStatus('dirty');
    setSaveMessage('切换分镜或关闭弹窗时自动保存');
  };

  /** 弹窗内改字：只改本地草稿，落盘交给切格 / 关闭时统一做 */
  const handleZoomNarrationChange = (beatId: string, text: string) => {
    updateZoomBeat(beatId, 'narration_text', text);
  };

  /**
   * Patch v4.2：弹窗内改说话人角色。
   *
   * 角色决定音色（讲解者 / 通用男声 / 通用女声 / 角色专属），所以只改角色就够；
   * 与表格行内 select 走同一套 speakerRolePatch：同步 speaker_gender、
   * 清空 voice_override，避免界面显示的角色与实际合成音色不一致。
   */
  const handleZoomRoleChange = (beatId: string, role: string) => {
    const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
    if (!beat) return;
    const rolePatch = speakerRolePatch(beat, role);
    // Patch v4.47e：弹窗内切回旁白同样清情绪 / 声场残留并摘锁。
    const patch = isNarratorRole(role)
      ? { ...rolePatch, ...narratorPerformancePatch(beat) }
      : rolePatch;
    (Object.keys(patch) as Array<keyof ScriptBeat>).forEach((key) => {
      updateZoomBeat(beatId, key, patch[key] as ScriptBeat[typeof key]);
    });
  };

  /**
   * Patch v4.4：弹窗内调单句语速。
   *
   * 只改本地草稿，落盘与其他弹窗字段一样交给切格 / 关闭时的统一保存；
   * 传 ``null`` 表示清空微调、恢复该角色的默认语速。
   */
  const handleZoomSpeedChange = (beatId: string, speed: number | null) => {
    updateZoomBeat(beatId, 'speed_override', speed);
  };

  /** 上一格 / 下一格：先把当前格的改动存下来，再翻页 */
  const handleZoomSelectBeat = useCallback(
    async (nextBeatId: string) => {
      if (nextBeatId === zoomBeatId) return;
      const ok = await flushSave();
      if (!ok) return; // 保存失败就别翻页，避免看起来改好了其实没存上
      setZoomBeatId(nextBeatId);
    },
    [flushSave, zoomBeatId]
  );

  /** 关闭弹窗：先存盘，成功才关 */
  const handleZoomClose = useCallback(async () => {
    const ok = await flushSave();
    if (!ok) {
      setSaveMessage('保存失败，请检查后端服务后再次点击关闭重试');
      return;
    }
    setZoomBeatId(null);
  }, [flushSave]);

  // 兜底：换话或卸载时把还挂着的草稿写回它所属的那一话。
  // 依赖只能是 episode_id —— 若依赖 flushSave，App 的定时刷新会让回调身份变化，
  // 清理函数被反复触发，等于又在编辑过程中偷偷保存。
  const flushSaveRef = useRef(flushSave);
  flushSaveRef.current = flushSave;
  useEffect(
    () => () => {
      void flushSaveRef.current();
    },
    [episode.episode_id]
  );

  /** 生成一个当前列表里没被占用的 beat_id（避免与既有 id 撞车）。 */
  const uniqueBeatId = (beats: ScriptBeat[]): string => {
    const used = new Set(beats.map((b) => b.beat_id));
    let n = beats.length + 1;
    let candidate = `b_new_${String(n).padStart(3, '0')}`;
    while (used.has(candidate)) {
      n += 1;
      candidate = `b_new_${String(n).padStart(3, '0')}`;
    }
    return candidate;
  };

  /**
   * Patch v4.25：展开指定的一幕（新增 / 插入解说句后自动展开所在幕）。
   */
  const expandSceneKey = useCallback((key: string) => {
    setExpandedSceneKeys((prev) => (prev.has(key) ? prev : new Set(prev).add(key)));
  }, []);

  /** Patch v4.25：展开 / 收起一幕（幕头部点击）。 */
  const toggleScene = useCallback((key: string) => {
    setExpandedSceneKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  /** Patch v4.25：展开全部幕（Patch v4.50：筛选态只展开可见的幕）。 */
  const expandAllScenes = useCallback(() => {
    setExpandedSceneKeys(new Set(visibleSceneGroups.map((group) => group.key)));
  }, [visibleSceneGroups]);

  /** Patch v4.25：全部折叠。 */
  const collapseAllScenes = useCallback(() => {
    setExpandedSceneKeys(new Set<string>());
  }, []);

  const handleAddBeat = useCallback(() => {
    const prev = draftBeatsRef.current;
    // Patch v4.32：新句默认落在「镜头编排范围内」的第一格分镜。
    // 以前取的是 episode.panels[0]（全部分镜的第一格），那一格往往根本不在
    // 用户编排的幕里 —— 于是新句从一开始就指向一张用户没选过的画面。
    const scopedFirst =
      episode.panels.find((p) => scopePanelIds.has(p.panel_id))?.panel_id ??
      episode.panels[0]?.panel_id ??
      'p_001';
    const firstPanel = scopedFirst;
    const newBeat: ScriptBeat = {
      beat_id: uniqueBeatId(prev),
      narration_text: '请在此输入新的短句解说文案。',
      tts_text: '',
      emotion_instruction: '用自然平稳的漫评解说语气说出',
      target_panel_ids: [firstPanel],
      motion: 'zoom_in',
      pause_after_ms: 250,
      audio_duration_ms: 0,
    };
    const next = [...prev, newBeat];
    draftBeatsRef.current = next;
    setDraftBeats(next);
    markTableDirty();
    // Patch v4.25：新句落在哪一幕就自动展开哪一幕，别让用户自己找。
    expandSceneKey(
      sceneKeyOfBeat(
        newBeat,
        storyboardScenes.filter((scene) => scene.enabled !== false)
      )
    );
  }, [
    episode.panels,
    markTableDirty,
    storyboardScenes,
    sceneKeyOfBeat,
    expandSceneKey,
    scopePanelIds,
  ]);

  /**
   * 在指定 beat 之后插入一条新解说句（Patch v3.4）。
   *
   * 画面默认继承**下一句**的分镜（插入的镜头承接后面的画面；没有下一句时继承当前句），
   * 情绪指令 / 运镜 / 停顿 / 说话角色沿用当前句，避免插进去就变味。
   * 新句尚未合成，时长记 0；落盘需要点「保存并从 Stage 5 重跑配音」。
   */
  const handleInsertBeat = useCallback((afterBeatId: string) => {
    const prev = draftBeatsRef.current;
    const index = prev.findIndex((b) => b.beat_id === afterBeatId);
    if (index < 0) return;
    const current = prev[index];
    const next = prev[index + 1];
    // Patch v4.32：继承分镜时只继承「镜头编排范围内」的那些格，
    // 避免把越界（用户没在编排里选过）的画面带进新句。
    const inherited = next
      ? [...next.target_panel_ids]
      : [...current.target_panel_ids];
    const inScope = scopePanelIds.size
      ? inherited.filter((pid) => scopePanelIds.has(pid))
      : inherited;
    const fallbackPanel =
      episode.panels.find((p) => scopePanelIds.has(p.panel_id))?.panel_id ??
      episode.panels[0]?.panel_id ??
      'p_001';
    const newBeat: ScriptBeat = {
      beat_id: uniqueBeatId(prev),
      narration_text: '请在此输入新的短句解说文案。',
      tts_text: '',
      emotion_instruction: current.emotion_instruction,
      target_panel_ids: inScope.length ? inScope : [fallbackPanel],
      motion: current.motion,
      pause_after_ms: current.pause_after_ms,
      audio_duration_ms: 0,
      speaker_role: current.speaker_role,
    };
    const nextBeats = [...prev];
    nextBeats.splice(index + 1, 0, newBeat);
    draftBeatsRef.current = nextBeats;
    setDraftBeats(nextBeats);
    markTableDirty();
    // Patch v4.25：插入后自动展开新句所在的那一幕。
    expandSceneKey(
      sceneKeyOfBeat(
        newBeat,
        storyboardScenes.filter((scene) => scene.enabled !== false)
      )
    );
  }, [
    markTableDirty,
    storyboardScenes,
    sceneKeyOfBeat,
    expandSceneKey,
    scopePanelIds,
    episode.panels,
  ]);

  const handleDeleteBeat = useCallback((beatId: string) => {
    const next = draftBeatsRef.current.filter((b) => b.beat_id !== beatId);
    draftBeatsRef.current = next;
    setDraftBeats(next);
    markTableDirty();
  }, [markTableDirty]);

  /**
   * Patch v4.23：角色名写法的**只读**预检。
   *
   * 后端不改写任何文本，只回传告警；预检失败（网络异常等）不阻断保存。
   */
  const checkCharacters = useCallback(
    async (beats: ScriptBeat[]): Promise<CharacterCheckWarning[]> => {
      if (!onCheckCharacters) return [];
      // Patch v4.25：预检期间锁住保存入口，避免用户连点造成重复提交。
      setCharacterCheckBusy(true);
      try {
        const res = await onCheckCharacters(episode.episode_id, beats);
        return res?.warnings ?? [];
      } catch {
        // 预检只是提醒，检查不了就直接保存。
        return [];
      } finally {
        setCharacterCheckBusy(false);
      }
    },
    [episode.episode_id, onCheckCharacters]
  );

  /**
   * 真正落盘（不含角色名预检）。
   *
   * autoUnifyCharacters=false：原样保存用户写的角色名（Patch v4.23 默认）；
   * autoUnifyCharacters=true ：按作品规范名归一后再落盘。
   */
  const persistBeats = useCallback(
    async (
      beats: ScriptBeat[],
      triggerFromStage5: boolean,
      autoUnifyCharacters: boolean,
      syncCharacterUpdates?: CharacterSyncUpdate[]
    ): Promise<boolean> => {
      setSavingBeats(true);
      try {
        const outcome = await onUpdateBeats(
          episode.episode_id,
          beats,
          triggerFromStage5,
          autoUnifyCharacters,
          syncCharacterUpdates
        );
        if (!outcome || outcome.ok === false) {
          setSaveHint('保存失败：后端拒绝了这次保存，草稿仍保留在本地，请检查后重试。');
          return false;
        }
        tableDirtyRef.current = false;
        tableDirtyEpisodeRef.current = '';
        setTableDirty(false);
        pendingRef.current = null;
        // Patch v4.32：后端把编排范围外的分镜引用收口了 —— 如实告诉用户改了哪几处。
        const scopeViolations = outcome.scope_violations ?? [];
        if (scopeViolations.length > 0) {
          const detail = scopeViolations
            .map(
              (item) =>
                `${item.beat_id}：去掉 ${item.removed.join('、')}` +
                (item.replacement ? ` → 改用 ${item.replacement}` : '')
            )
            .join('；');
          setSaveHint(
            `已保存，但有 ${scopeViolations.length} 处分镜引用不在镜头编排范围内，已自动改回编排内（${detail}）。`
          );
        } else if ((outcome.warnings ?? []).length > 0) {
          setSaveHint(
            `已保存，但有 ${outcome.warnings.length} 处角色名写法与规范名不一致（点「保存解说稿」可查看详情）。`
          );
        } else {
          // Patch v4.25：这次没有角色名告警，就把上一轮遗留的告警条清掉。
          setSaveHint((prev) =>
            prev.includes('角色名写法') ? '' : prev
          );
        }
        return true;
      } catch (err) {
        setSaveHint(
          `保存失败：${err instanceof Error ? err.message : String(err)}`
        );
        return false;
      } finally {
        setSavingBeats(false);
      }
    },
    [episode.episode_id, onUpdateBeats]
  );

  /**
   * 保存解说稿。
   *
   * triggerFromStage5=false：只落盘剧本（不重跑配音）；
   * triggerFromStage5=true ：落盘后顺带从 Stage 5 重跑配音与出片。
   * 保存失败时保留草稿与「未保存改动」标记，别让用户以为已经存上了。
   *
   * Patch v4.23：落盘前先做一次角色名写法的**只读**检查；发现不一致就弹
   * 应用内确认框，由用户决定「原样保存」还是「统一成规范名」。
   */
  const handleSaveBeats = useCallback(async (triggerFromStage5: boolean) => {
    const beats = draftBeatsRef.current;
    const invalid = beats.find((b) => (b.narration_text ?? '').trim().length < 2);
    if (invalid) {
      setSaveHint(
        `「${invalid.beat_id}」的字幕原文为空或不足 2 字，后端会拒收整批，请先补齐再保存。`
      );
      return;
    }
    setSaveHint('');
    const warnings = await checkCharacters(beats);
    if (warnings.length > 0) {
      // Patch v4.25：每次弹窗都从「不改档案」开始。
      setCharSyncChoices({});
      setCharPrompt({
        warnings,
        beats,
        triggerFromStage5,
        busy: false,
      });
      return;
    }
    await persistBeats(beats, triggerFromStage5, false);
  }, [checkCharacters, persistBeats]);

  /**
   * Patch v4.25：把弹窗里勾选的档案同步选项翻译成后端契约。
   *
   * 没有勾选的分组表示「仅本次放行，不改档案」，不会出现在请求体里。
   */
  const collectSyncUpdates = useCallback(
    (warnings: CharacterCheckWarning[]): CharacterSyncUpdate[] => {
      const updates: CharacterSyncUpdate[] = [];
      buildCharacterSyncGroups(warnings).forEach((group) => {
        const action = charSyncChoices[group.key];
        if (!action || !group.actions.includes(action)) return;
        updates.push({
          action,
          found_name: group.found_name,
          target_canonical: group.suggested_canonical,
        });
      });
      return updates;
    },
    [charSyncChoices]
  );

  /** Patch v4.23 + v4.25：确认框「仍按我的修改保存（放行）」——原样落盘，不归一。 */
  const handleCharPromptSaveAsIs = async () => {
    const prompt = charPrompt;
    if (!prompt || prompt.busy) return;
    setCharPrompt({ ...prompt, busy: true });
    const syncUpdates = collectSyncUpdates(prompt.warnings);
    const ok = await persistBeats(
      prompt.beats,
      prompt.triggerFromStage5,
      false,
      syncUpdates
    );
    setCharPrompt(null);
    setCharSyncChoices({});
    if (ok) {
      // Patch v4.25：真的改了作品角色档案，重新拉一次 TTS 配置，
      // 让「本句配音」下拉立刻反映新的规范名/别名。
      if (syncUpdates.length > 0) {
        await reloadSeriesTts();
      }
      prompt.onDone?.();
    }
  };

  /** Patch v4.23：确认框「按建议统一为规范名并保存」——后端归一后落盘。 */
  const handleCharPromptUnify = async () => {
    const prompt = charPrompt;
    if (!prompt || prompt.busy) return;
    setCharPrompt({ ...prompt, busy: true });
    const ok = await persistBeats(prompt.beats, prompt.triggerFromStage5, true);
    setCharPrompt(null);
    setCharSyncChoices({});
    if (ok) prompt.onDone?.();
  };

  /** Patch v4.23：确认框「返回继续修改」——不保存，保留草稿。 */
  const handleCharPromptCancel = () => {
    if (!charPrompt || charPrompt.busy) return;
    setCharPrompt(null);
  };

  /**
   * Patch v4.8：草稿里是否改动了「必须重跑 Stage 5 才会生效」的字段。
   *
   * 对比本地草稿与后端已落盘的 `episode.beats`（停顿不在其中——停顿改完
   * 只需重建时间轴，不必重跑配音）。改动送音文本 / 角色 / 情绪 / 音色 /
   * 语速，或增删句子时，旧配音就是残留数据，必须提醒用户从 S5 重跑。
   */
  const hasVoiceRelevantDraftChanges = useCallback((): boolean => {
    const draft = draftBeatsRef.current;
    const saved = episode.beats ?? [];
    if (draft.length !== saved.length) return true;
    const savedMap = new Map(saved.map((beat) => [beat.beat_id, beat]));
    const norm = (value: unknown): unknown =>
      value === null || value === undefined ? '' : value;
    for (const beat of draft) {
      const other = savedMap.get(beat.beat_id);
      if (!other) return true;
      if (
        (beat.narration_text ?? '') !== (other.narration_text ?? '') ||
        (beat.tts_text ?? '') !== (other.tts_text ?? '') ||
        (beat.speaker_role ?? '') !== (other.speaker_role ?? '') ||
        (beat.emotion_instruction ?? '') !== (other.emotion_instruction ?? '') ||
        norm(beat.voice_override) !== norm(other.voice_override) ||
        norm(beat.speed_override) !== norm(other.speed_override) ||
        // Patch v4.47：表现力参数（情绪 / 声场 / 力度 / 音高）同样要重跑配音才生效。
        norm(beat.emotion) !== norm(other.emotion) ||
        norm(beat.emotion_source) !== norm(other.emotion_source) ||
        norm(beat.tts_sound_effect) !== norm(other.tts_sound_effect) ||
        norm(beat.tts_intensity) !== norm(other.tts_intensity) ||
        norm(beat.tts_pitch) !== norm(other.tts_pitch)
      ) {
        return true;
      }
    }
    return false;
  }, [episode.beats]);

  /**
   * Patch v4.53：草稿出片按钮（先出 / 再出 / 重新出草稿）的**起点补跑**判定。
   *
   * 这三个按钮原本一律从 S7 起跑，但当 S5（配音）或 S6（时间轴）还没做、
   * 或草稿改了配音 / 停顿时，后端会因为缺时间轴直接报错（"s6 没做"）。
   * 这里按 `episode.stages` 的 status + 草稿改动动态算起点，终点恒为 s7_renderer：
   * - 配音相关有改动 或 S5 未完成 → 从 S5 起（重配音）；
   * - 停顿有改动 或 S6 未完成 → 从 S6 起（0 TTS 费用）；
   * - 都满足 → 从 S7 起（只重新合成）。
   */
  const resolveDraftOutStart = useCallback((): StageId => {
    const s5 = episode.stages.find((s) => s.id === 's5_tts')?.status;
    const s6 = episode.stages.find((s) => s.id === 's6_timeline')?.status;
    if (hasVoiceRelevantDraftChanges() || s5 !== 'done') return 's5_tts';
    if (needsTimelineRebuild || s6 !== 'done') return 's6_timeline';
    return 's7_renderer';
  }, [episode.stages, hasVoiceRelevantDraftChanges, needsTimelineRebuild]);

  /**
   * Patch v4.8：真正发起「从此步重跑」（③④ 两步）。
   *
   * 拆出来是为了让 Patch v4.23 的角色名确认弹窗可以在用户确认后接着跑。
   *
   * Patch v4.53：新增 toStage（终点阶段）。
   * - 缺省 = 沿用既有 mode 逻辑，从 stageId 一路跑到流水线末端；
   * - 指定 = 只跑 [stageId, toStage] 这一段（后端校验 index(from) <= index(to)）。
   */
  const runStageRerun = useCallback(
    async (
      stageId: StageId,
      voiceChanged: boolean,
      quality?: RenderQuality,
      toStage?: StageId
    ) => {
      // Patch v4.53：终点阶段。缺省 = 跑到流水线末端（既有 mode 逻辑）。
      let endStage: StageId | undefined = toStage;
      let targetStage = stageId;

      // ③ 停顿改过却要跳过 S6 → 自动升级起点，保证新停顿进入成片。
      // Patch v4.53：起点已是 S5（整条跑 S5→S7）或 S6 时天然包含 S6，不升级；
      // 只有「从 S7 起跑」才需要把起点提到 S6（终点仍是 S7）。
      if (stageId === 's7_renderer' && needsTimelineRebuild) {
        targetStage = 's6_timeline';
        endStage = 's7_renderer';
        setNeedsTimelineRebuild(false);
        setRerunNotice('检测到句间停顿已更新，已自动先保存并从 Stage 6 开始重跑以确保停顿生效');
      }

      // ④ 草稿改了送音内容却要从 S6/S7 跑 → 内联横幅让用户决定。
      // Patch v4.53：起点是 S5（含 S5）时不弹——S5 会重新合成配音，改动自然生效。
      if (voiceChanged && (targetStage === 's6_timeline' || targetStage === 's7_renderer')) {
        // Patch v4.52/4.53：画质与终点随横幅一起保留。
        setPendingRerunChoice({ stageId: targetStage, quality, toStage: endStage });
        setRerunNotice('');
        return;
      }

      setPendingRerunChoice(null);
      setRerunningStage(targetStage);
      // Patch v4.53：S5→S7 整条跑 = 「出片」，S7 卡片按钮据此显示
      // 「正在出正片…」/「正在出草稿…」。
      setOutRerunKind(
        stageId === 's5_tts' && endStage === 's7_renderer'
          ? quality === 'draft'
            ? 'draft'
            : 'final'
          : null
      );
      try {
        // Patch v4.52：画质透传给后端（正式高清 / 审片草稿）。
        // Patch v4.53：终点阶段透传给后端（只跑这一段）。
        await onRerunFromStage(episode.episode_id, targetStage, quality, endStage);
        // 只有这一轮真的覆盖了 S6（时间轴），停顿标记才可以清掉——
        // Patch v4.53：S5 单步重跑不会重建时间轴，标记必须留着提醒用户补跑 S6。
        if (rerunRebuildsTimeline(targetStage, endStage)) {
          setNeedsTimelineRebuild(false);
        }
      } catch (err) {
        setSaveHint(err instanceof Error ? err.message : '重跑失败，请稍后重试');
      } finally {
        setRerunningStage(null);
        setOutRerunKind(null);
      }
    },
    [episode.episode_id, needsTimelineRebuild, onRerunFromStage]
  );

  /**
   * Patch v4.8：统一接管步骤条上的「从此步重跑」。
   *
   * 三道保护：
   * 1. 有未保存草稿时，先校验并自动落盘（同步 audio_manifest），失败即中止；
   * 2. 草稿改过送音内容却想从 S6/S7 跑 → 内联横幅让用户选「从 S5 重跑」还是「仍从当前阶段跑」；
   * 3. 停顿被改过却想跳过 S6 → 自动把起点升级成 S6（0 TTS 成本），并说明原因。
   *
   * Patch v4.23：落盘前先做角色名写法的**只读**检查，有告警就弹确认框。
   *
   * Patch v4.52：quality 可选——'draft' 出审片草稿（540p），缺省走正式高清。
   * 三道保护（自动落盘 / 送音改动横幅 / 停顿升级起点）在两种画质下一视同仁。
   *
   * Patch v4.53：新增 toStage（终点阶段）——
   * - S5 卡片「重跑此步」→ ('s5_tts', undefined, 's5_tts')：只跑 S5；
   * - S6 卡片「重跑此步」→ ('s6_timeline', undefined, 's6_timeline')：只跑 S6；
   * - S7 卡片「生成正片 / 生成草稿」→ ('s5_tts', quality, 's7_renderer')：S5→S6→S7 整条跑。
   * 起点已是 S5 时天然包含 S5 与 S6，因此跳过停顿升级与送音改动横幅。
   */
  const handleStageRerunClick = useCallback(
    async (stageId: StageId, quality?: RenderQuality, toStage?: StageId) => {
      if (rerunningStage) return;

      // ① 草稿是否影响配音（必须在自动保存之前比较：保存后两边就一致了）。
      const voiceChanged = hasVoiceRelevantDraftChanges();
      const dirty = tableDirtyRef.current || pendingRef.current !== null;

      // ② 目标阶段为 S5/S6/S7 且有未保存草稿 → 先自动落盘。
      if (dirty && (stageId === 's5_tts' || stageId === 's6_timeline' || stageId === 's7_renderer')) {
        const beats = draftBeatsRef.current;
        const invalid = beats.find((b) => (b.narration_text ?? '').trim().length < 2);
        if (invalid) {
          setSaveHint(
            `「${invalid.beat_id}」的字幕原文为空或不足 2 字，后端会拒收整批，请先补齐再重跑。`
          );
          return;
        }
        setSaveHint('');
        // Patch v4.23：先只读检查角色名写法，有告警就停下来让用户确认。
        const warnings = await checkCharacters(beats);
        if (warnings.length > 0) {
          // Patch v4.25：每次弹窗都从「不改档案」开始。
          setCharSyncChoices({});
          setCharPrompt({
            warnings,
            beats,
            triggerFromStage5: false,
            busy: false,
            onDone: () => {
              void runStageRerun(stageId, voiceChanged, quality, toStage);
            },
          });
          return;
        }
        const ok = await persistBeats(beats, false, false);
        if (!ok) {
          setSaveHint('保存失败：后端拒绝了这次保存，已中止重跑，草稿仍保留在本地。');
          return;
        }
      }

      await runStageRerun(stageId, voiceChanged, quality, toStage);
    },
    [
      checkCharacters,
      hasVoiceRelevantDraftChanges,
      persistBeats,
      rerunningStage,
      runStageRerun,
    ]
  );

  /**
   * Patch v4.47：真正发起 AI 一键校正请求并把结果原地刷回审核台。
   *
   * 后端写回 ``04_script/script.json``，这里用返回的剧本**原地刷新**审核台，
   * 不另起草稿、不影响其它交互；配音仍走既有「保存并重配」流程。
   *
   * 校正动了停顿 / 运镜 / 音效 → 置 needsTimelineRebuild，重跑时自动从 S6 起。
   */
  const runCalibrationRequest = useCallback(async () => {
    setCalibrateBusy(true);
    setCalibrateNotice('');
    setCalibrateSummary('');
    setCalibrateRerunStage(null);
    // Patch v4.53：新一轮校正开始，先清掉上一轮的失败告警。
    setCalibrateFailures(null);
    // Patch v4.47c+d：弹出居中等待遮罩时收起设置浮层，避免两层浮层叠在一起。
    setCalibratePanelOpen(false);
    // Patch v4.47c+d：校正通常要几分钟，POST 期间用 500ms 轮询分幕进度，
    // 驱动居中遮罩弹窗（正在校正第 X/Y 幕 · 幕标题 + 百分比）。
    setCalibrateProgress({
      running: true,
      finished: false,
      batch_index: 0,
      total_batches: 0,
      scene_id: '',
      scene_title: '',
      done: false,
      error: null,
    });
    // 局部取消标记：finally 置 true 后，在途轮询回包不得再写状态，
    // 避免校正结束瞬间滞后回包把遮罩重新弹出来（竞态卡死）。
    startCalibrationPolling();
    try {
      const response = await calibrateEpisode(episode.episode_id, {
        fields: calibrateFields,
        respect_locks: calibrateRespectLocks,
        // 留空 = 后端沿用配置里的校正模型（config.calibratorModel 为空时回落脚本模型）。
        model: '',
      });
      const beats = (response.script?.beats ?? []) as ScriptBeat[];
      if (beats.length > 0) {
        draftBeatsRef.current = beats;
        setDraftBeats(beats);
      }
      const report = response.report;
      const updated = report.updated_beats?.length ?? 0;
      const locked = report.skipped_locked ?? 0;
      const counts = report.field_counts ?? {};
      const sfxInserted = report.sfx_inserted ?? 0;
      // Patch v4.49：记住本轮被 AI 改过的句子（精确到句子）。
      // 只改了 pause_after_ms / motion / [sfx:key] 而没动 emotion 的句子
      // 也能进这个集合 —— 靠的就是 report.updated_beats，而不是 emotion_source。
      setAiCalibratedBeatIds(new Set(report.updated_beats ?? []));
      // 停顿 / 运镜 / 音效由 S6 排时间轴、S7 取素材 → 改过就必须重建时间轴。
      const timelineTouched =
        (counts.pause_after_ms ?? 0) > 0 ||
        (counts.motion ?? 0) > 0 ||
        (counts.sfx ?? 0) > 0;
      // 情绪 / 声场 / 送音由 S5 配音生效 → 改过就要提醒重跑配音。
      const voiceTouched =
        (counts.emotion ?? 0) > 0 ||
        (counts.voice_effect ?? 0) > 0 ||
        (counts.tts_text ?? 0) > 0;
      if (timelineTouched) {
        setNeedsTimelineRebuild(true);
      }
      // Patch v4.47b：按改动类型决定结果条的重跑起点——
      // 碰了配音相关字段就从 S5 重跑（否则新情绪 / 声场不会进成片）；
      // 只碰时间轴字段则从 S6 重跑，0 TTS 费用；都没碰就不显示按钮。
      if (voiceTouched) {
        setCalibrateRerunStage('s5_tts');
      } else if (timelineTouched) {
        setCalibrateRerunStage('s6_timeline');
      } else {
        setCalibrateRerunStage(null);
      }
      // Patch v4.53：结果条要明示「写入了什么」——
      // 送音文本改动句数、句中音效个数、停顿 / 运镜改动句数，
      // 外加失败批次告警（部分幕没校正成功时必须让用户看见）。
      const ttsTextChanged = counts.tts_text ?? 0;
      const pauseChanged = counts.pause_after_ms ?? 0;
      const motionChanged = counts.motion ?? 0;
      const timelineChanged = pauseChanged + motionChanged;
      const failedBatches = report.failed_batches ?? 0;
      const batchErrors = report.batch_errors ?? [];
      setCalibrateFailures(
        failedBatches > 0 ? { count: failedBatches, errors: batchErrors } : null
      );
      const writeDetail =
        `送音文本改动 ${ttsTextChanged} 句` +
        `，句中音效 ${sfxInserted} 个` +
        `，停顿/运镜改动 ${timelineChanged} 句（停顿 ${pauseChanged} / 运镜 ${motionChanged}）`;
      const failDetail =
        failedBatches > 0
          ? ` ⚠ 有 ${failedBatches} 幕校正失败：${batchErrors[0] ?? '（后端未给出原因）'}` +
            (batchErrors.length > 1 ? `（另有 ${batchErrors.length - 1} 条失败原因）` : '') +
            '，请人工复核这些幕。'
          : '';
      const detail =
        `校正完成：${updated} 句被调整（${writeDetail}）` +
        (locked > 0 ? `，跳过人工锁定 ${locked} 处` : '') +
        (failedBatches > 0
          ? ` ⚠ 有 ${failedBatches} 幕校正失败：${batchErrors[0] ?? '（后端未给出原因）'}`
          : '');
      setCalibrateNotice(detail);
      // Patch v4.47c：明确「先人工复核微调，再手动进 Stage 5 配音」的工作流顺序。
      setCalibrateSummary(
        `AI 校正已完成：${updated} 句被调整（${writeDetail}` +
          (locked > 0 ? `，跳过人工锁定 ${locked} 处` : '') +
          '）。请在表格中复核微调后，再点击按钮进入 Stage 5 配音' +
          '（情绪 / 声场 / 送音的改动要重跑 Stage 5 才生效；停顿 / 运镜 / 音效要重跑 Stage 6 时间轴）。' +
          failDetail
      );
      if (voiceTouched) {
        // 走既有「需要重跑 S5/S6」横幅机制（pendingRerunChoice），不另起横幅体系。
        setRerunNotice(
          'AI 校正改动了情绪 / 声场 / 送音，重跑成片前请先从 Stage 5 重跑配音。'
        );
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setCalibrateNotice(`校正失败：${message}`);
      setSaveHint(`AI 一键校正失败：${message}`);
    } finally {
      // 先置取消标记，再清 timer：杜绝在途轮询回包在遮罩关闭后重新写入。
      stopCalibrationPolling();
      setCalibrateBusy(false);
      // 关闭遮罩：成功走 calibrateSummary 结果条，失败走 calibrateNotice/saveHint。
      setCalibrateProgress(null);
    }
  }, [
    calibrateFields,
    calibrateRespectLocks,
    episode.episode_id,
    setNeedsTimelineRebuild,
  ]);

  /**
   * Patch v4.47：跑一次 AI 一键校正。
   *
   * Patch v4.47c 工作流调整：S4 出稿默认不再自动校正，人工改完分镜与台词后
   * 在这里手动触发。若本地还有未保存草稿，**先校验并自动落盘，再无缝继续校正**，
   * 不再要求用户多点一次保存（后端按已落盘剧本改写，先存才能保证不丢草稿）。
   *
   * 保护与 ``handleStageRerunClick`` 的自动落盘同口径：
   * 1. 任一分句 ``narration_text`` 不足 2 字 → 拦截提示（后端会拒收整批）；
   * 2. 角色名写法告警 → 弹既有确认框，用户确认后接着校正；
   * 3. 落盘失败 → 中止校正，草稿原样保留在本地；
   * 4. 校正动了停顿 / 运镜 / 音效 → 置 needsTimelineRebuild，重跑时自动从 S6 起。
   */
  const handleRunCalibrate = useCallback(async () => {
    if (calibrateBusy) return;
    if (tableDirtyRef.current || pendingRef.current !== null) {
      const beats = draftBeatsRef.current;
      const invalid = beats.find((b) => (b.narration_text ?? '').trim().length < 2);
      if (invalid) {
        const hint = `「${invalid.beat_id}」的字幕原文为空或不足 2 字，后端会拒收整批，请先补齐再执行 AI 一键校正。`;
        setCalibrateNotice(hint);
        setSaveHint(hint);
        return;
      }
      setSaveHint('');
      // Patch v4.23：先只读检查角色名写法，有告警就停下来让用户确认，
      // 确认保存后通过 onDone 无缝接着跑校正。
      const warnings = await checkCharacters(beats);
      if (warnings.length > 0) {
        // Patch v4.25：每次弹窗都从「不改档案」开始。
        setCharSyncChoices({});
        setCharPrompt({
          warnings,
          beats,
          triggerFromStage5: false,
          busy: false,
          onDone: () => {
            void runCalibrationRequest();
          },
        });
        return;
      }
      const ok = await persistBeats(beats, false, false);
      if (!ok) {
        const hint = '保存失败：后端拒绝了这次保存，已中止 AI 校正，草稿仍保留在本地。';
        setCalibrateNotice(hint);
        return;
      }
    }
    await runCalibrationRequest();
  }, [
    calibrateBusy,
    checkCharacters,
    persistBeats,
    runCalibrationRequest,
  ]);

  /** 横幅里的「仍从当前阶段重跑」：放弃重跑配音，继续用旧音频出片。 */
  const handleRerunKeepStage = useCallback(async () => {
    const stage = pendingRerunChoice?.stageId;
    const quality = pendingRerunChoice?.quality;
    // Patch v4.53：终点阶段随横幅一起带回来（否则会把整条流水线跑掉）。
    const toStage = pendingRerunChoice?.toStage;
    if (!stage) return;
    setPendingRerunChoice(null);
    setRerunningStage(stage);
    // Patch v4.53：终点是 S7 时同样显示「正在出正片…/正在出草稿…」。
    setOutRerunKind(
      toStage === 's7_renderer' ? (quality === 'draft' ? 'draft' : 'final') : null
    );
    try {
      // Patch v4.52：画质随横幅一起带回来。
      await onRerunFromStage(episode.episode_id, stage, quality, toStage);
      // Patch v4.53：只有这一轮真的覆盖了 S6，停顿标记才可以清掉。
      if (rerunRebuildsTimeline(stage, toStage)) {
        setNeedsTimelineRebuild(false);
      }
    } catch (err) {
      setSaveHint(err instanceof Error ? err.message : '重跑失败，请稍后重试');
    } finally {
      setRerunningStage(null);
      setOutRerunKind(null);
    }
  }, [episode.episode_id, onRerunFromStage, pendingRerunChoice]);

  /**
   * 横幅里的「改为从 Stage 5 重跑配音（推荐）」：旧配音作废，重新合成。
   *
   * Patch v4.53：终点阶段沿用横幅记录的值——
   * 原本只想跑 S6 的（toStage='s6_timeline'）变成 S5→S6；
   * 原本要出片的（toStage='s7_renderer'）变成 S5→S6→S7。
   */
  const handleRerunFromStage5 = useCallback(async () => {
    const quality = pendingRerunChoice?.quality;
    const toStage = pendingRerunChoice?.toStage;
    setPendingRerunChoice(null);
    setRerunningStage('s5_tts');
    // Patch v4.53：S5→S7 整条跑时，S7 卡片按钮显示「正在出正片…/正在出草稿…」。
    setOutRerunKind(
      toStage === 's7_renderer' ? (quality === 'draft' ? 'draft' : 'final') : null
    );
    try {
      await onRerunFromStage(episode.episode_id, 's5_tts', quality, toStage);
      // Patch v4.53：终点是 S5 时这一轮只重跑配音，时间轴没重建，标记要留着。
      if (rerunRebuildsTimeline('s5_tts', toStage)) {
        setNeedsTimelineRebuild(false);
      }
    } catch (err) {
      setSaveHint(err instanceof Error ? err.message : '重跑失败，请稍后重试');
    } finally {
      setRerunningStage(null);
      setOutRerunKind(null);
    }
  }, [episode.episode_id, onRerunFromStage, pendingRerunChoice]);

  // 有未落盘的改动时，刷新 / 关页面前提醒一次，避免草稿被静默丢掉。
  useEffect(() => {
    if (!tableDirty) return;
    const handler = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, [tableDirty]);

  /**
   * Patch v4.25：审核台快捷键。
   *
   * - Cmd/Ctrl+S      → 保存解说稿
   * - Cmd/Ctrl+Shift+S→ 保存并从 Stage 5 重跑配音
   * - Esc             → 关掉角色名写法确认弹窗
   *
   * 焦点在输入框里也要拦（否则 Cmd+S 会变成浏览器「保存网页」）；
   * 有应用内弹窗遮挡、或正在保存 / 预检时不抢快捷键。
   * 大图弹窗（PanelZoomModal）自己处理 Cmd/Ctrl+S，这里要让开，避免保存两次。
   */
  useEffect(() => {
    if (activeTab !== 'script') return;
    const onKeyDown = (event: KeyboardEvent) => {
      const key = event.key.toLowerCase();
      if ((event.metaKey || event.ctrlKey) && !event.altKey && key === 's') {
        if (zoomBeatId) return;
        event.preventDefault();
        if (charPrompt || regenerateTarget || resetTarget || cleanupConfirm) return;
        if (savingBeats || characterCheckBusy) return;
        void handleSaveBeats(event.shiftKey);
        return;
      }
      if (key === 'escape' && charPrompt && !charPrompt.busy) {
        event.preventDefault();
        setCharPrompt(null);
        setCharSyncChoices({});
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    activeTab,
    charPrompt,
    regenerateTarget,
    resetTarget,
    cleanupConfirm,
    savingBeats,
    characterCheckBusy,
    zoomBeatId,
    handleSaveBeats,
  ]);

  /** Patch v4.12：本话是否已有真实配音（S5 完成即可按 beat_id 回源 WAV）。 */
  const isTtsReady =
    episode.stages.find((stage) => stage.id === 's5_tts')?.status === 'done';

  /**
   * Patch v4.49：释放上一条即时试听的 blob URL。
   *
   * blob URL 不会自动回收，反复试听会一直漏内存 —— 用完立刻 revoke。
   */
  const releasePreviewBlobUrl = useCallback(() => {
    const url = previewBlobUrlRef.current;
    if (url) {
      URL.revokeObjectURL(url);
      previewBlobUrlRef.current = null;
    }
  }, []);

  /** 停止当前真实音频播放并清空 audio 元素。 */
  const stopPreviewAudio = useCallback(() => {
    const el = audioElRef.current;
    if (el) {
      el.pause();
      el.src = '';
      audioElRef.current = null;
    }
    // Patch v4.49：连同 blob URL 一起释放。
    releasePreviewBlobUrl();
    setPlayingBeatId(null);
  }, [releasePreviewBlobUrl]);

  // 组件卸载 / 切换话次时确保音频停止，避免离开页面后仍在播放。
  useEffect(() => {
    return () => {
      const el = audioElRef.current;
      if (el) {
        el.pause();
        el.src = '';
        audioElRef.current = null;
      }
      // Patch v4.49：卸载时也要回收 blob URL。
      releasePreviewBlobUrl();
    };
  }, [episode.episode_id]);

  /**
   * Patch v4.35：幕 BGM 试听（迷你按钮）。
   *
   * 原来每个幕挂一个原生 `<audio controls>`（宽 160px），12 个幕就把幕头部
   * 撑爆了；换成 [▶/■] 小按钮，并且**全局只保留一个 Audio 实例**，
   * 点谁停谁，不会出现多幕串音。
   */
  const bgmAudioRef = useRef<HTMLAudioElement | null>(null);
  const [bgmPlayingSceneId, setBgmPlayingSceneId] = useState<string | null>(null);

  const stopBgmPreview = useCallback(() => {
    const el = bgmAudioRef.current;
    if (el) {
      el.pause();
      el.src = '';
      bgmAudioRef.current = null;
    }
    setBgmPlayingSceneId(null);
  }, []);

  const toggleBgmPreview = useCallback(
    (sceneId: string, url: string) => {
      if (bgmPlayingSceneId === sceneId) {
        stopBgmPreview();
        return;
      }
      stopBgmPreview();
      const audio = new Audio(url);
      bgmAudioRef.current = audio;
      setBgmPlayingSceneId(sceneId);
      audio.onended = () => {
        if (bgmAudioRef.current === audio) {
          bgmAudioRef.current = null;
          setBgmPlayingSceneId(null);
        }
      };
      void audio.play().catch(() => {
        if (bgmAudioRef.current === audio) bgmAudioRef.current = null;
        setBgmPlayingSceneId(null);
      });
    },
    [bgmPlayingSceneId, stopBgmPreview]
  );

  // 离开话次时停掉 BGM 试听。
  useEffect(() => {
    return () => {
      const el = bgmAudioRef.current;
      if (el) {
        el.pause();
        el.src = '';
        bgmAudioRef.current = null;
      }
    };
  }, [episode.episode_id]);

  /**
   * Patch v4.49：这一句的草稿里有没有**影响配音**的未保存改动。
   *
   * 有的话就不能直接播旧的成品 WAV —— 那会让人以为「改了没用」。
   * 这种情况下走即时试听（后端按草稿现合成一句）。
   */
  const beatHasPendingTtsChange = useCallback(
    (beatId: string): boolean => {
      const draft = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      const saved = episode.beats.find((b) => b.beat_id === beatId);
      if (!draft || !saved) return false;
      return TTS_AFFECTING_FIELDS.some((field) => {
        const next = draft[field] ?? '';
        const prev = saved[field] ?? '';
        return next !== prev;
      });
    },
    [episode.beats]
  );

  /**
   * Patch v4.49：即时试听这一句（尚未跑 Stage 5，或刚改了配音相关参数）。
   *
   * 后端把合成结果直接回传（blob），成品落进 `05_audio/_cache/`，
   * 后续整话 S5 会命中同一份缓存 —— 不重复计费。
   */
  const runBeatAudition = useCallback(
    async (beatId: string) => {
      if (auditionBusyBeatId) return;
      const draft = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      setAuditionBusyBeatId(beatId);
      try {
        const { blobUrl, cacheHit } = await auditionBeatTts(
          episode.episode_id,
          beatId,
          draft
        );
        // 先停掉正在播的，再接管 blob URL。
        const current = audioElRef.current;
        if (current) {
          current.pause();
          current.src = '';
          audioElRef.current = null;
        }
        releasePreviewBlobUrl();
        previewBlobUrlRef.current = blobUrl;
        const audio = new Audio(blobUrl);
        audioElRef.current = audio;
        setPlayingBeatId(beatId);
        const done = () => {
          if (audioElRef.current === audio) {
            audioElRef.current = null;
            releasePreviewBlobUrl();
            setPlayingBeatId((cur) => (cur === beatId ? null : cur));
          }
        };
        audio.onended = done;
        audio.onerror = () => {
          done();
          setSaveHint(`「${beatId}」的试听音频播放失败，已退回提示音`);
          playPreviewTone();
        };
        await audio.play();
        if (cacheHit) {
          setSaveHint(`「${beatId}」命中 S5 缓存，未重复计费`);
        }
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        setSaveHint(`试听失败：${message}；已退回提示音`);
        playPreviewTone();
        setPlayingBeatId(beatId);
        setTimeout(() => {
          setPlayingBeatId((cur) => (cur === beatId ? null : cur));
        }, 1200);
      } finally {
        setAuditionBusyBeatId((cur) => (cur === beatId ? null : cur));
      }
    },
    [
      auditionBusyBeatId,
      episode.episode_id,
      playPreviewTone,
      releasePreviewBlobUrl,
    ]
  );

  const handlePreviewAudio = useCallback(
    (beatId: string) => {
      // Patch v4.49：正在播这一句 → 再点一次就是停掉。
      if (playingBeatId === beatId) {
        stopPreviewAudio();
        return;
      }
      // Patch v4.12：只要这一句在清单里有真实时长，就优先播放后端 WAV；
      // 否则退回提示音（S5 未跑或该句尚未合成）。
      const beatAudioMs =
        draftBeatsRef.current.find((b) => b.beat_id === beatId)?.audio_duration_ms ??
        episode.beats.find((b) => b.beat_id === beatId)?.audio_duration_ms ??
        0;
      const hasRealAudio = isTtsReady || beatAudioMs > 0;
      // 已有真实配音、且这一句没有未保存的配音相关改动 → 沿用极速本地播放。
      if (hasRealAudio && !beatHasPendingTtsChange(beatId)) {
        const current = audioElRef.current;
        if (current) {
          current.pause();
          current.src = '';
        }
        const audio = new Audio(
          `/api/episodes/${encodeURIComponent(episode.episode_id)}/audio/${encodeURIComponent(
            beatId
          )}?t=${audioRevision}`
        );
        audioElRef.current = audio;
        setPlayingBeatId(beatId);
        audio.onended = () => {
          if (audioElRef.current === audio) {
            audioElRef.current = null;
            setPlayingBeatId((cur) => (cur === beatId ? null : cur));
          }
        };
        audio.onerror = () => {
          if (audioElRef.current === audio) {
            audioElRef.current = null;
            setPlayingBeatId((cur) => (cur === beatId ? null : cur));
            // 该句的 WAV 取不到（清单有记录但文件缺失）：退回提示音，避免完全无声。
            setSaveHint(
              `「${beatId}」的配音文件取不到，已退回提示音；请确认 Stage 5 已完成`
            );
            playPreviewTone();
          }
        };
        void audio.play().catch(() => {
          // 浏览器拦截自动播放时退回本地提示音，保证按钮仍有反馈。
          if (audioElRef.current === audio) {
            audioElRef.current = null;
          }
          playPreviewTone();
        });
        return;
      }
      // Patch v4.49：还没跑 Stage 5，或刚改了情绪 / 声场 / 音高 / 送音 / 音色 / 语速
      // 但还没保存重配 → 现合成这一句来试听。
      void runBeatAudition(beatId);
    },
    [
      episode.episode_id,
      episode.beats,
      isTtsReady,
      playingBeatId,
      audioRevision,
      stopPreviewAudio,
      beatHasPendingTtsChange,
      runBeatAudition,
    ]
  );

  // ── Patch v4.25：审核表行的稳定回调 ──────────────────────────────────────
  /**
   * 审核表每一行都是 memo 子组件，回调引用一变整表都会重绘；
   * 这里统一用 useCallback 固定住，并从 draftBeatsRef 里取当前这一句的最新值。
   */
  const handleRowChangeText = useCallback(
    (beatId: string, key: 'narration_text' | 'tts_text', value: string) => {
      updateBeatField(beatId, key, value);
      // Patch v4.47：人工改过送音文本 → 锁住 tts_text，AI 校正不再改它。
      // 字幕原文不在校正范围内，不锁。
      if (key === 'tts_text') lockBeatFields(beatId, ['tts_text']);
    },
    [updateBeatField, lockBeatFields]
  );

  const handleRowChangeRole = useCallback(
    (beatId: string, nextRole: string) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const rolePatch = speakerRolePatchOf(beat, nextRole, seriesTts);
      // Patch v4.47e：切回旁白 → 清情绪 / 声场残留并摘掉对应人工锁。
      const patch = isNarratorRole(nextRole)
        ? { ...rolePatch, ...narratorPerformancePatch(beat) }
        : rolePatch;
      (Object.keys(patch) as Array<keyof ScriptBeat>).forEach((key) => {
        updateBeatField(beatId, key, patch[key] as ScriptBeat[typeof key]);
      });
    },
    [updateBeatField, seriesTts]
  );

  /**
   * Patch v4.27：逐句指定 MiniMax 音色（voice_override）。
   *
   * 只改这一句的音色字段，不动角色，也不清单句语速微调；传空串＝清除指定，
   * 恢复按角色解析（与后端 ``voice_override`` 为空串的语义一致）。
   */
  const handleRowChangeVoiceOverride = useCallback(
    (beatId: string, voiceId: string) => {
      updateBeatField(beatId, 'voice_override', voiceId);
    },
    [updateBeatField]
  );

  const handleRowNudgeSpeed = useCallback(
    (beatId: string, delta: number) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const base = beat.speed_override ?? roleSpeedForBeatOf(beat, seriesTts);
      const next = Math.min(2, Math.max(0.5, Math.round((base + delta) * 100) / 100));
      updateBeatField(beatId, 'speed_override', next);
    },
    [updateBeatField, seriesTts]
  );

  const handleRowResetSpeed = useCallback(
    (beatId: string) => updateBeatField(beatId, 'speed_override', null),
    [updateBeatField]
  );

  const handleRowChangeMotion = useCallback(
    (beatId: string, motion: CameraMotion) => {
      updateBeatField(beatId, 'motion', motion);
      // Patch v4.47：人工指定过运镜 → 锁住 motion，AI 校正不再改它。
      lockBeatFields(beatId, ['motion']);
      // 运镜由 S6 排时间轴 / S7 渲染消费，改了必须重建时间轴（与自动分配动效同一惯例）。
      setNeedsTimelineRebuild(true);
    },
    [updateBeatField, lockBeatFields]
  );

  const handleRowChangePause = useCallback(
    (beatId: string, ms: number) => {
      updateBeatField(beatId, 'pause_after_ms', ms);
      // Patch v4.47：人工调过留白 → 锁住 pause_after_ms。
      lockBeatFields(beatId, ['pause_after_ms']);
    },
    [updateBeatField, lockBeatFields]
  );

  /**
   * Patch v4.47：人工改动表现力字段（情绪 / 声场 / 力度 / 音高）。
   *
   * 改动**同时写进 manual_locks** —— AI 一键校正尊重锁定，不再覆盖人工决定；
   * 情绪另外把 emotion_source 标成 manual，前端据此显示「人工锁定」小标。
   */
  const applyPerformancePatch = useCallback(
    (beatId: string, patch: Partial<ScriptBeat>, lockFields: CalibrationField[]) => {
      const next = draftBeatsRef.current.map((b) => {
        if (b.beat_id !== beatId) return b;
        const locks = new Set<CalibrationField>(b.manual_locks ?? []);
        lockFields.forEach((field) => locks.add(field));
        return { ...b, ...patch, manual_locks: Array.from(locks) };
      });
      draftBeatsRef.current = next;
      setDraftBeats(next);
      markTableDirty();
    },
    [markTableDirty]
  );

  const handleRowChangeEmotion = useCallback(
    (beatId: string, emotion: string) => {
      applyPerformancePatch(
        beatId,
        {
          emotion: (emotion || null) as MiniMaxEmotion | null,
          emotion_source: emotion ? 'manual' : 'auto',
        },
        ['emotion']
      );
    },
    [applyPerformancePatch]
  );

  const handleRowChangeVoiceEffect = useCallback(
    (beatId: string, effect: string, intensity: number | null) => {
      applyPerformancePatch(
        beatId,
        {
          tts_sound_effect: (effect || null) as MiniMaxVoiceEffect | null,
          tts_intensity:
            intensity === null ? null : Math.max(-100, Math.min(100, intensity)),
        },
        ['voice_effect']
      );
    },
    [applyPerformancePatch]
  );

  const handleRowChangePitch = useCallback(
    (beatId: string, pitch: number | null) => {
      applyPerformancePatch(
        beatId,
        {
          tts_pitch:
            pitch === null ? null : Math.max(-12, Math.min(12, Math.round(pitch))),
        },
        ['voice_effect']
      );
    },
    [applyPerformancePatch]
  );

  /**
   * Patch v4.47：解锁 / 重置表现力字段。
   *
   * - unlock：只摘掉锁定（值保留，AI 校正以后可以再动它）；
   * - reset：连人工值一起清掉（情绪 / 声场 / 力度 / 音高回到「不干预」）。
   */
  const handleRowResetPerformanceField = useCallback(
    (beatId: string, field: string, mode: 'unlock' | 'reset') => {
      const next = draftBeatsRef.current.map((b) => {
        if (b.beat_id !== beatId) return b;
        const locks = new Set<CalibrationField>(b.manual_locks ?? []);
        locks.delete(field as CalibrationField);
        const rest = { ...b, manual_locks: Array.from(locks) };
        if (mode !== 'reset') return rest;
        if (field === 'emotion') {
          return { ...rest, emotion: null, emotion_source: 'auto' as const };
        }
        if (field === 'voice_effect') {
          return {
            ...rest,
            tts_sound_effect: null,
            tts_intensity: null,
            tts_pitch: null,
          };
        }
        return rest;
      });
      draftBeatsRef.current = next;
      setDraftBeats(next);
      markTableDirty();
    },
    [markTableDirty]
  );

  /**
   * Patch v4.32：改这一句的**主画面**分镜（第 1 格）。
   *
   * 以前这里是 `updateBeatField(beatId, 'target_panel_ids', [panelId])` ——
   * 一改就把整句的多目标压成一格，Stage 4 分配的「一句多格」信息当场丢失，
   * 成片随之与审核台对不上。现在只替换第 1 格，其余目标格原样保留。
   */
  const handleRowChangePanel = useCallback(
    (beatId: string, panelId: string) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const next = [...(beat.target_panel_ids ?? [])];
      if (next.length === 0) {
        updateBeatField(beatId, 'target_panel_ids', [panelId]);
        return;
      }
      next[0] = panelId;
      updateBeatField(beatId, 'target_panel_ids', next);
    },
    [updateBeatField]
  );

  /**
   * Patch v4.32：改第 index 个目标分镜（保留其它目标格）。
   *
   * 以前改分镜会把多目标压成一格 —— Stage 4 分配的「一句多格」信息一改就丢，
   * 成片随之与审核台对不上。现在只替换被点的那一格。
   */
  const handleRowChangePanelAt = useCallback(
    (beatId: string, index: number, panelId: string) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const next = [...(beat.target_panel_ids ?? [])];
      if (index < 0 || index >= next.length) return;
      next[index] = panelId;
      updateBeatField(beatId, 'target_panel_ids', next);
    },
    [updateBeatField]
  );

  /** Patch v4.32：删掉第 index 个目标分镜（至少保留一格，否则后端校验会拒）。 */
  const handleRowRemovePanelAt = useCallback(
    (beatId: string, index: number) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const current = beat.target_panel_ids ?? [];
      if (current.length <= 1 || index < 0 || index >= current.length) return;
      const next = current.filter((_, i) => i !== index);
      updateBeatField(beatId, 'target_panel_ids', next);
    },
    [updateBeatField]
  );

  /**
   * Patch v4.35：给这一句再加一格轮播画面。
   *
   * 候选范围与下拉一致（编排范围内优先）；已经用过的格不再重复。
   */
  const handleRowAddPanelAt = useCallback(
    (beatId: string) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const current = beat.target_panel_ids ?? [];
      const candidates =
        scopePanelIds.size > 0
          ? panelOptions.filter((option) => scopePanelIds.has(option.value))
          : panelOptions;
      const next = candidates.find((option) => !current.includes(option.value));
      if (!next) return;
      updateBeatField(beatId, 'target_panel_ids', [...current, next.value]);
    },
    [panelOptions, scopePanelIds, updateBeatField]
  );

  /**
   * Patch v4.33：一键把「一句多格画面」收敛为「只播主画面」。
   *
   * 背景：Stage 4 会给一句解说配多格分镜（Stage 6 按格数**均分时长**轮播它们）。
   * 用户在审核台并没有逐格确认过这些画面 —— 成片里就会播到「用户没参与决策」
   * 的画面（真实案例：wt_3924 EP.001 的 b4 配了 p_014 + p_017，成片 26 秒
   * 播的是第 2 格 p_017，而审核台那一行只让人看到第 1 格）。
   *
   * 这个按钮把全话所有多目标句统一收敛成只保留第 1 格（主画面）：
   * - 满足铁律「成片播的画面 = 审核台这一行选中的画面」；
   * - 想要轮播的用户，仍然可以在行内手动加回第 2 格（Patch v4.32 的逐格编辑）。
   */
  const handleCollapseToMainPanel = useCallback(() => {
    const beats = draftBeatsRef.current;
    let changed = 0;
    const next = beats.map((beat) => {
      const ids = beat.target_panel_ids ?? [];
      if (ids.length <= 1) return beat;
      changed += 1;
      return { ...beat, target_panel_ids: [ids[0]] };
    });
    if (changed === 0) {
      setMultiPanelHint('当前没有「一句多格画面」的句子，无需处理。');
      return;
    }
    draftBeatsRef.current = next;
    setDraftBeats(next);
    markTableDirty();
    setMultiPanelHint(
      `已把 ${changed} 句的「一句多格画面」收敛为只播主画面（第 1 格）。` +
        '保存解说稿后重跑 S6~S7 即可生效（无需重跑配音）。'
    );
  }, [markTableDirty]);

  /**
   * Patch v4.43：把一条**音效建议**应用到这句解说。
   *
   * 插入位置的优先级：
   * 1. 用户在送音文本框里最后碰过的光标位置；
   * 2. 建议自带的触发词 `anchor_text` 之前；
   * 3. 句末。
   *
   * 底本口径：送音文本非空 → 用送音文本；送音文本留空 → 用字幕原文当底本
   * （标签必须跟着整句一起写进 tts_text，否则这一句就只剩一个孤零零的标签）。
   *
   * `legacy=true`（这条建议来自历史整句级 `sfx_cue`）→ 顺手把旧字段清掉，
   * 否则同一句会响两次。
   */
  const handleApplySfxSuggestion = useCallback(
    (
      beatId: string,
      sfxKey: string,
      reason: string,
      anchorText: string,
      legacy: boolean
    ) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const snippet = `[sfx:${sfxKey}]`;
      const current = (beat.tts_text ?? '').trim();
      const base = current !== '' ? (beat.tts_text ?? '') : (beat.narration_text ?? '');
      if (base.trim() === '') {
        setSaveHint('这一句既没有送音文本也没有字幕原文，插不了音效标签。');
        return;
      }
      const caret = ttsSelections.current[beatId]?.start;
      let at =
        typeof caret === 'number' && caret >= 0 && caret <= base.length ? caret : -1;
      if (at < 0 && anchorText) {
        const anchorIndex = base.indexOf(anchorText);
        if (anchorIndex >= 0) at = anchorIndex;
      }
      if (at < 0) at = base.length;
      const next = `${base.slice(0, at)}${snippet}${base.slice(at)}`;
      updateBeatField(beatId, 'tts_text', next);
      // Patch v4.47：人工插了句中音效 → 锁住 sfx（不是 tts_text：
      // 只锁音效时，AI 仍然可以调语气停顿标签，两者互不破坏）。
      lockBeatFields(beatId, ['sfx']);
      if (legacy) {
        // 旧字段要真清空：后端 NULLABLE_BEAT_FIELDS 含 sfx_cue，传 null 才是清空。
        updateBeatField(beatId, 'sfx_cue', null);
      }
      ttsSelections.current[beatId] = {
        start: at + snippet.length,
        end: at + snippet.length,
      };
      setSaveHint(
        `已在 ${beatId} 插入 ${snippet}` +
          (reason ? `（${reason}）` : '') +
          '；保存后从 Stage 5 重跑配音才会生效。'
      );
    },
    [updateBeatField, lockBeatFields]
  );

  /**
   * Patch v4.43：移除这句里已经插入的某个音效标签。
   *
   * 只删 `[sfx:key]` 这一段标签文本，句子本身一个字不动。
   */
  const handleRemoveSfxTag = useCallback(
    (beatId: string, sfxKey: string) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (!beat) return;
      const pattern = new RegExp(`\\[\\s*sfx\\s*:\\s*${sfxKey}\\s*\\]`, 'gi');
      const next = (beat.tts_text ?? '').replace(pattern, '');
      updateBeatField(beatId, 'tts_text', next);
      // Patch v4.47：人工删了句中音效 → 同样锁住 sfx。
      lockBeatFields(beatId, ['sfx']);
      setSaveHint(
        `已从 ${beatId} 移除 [sfx:${sfxKey}]；保存后从 Stage 5 重跑配音才会生效。`
      );
    },
    [updateBeatField, lockBeatFields]
  );

  const handleRowChangeScene = useCallback(
    (beatId: string, sceneId: string | null) =>
      updateBeatField(beatId, 'scene_id', sceneId),
    [updateBeatField]
  );

  /**
   * Patch v4.35：命令栏「+ 多音字规则」弹层的提交动作。
   *
   * 只新增送音替换规则（source → replacement），绝不碰字幕原文；
   * 规则保存后由后端整体覆盖同一 scope，父组件收到后刷新 rules 列表。
   */
  const commitRule = useCallback(() => {
    const source = ruleDraft.source.trim();
    const replacement = ruleDraft.replacement.trim();
    if (!source || !replacement || !onAddRule) return;
    onAddRule({ source, replacement, note: '审核台快捷添加' });
    setRuleDraft({ source: '', replacement: '' });
    setRulePopoverOpen(false);
  }, [onAddRule, ruleDraft.replacement, ruleDraft.source]);

  const handleRowToggleTagPicker = useCallback((beatId: string) => {
    setTagPickerBeatId((prev) => (prev === beatId ? null : beatId));
  }, []);

  const handleRowPickTag = useCallback(
    (beatId: string, snippet: string) => {
      const beat = draftBeatsRef.current.find((b) => b.beat_id === beatId);
      if (beat) insertTtsTag(beat, snippet);
    },
    [insertTtsTag]
  );

  const handleRowRegenerate = useCallback(
    (beatId: string) => {
      stopPreviewAudio();
      setRegenerateTarget(beatId);
    },
    [stopPreviewAudio]
  );

  const stageProgressRatio =
    totalSimDurationMs > 0 && currentVideoSegment
      ? Math.min(
          1,
          Math.max(
            0,
            (videoTimeMs - currentVideoSegment.startMs) /
              Math.max(1, currentVideoSegment.totalBeatMs)
          )
        )
      : 0;

  const getMotionStyle = (motion: CameraMotion, progress: number): React.CSSProperties => {
    if (motion === 'zoom_in') {
      const s = 1 + 0.14 * progress;
      return { transform: `scale(${s.toFixed(3)})` };
    }
    if (motion === 'zoom_out') {
      const s = 1.14 - 0.14 * progress;
      return { transform: `scale(${s.toFixed(3)})` };
    }
    if (motion === 'pan_down') {
      const y = 16 - 32 * progress;
      return { transform: `scale(1.12) translateY(${y.toFixed(1)}px)` };
    }
    if (motion === 'pan_up') {
      const y = -16 + 32 * progress;
      return { transform: `scale(1.12) translateY(${y.toFixed(1)}px)` };
    }
    // Patch v4.28：横向扫镜（左右横扫）预览。
    if (motion === 'pan_right') {
      const x = -16 + 32 * progress;
      return { transform: `scale(1.12) translateX(${x.toFixed(1)}px)` };
    }
    if (motion === 'pan_left') {
      const x = 16 - 32 * progress;
      return { transform: `scale(1.12) translateX(${x.toFixed(1)}px)` };
    }
    return { transform: 'scale(1)' };
  };

  /* ------------------------------------------------------------------
   * Patch v4.1 Patch 21：按步向后级联清理（内联确认，不用 window.confirm）
   * ---------------------------------------------------------------- */
  const resetAffectedStages = useMemo(() => {
    if (!resetTarget) return [] as StageId[];
    const index = STAGE_SEQUENCE.indexOf(resetTarget);
    return index < 0 ? [] : STAGE_SEQUENCE.slice(index);
  }, [resetTarget]);

  const resetAffectedCodes = useMemo(
    () =>
      resetAffectedStages.map((stageId) => {
        const found = episode.stages.find((item) => item.id === stageId);
        return found ? `${found.code} ${found.label}` : stageId;
      }),
    [episode.stages, resetAffectedStages]
  );

  const resetStageLabel = (stageId: StageId): string => {
    const found = episode.stages.find((item) => item.id === stageId);
    return found ? `${found.code} ${found.label}` : stageId;
  };

  const handleConfirmReset = useCallback(async () => {
    if (!resetTarget || !onResetFromStage) return;
    setResetBusy(true);
    try {
      await onResetFromStage(episode.episode_id, resetTarget, resetIncludeHuman);
      setResetTarget(null);
      setResetIncludeHuman(false);
    } finally {
      setResetBusy(false);
    }
  }, [episode.episode_id, onResetFromStage, resetIncludeHuman, resetTarget]);

  /** Patch v4.11：确认清理过程文件（只留成片）。 */
  const handleConfirmCleanup = useCallback(async () => {
    if (!onCleanupIntermediates) return;
    setCleanupBusy(true);
    try {
      const ok = await onCleanupIntermediates(episode.episode_id);
      if (ok) setCleanupConfirm(false);
    } finally {
      setCleanupBusy(false);
    }
  }, [episode.episode_id, onCleanupIntermediates]);

  /** Patch v4.12：「重配此句」按钮的可用条件——S5 已完成、未归档、非运行中且回调就绪。 */
  const regenerateEnabled =
    isTtsReady &&
    !episode.archived &&
    episode.status !== 'running' &&
    episode.status !== 'queued' &&
    !!onRegenerateBeatTts;

  /** Patch v4.13：重配弹窗里展示的「这一句」信息。 */
  const regeneratePreview = useMemo(() => {
    if (!regenerateTarget) return null;
    const beat =
      draftBeatsRef.current.find((b) => b.beat_id === regenerateTarget) ??
      draftBeats.find((b) => b.beat_id === regenerateTarget);
    if (!beat) return null;
    const voice = beatVoiceInfo(beat);
    return {
      narrationText: beat.narration_text ?? '',
      ttsText: beat.tts_text ?? '',
      role: (beat.speaker_role ?? '').trim() || voice.label,
      voice: voice.voice,
      speed: voice.speed,
      speedOverridden: voice.speedOverridden,
      pauseAfterMs: beat.pause_after_ms ?? 0,
    };
  }, [regenerateTarget, draftBeats]);

  /** Patch v4.13：重配弹窗按 Esc 关闭（合成中锁定，防止半途改目标）。 */
  useEffect(() => {
    if (!regenerateTarget) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      if (regenerateBusy) return;
      setRegenerateTarget(null);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [regenerateTarget, regenerateBusy]);

  /** Patch v4.12：确认单句重配；rerunFromS6=true 时后端顺带提交从 S6 出片的任务。 */
  const handleConfirmRegenerate = useCallback(
    async (rerunFromS6: boolean) => {
      if (!regenerateTarget || !onRegenerateBeatTts) return;
      const draft = draftBeatsRef.current.find((b) => b.beat_id === regenerateTarget);
      if (!draft) {
        setSaveHint(`找不到「${regenerateTarget}」的草稿，无法重配`);
        return;
      }
      if ((draft.narration_text ?? '').trim().length < 2) {
        setSaveHint(`「${regenerateTarget}」的字幕原文为空或不足 2 字，请先补齐再重配`);
        return;
      }
      setSaveHint('');
      setRegenerateBusy(true);
      try {
        const result = await onRegenerateBeatTts(
          episode.episode_id,
          regenerateTarget,
          draft,
          rerunFromS6
        );
        if (!result) return; // 错误提示已在 App 层 reportError 弹出
        // Patch v4.12：只把这一句换成后端最新状态（含新的 audio_duration_ms），
        // 其余句子保留用户本地草稿，避免冲掉别的句子上尚未保存的改动。
        const serverBeat = result.beats.find((b) => b.beat_id === regenerateTarget);
        const mergedDraft = draftBeatsRef.current.map((b) =>
          b.beat_id === regenerateTarget && serverBeat ? { ...b, ...serverBeat } : b
        );
        draftBeatsRef.current = mergedDraft;
        setDraftBeats(mergedDraft);
        // 后端返回的 beats 即最新已落盘基准：若除本句外仍有差异，说明别的句子还有
        // 未保存改动，必须保持 dirty，否则后台回填会把那些改动覆盖掉。
        const otherPending = hasDraftChanges(mergedDraft, result.beats, regenerateTarget);
        if (otherPending) {
          tableDirtyRef.current = true;
          tableDirtyEpisodeRef.current = episode.episode_id;
          setTableDirty(true);
        } else {
          tableDirtyRef.current = false;
          tableDirtyEpisodeRef.current = '';
          setTableDirty(false);
          pendingRef.current = null;
        }
        setAudioRevision((v) => v + 1);
        setRegenerateTarget(null);
        stopPreviewAudio();
        if (!rerunFromS6) {
          // 音频时长已变，旧时间轴失效：标记需要从 S6 重建（点 S7 时会自动升级到 S6）。
          setNeedsTimelineRebuild(true);
          setRerunNotice(
            `「${regenerateTarget}」音频已更新，可直接从 Stage 6 重跑出新成片`
          );
        }
      } finally {
        setRegenerateBusy(false);
      }
    },
    [
      episode.episode_id,
      onRegenerateBeatTts,
      regenerateTarget,
      stopPreviewAudio,
    ]
  );

  /**
   * Patch v4.35：审核台结果条候选。
   *
   * 以前是 6~8 条并列 Banner 同时占屏，把表格挤到屏幕外；现在收敛成
   * 「错误 → 提示 → 成功」排序、最多同时显示 2 条，且每条都能手动关掉
   * （关掉的记在 dismissedNotices 里，不会再冒出来）。
   */
  const scriptNotices: Array<{
    key: string;
    tone: 'error' | 'success' | 'warn';
    node: React.ReactNode;
  }> = [];
  if (autoPacingError) {
    scriptNotices.push({
      key: 'autoPacingError',
      tone: 'error',
      node: <span>{autoPacingError}</span>,
    });
  }
  if (autoMotionError) {
    scriptNotices.push({
      key: 'autoMotionError',
      tone: 'error',
      node: <span>{autoMotionError}</span>,
    });
  }
  if (bgmError) {
    scriptNotices.push({ key: 'bgmError', tone: 'error', node: <span>{bgmError}</span> });
  }
  if (saveHint) {
    scriptNotices.push({ key: 'saveHint', tone: 'warn', node: <span>{saveHint}</span> });
  }
  if (multiPanelHint) {
    scriptNotices.push({
      key: 'multiPanelHint',
      tone: 'warn',
      node: <span>{multiPanelHint}</span>,
    });
  }
  // Patch v4.53：校正有失败批次 → 单独一条告警。
  // 结果条最多同时显示 2 条，所以放在成功摘要**之前**，保证失败告警一定看得到。
  if (calibrateFailures && calibrateFailures.count > 0) {
    scriptNotices.push({
      key: 'calibrateFailures',
      tone: 'warn',
      node: (
        <span>
          ⚠ AI 一键校正有 {calibrateFailures.count} 幕失败：
          {calibrateFailures.errors[0] ?? '（后端未给出原因）'}
          {calibrateFailures.errors.length > 1
            ? `（另有 ${calibrateFailures.errors.length - 1} 条失败原因）`
            : ''}
          ，这些幕没有写入校正结果，请人工复核。
        </span>
      ),
    });
  }
  // Patch v4.47：AI 一键校正结果（成功提示同时出现在浮层内与这条全局结果条）。
  // 放在成功组最前面：结果条最多同时显示 2 条，校正提示是用户最需要看到的那条。
  if (calibrateSummary) {
    scriptNotices.push({
      key: 'calibrateSummary',
      tone: 'success',
      node: (
        <>
          <p>{calibrateSummary}</p>
          {/* Patch v4.47b：按实际改动类型分流——配音相关改动走 S5（蓝色），仅时间轴改动走 S6（0 TTS 费用），无改动不渲染。 */}
          {calibrateRerunStage === 's5_tts' && (
            <button
              type="button"
              disabled={rerunningStage !== null}
              onClick={() => void handleStageRerunClick('s5_tts')}
              className="mt-1.5 inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded hover:bg-blue-700 transition-colors cursor-pointer disabled:opacity-50"
            >
              {rerunningStage === 's5_tts' ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Volume2 className="w-3.5 h-3.5" />
              )}
              立即从 S5 重跑配音并出片
            </button>
          )}
          {calibrateRerunStage === 's6_timeline' && (
            <button
              type="button"
              disabled={rerunningStage !== null}
              onClick={() => void handleStageRerunClick('s6_timeline')}
              className="mt-1.5 inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-emerald-600 rounded hover:bg-emerald-700 transition-colors cursor-pointer disabled:opacity-50"
            >
              {rerunningStage === 's6_timeline' ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Film className="w-3.5 h-3.5" />
              )}
              立即从 S6 重跑成片（0 TTS 费用）
            </button>
          )}
          {/* Patch v4.49：一键定位本轮被 AI 改动的句子（切筛选 + 展开命中的幕）。 */}
          {aiCalibratedBeatIds.size > 0 && (
            <button
              type="button"
              onClick={() => handleSelectScriptFilter('ai_calibrated')}
              className="mt-1.5 ml-2 inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-violet-700 bg-violet-50 border border-violet-200 rounded hover:bg-violet-100 transition-colors cursor-pointer"
            >
              只看 AI 改动的 {aiCalibratedBeatIds.size} 句
            </button>
          )}
        </>
      ),
    });
  }
  if (autoPacingSummary) {
    scriptNotices.push({
      key: 'autoPacingSummary',
      tone: 'success',
      node: autoPacingSummary.updated_count > 0 ? (
        <>
          <p>
            自动节奏留白完成：共调整 {autoPacingSummary.updated_count} 处停顿（跨幕{' '}
            {autoPacingSummary.scene_end_count} / 转折 {autoPacingSummary.turn_count} / 换气{' '}
            {autoPacingSummary.breath_count} / 切分镜{' '}
            {autoPacingSummary.panel_switch_count ?? 0}），已同步{' '}
            {autoPacingSummary.audio_manifest_synced} 条音频清单。可直接从 S6 重跑，无需重跑 S5
            配音。
          </p>
          {/* Patch v4.8：一键从 S6 重跑成片（只重建时间轴，0 TTS 费用），避免用户手点步骤条又吃到旧停顿。 */}
          <button
            type="button"
            disabled={rerunningStage !== null}
            onClick={() => void handleStageRerunClick('s6_timeline')}
            className="mt-1.5 inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-emerald-600 rounded hover:bg-emerald-700 transition-colors cursor-pointer disabled:opacity-50"
          >
            {rerunningStage === 's6_timeline' ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Film className="w-3.5 h-3.5" />
            )}
            立即从 S6 重跑成片（0 TTS 费用）
          </button>
        </>
      ) : (
        <p>自动节奏留白检查完成：现有停顿已符合叙事节奏规则，未做调整。</p>
      ),
    });
  }
  if (autoMotionSummary) {
    scriptNotices.push({
      key: 'autoMotionSummary',
      tone: 'success',
      node: autoMotionSummary.updated_count > 0 ? (
        <>
          <p>
            自动分配动效完成：共调整 {autoMotionSummary.updated_count} 处（横扫{' '}
            {autoMotionSummary.wide_pan_count} / 推拉 {autoMotionSummary.push_pull_count} / 静止{' '}
            {autoMotionSummary.static_count} / 震动 {autoMotionSummary.shake_count}），重跑
            S6~S7 即可生效，无需重跑配音。
          </p>
          <button
            type="button"
            disabled={rerunningStage !== null}
            onClick={() => void handleStageRerunClick('s6_timeline')}
            className="mt-1.5 inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-emerald-600 rounded hover:bg-emerald-700 transition-colors cursor-pointer disabled:opacity-50"
          >
            {rerunningStage === 's6_timeline' ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Film className="w-3.5 h-3.5" />
            )}
            立即从 S6 重跑成片（0 TTS 费用）
          </button>
        </>
      ) : (
        <p>自动分配动效检查完成：现有运镜已符合分配规则，未做调整。</p>
      ),
    });
  }
  if (bgmHint) {
    scriptNotices.push({ key: 'bgmHint', tone: 'success', node: <span>{bgmHint}</span> });
  }

  return {
    sfxLibrary,
    activeTab,
    setActiveTab,
    storyboardDefaultAppliedRef,
    brandingOptions,
    coverOverrideDraft,
    setCoverOverrideDraft,
    brandingSaving,
    setBrandingSaving,
    brandingSavedAt,
    setBrandingSavedAt,
    brandingError,
    setBrandingError,
    autoPacingLoading,
    setAutoPacingLoading,
    autoPacingSummary,
    setAutoPacingSummary,
    autoPacingError,
    setAutoPacingError,
    autoMotionLoading,
    setAutoMotionLoading,
    autoMotionSummary,
    setAutoMotionSummary,
    autoMotionError,
    setAutoMotionError,
    persistRenderOptions,
    handleRunAutoPacing,
    handleRunAutoMotions,
    sceneStoryboard,
    setSceneStoryboard,
    bgmLibrary,
    setBgmLibrary,
    bgmDrawerOpen,
    setBgmDrawerOpen,
    suggestBgmLoading,
    setSuggestBgmLoading,
    sceneBgmSavingId,
    setSceneBgmSavingId,
    bgmHint,
    setBgmHint,
    bgmError,
    setBgmError,
    persistSceneBgm,
    handleSuggestBgm,
    storyboardSceneCount,
    setStoryboardSceneCount,
    selectedPanelId,
    setSelectedPanelId,
    showFocusOverlay,
    setShowFocusOverlay,
    visionEditOpen,
    setVisionEditOpen,
    visionDraftSummary,
    setVisionDraftSummary,
    visionDraftDialogues,
    setVisionDraftDialogues,
    visionSaving,
    setVisionSaving,
    draftBeats,
    setDraftBeats,
    compressingSceneId,
    setCompressingSceneId,
    handleCompressMontage,
    storyboardScenes,
    beatSceneGroups,
    tableDirty,
    setTableDirty,
    expandedSceneKeys,
    setExpandedSceneKeys,
    savingBeats,
    setSavingBeats,
    characterCheckBusy,
    setCharacterCheckBusy,
    saveHint,
    setSaveHint,
    multiPanelHint,
    setMultiPanelHint,
    ownSfxLibrary,
    setOwnSfxLibrary,
    scriptQuery,
    setScriptQuery,
    scriptFilter,
    setScriptFilter,
    batchMenuOpen,
    setBatchMenuOpen,
    rulePopoverOpen,
    setRulePopoverOpen,
    ruleDraft,
    setRuleDraft,
    dismissedNotices,
    setDismissedNotices,
    charPrompt,
    setCharPrompt,
    charSyncChoices,
    setCharSyncChoices,
    playingBeatId,
    setPlayingBeatId,
    aiCalibratedBeatIds,
    setAiCalibratedBeatIds,
    auditionBusyBeatId,
    setAuditionBusyBeatId,
    previewBlobUrlRef,
    seriesTts,
    setSeriesTts,
    voiceOptions,
    setVoiceOptions,
    resetTarget,
    setResetTarget,
    resetIncludeHuman,
    setResetIncludeHuman,
    resetBusy,
    setResetBusy,
    cleanupConfirm,
    setCleanupConfirm,
    cleanupBusy,
    setCleanupBusy,
    pipelineCollapsed,
    setPipelineCollapsed,
    brandingCollapsed,
    setBrandingCollapsed,
    regenerateTarget,
    setRegenerateTarget,
    regenerateBusy,
    setRegenerateBusy,
    audioRevision,
    setAudioRevision,
    audioElRef,
    tagPickerBeatId,
    setTagPickerBeatId,
    ttsTextareaRefs,
    ttsSelections,
    needsTimelineRebuild,
    setNeedsTimelineRebuild,
    rerunningStage,
    setRerunningStage,
    pendingRerunChoice,
    setPendingRerunChoice,
    outRerunKind,
    setOutRerunKind,
    rerunNotice,
    setRerunNotice,
    zoomBeatId,
    setZoomBeatId,
    zoomBeat,
    saveStatus,
    setSaveStatus,
    saveMessage,
    setSaveMessage,
    draftBeatsRef,
    pendingRef,
    tableDirtyRef,
    tableDirtyEpisodeRef,
    isPlayingVideo,
    setIsPlayingVideo,
    videoTimeMs,
    setVideoTimeMs,
    isVideoReady,
    epFolderName,
    localOutputPath,
    renderStatus,
    hasFinalVideo,
    hasDraftVideo,
    latestRenderQuality,
    playableQuality,
    isDraftStage,
    previewMode,
    setPreviewMode,
    previewModeTouchedRef,
    videoCacheKey,
    setVideoCacheKey,
    reloadSeriesTts,
    roleNames,
    voiceGroups,
    voiceOptionMap,
    handlePreviewBeatVoice,
    genderForRole,
    speakerRolePatch,
    roleOptionsFor,
    roleSpeedForBeat,
    beatVoiceInfo,
    panelMap,
    panelOptions,
    scopePanelIds,
    sceneOptions,
    sceneKeyOfBeat,
    dirtySceneKeys,
    pipelineNeedsAttention,
    brandingForceOpen,
    togglePipelineCollapsed,
    toggleBrandingCollapsed,
    pipelineSummary,
    isBeatAiCalibrated,
    isBeatMatchingFilter,
    isBeatMatchingQuery,
    scriptFilterState,
    isFilteringBeats,
    visibleSceneGroups,
    handleSelectScriptFilter,
    dirtyBeatCount,
    panelQuery,
    setPanelQuery,
    panelFilter,
    setPanelFilter,
    highlightBeatId,
    setHighlightBeatId,
    panelListRef,
    panelSceneOwner,
    panelBeatsByPanel,
    filteredPanels,
    movePanelSelection,
    jumpToBeatInScript,
    activePanel,
    saveVisionEdit,
    timelineSegments,
    totalSimDurationMs,
    viewerUrl,
    isHttpViewerUrl,
    currentVideoSegment,
    activeSubtitle,
    markTableDirty,
    updateBeatField,
    lockBeatFields,
    bulkBarOpen,
    setBulkBarOpen,
    bulkFind,
    setBulkFind,
    bulkReplace,
    setBulkReplace,
    bulkScope,
    setBulkScope,
    bulkRoleFrom,
    setBulkRoleFrom,
    bulkRoleTo,
    setBulkRoleTo,
    bulkNotice,
    setBulkNotice,
    calibratePanelOpen,
    setCalibratePanelOpen,
    calibrateFields,
    setCalibrateFields,
    calibrateRespectLocks,
    setCalibrateRespectLocks,
    calibrateBusy,
    setCalibrateBusy,
    calibrateNotice,
    setCalibrateNotice,
    calibrateSummary,
    setCalibrateSummary,
    calibrateRerunStage,
    setCalibrateRerunStage,
    calibrateFailures,
    setCalibrateFailures,
    calibrateProgress,
    setCalibrateProgress,
    calibratePollRef,
    pronunciationHits,
    applyBulkReplace,
    applyBulkSpeaker,
    nudgeBeatSpeed,
    focusAfterTag,
    insertTtsTag,
    flushSave,
    updateZoomBeat,
    handleZoomNarrationChange,
    handleZoomRoleChange,
    handleZoomSpeedChange,
    handleZoomSelectBeat,
    handleZoomClose,
    flushSaveRef,
    uniqueBeatId,
    expandSceneKey,
    toggleScene,
    expandAllScenes,
    collapseAllScenes,
    handleAddBeat,
    handleInsertBeat,
    handleDeleteBeat,
    checkCharacters,
    persistBeats,
    handleSaveBeats,
    collectSyncUpdates,
    handleCharPromptSaveAsIs,
    handleCharPromptUnify,
    handleCharPromptCancel,
    hasVoiceRelevantDraftChanges,
    resolveDraftOutStart,
    runStageRerun,
    handleStageRerunClick,
    runCalibrationRequest,
    handleRunCalibrate,
    handleRerunKeepStage,
    handleRerunFromStage5,
    releasePreviewBlobUrl,
    stopPreviewAudio,
    bgmAudioRef,
    bgmPlayingSceneId,
    setBgmPlayingSceneId,
    stopBgmPreview,
    toggleBgmPreview,
    beatHasPendingTtsChange,
    runBeatAudition,
    handlePreviewAudio,
    handleRowChangeText,
    handleRowChangeRole,
    handleRowChangeVoiceOverride,
    handleRowNudgeSpeed,
    handleRowResetSpeed,
    handleRowChangeMotion,
    handleRowChangePause,
    applyPerformancePatch,
    handleRowChangeEmotion,
    handleRowChangeVoiceEffect,
    handleRowChangePitch,
    handleRowResetPerformanceField,
    handleRowChangePanel,
    handleRowChangePanelAt,
    handleRowRemovePanelAt,
    handleRowAddPanelAt,
    handleCollapseToMainPanel,
    handleApplySfxSuggestion,
    handleRemoveSfxTag,
    handleRowChangeScene,
    commitRule,
    handleRowToggleTagPicker,
    handleRowPickTag,
    handleRowRegenerate,
    getMotionStyle,
    resetAffectedStages,
    resetAffectedCodes,
    resetStageLabel,
    handleConfirmReset,
    handleConfirmCleanup,
    regeneratePreview,
    handleConfirmRegenerate,
    scriptNotices,
    previewVoiceSample,
    stopVoiceSample,
    episode,
    sfxLibraryItems,
    seriesId,
    config,
    rules,
    onRerunFromStage,
    onResetFromStage,
    onTogglePanelBlank,
    onUpdatePanelVision,
    onReplaceVisionSpeaker,
    onCropPanelImage,
    onRestorePanelImage,
    onSplitPanelImage,
    onUndoSplitPanels,
    onUpdateBeats,
    onAutoSaveBeats,
    onCheckCharacters,
    onAutoPacing,
    onAutoMotions,
    onAddRule,
    onUpdateEpisodeRenderOptions,
    onExportEpisode,
    onCleanupIntermediates,
    onRegenerateBeatTts,
    onMemoryCommitted,
    onPublishCopyCommitted,
    onNavigateEpisode,
    pipelineForceOpen,
    regenerateEnabled,
    stageProgressRatio,
  };
}

export type StudioController = ReturnType<typeof useStudioController>;
