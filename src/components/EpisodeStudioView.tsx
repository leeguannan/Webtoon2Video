import React, { useMemo } from 'react';
import {
  Archive,
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Clock,
  Download,
  Eye,
  FileText,
  Film,
  FolderOutput,
  HardDrive,
  Loader2,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Search,
  Square,
  Terminal,
  Trash2,
  Volume2,
  X,
  AlertCircle,
  Wand2,
  Music,
  Sparkles,
  Scissors,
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
} from '../types/studio';
import { formatMs, playPreviewTone, resolveSpokenText } from '../utils/pronunciation';
import {
  auditionBeatTts,
  calibrateEpisode,
  compressSceneMontage,
  fetchCalibrateProgress,
  fetchSfxLibrary,
  sfxFileUrl,
} from '../api/studioApi';
import { formatBytes } from '../utils/format';
import { PanelZoomModal, type RoleOption, type SaveStatus } from './PanelZoomModal';
import {
  CUSTOM_VOICE,
  findVoiceOption,
  groupVoices,
  useVoicePreview,
  type VoiceGroup,
} from './VoicePicker';
import { StoryboardEditor } from './StoryboardEditor';
import { TtsTagPicker } from './TtsTagPicker';
import BgmLibraryDrawer from './BgmLibraryDrawer';
import { MemoryConfirmCard } from './MemoryConfirmCard';


import {
  STAGE_NUM_CN,
  rerunRebuildsTimeline,
  DEFAULT_RENDER_OPTIONS,
  EPISODE_OUTRO_OPTIONS,
  CharacterPrompt,
  CHARACTER_FIELD_LABELS,
  CHARACTER_REASON_LABELS,
  CharacterSyncGroup,
  CHARACTER_SYNC_ACTION_LABELS,
  characterSyncActionsFor,
  buildCharacterSyncGroups,
  StudioTab,
  STAGE_SEQUENCE,
  DRAFT_EDITABLE_FIELDS,
  normDraftField,
  hasDraftChanges,
  PAUSE_INSERT_MARKS,
  findSentenceMark,
  MOTION_LABELS,
  RECOMMENDED_MOTIONS,
  motionOptions,
  orderBeatsByScene,
  readCollapsePref,
  writeCollapsePref,
  PIPELINE_COLLAPSE_KEY,
  BRANDING_COLLAPSE_KEY,
  ScriptFilterKey,
  SCRIPT_FILTER_LABELS,
  BULK_ROLE_UNMARKED,
  NARRATOR_ROLE_NAMES,
  isNarratorRole,
  narratorPerformancePatch,
  EMOTION_OPTIONS,
  VOICE_EFFECT_OPTIONS,
  MANUAL_LOCK_LABELS,
  CALIBRATION_FIELD_OPTIONS,
  SCRIPT_FILTER_ORDER,
  TTS_AFFECTING_FIELDS,
  panelThumbUrl,
  genderForRoleOf,
  roleOptionsForBeat,
  roleSpeedForBeatOf,
  beatVoiceInfoBase,
  BeatVoiceInfo,
  beatVoiceInfoOf,
  playSfxPreview,
  speakerRolePatchOf,
  EMPTY_SCENES,
  INLINE_SFX_TAG_PATTERN,
  inlineSfxKeys,
} from './studio/studioHelpers';
import { ScriptBeatRow } from './studio/ScriptBeatRow';
import { CharacterSyncModal } from './studio/CharacterSyncModal';
import { PanelsTab } from './studio/PanelsTab';
import { PreviewTab } from './studio/PreviewTab';
import { ScriptReviewTab, ScriptReviewTable } from './studio/ScriptReviewTab';
import { TimelineTab } from './studio/TimelineTab';
import {
  useStudioController,
  type EpisodeStudioViewProps,
} from './studio/useStudioController';
const EpisodeStudioViewImpl: React.FC<EpisodeStudioViewProps> = (props) => {
  const s = useStudioController(props);
  // charPrompt 保留为本地 const，以维持原闭包内的 null-narrowing（等价于拆分前）。
  const { charPrompt, setCharPrompt } = s;
  const scriptToolbarProps = useMemo(
    () => ({
      activeTab: s.activeTab,
      applyBulkReplace: s.applyBulkReplace,
      applyBulkSpeaker: s.applyBulkSpeaker,
      autoMotionLoading: s.autoMotionLoading,
      autoPacingLoading: s.autoPacingLoading,
      batchMenuOpen: s.batchMenuOpen,
      bulkBarOpen: s.bulkBarOpen,
      bulkFind: s.bulkFind,
      bulkNotice: s.bulkNotice,
      bulkReplace: s.bulkReplace,
      bulkRoleFrom: s.bulkRoleFrom,
      bulkRoleTo: s.bulkRoleTo,
      bulkScope: s.bulkScope,
      calibrateBusy: s.calibrateBusy,
      calibrateFields: s.calibrateFields,
      calibrateNotice: s.calibrateNotice,
      calibratePanelOpen: s.calibratePanelOpen,
      calibrateRespectLocks: s.calibrateRespectLocks,
      characterCheckBusy: s.characterCheckBusy,
      collapseAllScenes: s.collapseAllScenes,
      commitRule: s.commitRule,
      config: s.config,
      dirtyBeatCount: s.dirtyBeatCount,
      expandAllScenes: s.expandAllScenes,
      handleAddBeat: s.handleAddBeat,
      handleCollapseToMainPanel: s.handleCollapseToMainPanel,
      handleRunAutoMotions: s.handleRunAutoMotions,
      handleRunAutoPacing: s.handleRunAutoPacing,
      handleRunCalibrate: s.handleRunCalibrate,
      handleSaveBeats: s.handleSaveBeats,
      handleSelectScriptFilter: s.handleSelectScriptFilter,
      handleSuggestBgm: s.handleSuggestBgm,
      jumpToBeatInScript: s.jumpToBeatInScript,
      onAddRule: s.onAddRule,
      onAutoMotions: s.onAutoMotions,
      onAutoPacing: s.onAutoPacing,
      pronunciationHits: s.pronunciationHits,
      roleNames: s.roleNames,
      ruleDraft: s.ruleDraft,
      rulePopoverOpen: s.rulePopoverOpen,
      savingBeats: s.savingBeats,
      scriptFilter: s.scriptFilter,
      scriptFilterState: s.scriptFilterState,
      scriptQuery: s.scriptQuery,
      setBatchMenuOpen: s.setBatchMenuOpen,
      setBgmDrawerOpen: s.setBgmDrawerOpen,
      setBulkBarOpen: s.setBulkBarOpen,
      setBulkFind: s.setBulkFind,
      setBulkReplace: s.setBulkReplace,
      setBulkRoleFrom: s.setBulkRoleFrom,
      setBulkRoleTo: s.setBulkRoleTo,
      setBulkScope: s.setBulkScope,
      setCalibrateFields: s.setCalibrateFields,
      setCalibratePanelOpen: s.setCalibratePanelOpen,
      setCalibrateRespectLocks: s.setCalibrateRespectLocks,
      setRuleDraft: s.setRuleDraft,
      setRulePopoverOpen: s.setRulePopoverOpen,
      setScriptQuery: s.setScriptQuery,
      suggestBgmLoading: s.suggestBgmLoading,
    }),
    [s.activeTab, s.applyBulkReplace, s.applyBulkSpeaker, s.autoMotionLoading, s.autoPacingLoading, s.batchMenuOpen, s.bulkBarOpen, s.bulkFind, s.bulkNotice, s.bulkReplace, s.bulkRoleFrom, s.bulkRoleTo, s.bulkScope, s.calibrateBusy, s.calibrateFields, s.calibrateNotice, s.calibratePanelOpen, s.calibrateRespectLocks, s.characterCheckBusy, s.collapseAllScenes, s.commitRule, s.config, s.dirtyBeatCount, s.expandAllScenes, s.handleAddBeat, s.handleCollapseToMainPanel, s.handleRunAutoMotions, s.handleRunAutoPacing, s.handleRunCalibrate, s.handleSaveBeats, s.handleSelectScriptFilter, s.handleSuggestBgm, s.jumpToBeatInScript, s.onAddRule, s.onAutoMotions, s.onAutoPacing, s.pronunciationHits, s.roleNames, s.ruleDraft, s.rulePopoverOpen, s.savingBeats, s.scriptFilter, s.scriptFilterState, s.scriptQuery, s.setBatchMenuOpen, s.setBgmDrawerOpen, s.setBulkBarOpen, s.setBulkFind, s.setBulkReplace, s.setBulkRoleFrom, s.setBulkRoleTo, s.setBulkScope, s.setCalibrateFields, s.setCalibratePanelOpen, s.setCalibrateRespectLocks, s.setRuleDraft, s.setRulePopoverOpen, s.setScriptQuery, s.suggestBgmLoading],
  );

  const scriptTableProps = useMemo(
    () => ({
      sfxLibrary: s.sfxLibrary,
      regenerateEnabled: s.regenerateEnabled,
      activeTab: s.activeTab,
      auditionBusyBeatId: s.auditionBusyBeatId,
      bgmLibrary: s.bgmLibrary,
      bgmPlayingSceneId: s.bgmPlayingSceneId,
      compressingSceneId: s.compressingSceneId,
      config: s.config,
      dirtySceneKeys: s.dirtySceneKeys,
      expandedSceneKeys: s.expandedSceneKeys,
      handleApplySfxSuggestion: s.handleApplySfxSuggestion,
      handleCompressMontage: s.handleCompressMontage,
      handleDeleteBeat: s.handleDeleteBeat,
      handleInsertBeat: s.handleInsertBeat,
      handlePreviewAudio: s.handlePreviewAudio,
      handlePreviewBeatVoice: s.handlePreviewBeatVoice,
      handleRemoveSfxTag: s.handleRemoveSfxTag,
      handleRowAddPanelAt: s.handleRowAddPanelAt,
      handleRowChangeEmotion: s.handleRowChangeEmotion,
      handleRowChangeMotion: s.handleRowChangeMotion,
      handleRowChangePanel: s.handleRowChangePanel,
      handleRowChangePanelAt: s.handleRowChangePanelAt,
      handleRowChangePause: s.handleRowChangePause,
      handleRowChangePitch: s.handleRowChangePitch,
      handleRowChangeRole: s.handleRowChangeRole,
      handleRowChangeScene: s.handleRowChangeScene,
      handleRowChangeText: s.handleRowChangeText,
      handleRowChangeVoiceEffect: s.handleRowChangeVoiceEffect,
      handleRowChangeVoiceOverride: s.handleRowChangeVoiceOverride,
      handleRowNudgeSpeed: s.handleRowNudgeSpeed,
      handleRowPickTag: s.handleRowPickTag,
      handleRowRegenerate: s.handleRowRegenerate,
      handleRowRemovePanelAt: s.handleRowRemovePanelAt,
      handleRowResetPerformanceField: s.handleRowResetPerformanceField,
      handleRowResetSpeed: s.handleRowResetSpeed,
      handleRowToggleTagPicker: s.handleRowToggleTagPicker,
      isBeatAiCalibrated: s.isBeatAiCalibrated,
      isFilteringBeats: s.isFilteringBeats,
      panelMap: s.panelMap,
      panelOptions: s.panelOptions,
      persistSceneBgm: s.persistSceneBgm,
      playingBeatId: s.playingBeatId,
      roleNames: s.roleNames,
      rules: s.rules,
      sceneBgmSavingId: s.sceneBgmSavingId,
      sceneOptions: s.sceneOptions,
      scopePanelIds: s.scopePanelIds,
      scriptFilter: s.scriptFilter,
      scriptQuery: s.scriptQuery,
      seriesTts: s.seriesTts,
      setScriptFilter: s.setScriptFilter,
      setScriptQuery: s.setScriptQuery,
      setZoomBeatId: s.setZoomBeatId,
      tagPickerBeatId: s.tagPickerBeatId,
      toggleBgmPreview: s.toggleBgmPreview,
      toggleScene: s.toggleScene,
      ttsSelections: s.ttsSelections,
      ttsTextareaRefs: s.ttsTextareaRefs,
      visibleSceneGroups: s.visibleSceneGroups,
      voiceGroups: s.voiceGroups,
      voiceOptionMap: s.voiceOptionMap,
      voiceOptions: s.voiceOptions,
    }),
    [s.activeTab, s.auditionBusyBeatId, s.bgmLibrary, s.bgmPlayingSceneId, s.compressingSceneId, s.config, s.dirtySceneKeys, s.expandedSceneKeys, s.handleApplySfxSuggestion, s.handleCompressMontage, s.handleDeleteBeat, s.handleInsertBeat, s.handlePreviewAudio, s.handlePreviewBeatVoice, s.handleRemoveSfxTag, s.handleRowAddPanelAt, s.handleRowChangeEmotion, s.handleRowChangeMotion, s.handleRowChangePanel, s.handleRowChangePanelAt, s.handleRowChangePause, s.handleRowChangePitch, s.handleRowChangeRole, s.handleRowChangeScene, s.handleRowChangeText, s.handleRowChangeVoiceEffect, s.handleRowChangeVoiceOverride, s.handleRowNudgeSpeed, s.handleRowPickTag, s.handleRowRegenerate, s.handleRowRemovePanelAt, s.handleRowResetPerformanceField, s.handleRowResetSpeed, s.handleRowToggleTagPicker, s.isBeatAiCalibrated, s.isFilteringBeats, s.panelMap, s.panelOptions, s.persistSceneBgm, s.playingBeatId, s.roleNames, s.rules, s.sceneBgmSavingId, s.sceneOptions, s.scopePanelIds, s.scriptFilter, s.scriptQuery, s.seriesTts, s.setScriptFilter, s.setScriptQuery, s.setZoomBeatId, s.tagPickerBeatId, s.toggleBgmPreview, s.toggleScene, s.ttsSelections, s.ttsTextareaRefs, s.visibleSceneGroups, s.voiceGroups, s.voiceOptionMap, s.voiceOptions, s.regenerateEnabled, s.sfxLibrary],
  );

  const panelsTabProps = useMemo(
    () => ({
      activePanel: s.activePanel,
      activeTab: s.activeTab,
      config: s.config,
      episode: s.episode,
      filteredPanels: s.filteredPanels,
      jumpToBeatInScript: s.jumpToBeatInScript,
      movePanelSelection: s.movePanelSelection,
      onTogglePanelBlank: s.onTogglePanelBlank,
      onUpdatePanelVision: s.onUpdatePanelVision,
      panelBeatsByPanel: s.panelBeatsByPanel,
      panelFilter: s.panelFilter,
      panelListRef: s.panelListRef,
      panelQuery: s.panelQuery,
      panelSceneOwner: s.panelSceneOwner,
      roleNames: s.roleNames,
      saveVisionEdit: s.saveVisionEdit,
      setPanelFilter: s.setPanelFilter,
      setPanelQuery: s.setPanelQuery,
      setSelectedPanelId: s.setSelectedPanelId,
      setShowFocusOverlay: s.setShowFocusOverlay,
      setVisionDraftDialogues: s.setVisionDraftDialogues,
      setVisionDraftSummary: s.setVisionDraftSummary,
      setVisionEditOpen: s.setVisionEditOpen,
      showFocusOverlay: s.showFocusOverlay,
      visionDraftDialogues: s.visionDraftDialogues,
      visionDraftSummary: s.visionDraftSummary,
      visionEditOpen: s.visionEditOpen,
      visionSaving: s.visionSaving,
      onCropPanelImage: s.onCropPanelImage,
      onRestorePanelImage: s.onRestorePanelImage,
      onSplitPanelImage: s.onSplitPanelImage,
      onUndoSplitPanels: s.onUndoSplitPanels,
      handleStageRerunClick: s.handleStageRerunClick,
    }),
    [s.activePanel, s.activeTab, s.config, s.episode, s.filteredPanels, s.jumpToBeatInScript, s.movePanelSelection, s.onTogglePanelBlank, s.onUpdatePanelVision, s.panelBeatsByPanel, s.panelFilter, s.panelListRef, s.panelQuery, s.panelSceneOwner, s.roleNames, s.saveVisionEdit, s.setPanelFilter, s.setPanelQuery, s.setSelectedPanelId, s.setShowFocusOverlay, s.setVisionDraftDialogues, s.setVisionDraftSummary, s.setVisionEditOpen, s.showFocusOverlay, s.visionDraftDialogues, s.visionDraftSummary, s.visionEditOpen, s.visionSaving, s.onCropPanelImage, s.onRestorePanelImage, s.onSplitPanelImage, s.onUndoSplitPanels, s.handleStageRerunClick],
  );

  const timelineTabProps = useMemo(
    () => ({
      activeTab: s.activeTab,
      episode: s.episode,
      timelineSegments: s.timelineSegments,
      totalSimDurationMs: s.totalSimDurationMs,
    }),
    [s.activeTab, s.episode, s.timelineSegments, s.totalSimDurationMs],
  );

  const previewTabProps = useMemo(
    () => ({
      stageProgressRatio: s.stageProgressRatio,
      activeSubtitle: s.activeSubtitle,
      activeTab: s.activeTab,
      currentVideoSegment: s.currentVideoSegment,
      draftBeats: s.draftBeats,
      episode: s.episode,
      getMotionStyle: s.getMotionStyle,
      handleStageRerunClick: s.handleStageRerunClick,
      hasDraftVideo: s.hasDraftVideo,
      hasFinalVideo: s.hasFinalVideo,
      isDraftStage: s.isDraftStage,
      isPlayingVideo: s.isPlayingVideo,
      isVideoReady: s.isVideoReady,
      localOutputPath: s.localOutputPath,
      onExportEpisode: s.onExportEpisode,
      onPublishCopyCommitted: s.onPublishCopyCommitted,
      onRerunFromStage: s.onRerunFromStage,
      playableQuality: s.playableQuality,
      previewMode: s.previewMode,
      previewModeTouchedRef: s.previewModeTouchedRef,
      rerunningStage: s.rerunningStage,
      resolveDraftOutStart: s.resolveDraftOutStart,
      rules: s.rules,
      setIsPlayingVideo: s.setIsPlayingVideo,
      setPreviewMode: s.setPreviewMode,
      setVideoTimeMs: s.setVideoTimeMs,
      totalSimDurationMs: s.totalSimDurationMs,
      videoCacheKey: s.videoCacheKey,
      videoTimeMs: s.videoTimeMs,
    }),
    [s.activeSubtitle, s.activeTab, s.currentVideoSegment, s.draftBeats, s.episode, s.getMotionStyle, s.handleStageRerunClick, s.hasDraftVideo, s.hasFinalVideo, s.isDraftStage, s.isPlayingVideo, s.isVideoReady, s.localOutputPath, s.onExportEpisode, s.onPublishCopyCommitted, s.onRerunFromStage, s.playableQuality, s.previewMode, s.previewModeTouchedRef, s.rerunningStage, s.resolveDraftOutStart, s.rules, s.setIsPlayingVideo, s.setPreviewMode, s.setVideoTimeMs, s.totalSimDurationMs, s.videoCacheKey, s.videoTimeMs, s.stageProgressRatio],
  );

  const characterSyncModalProps = useMemo(
    () => ({
      charPrompt: charPrompt,
      charSyncChoices: s.charSyncChoices,
      handleCharPromptCancel: s.handleCharPromptCancel,
      handleCharPromptSaveAsIs: s.handleCharPromptSaveAsIs,
      handleCharPromptUnify: s.handleCharPromptUnify,
      setCharPrompt: setCharPrompt,
      setCharSyncChoices: s.setCharSyncChoices,
    }),
    [charPrompt, s.charSyncChoices, s.handleCharPromptCancel, s.handleCharPromptSaveAsIs, s.handleCharPromptUnify, setCharPrompt, s.setCharSyncChoices],
  );


  return (
    <div className="space-y-6">
      {/* Patch v4.57：单话记忆确认卡（S4 出稿先 pending，人工确认才入库）。
          Patch v4.57.1：未出 S4 剧本的话次不挂卡——既不请求也不显示空红框。 */}
      {s.episode.beats.length > 0 ||
      s.episode.memory_status === 'pending' ||
      s.episode.memory_status === 'confirmed' ? (
        <MemoryConfirmCard
          episodeId={s.episode.episode_id}
          onCommitted={s.onMemoryCommitted}
          onNavigateNext={s.onNavigateEpisode}
          // Patch v4.72：同话「清理重置 S4」或「重跑 S4」后让记忆卡自动重拉。
          // 记忆状态 / 剧本条数 / S4 阶段状态任一变化都说明后端产物已变；
          // 带上 episode_id 保证切话时也一定触发。
          refreshKey={`${s.episode.episode_id}:${s.episode.memory_status}:${
            s.episode.beats.length
          }:${
            s.episode.stages.find((item) => item.id === 's4_scriptwriter')?.status ?? 'none'
          }`}
        />
      ) : null}
      {/* 8-Step Interactive Pipeline Stepper */}
      <section className="bg-white border border-slate-200 rounded-xl p-5">
        <div
          className={`flex flex-col sm:flex-row sm:items-center justify-between gap-3 ${
            s.pipelineCollapsed && !s.pipelineForceOpen ? '' : 'mb-4'
          }`}
        >
          <div>
            <h2 className="text-sm font-semibold text-slate-900">
              流水线执行状态与断点重跑（manifest.json）
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              点击「从此步重跑」或「向后清理」都会先清空该步及全部下游旧产物与完成标记，保证状态与真实成片一致。
            </p>
          </div>
          {/* Patch v4.35：窄视口（1280）下允许换行，且按钮文字不折行。 */}
          <div className="flex flex-wrap items-center gap-3 text-xs font-mono-tabular text-slate-500">
            <span className="whitespace-nowrap">
              {s.episode.episode_id} · 总时长{' '}
              {s.totalSimDurationMs > 0 ? formatMs(s.totalSimDurationMs) : '未合成'}
            </span>
            {/* Patch v4.13：原漫链接。只渲染 http/https 外链；local:// 目录导入只给标签。 */}
            {s.viewerUrl && s.isHttpViewerUrl ? (
              <a
                href={s.viewerUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:border-slate-400 hover:text-slate-900"
              >
                <Eye size={12} />
                查看原漫
              </a>
            ) : s.viewerUrl ? (
              <span className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-slate-50 px-2 py-1 text-[11px] text-slate-500">
                <FolderOutput size={12} />
                本地目录导入
              </span>
            ) : null}
            {/* Patch v4.35：折叠开关——把首屏垂直空间还给分镜与审核表。 */}
            <button
              type="button"
              onClick={s.togglePipelineCollapsed}
              aria-label={s.pipelineCollapsed ? '展开流水线' : '收起流水线'}
              title={
                s.pipelineCollapsed
                  ? '展开流水线（显示各阶段状态与重跑入口）'
                  : '收起流水线，只留一行摘要'
              }
              className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:border-slate-400 hover:text-slate-900"
            >
              {s.pipelineCollapsed ? (
                <ChevronDown className="w-3 h-3" />
              ) : (
                <ChevronRight className="w-3 h-3" />
              )}
              {s.pipelineCollapsed ? '展开' : '收起'}
            </button>
          </div>
        </div>

        {s.pipelineCollapsed && !s.pipelineForceOpen ? (
          /* Patch v4.35：折叠态的一行摘要（EP / 阶段总览 / 总时长 / 封页状态）。 */
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2 text-xs text-slate-600">
            <span className="font-mono-tabular font-semibold text-slate-800">
              {s.episode.episode_id}
            </span>
            <span className="text-slate-300">·</span>
            <span>
              {s.pipelineSummary.done}/{s.pipelineSummary.total} 阶段完成
            </span>
            {s.pipelineSummary.running > 0 && (
              <>
                <span className="text-slate-300">·</span>
                <span className="text-blue-600">{s.pipelineSummary.running} 个执行中</span>
              </>
            )}
            {s.pipelineSummary.failed > 0 && (
              <>
                <span className="text-slate-300">·</span>
                <span className="text-red-600">{s.pipelineSummary.failed} 个失败</span>
              </>
            )}
            <span className="text-slate-300">·</span>
            <span className="font-mono-tabular">
              总时长 {s.totalSimDurationMs > 0 ? formatMs(s.totalSimDurationMs) : '未合成'}
            </span>
            <span className="text-slate-300">·</span>
            <span>封页 {s.brandingOptions.cover_enabled ? '开' : '关'}</span>
            <button
              type="button"
              onClick={s.togglePipelineCollapsed}
              className="ml-auto inline-flex items-center gap-1 rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:border-slate-400 hover:text-slate-900"
            >
              <ChevronDown className="w-3 h-3" />
              展开流水线
            </button>
          </div>
        ) : (
          <>
        <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2.5">
          {s.episode.stages.map((st) => {
            const isDone = st.status === 'done';
            const isRunning = st.status === 'running';
            const isFailed = st.status === 'failed';
            return (
              <div
                key={st.id}
                className={`p-3 rounded-lg border transition-colors flex flex-col justify-between gap-2 ${
                  isRunning
                    ? 'border-blue-500 bg-blue-50/40'
                    : isDone
                    ? 'border-slate-200 bg-slate-50/60'
                    : isFailed
                    ? 'border-red-300 bg-red-50/40'
                    : 'border-slate-200 bg-white opacity-70'
                }`}
              >
                <div className="flex items-center justify-between gap-1">
                  <span className="text-xs font-mono-tabular font-semibold text-slate-700">
                    {st.code}
                  </span>
                  {isRunning ? (
                    <Loader2 className="w-3.5 h-3.5 text-blue-600 animate-spin" />
                  ) : isDone ? (
                    <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
                  ) : isFailed ? (
                    <AlertCircle className="w-3.5 h-3.5 text-red-600" />
                  ) : (
                    <Clock className="w-3.5 h-3.5 text-slate-400" />
                  )}
                </div>

                <div>
                  <div className="text-xs font-medium text-slate-900 truncate">{st.label}</div>
                  <div className="text-[11px] font-mono-tabular text-slate-500 mt-0.5">
                    {st.durationSec !== undefined
                      ? `${st.durationSec.toFixed(1)}s`
                      : isDone
                        ? '已完成'
                        : isFailed
                          ? '失败'
                          : isRunning
                            ? '执行中'
                            : '待执行'}
                  </div>
                </div>

                <div className="flex flex-col gap-1.5">
                  {/* Patch v4.53：阶段卡片按钮语义统一。
                      - S0~S4：沿用「从此步重跑」（不传 toStage，沿用既有 mode 逻辑）；
                      - S5 配音：「重跑此步」——只跑 S5，不自动执行 S6/S7；
                      - S6 时间轴字幕：「重跑此步」——只跑 S6，不自动执行 S7；
                      - S7 合成：「生成正片 (1080p)」/「生成草稿 (540p)」——完整执行 S5→S6→S7。 */}
                  {st.id === 's5_tts' && (
                    <button
                      type="button"
                      disabled={s.rerunningStage !== null}
                      onClick={() => void s.handleStageRerunClick('s5_tts', undefined, 's5_tts')}
                      title="仅重新执行 Stage 5 配音（不自动执行 S6/S7）"
                      className="w-full py-1 px-2 text-[11px] font-medium text-slate-700 bg-white border border-slate-200 rounded hover:border-blue-400 hover:text-blue-600 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      {s.rerunningStage === 's5_tts' ? '正在重跑…' : '重跑此步'}
                    </button>
                  )}
                  {st.id === 's6_timeline' && (
                    <button
                      type="button"
                      disabled={s.rerunningStage !== null}
                      onClick={() =>
                        void s.handleStageRerunClick('s6_timeline', undefined, 's6_timeline')
                      }
                      title="仅重新执行 Stage 6 时间轴字幕（不自动执行 S7）"
                      className="w-full py-1 px-2 text-[11px] font-medium text-slate-700 bg-white border border-slate-200 rounded hover:border-blue-400 hover:text-blue-600 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      {s.rerunningStage === 's6_timeline' ? '正在重跑…' : '重跑此步'}
                    </button>
                  )}
                  {st.id === 's7_renderer' ? (
                    <>
                      {/* Patch v4.53：出片两个入口统一命名，且都完整执行 S5→S6→S7
                          （起点 s5_tts / 终点 s7_renderer），先自动保存草稿并校验角色名。 */}
                      <button
                        type="button"
                        disabled={s.rerunningStage !== null}
                        onClick={() => void s.handleStageRerunClick('s5_tts', undefined, 's7_renderer')}
                        title="自动保存草稿后完整执行 S5 配音 → S6 时间轴字幕 → S7 合成，输出 1080×1920 正式成片"
                        className="w-full py-1 px-2 text-[11px] font-medium text-emerald-700 bg-emerald-50 border border-emerald-200 rounded hover:border-emerald-400 hover:text-emerald-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                      >
                        {s.outRerunKind === 'final' ? '正在出正片…' : '生成正片 (1080p)'}
                      </button>
                      <button
                        type="button"
                        disabled={s.rerunningStage !== null}
                        onClick={() => void s.handleStageRerunClick('s5_tts', 'draft', 's7_renderer')}
                        title="自动保存草稿后完整执行 S5 → S6 → S7，按审片草稿画质出片（540×960 · 15fps），不写入 exports/ 正式目录"
                        className="w-full py-1 px-2 text-[11px] font-medium text-amber-700 bg-amber-50 border border-amber-200 rounded hover:border-amber-400 hover:text-amber-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                      >
                        {s.outRerunKind === 'draft' ? '正在出草稿…' : '生成草稿 (540p)'}
                      </button>
                    </>
                  ) : st.id === 's1_crawler' || st.id === 's2_segmenter' || st.id === 's3_vision' ? (
                    <>
                      {/* Patch v4.70：单话按步推进。
                          - S1：「只跑到切图」= S1→S2 之后就停，让用户先审图；
                          - S2：「重跑此步 (仅切图)」= 只重切，不往下跑 S3；
                          - S3：「运行 S3 识图 / 仅跑本步」= 只跑识图，不往下跑 S4。 */}
                      <button
                        type="button"
                        disabled={s.rerunningStage !== null}
                        onClick={() => void s.handleStageRerunClick(st.id)}
                        className="w-full py-1 px-2 text-[11px] font-medium text-slate-700 bg-white border border-slate-200 rounded hover:border-blue-400 hover:text-blue-600 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                      >
                        {s.rerunningStage === st.id ? '正在重跑…' : '从此步重跑'}
                      </button>
                      {st.id === 's1_crawler' && (
                        <button
                          type="button"
                          disabled={s.rerunningStage !== null}
                          onClick={() =>
                            void s.handleStageRerunClick('s1_crawler', undefined, 's2_segmenter')
                          }
                          title="只执行 S1 采集 → S2 切图，切完就停，等你在「分镜与视觉抽取」里审图后再跑 S3"
                          className="w-full py-1 px-2 text-[11px] font-medium text-amber-700 bg-amber-50 border border-amber-200 rounded hover:border-amber-400 hover:text-amber-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                        >
                          {s.rerunningStage === 's1_crawler' ? '正在切图…' : '只跑到切图'}
                        </button>
                      )}
                      {st.id === 's2_segmenter' && (
                        <button
                          type="button"
                          disabled={s.rerunningStage !== null}
                          onClick={() =>
                            void s.handleStageRerunClick('s2_segmenter', undefined, 's2_segmenter')
                          }
                          title="仅重新执行 Stage 2 切图（不自动执行 S3）"
                          className="w-full py-1 px-2 text-[11px] font-medium text-amber-700 bg-amber-50 border border-amber-200 rounded hover:border-amber-400 hover:text-amber-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                        >
                          {s.rerunningStage === 's2_segmenter' ? '正在切图…' : '重跑此步 (仅切图)'}
                        </button>
                      )}
                      {st.id === 's3_vision' && (
                        <button
                          type="button"
                          disabled={s.rerunningStage !== null}
                          onClick={() =>
                            void s.handleStageRerunClick('s3_vision', undefined, 's3_vision')
                          }
                          title="仅执行 Stage 3 视觉抽取（含超高格切片），不自动执行 S4"
                          className={`w-full py-1 px-2 text-[11px] font-medium border rounded transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
                            isDone
                              ? 'text-slate-700 bg-white border-slate-200 hover:border-blue-400 hover:text-blue-600'
                              : 'text-emerald-700 bg-emerald-50 border-emerald-200 hover:border-emerald-400 hover:text-emerald-800'
                          }`}
                        >
                          {s.rerunningStage === 's3_vision'
                            ? '正在识图…'
                            : isDone
                              ? '仅跑本步 (S3 识图)'
                              : '运行 S3 识图'}
                        </button>
                      )}
                    </>
                  ) : st.id !== 's5_tts' && st.id !== 's6_timeline' ? (
                    <button
                      type="button"
                      disabled={s.rerunningStage !== null}
                      onClick={() => void s.handleStageRerunClick(st.id)}
                      className="w-full py-1 px-2 text-[11px] font-medium text-slate-700 bg-white border border-slate-200 rounded hover:border-blue-400 hover:text-blue-600 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      {s.rerunningStage === st.id ? '正在重跑…' : '从此步重跑'}
                    </button>
                  ) : null}
                  {st.id !== 's0_catalog' && (
                    <button
                      type="button"
                      disabled={isRunning}
                      onClick={() => {
                        s.setResetIncludeHuman(false);
                        s.setResetTarget(st.id);
                      }}
                      className="w-full py-1 px-2 text-[11px] font-medium text-slate-500 bg-white border border-slate-200 rounded hover:border-red-300 hover:text-red-600 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      清理重置
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>

        {/* Patch v4.1 Patch 21：清理重置的内联确认（不用 window.confirm） */}
        {s.resetTarget && (
          <div className="mt-3 p-3.5 rounded-lg border border-red-200 bg-red-50/60 text-xs text-red-900">
            <div className="flex items-start gap-2">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-red-600" />
              <div className="flex-1 space-y-2">
                <p className="font-medium">
                  确认清理并重置「{s.resetStageLabel(s.resetTarget)}」及之后全部阶段（
                  {s.resetAffectedCodes.join(' → ')}）？
                </p>
                <ul className="list-disc pl-4 space-y-0.5 text-red-800/90">
                  <li>将删除该阶段及其下游的磁盘产物（脚本 / 配音 / 时间轴 / 成片）与绿色完成标记。</li>
                  {s.resetTarget === 's4_scriptwriter' && (
                    <li>剧本、故事稿会被删除；人工编排的镜头组默认保留。</li>
                  )}
                  {(s.resetTarget === 's1_crawler' ||
                    s.resetTarget === 's2_segmenter' ||
                    s.resetTarget === 's3_vision') && (
                    <li>会一并清除旧分镜与识图结果，下游镜头组编排也会被重新生成。</li>
                  )}
                  {s.resetTarget === 's7_renderer' && (
                    <li>作品目录下的导出成片（EP{s.episode.episode_no}_*）也会被删除。</li>
                  )}
                </ul>
                {s.resetTarget === 's4_scriptwriter' && (
                  <label className="flex items-center gap-2 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={s.resetIncludeHuman}
                      onChange={(event) => s.setResetIncludeHuman(event.target.checked)}
                      className="accent-red-600"
                    />
                    同时清空人工编排的镜头组（storyboard.json）（默认保留）
                  </label>
                )}
                <div className="flex items-center gap-2 pt-0.5">
                  <button
                    type="button"
                    disabled={s.resetBusy}
                    onClick={() => void s.handleConfirmReset()}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-red-600 rounded hover:bg-red-700 transition-colors cursor-pointer disabled:opacity-50"
                  >
                    {s.resetBusy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                    确认清理
                  </button>
                  <button
                    type="button"
                    disabled={s.resetBusy}
                    onClick={() => {
                      s.setResetTarget(null);
                      s.setResetIncludeHuman(false);
                    }}
                    className="px-3 py-1.5 text-xs font-medium text-slate-600 bg-white border border-slate-200 rounded hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
                  >
                    取消
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* Patch v4.11：磁盘占用与一键清理过程文件（只留成片） */}
        <div className="mt-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-lg border border-slate-200 bg-slate-50/60 px-3.5 py-3">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-600">
            <HardDrive className="w-4 h-4 text-slate-400 shrink-0" />
            <span>
              磁盘占用{' '}
              <span className="font-mono-tabular font-semibold text-slate-800">
                {formatBytes(s.episode.disk_bytes)}
              </span>
            </span>
            {s.episode.archived ? (
              <span className="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                <Archive className="w-3 h-3" />
                已归档（仅留成片）
              </span>
            ) : (
              (s.episode.reclaimable_bytes ?? 0) > 0 && (
                <span>
                  · 清理可释放约{' '}
                  <span className="font-mono-tabular font-semibold text-amber-700">
                    {formatBytes(s.episode.reclaimable_bytes)}
                  </span>
                </span>
              )
            )}
          </div>
          {!s.episode.archived && (
            <button
              type="button"
              disabled={
                // Patch v4.52：只有正式高清成片才算已交付；只有审片草稿时不许清理
                // （否则草稿会被当成成片，连带把它的过程文件也清掉）。
                !s.hasFinalVideo ||
                s.episode.status === 'running' ||
                s.episode.status === 'queued' ||
                s.cleanupBusy ||
                !s.onCleanupIntermediates
              }
              onClick={() => s.setCleanupConfirm(true)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded hover:border-amber-400 hover:text-amber-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Archive className="w-3.5 h-3.5" />
              清理过程文件（只留成片）
            </button>
          )}
        </div>

        {/* Patch v4.11：清理过程文件的内联二次确认（不用 window.confirm） */}
        {s.cleanupConfirm && (
          <div className="mt-3 p-3.5 rounded-lg border border-amber-200 bg-amber-50/70 text-xs text-amber-900">
            <div className="flex items-start gap-2">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-amber-600" />
              <div className="flex-1 space-y-2">
                <p className="font-medium">
                  确认清理本话过程文件、只保留最终成片？
                  {(s.episode.reclaimable_bytes ?? 0) > 0 && (
                    <>
                      预计释放约{' '}
                      <span className="font-mono-tabular">
                        {formatBytes(s.episode.reclaimable_bytes)}
                      </span>
                      。
                    </>
                  )}
                </p>
                <ul className="list-disc pl-4 space-y-0.5 text-amber-800/90">
                  <li>删除原始截图、切图、识图、分镜、剧本、配音与时间轴等过程目录，9:16 成片完整保留，试看与导出不受影响。</li>
                  <li>作品级剧情记忆（story_bible.json）保留，不影响后续集数的记忆连贯。</li>
                  <li>07_out 与 exports 两份成片会合并为硬链接，同盘只占一份体积。</li>
                  <li>日后需要修改本集时，得从 Stage 1 重新跑完整流水线。</li>
                </ul>
                <div className="flex items-center gap-2 pt-0.5">
                  <button
                    type="button"
                    disabled={s.cleanupBusy}
                    onClick={() => void s.handleConfirmCleanup()}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-amber-600 rounded hover:bg-amber-700 transition-colors cursor-pointer disabled:opacity-50"
                  >
                    {s.cleanupBusy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                    确认清理
                  </button>
                  <button
                    type="button"
                    disabled={s.cleanupBusy}
                    onClick={() => s.setCleanupConfirm(false)}
                    className="px-3 py-1.5 text-xs font-medium text-slate-600 bg-white border border-slate-200 rounded hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
                  >
                    取消
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}
          </>
        )}
      </section>

      {/* Patch v4.8：重跑前草稿防残留保护——保存失败即中止；送音内容改动需用户裁决；停顿改动自动升级起点。 */}
      {s.pendingRerunChoice && (
        <div className="mt-3 p-3.5 rounded-lg border border-amber-200 bg-amber-50/70 text-xs text-amber-900">
          <div className="flex items-start gap-2">
            <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-amber-600" />
            <div className="flex-1 space-y-2">
              <p className="font-medium">
                检测到解说稿改动会影响配音（送音文本 / 角色 / 情绪 / 音色 / 语速 / 增删句）。
              </p>
              <p className="text-amber-800/90">
                直接从 {STAGE_NUM_CN[s.pendingRerunChoice.stageId]}
                {/* Patch v4.53：终点与起点不同时把范围写清楚。 */}
                {s.pendingRerunChoice.toStage &&
                s.pendingRerunChoice.toStage !== s.pendingRerunChoice.stageId
                  ? ` 到 ${STAGE_NUM_CN[s.pendingRerunChoice.toStage]}`
                  : ''}{' '}
                重跑会沿用旧配音，新改动不会出现在成片里。草稿已自动保存，请选择重跑起点：
              </p>
              <div className="flex flex-wrap items-center gap-2 pt-0.5">
                <button
                  type="button"
                  disabled={s.rerunningStage !== null}
                  onClick={() => void s.handleRerunFromStage5()}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded hover:bg-blue-700 transition-colors cursor-pointer disabled:opacity-50"
                >
                  {s.rerunningStage === 's5_tts' && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                  改为从 Stage 5 重跑配音（推荐）
                </button>
                <button
                  type="button"
                  disabled={s.rerunningStage !== null}
                  onClick={() => void s.handleRerunKeepStage()}
                  className="px-3 py-1.5 text-xs font-medium text-slate-600 bg-white border border-slate-200 rounded hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
                >
                  仍从当前阶段重跑
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
      {!s.pendingRerunChoice && s.rerunNotice && (
        <div className="mt-3 flex items-start gap-2 px-3 py-2 text-xs text-emerald-800 bg-emerald-50 border border-emerald-200 rounded-lg">
          <CheckCircle2 className="w-4 h-4 mt-0.5 shrink-0" />
          <span>{s.rerunNotice}</span>
        </div>
      )}

      {/* Patch v4.5：本话封页与结尾片包（仅重跑 S7 合成成片即可生效，无需重跑 S4~S6） */}
      <section className="bg-white border border-slate-200 rounded-xl px-5 py-4">
        <div
          className={`flex flex-wrap items-center justify-between gap-3 ${
            s.brandingCollapsed && !s.brandingForceOpen ? '' : 'mb-3'
          }`}
        >
          <h3 className="inline-flex items-center gap-2 text-sm font-semibold text-slate-900">
            <Film className="w-4 h-4 text-blue-600" />
            本话封页与结尾片包
            <span className="text-xs font-normal text-slate-400">仅重跑 S7 生效</span>
          </h3>
          <div className="inline-flex flex-wrap items-center gap-2 text-xs text-slate-500">
            {s.brandingSaving && (
              <>
                <Loader2 className="w-3.5 h-3.5 animate-spin text-blue-600" />
                正在保存…
              </>
            )}
            {!s.brandingSaving && s.brandingError && (
              <span className="inline-flex items-center gap-1 text-red-600">
                <AlertCircle className="w-3.5 h-3.5" />
                {s.brandingError}
              </span>
            )}
            {!s.brandingSaving && !s.brandingError && s.brandingSavedAt && (
              <span className="text-emerald-600">
                已保存 {s.brandingSavedAt} · 修改后仅需从 S7 合成成片重跑即可生效
              </span>
            )}
            {!s.brandingSaving && !s.brandingError && !s.brandingSavedAt && (
              <span>修改后仅需从 S7 合成成片重跑即可生效</span>
            )}
            {/* Patch v4.35：折叠开关。 */}
            <button
              type="button"
              onClick={s.toggleBrandingCollapsed}
              aria-label={s.brandingCollapsed ? '展开封页选项' : '收起封页选项'}
              title={s.brandingCollapsed ? '展开封页与结尾片包选项' : '收起封页选项，只留一行摘要'}
              className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:border-slate-400 hover:text-slate-900"
            >
              {s.brandingCollapsed ? (
                <ChevronDown className="w-3 h-3" />
              ) : (
                <ChevronRight className="w-3 h-3" />
              )}
              {s.brandingCollapsed ? '展开' : '收起'}
            </button>
          </div>
        </div>
        {s.brandingCollapsed && !s.brandingForceOpen ? (
          /* Patch v4.35：折叠态一行摘要。 */
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2 text-xs text-slate-600">
            <span>封页 {s.brandingOptions.cover_enabled ? '开' : '关'}</span>
            <span className="text-slate-300">·</span>
            <span>
              结尾图{' '}
              {EPISODE_OUTRO_OPTIONS.find((o) => o.value === s.brandingOptions.outro_mode)
                ?.label ?? s.brandingOptions.outro_mode}
            </span>
            {s.brandingOptions.cover_text_override && (
              <>
                <span className="text-slate-300">·</span>
                <span className="truncate max-w-[16rem]">
                  封面文字「{s.brandingOptions.cover_text_override}」
                </span>
              </>
            )}
            <span className="text-slate-300">·</span>
            <span className="font-mono-tabular">
              总时长 {s.totalSimDurationMs > 0 ? formatMs(s.totalSimDurationMs) : '未合成'}
            </span>
            <button
              type="button"
              onClick={s.toggleBrandingCollapsed}
              className="ml-auto inline-flex items-center gap-1 rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:border-slate-400 hover:text-slate-900"
            >
              <ChevronDown className="w-3 h-3" />
              展开封页选项
            </button>
          </div>
        ) : (
          <>
        <div className="flex flex-wrap items-end gap-4">
          <label className="inline-flex items-center gap-2 text-xs text-slate-700 cursor-pointer">
            <input
              type="checkbox"
              checked={s.brandingOptions.cover_enabled}
              onChange={(e) =>
                void s.persistRenderOptions({
                  ...s.brandingOptions,
                  cover_enabled: e.target.checked,
                })
              }
              className="accent-blue-600 cursor-pointer"
            />
            启用作品通用封页
          </label>
          <label className="block min-w-[220px] flex-1 max-w-sm">
            <span className="block text-xs text-slate-500 mb-1">
              封面文字覆盖（留空自动填如「第一话」）
            </span>
            <input
              type="text"
              value={s.coverOverrideDraft}
              onChange={(e) => s.setCoverOverrideDraft(e.target.value)}
              placeholder="留空则按作品模板自动生成"
              className="w-full rounded-md border border-slate-300 px-2.5 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-600/20 focus:border-blue-600"
            />
          </label>
          <label className="block">
            <span className="block text-xs text-slate-500 mb-1">结尾图</span>
            <select
              aria-label="本话结尾图模式"
              value={s.brandingOptions.outro_mode}
              onChange={(e) =>
                void s.persistRenderOptions({
                  ...s.brandingOptions,
                  outro_mode: e.target.value as OutroMode,
                })
              }
              className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-600/20 focus:border-blue-600 cursor-pointer"
            >
              {EPISODE_OUTRO_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
        </div>
          </>
        )}
      </section>

      {/* Main Studio Workspace Tabs */}
      <section className="bg-white border border-slate-200 rounded-xl">
        <div className="px-5 py-3.5 border-b border-slate-200 rounded-t-xl flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-lg overflow-x-auto">
            {(
              [
                { id: 'panels', label: `分镜与视觉抽取 (${s.episode.panels.length})` },
                {
                  id: 'storyboard',
                  label:
                    s.storyboardSceneCount === null
                      ? '镜头编排 (Storyboard)'
                      : `镜头编排 (${s.storyboardSceneCount})`,
                },
                { id: 'script', label: `解说与多音字审核 (${s.draftBeats.length})` },
                { id: 'timeline', label: '时间轴与执行日志' },
                { id: 'preview', label: '成片预览' },
              ] as const
            ).map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => s.setActiveTab(tab.id)}
                className={`px-3.5 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                  s.activeTab === tab.id
                    ? 'bg-white text-slate-900 shadow-xs'
                    : 'text-slate-600 hover:text-slate-900'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>

        </div>
          <ScriptReviewTab {...scriptToolbarProps} />

        {s.activeTab === 'script' && s.scriptNotices.length > 0 && (
          /* Patch v4.35：结果条收敛为「最多 2 条 + 可关闭」，
             避免 6~8 条并列 Banner 把表格挤到屏幕外。 */
          <div className="mt-2 space-y-2">
            {s.scriptNotices
              .filter((notice) => !s.dismissedNotices.includes(notice.key))
              .slice(0, 2)
              .map((notice) => (
                <div
                  key={notice.key}
                  className={`flex items-start gap-2 px-3 py-2 text-xs rounded-lg border ${
                    notice.tone === 'error'
                      ? 'text-red-700 bg-red-50 border-red-200'
                      : notice.tone === 'success'
                        ? 'text-emerald-800 bg-emerald-50 border-emerald-200'
                        : 'text-amber-800 bg-amber-50 border-amber-200'
                  }`}
                >
                  {notice.tone === 'success' ? (
                    <CheckCircle2 className="w-4 h-4 mt-0.5 shrink-0" />
                  ) : notice.tone === 'error' ? (
                    <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" />
                  ) : (
                    <Film className="w-4 h-4 mt-0.5 shrink-0" />
                  )}
                  <div className="space-y-0.5 flex-1">{notice.node}</div>
                  <button
                    type="button"
                    onClick={() => s.setDismissedNotices((prev) => [...prev, notice.key])}
                    title="关闭这条提示"
                    aria-label="关闭这条提示"
                    className="shrink-0 opacity-60 hover:opacity-100 cursor-pointer"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              ))}
          </div>
        )}

        {/* Empty State if Episode not crawled yet */}
        {s.episode.panels.length === 0 ? (
          <div className="p-12 text-center">
            <p className="text-sm font-medium text-slate-900">
              本话尚未完成 Stage 1–3 下载与分镜抽取
            </p>
            <p className="text-xs text-slate-500 mt-1 mb-4">
              请点击上方步骤条中的「S1 从此步重跑」，模拟本地下载切片并调用百炼 qwen3-vl-plus 解析分镜。
            </p>
            <button
              type="button"
              onClick={() => s.onRerunFromStage(s.episode.episode_id, 's1_crawler')}
              className="inline-flex items-center gap-2 px-4 py-2 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 cursor-pointer"
            >
              <Play className="w-3.5 h-3.5" />
              立即启动 S1–S4 流水线
            </button>
          </div>
        ) : (
          <>
            <PanelsTab {...panelsTabProps} />

            {/* Patch v4.0 Patch 20: 镜头编排（Storyboard）Tab */}
            {s.activeTab === 'storyboard' && (
              <div className="space-y-3">
                {/* Patch v4.36：说明「移出/跳过」与「关闭整幕」的区别。 */}
                <p className="text-[11px] text-slate-500 leading-relaxed">
                  移出/跳过纯对话与空镜仅不出镜，S4 写稿仍会参考其台词全貌；需整段跳过请关闭整幕开关。
                </p>
                <StoryboardEditor
                  episode={s.episode}
                  onJobSubmitted={() => {
                    // 后台任务进度由 App 层定时刷新剧集 stages 驱动，这里无需额外轮询。
                  }}
                  onSwitchToScriptTab={() => s.setActiveTab('script')}
                  onScenesLoaded={s.setStoryboardSceneCount}
                  knownCharacters={s.roleNames}
                  onUpdatePanelVision={s.onUpdatePanelVision}
                  onReplaceVisionSpeaker={s.onReplaceVisionSpeaker}
                  // Patch v4.76：逐格检视器用「名字 + 性别 + 外貌锚点」帮人工判断
                  // 画面里的人与说话人是否对得上（认错人是识图最大的一类错误）。
                  characterProfiles={s.seriesTts?.characters?.map((c) => ({
                    name: c.name,
                    aliases: c.aliases ?? [],
                    visual_traits: c.traits ?? '',
                    current_status: '',
                    first_seen_ep: 0,
                    last_seen_ep: 0,
                    gender: c.gender,
                  }))}
                />
              </div>
            )}

            <ScriptReviewTable {...scriptTableProps} />

            <TimelineTab {...timelineTabProps} />

            <PreviewTab {...previewTabProps} />
          </>
        )}
      </section>

      {/* Patch v4.7：作品曲库管理抽屉（情绪关键词 / 试听 / 上传 / 删除） */}
      <BgmLibraryDrawer
        seriesId={s.seriesId}
        open={s.bgmDrawerOpen}
        onClose={() => s.setBgmDrawerOpen(false)}
        onLibraryChange={s.setBgmLibrary}
      />

      {/* 分镜大图 + 字幕原文编辑（改完自动保存） */}
      <PanelZoomModal
        open={s.zoomBeatId !== null}
        beats={s.draftBeats}
        panels={s.episode.panels}
        activeBeatId={s.zoomBeatId}
        saveStatus={s.saveStatus}
        saveMessage={s.saveMessage}
        roleOptions={s.zoomBeat ? s.roleOptionsFor(s.zoomBeat) : []}
        voiceInfo={
          s.zoomBeat
            ? s.beatVoiceInfo(s.zoomBeat)
            : {
                label: '待解析',
                voice: '—',
                hint: '',
                speed: 1.15,
                roleSpeed: 1.15,
                speedOverridden: false,
              }
        }
        voiceOptions={s.voiceOptions}
        onClose={s.handleZoomClose}
        onSelectBeat={s.handleZoomSelectBeat}
        onChangeNarration={s.handleZoomNarrationChange}
        onChangeRole={s.handleZoomRoleChange}
        onChangeVoiceOverride={(beatId, voiceId) =>
          s.updateZoomBeat(beatId, 'voice_override', voiceId)
        }
        onChangeSpeed={s.handleZoomSpeedChange}
        onQuickSave={s.flushSave}
        /* Patch v4.35：补全 PanelZoomModal 的专注审校能力。 */
        onPreviewAudio={s.handlePreviewAudio}
        playingBeatId={s.playingBeatId}
        /* Patch v4.49：弹窗内即时试听的忙碌态。 */
        auditionBusyBeatId={s.auditionBusyBeatId}
        rules={s.rules}
        onChangeTtsText={(beatId, text) => s.handleRowChangeText(beatId, 'tts_text', text)}
        onChangeMotion={s.handleRowChangeMotion}
        onChangePause={s.handleRowChangePause}
        onPickTag={s.handleRowPickTag}
        /* Patch v4.47：分镜大图审校弹窗里的表现力控件（情绪 / 声场 / 力度 / 音高）。 */
        onChangeEmotion={s.handleRowChangeEmotion}
        onChangeVoiceEffect={s.handleRowChangeVoiceEffect}
        onChangePitch={s.handleRowChangePitch}
        onResetPerformanceField={s.handleRowResetPerformanceField}
      />

      {/* Patch v4.13：单句重配 TTS 的居中确认弹窗（禁用 window.confirm / window.alert）。 */}
      {s.regenerateTarget && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-[1px] p-4"
          role="dialog"
          aria-modal="true"
          aria-label="确认重配这一句的配音"
          onClick={() => {
            if (!s.regenerateBusy) s.setRegenerateTarget(null);
          }}
        >
          <div
            className="w-full max-w-md rounded-xl border border-slate-200 bg-white shadow-xl"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="flex items-start gap-2 border-b border-slate-100 px-4 py-3">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-amber-600" />
              <div className="flex-1 space-y-1">
                <p className="text-sm font-semibold text-slate-900">
                  确认重配「
                  <span className="font-mono-tabular">{s.regenerateTarget}</span>
                  」这一句的配音？
                </p>
                <p className="text-[11px] leading-4 text-slate-500">
                  按当前草稿重新合成，只调用 1 次 TTS；其它句子的音频与顺序完全不动。
                </p>
              </div>
            </div>
            <div className="space-y-2.5 px-4 py-3 text-xs text-slate-700">
              <div className="rounded-lg bg-slate-50 px-2.5 py-2">
                <div className="text-[11px] text-slate-500">待合成文本</div>
                <div className="mt-0.5 whitespace-pre-wrap break-words leading-5 text-slate-800">
                  {s.regeneratePreview?.ttsText ||
                    s.regeneratePreview?.narrationText ||
                    '（这句还没有草稿文本）'}
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-500">
                <span>
                  配音角色：{s.regeneratePreview?.role || '未指定'}
                  {s.regeneratePreview?.voice ? ` · ${s.regeneratePreview.voice}` : ''}
                </span>
                <span>
                  语速：
                  {s.regeneratePreview
                    ? `${s.regeneratePreview.speed.toFixed(2)}x${
                        s.regeneratePreview.speedOverridden ? '（已逐句微调）' : ''
                      }`
                    : '—'}
                </span>
                <span>停顿：{s.regeneratePreview ? `${s.regeneratePreview.pauseAfterMs}ms` : '—'}</span>
              </div>
            </div>
            <div className="flex flex-wrap items-center justify-end gap-2 border-t border-slate-100 px-4 py-3">
              <button
                type="button"
                disabled={s.regenerateBusy}
                onClick={() => s.setRegenerateTarget(null)}
                className="px-3 py-1.5 text-xs font-medium text-slate-600 bg-white border border-slate-200 rounded hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
              >
                取消
              </button>
              <button
                type="button"
                disabled={s.regenerateBusy}
                onClick={() => void s.handleConfirmRegenerate(false)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-amber-600 rounded hover:bg-amber-700 transition-colors cursor-pointer disabled:opacity-50"
              >
                {s.regenerateBusy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                只重配此句
              </button>
              <button
                type="button"
                disabled={s.regenerateBusy}
                onClick={() => void s.handleConfirmRegenerate(true)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded hover:bg-blue-700 transition-colors cursor-pointer disabled:opacity-50"
              >
                {s.regenerateBusy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                重配并从 S6 重新出片
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Patch v4.47c+d：AI 校正分幕进度遮罩——校正期间盖住全页，禁止编辑表格。
          s.calibrateBusy 双重兜底：校正结束后即使有滞后轮询回包，遮罩也不会重新弹出。 */}
      {s.calibrateBusy && s.calibrateProgress && (
        <div
          className="fixed inset-0 z-[60] flex items-center justify-center bg-slate-900/50 backdrop-blur-[1px] p-4"
          role="dialog"
          aria-modal="true"
          aria-label="AI 校正进度"
        >
          <div className="w-full max-w-md rounded-xl bg-white shadow-2xl p-6">
            <div className="flex items-center gap-3">
              <Loader2 className="w-5 h-5 text-blue-600 animate-spin shrink-0" />
              <div className="min-w-0">
                <p className="text-sm font-semibold text-slate-800">AI 校正进行中</p>
                <p className="mt-0.5 text-xs text-slate-500">
                  分幕逐批精修情绪 / 声场 / 语气停顿 / 句中音效 / 留白 / 运镜，请勿关闭页面
                </p>
              </div>
            </div>

            {s.calibrateProgress.error ? (
              <p className="mt-4 text-xs text-red-600 break-words">{s.calibrateProgress.error}</p>
            ) : (
              <>
                <p className="mt-4 text-sm text-slate-700">
                  {s.calibrateProgress.total_batches > 0 ? (
                    <>
                      正在校正第 {s.calibrateProgress.batch_index}/
                      {s.calibrateProgress.total_batches} 幕
                      {s.calibrateProgress.scene_title
                        ? ` · ${s.calibrateProgress.scene_title}`
                        : ''}
                      {s.calibrateProgress.done &&
                        s.calibrateProgress.batch_index < s.calibrateProgress.total_batches &&
                        '（本幕完成，准备下一幕…）'}
                    </>
                  ) : (
                    '正在准备校正任务…'
                  )}
                </p>
                <div className="mt-3 h-2 w-full overflow-hidden rounded-full bg-slate-100">
                  <div
                    className="h-full rounded-full bg-blue-600 transition-all duration-300"
                    style={{
                      width: `${
                        s.calibrateProgress.total_batches > 0
                          ? Math.round(
                              (s.calibrateProgress.batch_index /
                                s.calibrateProgress.total_batches) *
                                100
                            )
                          : 0
                      }%`,
                    }}
                  />
                </div>
                <p className="mt-2 text-right text-xs tabular-nums text-slate-400">
                  {s.calibrateProgress.total_batches > 0
                    ? Math.round(
                        (s.calibrateProgress.batch_index /
                          s.calibrateProgress.total_batches) *
                          100
                      )
                    : 0}
                  %
                </p>
              </>
            )}

            <p className="mt-4 rounded-lg bg-slate-50 px-3 py-2 text-xs leading-5 text-slate-500">
              校正完成后请在表格中复核微调，再点击按钮进入 Stage 5 配音；
              情绪 / 声场 / 送音的改动需重跑 Stage 5，停顿 / 运镜 / 音效需重跑 Stage 6 时间轴。
            </p>
          </div>
        </div>
      )}

      <CharacterSyncModal {...characterSyncModalProps} />
    </div>
  );
};

EpisodeStudioViewImpl.displayName = 'EpisodeStudioViewImpl';

/**
 * 容器按浅比较 memo：props 来自 App，编辑时父级若传新引用也能正常刷新；
 * 真正的重渲染收敛靠内部 useStudioController 的 useCallback 与下方各 Tab 的 memo。
 */
export const EpisodeStudioView = React.memo(EpisodeStudioViewImpl);
EpisodeStudioView.displayName = 'EpisodeStudioView';
