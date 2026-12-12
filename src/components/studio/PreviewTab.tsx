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
import { PublishCopyPanel } from './PublishCopyPanel';
import BgmLibraryDrawer from '../BgmLibraryDrawer';
import { MemoryConfirmCard } from '../MemoryConfirmCard';

import type { StudioController } from './useStudioController';

export type PreviewTabProps = Pick<
  StudioController,
  | 'activeSubtitle'
  | 'activeTab'
  | 'currentVideoSegment'
  | 'draftBeats'
  | 'episode'
  | 'getMotionStyle'
  | 'handleStageRerunClick'
  | 'hasDraftVideo'
  | 'hasFinalVideo'
  | 'isDraftStage'
  | 'isPlayingVideo'
  | 'isVideoReady'
  | 'localOutputPath'
  | 'onExportEpisode'
  | 'onPublishCopyCommitted'
  | 'onRerunFromStage'
  | 'playableQuality'
  | 'previewMode'
  | 'previewModeTouchedRef'
  | 'rerunningStage'
  | 'resolveDraftOutStart'
  | 'rules'
  | 'setIsPlayingVideo'
  | 'setPreviewMode'
  | 'setVideoTimeMs'
  | 'totalSimDurationMs'
  | 'videoCacheKey'
  | 'videoTimeMs'
  | 'stageProgressRatio'
>;

const PreviewTabImpl: React.FC<PreviewTabProps> = (props) => {
  const { activeSubtitle, activeTab, currentVideoSegment, draftBeats, episode, getMotionStyle, handleStageRerunClick, hasDraftVideo, hasFinalVideo, isDraftStage, isPlayingVideo, isVideoReady, localOutputPath, onExportEpisode, onPublishCopyCommitted, onRerunFromStage, playableQuality, previewMode, previewModeTouchedRef, rerunningStage, resolveDraftOutStart, rules, setIsPlayingVideo, setPreviewMode, setVideoTimeMs, totalSimDurationMs, videoCacheKey, videoTimeMs, stageProgressRatio } = props;
  return (
    <>
            {/* TAB 4: Video Dynamic Previewer —— Patch v4.52：真片审核台 */}
            {activeTab === 'preview' && (
              <div className="p-5 space-y-4">
                {/* Patch v4.52：真实成片试看 / 分镜实时模拟 */}
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-lg">
                    <button
                      type="button"
                      onClick={() => {
                        previewModeTouchedRef.current = true;
                        setPreviewMode('real');
                      }}
                      title="直接播放后端出好的 mp4（审片草稿或正式成片）"
                      className={`px-3.5 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                        previewMode === 'real'
                          ? 'bg-white text-slate-900 shadow-xs'
                          : 'text-slate-600 hover:text-slate-900'
                      }`}
                    >
                      真实成片试看 (.mp4)
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        previewModeTouchedRef.current = true;
                        setPreviewMode('sim');
                      }}
                      title="按分镜与 ASS 字幕实时模拟运镜效果（不需要先出片）"
                      className={`px-3.5 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                        previewMode === 'sim'
                          ? 'bg-white text-slate-900 shadow-xs'
                          : 'text-slate-600 hover:text-slate-900'
                      }`}
                    >
                      分镜实时模拟
                    </button>
                  </div>
                  <span className="text-[11px] text-slate-500">
                    {hasFinalVideo
                      ? '正式高清 1920×1080 · 30fps 已就绪'
                      : hasDraftVideo
                        ? '审片草稿 540×960 · 15fps 已就绪（未写入 exports/）'
                        : '本话尚未出片，先跑 S7 再来试看'}
                  </span>
                </div>

                <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
                <div className="lg:col-span-7 flex flex-col items-center bg-slate-900 rounded-xl p-6">
                  {previewMode === 'real' ? (
                    <>
                      <div className="w-full flex items-center justify-between mb-4 text-xs text-slate-300">
                        <span className="inline-flex items-center gap-1.5 font-medium">
                          <Film className="w-4 h-4 text-blue-400" />
                          真实成片试看（{playableQuality === 'draft'
                            ? '审片草稿 540×960 · 15fps'
                            : playableQuality === 'final'
                              ? '正式高清 1920×1080 · 30fps'
                              : '自动选择最新一版'}）
                        </span>
                        <span className="px-2.5 py-1 text-[11px] font-mono-tabular bg-slate-800 text-slate-200 rounded-md">
                          默认 16:9
                        </span>
                      </div>
                      {/* 真实 mp4 播放器：t= 时间戳用于绕过缓存，出片后能立刻看到新版本 */}
                      <video
                        controls
                        playsInline
                        preload="metadata"
                        src={`/api/episodes/${episode.episode_id}/video?quality=${playableQuality}&t=${videoCacheKey}`}
                        className="w-[280px] aspect-[9/16] object-contain bg-black rounded-xl border border-slate-700"
                      />
                      {!hasFinalVideo && !hasDraftVideo && (
                        <p className="mt-3 text-[11px] text-slate-400">
                          本话还没有成片。跑一次 S7 就能在这里试看。
                        </p>
                      )}
                    </>
                  ) : (
                    <>
                  <div className="w-full flex items-center justify-between mb-4 text-xs text-slate-300">
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      <Film className="w-4 h-4 text-blue-400" />
                      成片运镜与 ASS 字幕实时模拟播放器
                    </span>
                    <span className="px-2.5 py-1 text-[11px] font-mono-tabular bg-slate-800 text-slate-200 rounded-md">
                      默认 16:9 · 1920×1080 · 30fps
                    </span>
                  </div>

                  {/* Viewport Frame：沿用 9:16 竖屏框预览，横屏成片按 object-contain 正确留黑边 */}
                  <div className="relative overflow-hidden rounded-xl border border-slate-700 bg-black flex items-center justify-center w-[280px] aspect-[9/16]">
                    {currentVideoSegment?.panel ? (
                      <>
                        {/* Blurred Ambient Background */}
                        <img
                          src={currentVideoSegment.panel.image_url}
                          alt=""
                          aria-hidden="true"
                          referrerPolicy="no-referrer"
                          className="absolute inset-0 w-full h-full object-cover scale-125 blur-xl brightness-50"
                        />
                        {/* Active Motion Foreground Panel */}
                        <div className="relative z-10 w-[92%] max-h-[82%] overflow-hidden rounded-md shadow-lg">
                          <img
                            src={currentVideoSegment.panel.image_url}
                            alt={currentVideoSegment.panel.panel_id}
                            referrerPolicy="no-referrer"
                            style={getMotionStyle(
                              currentVideoSegment.beat.motion,
                              stageProgressRatio
                            )}
                            className={`w-full h-full object-cover ${
                              currentVideoSegment.beat.motion === 'shake' && isPlayingVideo
                                ? 'animate-panel-shake'
                                : ''
                            }`}
                          />
                        </div>

                        {/* ASS Bottom Safe-Zone Subtitle */}
                        {activeSubtitle && (
                          <div className="absolute z-20 inset-x-4 bottom-8 text-center pointer-events-none">
                            <span
                              className="inline-block px-3 py-1.5 rounded bg-black/75 text-white font-semibold leading-snug shadow"
                              style={{
                                fontSize: '13px',
                                textShadow: '0 1px 3px rgba(0,0,0,0.9)',
                              }}
                            >
                              {activeSubtitle}
                            </span>
                          </div>
                        )}
                      </>
                    ) : (
                      <div className="text-xs text-slate-400">暂无可预览分镜</div>
                    )}
                  </div>

                  {/* Scrubber & Play Controls */}
                  <div className="w-full max-w-[460px] mt-4 space-y-2">
                    <input
                      type="range"
                      min={0}
                      max={Math.max(1, totalSimDurationMs)}
                      value={videoTimeMs}
                      onChange={(e) => setVideoTimeMs(Number(e.target.value))}
                      className="w-full accent-blue-500 cursor-pointer"
                    />
                    <div className="flex items-center justify-between text-xs text-slate-300 font-mono-tabular">
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          onClick={() => {
                            if (videoTimeMs >= totalSimDurationMs) setVideoTimeMs(0);
                            setIsPlayingVideo((p) => !p);
                          }}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-blue-600 text-white rounded-lg hover:bg-blue-700 cursor-pointer"
                        >
                          {isPlayingVideo ? (
                            <>
                              <Pause className="w-3.5 h-3.5" /> 暂停
                            </>
                          ) : (
                            <>
                              <Play className="w-3.5 h-3.5" /> 播放模拟成片
                            </>
                          )}
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setVideoTimeMs(0);
                            setIsPlayingVideo(true);
                          }}
                          className="px-2.5 py-1.5 bg-slate-800 text-slate-200 rounded-lg hover:bg-slate-700 cursor-pointer"
                        >
                          重头播放
                        </button>
                      </div>
                      <span>
                        {formatMs(videoTimeMs)} / {formatMs(totalSimDurationMs)}
                      </span>
                    </div>
                  </div>
                    </>
                  )}
                </div>

                {/* Right Side: Export & Current Beat Telemetry */}
                <div className="lg:col-span-5 space-y-4">
                  {/* Patch v4.52：审片交付状态（审片草稿 / 正式高清） */}
                  <div
                    className={`p-4 rounded-xl border space-y-3 ${
                      isDraftStage
                        ? 'border-amber-200 bg-amber-50/70'
                        : 'border-emerald-200 bg-emerald-50/70'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
                        {isDraftStage ? (
                          <Film className="w-4 h-4 text-amber-600" />
                        ) : (
                          <CheckCircle2 className="w-4 h-4 text-emerald-600" />
                        )}
                        审片交付状态
                      </div>
                      <span
                        className={`text-[11px] font-mono-tabular ${
                          isDraftStage ? 'text-amber-700' : 'text-emerald-700'
                        }`}
                      >
                        {isDraftStage ? '审片草稿 · 540p' : '正式成片 · 1080p'}
                      </span>
                    </div>

                    {isDraftStage ? (
                      <>
                        <p className="text-xs leading-relaxed text-amber-900">
                          {hasDraftVideo
                            ? '当前为低画质审片草稿（540×960 · 15fps），未写入 `exports/` 正式目录。'
                            : '本话还没有正式成片。审片草稿（540×960 · 15fps）只落在 `07_out/_draft/`，未写入 `exports/` 正式目录。'}
                        </p>
                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            onClick={() =>
                              void onRerunFromStage(
                                episode.episode_id,
                                's7_renderer',
                                'final',
                                // Patch v4.53：终点显式钉在 S7（只重跑合成，不重复跑 S5/S6）。
                                's7_renderer'
                              )
                            }
                            title="审核无误后按正式高清 1920×1080 · 30fps 重跑这一步，成片同步至 exports/"
                            className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-medium text-white bg-emerald-600 rounded-lg hover:bg-emerald-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                          >
                            <Sparkles className="w-3.5 h-3.5" />
                            审核无误 · 一键正式高清出片 (1080p)
                          </button>
                          <button
                            type="button"
                            disabled={rerunningStage !== null}
                            onClick={() =>
                              // Patch v4.53：S5/S6 未完成或草稿改了配音/停顿时，
                              // 自动把起点提到 s5_tts / s6_timeline 再跑到 s7_renderer，
                              // 避免后端因为「s6 没做」直接失败。
                              void handleStageRerunClick(resolveDraftOutStart(), 'draft', 's7_renderer')
                            }
                            title="再出一版审片草稿（540×960 · 15fps），只用于审片，不写 exports/；若 S5/S6 未完成会自动补跑"
                            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-amber-700 bg-white border border-amber-300 rounded-lg hover:bg-amber-100 disabled:opacity-40 disabled:cursor-not-allowed transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                          >
                            {hasDraftVideo ? '再出一版草稿 (540p)' : '先出一版草稿 (540p)'}
                          </button>
                          <button
                            type="button"
                            disabled={!hasDraftVideo}
                            onClick={() => onExportEpisode(episode.episode_id, 'mp4', 'draft')}
                            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                          >
                            <Download className="w-3.5 h-3.5" />
                            下载草稿 (.mp4)
                          </button>
                        </div>
                      </>
                    ) : (
                      <>
                        <p className="text-xs leading-relaxed text-emerald-900">
                          正式高清成片已就绪（1920×1080 · 30fps），已同步至 `exports/`。
                        </p>
                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            onClick={() => onExportEpisode(episode.episode_id, 'mp4', 'final')}
                            className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-medium text-white bg-emerald-600 rounded-lg hover:bg-emerald-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                          >
                            <Download className="w-3.5 h-3.5" />
                            下载正式成片 (.mp4)
                          </button>
                          <button
                            type="button"
                            disabled={rerunningStage !== null}
                            onClick={() =>
                              // Patch v4.53：同「再出一版草稿」——S5/S6 未完成时自动补跑起点。
                              void handleStageRerunClick(resolveDraftOutStart(), 'draft', 's7_renderer')
                            }
                            title="再出一版审片草稿（540×960 · 15fps），只用于审片，不写 exports/；若 S5/S6 未完成会自动补跑"
                            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                          >
                            重新出草稿 (540p)
                          </button>
                        </div>
                      </>
                    )}
                  </div>

                  {/* Export & Delivery Box */}
                  <div className="p-4 border border-slate-200 rounded-xl space-y-3 bg-white">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
                        <FolderOutput className="w-4 h-4 text-blue-600" />
                        成片交付与导出
                      </div>
                      <span
                        className={`text-[11px] font-mono-tabular ${
                          isVideoReady ? 'text-emerald-700 font-medium' : 'text-amber-600'
                        }`}
                      >
                        {isVideoReady ? 'Stage 7 已出片' : '待运行 S5–S7 合成'}
                      </span>
                    </div>

                    <div className="p-2.5 bg-slate-50 border border-slate-200 rounded-lg text-[11px] font-mono-tabular text-slate-600 break-all">
                      本地落盘：{localOutputPath}
                    </div>

                    <div className="flex flex-wrap gap-2">
                      <button
                        type="button"
                        disabled={!isVideoReady}
                        onClick={() => onExportEpisode(episode.episode_id, 'mp4')}
                        className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                      >
                        <Download className="w-3.5 h-3.5" />
                        下载成片 (.mp4)
                      </button>

                      <button
                        type="button"
                        disabled={draftBeats.length === 0}
                        onClick={() => onExportEpisode(episode.episode_id, 'ass')}
                        className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                      >
                        <FileText className="w-3.5 h-3.5" />
                        外挂字幕 (.ass)
                      </button>

                      <button
                        type="button"
                        disabled={draftBeats.length === 0}
                        onClick={() => onExportEpisode(episode.episode_id, 'script')}
                        className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                      >
                        <FileText className="w-3.5 h-3.5" />
                        解说稿 (.md)
                      </button>
                    </div>
                  </div>

                  {/* Patch v4.67：单话「AI 发布文案」面板（发布阶段交付物，与渲染链路无关） */}
                  <PublishCopyPanel
                    episode={episode}
                    onCommitted={onPublishCopyCommitted}
                    onExportPublishText={(episodeId) => onExportEpisode(episodeId, 'publish')}
                  />

                  <div className="p-4 border border-slate-200 rounded-xl space-y-3">
                    <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
                      <Eye className="w-4 h-4 text-slate-500" />
                      当前播放分镜参数
                    </div>
                    {currentVideoSegment ? (
                      <dl className="grid grid-cols-2 gap-y-2.5 text-xs">
                        <dt className="text-slate-500">当前 Beat</dt>
                        <dd className="font-mono-tabular font-medium text-slate-900">
                          {currentVideoSegment.beat.beat_id}
                        </dd>
                        <dt className="text-slate-500">绑定分镜</dt>
                        <dd className="font-mono-tabular font-medium text-slate-900">
                          {currentVideoSegment.beat.target_panel_ids.join(', ')}
                        </dd>
                        <dt className="text-slate-500">FFmpeg 运镜</dt>
                        <dd className="font-mono-tabular font-medium text-blue-700">
                          {currentVideoSegment.beat.motion}
                        </dd>
                        <dt className="text-slate-500">实际送音文本</dt>
                        <dd className="text-slate-800">
                          {resolveSpokenText(currentVideoSegment.beat, rules).spokenText}
                        </dd>
                      </dl>
                    ) : (
                      <p className="text-xs text-slate-500">请先生成解说脚本</p>
                    )}
                  </div>

                  <div className="p-4 bg-slate-50 border border-slate-200 rounded-xl text-xs text-slate-600 leading-relaxed">
                    <strong className="text-slate-900 block mb-1">
                      成片画幅与导出说明：
                    </strong>
                    默认 16:9（1920×1080）横屏标准：主画面等比缩进安全框、四周纯黑留边；竖屏作品可在配置里切回 9:16。成品默认保存在{' '}
                    <code className="font-mono-tabular text-slate-800">07_out/*.mp4</code>，并支持浏览器一键下载 MP4、外挂 ASS 字幕或解说文稿。
                  </div>
                </div>
                </div>
              </div>
            )}
    </>
  );
};

export const PreviewTab = React.memo(PreviewTabImpl);
PreviewTab.displayName = 'PreviewTab';

