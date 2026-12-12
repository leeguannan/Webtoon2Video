import React from 'react';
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
} from '../../types/studio';
import { formatMs, playPreviewTone, resolveSpokenText } from '../../utils/pronunciation';
import {
  auditionBeatTts,
  calibrateEpisode,
  compressSceneMontage,
  fetchCalibrateProgress,
  fetchSfxLibrary,
  sfxFileUrl,
} from '../../api/studioApi';
import { formatBytes } from '../../utils/format';
import { PanelImageEditor } from './PanelImageEditor';
import { PanelZoomModal, type RoleOption, type SaveStatus } from '../PanelZoomModal';
import {
  CUSTOM_VOICE,
  findVoiceOption,
  groupVoices,
  useVoicePreview,
  type VoiceGroup,
} from '../VoicePicker';
import { StoryboardEditor } from '../StoryboardEditor';
import { TtsTagPicker } from '../TtsTagPicker';
import BgmLibraryDrawer from '../BgmLibraryDrawer';
import { MemoryConfirmCard } from '../MemoryConfirmCard';

import type { StudioController } from './useStudioController';
import {
  panelThumbUrl,
} from './studioHelpers';

export type PanelsTabProps = Pick<
  StudioController,
  | 'activePanel'
  | 'activeTab'
  | 'config'
  | 'episode'
  | 'filteredPanels'
  | 'jumpToBeatInScript'
  | 'movePanelSelection'
  | 'onTogglePanelBlank'
  | 'onUpdatePanelVision'
  | 'panelBeatsByPanel'
  | 'panelFilter'
  | 'panelListRef'
  | 'panelQuery'
  | 'panelSceneOwner'
  | 'roleNames'
  | 'saveVisionEdit'
  | 'setPanelFilter'
  | 'setPanelQuery'
  | 'setSelectedPanelId'
  | 'setShowFocusOverlay'
  | 'setVisionDraftDialogues'
  | 'setVisionDraftSummary'
  | 'setVisionEditOpen'
  | 'showFocusOverlay'
  | 'visionDraftDialogues'
  | 'visionDraftSummary'
  | 'visionEditOpen'
  | 'visionSaving'
  | 'onCropPanelImage'
  | 'onRestorePanelImage'
  | 'onSplitPanelImage'
  | 'onUndoSplitPanels'
  | 'handleStageRerunClick'
>;

/**
 * Patch v4.70：改图回执归一。
 *
 * 四个改图回调缺省（只读预览）时返回 null；这里把「后端真的改了原图」
 * 统一折算成 boolean 交给 PanelImageEditor 收拾编辑态。
 */
const panelEditSettled = (result: unknown): boolean => result !== null && result !== undefined;

const PanelsTabImpl: React.FC<PanelsTabProps> = (props) => {
  const {
    activePanel,
    activeTab,
    config,
    episode,
    filteredPanels,
    jumpToBeatInScript,
    movePanelSelection,
    handleStageRerunClick,
    onCropPanelImage,
    onRestorePanelImage,
    onSplitPanelImage,
    onTogglePanelBlank,
    onUndoSplitPanels,
    onUpdatePanelVision,
    panelBeatsByPanel,
    panelFilter,
    panelListRef,
    panelQuery,
    panelSceneOwner,
    roleNames,
    saveVisionEdit,
    setPanelFilter,
    setPanelQuery,
    setSelectedPanelId,
    setShowFocusOverlay,
    setVisionDraftDialogues,
    setVisionDraftSummary,
    setVisionEditOpen,
    showFocusOverlay,
    visionDraftDialogues,
    visionDraftSummary,
    visionEditOpen,
    visionSaving,
  } = props;
  return (
    <>
            {/* TAB 1: Panels & Vision Inspector */}
            {activeTab === 'panels' && activePanel && (
              <div className="p-5 space-y-4">
                {/* Patch v4.70：S2 审图引导条。
                    切图刚完成、还没跑过 S3 时，把「先审图再识图」的分步节奏摆在最前面，
                    主按钮直接触发 S3（与阶段卡片同一套 rerun 逻辑）。 */}
                {!episode.panels.some((p) => p.has_vision) && (
                  <div className="rounded-xl border border-blue-200 bg-blue-50/70 px-4 py-3 flex flex-col sm:flex-row sm:items-center gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5 text-xs font-semibold text-blue-900">
                        <Scissors className="w-3.5 h-3.5" />
                        Stage 2 切图已完成
                        <span className="font-mono-tabular text-[11px] font-normal text-blue-700/80">
                          共 {episode.panels.length} 格
                        </span>
                      </div>
                      <p className="text-[11px] text-blue-900/80 leading-relaxed mt-1">
                        可先逐格「框选裁剪主体」、对粘连格「横向一刀切分」或「标记跳过废格」，
                        确认全部画格无误后再运行 Stage 3 视觉抽取。
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={() => void handleStageRerunClick('s3_vision', undefined, 's3_vision')}
                      className="shrink-0 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      <Sparkles className="w-3.5 h-3.5" />
                      确认切图无误，运行 Stage 3 视觉抽取
                    </button>
                  </div>
                )}

              <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
                {/* 左列：搜索 + 筛选 + 分镜列表 */}
                <div className="lg:col-span-4 space-y-3">
                  {/* Patch v4.35：搜索 + 四态筛选（原来只能一路往下滚）。 */}
                  <div className="space-y-2">
                    <div className="relative">
                      <Search className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none" />
                      <input
                        type="search"
                        value={panelQuery}
                        onChange={(event) => setPanelQuery(event.target.value)}
                        placeholder="搜索分镜号 / 画面描述 / 气泡台词"
                        aria-label="搜索分镜"
                        className="w-full pl-8 pr-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                      />
                    </div>
                    <div
                      className="flex flex-wrap items-center gap-1"
                      role="group"
                      aria-label="分镜筛选"
                    >
                      {(
                        [
                          { key: 'all', label: '全部' },
                          { key: 'dialogue', label: '有台词' },
                          { key: 'skipped', label: '已跳过' },
                          { key: 'tall', label: '长竖格' },
                        ] as const
                      ).map((item) => (
                        <button
                          key={item.key}
                          type="button"
                          onClick={() => setPanelFilter(item.key)}
                          aria-pressed={panelFilter === item.key}
                          className={`px-2 py-1 text-[11px] rounded-lg border cursor-pointer transition-colors ${
                            panelFilter === item.key
                              ? 'text-blue-700 bg-blue-50 border-blue-300'
                              : 'text-slate-600 bg-white border-slate-200 hover:bg-slate-50'
                          }`}
                        >
                          {item.label}
                        </button>
                      ))}
                      <span className="ml-auto text-[11px] font-mono-tabular text-slate-400">
                        {filteredPanels.length} / {episode.panels.length}
                      </span>
                    </div>
                  </div>

                  {/* Patch v4.35：↑ / ↓ 键盘切换分镜（容器聚焦后可用）。 */}
                  <div
                    ref={panelListRef}
                    tabIndex={0}
                    onKeyDown={(event) => {
                      if (event.key === 'ArrowDown') {
                        event.preventDefault();
                        movePanelSelection(1);
                      } else if (event.key === 'ArrowUp') {
                        event.preventDefault();
                        movePanelSelection(-1);
                      }
                    }}
                    title="点一下列表后可用 ↑ / ↓ 切换分镜"
                    className="space-y-2.5 max-h-[560px] overflow-y-auto pr-1 rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-600/30"
                  >
                    {filteredPanels.length === 0 ? (
                      <p className="px-3 py-6 text-xs text-slate-500 text-center">
                        没有符合当前筛选的分镜，换个筛选或清空搜索词试试。
                      </p>
                    ) : (
                      filteredPanels.map((p) => {
                        const isSelected = p.panel_id === activePanel.panel_id;
                        const owner = panelSceneOwner.get(p.panel_id);
                        const beatCount = panelBeatsByPanel.get(p.panel_id)?.length ?? 0;
                        return (
                          <button
                            key={p.panel_id}
                            type="button"
                            data-panel-id={p.panel_id}
                            onClick={() => setSelectedPanelId(p.panel_id)}
                            className={`w-full text-left p-2.5 rounded-lg border flex items-start gap-3 transition-colors cursor-pointer [content-visibility:auto] [contain-intrinsic-size:88px] ${
                              isSelected
                                ? 'border-blue-600 bg-blue-50/40'
                                : 'border-slate-200 hover:bg-slate-50'
                            } ${p.is_transition_blank ? 'opacity-50' : ''}`}
                          >
                            {/* Patch v4.25：缩略图走 ?w=180，并让浏览器懒加载；
                                容器用 content-visibility:auto，200~300 张也不会一次性解码。 */}
                            <img
                              src={panelThumbUrl(p.image_url, 180)}
                              alt={p.panel_id}
                              referrerPolicy="no-referrer"
                              loading="lazy"
                              decoding="async"
                              className="w-16 h-20 object-cover rounded border border-slate-200 shrink-0"
                            />
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center justify-between gap-2">
                                <span className="text-xs font-mono-tabular font-semibold text-slate-900">
                                  {p.panel_id}
                                </span>
                                <span className="text-[11px] font-mono-tabular text-slate-500">
                                  切片 {p.source_slice_range[0]}–{p.source_slice_range[1]}
                                </span>
                              </div>
                              <p className="text-xs text-slate-600 line-clamp-2 mt-1">
                                {p.scene_summary}
                              </p>
                              {/* Patch v4.35：补上「所属幕次」与「关联句数」，一眼看出这格在成片里的位置。 */}
                              <div className="text-[11px] text-slate-400 font-mono-tabular mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1">
                                <span>
                                  {p.width}×{p.height}
                                </span>
                                <span>{p.dialogues.length} 条气泡</span>
                                {owner ? (
                                  <span className="text-blue-600 not-italic">
                                    第 {owner.sceneIndex + 1} 幕 · {owner.title}
                                  </span>
                                ) : (
                                  <span>未编入任何幕</span>
                                )}
                                {beatCount > 0 ? (
                                  <span className="text-emerald-600">{beatCount} 句引用</span>
                                ) : (
                                  <span>未被引用</span>
                                )}
                                {p.is_transition_blank ? <span>已跳过</span> : null}
                                {p.has_original_backup ? (
                                  <span className="text-amber-600">已裁剪</span>
                                ) : null}
                                {p.has_vision ? (
                                  <span className="text-emerald-600">已识图</span>
                                ) : (
                                  <span>未识图</span>
                                )}
                              </div>
                              {/* Patch v4.58：识图存疑角标。 */}
                              {(p.vision_warnings?.length ?? 0) > 0 && (
                                <p className="mt-1 inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 border border-amber-200 text-[10px]">
                                  <AlertCircle className="w-3 h-3" />
                                  识图存疑 {p.vision_warnings?.length} 条
                                </p>
                              )}
                            </div>
                          </button>
                        );
                      })
                    )}
                  </div>
                </div>

                {/* 右列：紧凑信息头 + 真比例预览 + 画面详情 */}
                <div className="lg:col-span-8 space-y-4">
                  {/* Patch v4.35：紧凑信息头（分镜号 / 尺寸 / 切片 / 跳过切换 / 上下格）。 */}
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-2 px-3.5 py-2.5 border border-slate-200 rounded-lg bg-slate-50/60">
                    <span className="text-sm font-mono-tabular font-semibold text-slate-900">
                      {activePanel.panel_id}
                    </span>
                    <span className="text-xs text-slate-600 font-mono-tabular">
                      {activePanel.width}×{activePanel.height}
                    </span>
                    <span className="text-xs text-slate-500 font-mono-tabular">
                      切片 {activePanel.source_slice_range[0]}–{activePanel.source_slice_range[1]}
                    </span>
                    {activePanel.is_transition_blank ? (
                      <span className="text-[11px] text-amber-700">已标记跳过</span>
                    ) : null}
                    <div className="ml-auto flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => movePanelSelection(-1)}
                        className="px-2 py-1 text-[11px] text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 cursor-pointer"
                      >
                        上一格
                      </button>
                      <button
                        type="button"
                        onClick={() => movePanelSelection(1)}
                        className="px-2 py-1 text-[11px] text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 cursor-pointer"
                      >
                        下一格
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          onTogglePanelBlank(episode.episode_id, activePanel.panel_id)
                        }
                        className="px-2 py-1 text-[11px] text-slate-600 underline cursor-pointer"
                      >
                        {activePanel.is_transition_blank ? '恢复参与剪辑' : '标记为过渡废格(跳过)'}
                      </button>
                    </div>
                    {/* Patch v4.36：说明「跳过」到底跳过了什么。 */}
                    <p className="text-[11px] text-slate-500 leading-relaxed">
                      移出/跳过纯对话与空镜仅不出镜，S4 写稿仍会参考其台词全貌；需整段跳过请关闭整幕开关。
                    </p>
                  </div>

                  <div className="grid grid-cols-1 md:grid-cols-2 gap-6 items-start">
                    <div className="bg-slate-900 rounded-xl p-3 flex flex-col items-center">
                      {/* Patch v4.70：Stage 2 审图期的唯一改图入口。
                          框选裁剪 / 横向切分 / 恢复原图 / 撤销拆分都在这里，
                          任何画格都可用（不再只限长竖格）。 */}
                      {onCropPanelImage && onRestorePanelImage && onSplitPanelImage && onUndoSplitPanels ? (
                        <PanelImageEditor
                          key={activePanel.panel_id}
                          panel={activePanel}
                          canUndoSplit={episode.has_split_backup}
                          hasVisionResults={episode.panels.some((item) => item.has_vision)}
                          showFocusOverlay={showFocusOverlay}
                          setShowFocusOverlay={setShowFocusOverlay}
                          onCrop={async (box) =>
                            panelEditSettled(
                              await onCropPanelImage(episode.episode_id, activePanel.panel_id, box)
                            )
                          }
                          onRestore={async () =>
                            panelEditSettled(
                              await onRestorePanelImage(episode.episode_id, activePanel.panel_id)
                            )
                          }
                          onSplit={async (splitY) => {
                            const result = await onSplitPanelImage(
                              episode.episode_id,
                              activePanel.panel_id,
                              splitY
                            );
                            // 拆完整目录会重排编号，原格不再存在——直接选中拆出的第一格，
                            // 否则右侧预览会停在一个已经不存在的 panel_id 上。
                            if (result?.panel_ids?.length) {
                              setSelectedPanelId(result.panel_ids[0]);
                            }
                            return result !== null;
                          }}
                          onUndoSplit={async () => {
                            const result = await onUndoSplitPanels(episode.episode_id);
                            // 撤销后编号回到 p_001…，选中格大概率已不存在，直接落到第一格。
                            if (result) setSelectedPanelId('p_001');
                            return result !== null;
                          }}
                        />
                      ) : (
                        <>
                          {/* 未接入改图回调时（例如只读预览）退回只读渲染。 */}
                          <div
                            className="relative w-full max-w-[320px] overflow-hidden rounded-lg"
                            style={{
                              aspectRatio: `${activePanel.width} / ${activePanel.height}`,
                              maxHeight: '68vh',
                            }}
                          >
                            <img
                              src={activePanel.image_url}
                              alt={activePanel.panel_id}
                              referrerPolicy="no-referrer"
                              className="w-full h-full object-contain"
                            />
                            {showFocusOverlay && (
                              <div
                                className="absolute border-2 border-amber-400 bg-amber-400/10 pointer-events-none"
                                style={{
                                  left: `${activePanel.focus_region[0] * 100}%`,
                                  top: `${activePanel.focus_region[1] * 100}%`,
                                  width: `${(activePanel.focus_region[2] - activePanel.focus_region[0]) * 100}%`,
                                  height: `${(activePanel.focus_region[3] - activePanel.focus_region[1]) * 100}%`,
                                }}
                              >
                                <span className="inline-block bg-amber-400 text-slate-950 text-[10px] font-mono-tabular font-semibold px-1">
                                  focus_region
                                </span>
                              </div>
                            )}
                          </div>

                          <div className="w-full flex items-center justify-between mt-3 pt-3 border-t border-slate-800 text-xs text-slate-300">
                            <label className="inline-flex items-center gap-2 cursor-pointer">
                              <input
                                type="checkbox"
                                checked={showFocusOverlay}
                                onChange={(e) => setShowFocusOverlay(e.target.checked)}
                                className="rounded border-slate-600"
                              />
                              显示视觉焦点框
                            </label>
                            <span className="font-mono-tabular text-slate-400">
                              [{activePanel.focus_region.map((n) => n.toFixed(2)).join(', ')}]
                            </span>
                          </div>
                        </>
                      )}
                    </div>

                    <div className="space-y-4">
                      {/* Patch v4.70：还没跑 S3 时，右侧不摆一屏空白。
                          这里给一句人话指引，并说明「标记废格」现在就能做。 */}
                      {!activePanel.has_vision && (
                        <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 space-y-2">
                          <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-700">
                            <Sparkles className="w-3.5 h-3.5" />
                            尚未运行 Stage 3 视觉抽取
                          </div>
                          <p className="text-[11px] leading-snug text-slate-600">
                            完成切图检查后点击上方「确认切图无误，运行 Stage 3 视觉抽取」，
                            即可提取这一格的画面描述与对白。裁掉多余主体、拆开粘连格都属于切图阶段的活，
                            现在改完再识图最省一次重跑。
                          </p>
                          <button
                            type="button"
                            onClick={() => onTogglePanelBlank(episode.episode_id, activePanel.panel_id)}
                            className="px-2 py-1 text-[11px] text-slate-600 underline cursor-pointer"
                          >
                            {activePanel.is_transition_blank
                              ? '恢复参与剪辑'
                              : '标记为过渡废格(跳过)'}
                          </button>
                        </div>
                      )}
                      {activePanel.has_vision && (
                      <>
                      {/* Patch v4.58：识图存疑告警卡——逐条列出 Stage 3 后置核查结论。 */}
                      {(activePanel.vision_warnings?.length ?? 0) > 0 && (
                        <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 space-y-1.5">
                          <div className="flex items-center gap-1.5 text-xs font-semibold text-amber-900">
                            <AlertCircle className="w-3.5 h-3.5" />
                            识图存疑（{activePanel.vision_warnings?.length} 条）
                          </div>
                          {(activePanel.vision_warnings ?? []).map((warn, warnIdx) => (
                            <p key={warnIdx} className="text-[11px] leading-snug text-amber-900/90">
                              · {warn}
                            </p>
                          ))}
                        </div>
                      )}

                      <div>
                        <div className="flex items-center justify-between gap-2">
                          <div className="text-xs font-medium text-slate-500">
                            {config.visionModel} 画面描述 (scene_summary)
                          </div>
                          {/* Patch v4.58：该格识图就地编辑。 */}
                          {onUpdatePanelVision && (
                            <button
                              type="button"
                              onClick={() => setVisionEditOpen((prev) => !prev)}
                              className="text-[11px] text-blue-700 underline cursor-pointer"
                            >
                              {visionEditOpen ? '收起编辑' : '编辑并保存该格识图'}
                            </button>
                          )}
                        </div>
                        {visionEditOpen ? (
                          <div className="mt-2 space-y-2">
                            <textarea
                              value={visionDraftSummary}
                              onChange={(e) => setVisionDraftSummary(e.target.value)}
                              rows={3}
                              className="w-full px-2.5 py-2 text-xs leading-relaxed border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500/30"
                            />
                            {visionDraftDialogues.map((d, dIdx) => (
                              <div key={dIdx} className="space-y-1">
                                <input
                                  list="v458-audit-speakers"
                                  value={d.speaker_guess}
                                  onChange={(e) =>
                                    setVisionDraftDialogues((prev) =>
                                      prev.map((item, idx) =>
                                        idx === dIdx ? { ...item, speaker_guess: e.target.value } : item
                                      )
                                    )
                                  }
                                  className="w-full px-2.5 py-1.5 text-xs border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500/30"
                                />
                                <textarea
                                  value={d.text}
                                  onChange={(e) =>
                                    setVisionDraftDialogues((prev) =>
                                      prev.map((item, idx) =>
                                        idx === dIdx ? { ...item, text: e.target.value } : item
                                      )
                                    )
                                  }
                                  rows={2}
                                  className="w-full px-2.5 py-1.5 text-xs leading-relaxed border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500/30"
                                />
                              </div>
                            ))}
                            <datalist id="v458-audit-speakers">
                              {roleNames.map((name) => (
                                <option key={name} value={name} />
                              ))}
                              <option value="未知角色" />
                              <option value="旁白" />
                            </datalist>
                            <button
                              type="button"
                              onClick={() => void saveVisionEdit()}
                              disabled={visionSaving}
                              className="px-2.5 py-1 text-[11px] font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 cursor-pointer disabled:opacity-50"
                            >
                              {visionSaving ? '保存中…' : '保存该格识图'}
                            </button>
                          </div>
                        ) : (
                          <p className="text-sm text-slate-900 mt-1 leading-relaxed">
                            {activePanel.scene_summary}
                          </p>
                        )}
                      </div>

                      <div className="pt-3 border-t border-slate-100">
                        <div className="text-xs font-medium text-slate-500 mb-2">
                          气泡 OCR 与说话人归因 (dialogues)
                        </div>
                        {activePanel.dialogues.length === 0 ? (
                          <p className="text-xs text-slate-400 px-1 py-2">
                            这一格没有识别到气泡文字（纯画面分镜或 OCR 未命中）。
                          </p>
                        ) : (
                          <div className="space-y-2">
                            {activePanel.dialogues.map((d, idx) => (
                              <div
                                key={idx}
                                className="p-3 bg-slate-50 border border-slate-200 rounded-lg text-xs"
                              >
                                <div className="flex items-center justify-between text-slate-500 mb-1">
                                  <span className="font-semibold text-slate-800">
                                    {d.speaker_guess}
                                  </span>
                                  <span className="font-mono-tabular">emotion: {d.emotion}</span>
                                </div>
                                <p className="text-slate-800">{d.text}</p>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>

                      <div className="pt-3 border-t border-slate-100 text-xs text-slate-600">
                        <span>拟声词 (sfx_list)：{activePanel.sfx_list.join(' / ') || '无'}</span>
                      </div>
                      </>
                      )}

                      {/* Patch v4.35：关联解说句——点一下直接跳到审核台并高亮那一行。 */}
                      <div className="pt-3 border-t border-slate-100">
                        <div className="text-xs font-medium text-slate-500 mb-2">
                          关联解说句（{panelBeatsByPanel.get(activePanel.panel_id)?.length ?? 0}）
                        </div>
                        {(panelBeatsByPanel.get(activePanel.panel_id) ?? []).length === 0 ? (
                          <p className="text-xs text-slate-400 px-1 py-2">
                            这一格还没有被任何解说句引用，成片里不会出现。
                          </p>
                        ) : (
                          <div className="flex flex-wrap gap-1.5">
                            {(panelBeatsByPanel.get(activePanel.panel_id) ?? []).map((b) => (
                              <button
                                key={b.beat_id}
                                type="button"
                                onClick={() => jumpToBeatInScript(b.beat_id)}
                                title={`跳到审核台：${b.narration_text.slice(0, 40)}`}
                                className="px-2 py-1 text-[11px] font-mono-tabular text-blue-700 bg-blue-50 border border-blue-200 rounded-lg hover:bg-blue-100 cursor-pointer"
                              >
                                {b.beat_id}
                              </button>
                            ))}
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                </div>
              </div>
              </div>
            )}
    </>
  );
};

export const PanelsTab = React.memo(PanelsTabImpl);
PanelsTab.displayName = 'PanelsTab';

