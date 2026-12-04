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
import BgmLibraryDrawer from '../BgmLibraryDrawer';
import { MemoryConfirmCard } from '../MemoryConfirmCard';

import type { StudioController } from './useStudioController';
import {
  BULK_ROLE_UNMARKED,
  CALIBRATION_FIELD_OPTIONS,
  SCRIPT_FILTER_LABELS,
  SCRIPT_FILTER_ORDER,
} from './studioHelpers';
import { ScriptBeatRow } from './ScriptBeatRow';

export type ScriptReviewTabProps = Pick<
  StudioController,
  | 'activeTab'
  | 'applyBulkReplace'
  | 'applyBulkSpeaker'
  | 'autoMotionLoading'
  | 'autoPacingLoading'
  | 'batchMenuOpen'
  | 'bulkBarOpen'
  | 'bulkFind'
  | 'bulkNotice'
  | 'bulkReplace'
  | 'bulkRoleFrom'
  | 'bulkRoleTo'
  | 'bulkScope'
  | 'calibrateBusy'
  | 'calibrateFields'
  | 'calibrateNotice'
  | 'calibratePanelOpen'
  | 'calibrateRespectLocks'
  | 'characterCheckBusy'
  | 'collapseAllScenes'
  | 'commitRule'
  | 'config'
  | 'dirtyBeatCount'
  | 'expandAllScenes'
  | 'handleAddBeat'
  | 'handleCollapseToMainPanel'
  | 'handleRunAutoMotions'
  | 'handleRunAutoPacing'
  | 'handleRunCalibrate'
  | 'handleSaveBeats'
  | 'handleSelectScriptFilter'
  | 'handleSuggestBgm'
  | 'jumpToBeatInScript'
  | 'onAddRule'
  | 'onAutoMotions'
  | 'onAutoPacing'
  | 'pronunciationHits'
  | 'roleNames'
  | 'ruleDraft'
  | 'rulePopoverOpen'
  | 'savingBeats'
  | 'scriptFilter'
  | 'scriptFilterState'
  | 'scriptQuery'
  | 'setBatchMenuOpen'
  | 'setBgmDrawerOpen'
  | 'setBulkBarOpen'
  | 'setBulkFind'
  | 'setBulkReplace'
  | 'setBulkRoleFrom'
  | 'setBulkRoleTo'
  | 'setBulkScope'
  | 'setCalibrateFields'
  | 'setCalibratePanelOpen'
  | 'setCalibrateRespectLocks'
  | 'setRuleDraft'
  | 'setRulePopoverOpen'
  | 'setScriptQuery'
  | 'suggestBgmLoading'
>;

const ScriptReviewTabImpl: React.FC<ScriptReviewTabProps> = (props) => {
  const { activeTab, applyBulkReplace, applyBulkSpeaker, autoMotionLoading, autoPacingLoading, batchMenuOpen, bulkBarOpen, bulkFind, bulkNotice, bulkReplace, bulkRoleFrom, bulkRoleTo, bulkScope, calibrateBusy, calibrateFields, calibrateNotice, calibratePanelOpen, calibrateRespectLocks, characterCheckBusy, collapseAllScenes, commitRule, config, dirtyBeatCount, expandAllScenes, handleAddBeat, handleCollapseToMainPanel, handleRunAutoMotions, handleRunAutoPacing, handleRunCalibrate, handleSaveBeats, handleSelectScriptFilter, handleSuggestBgm, jumpToBeatInScript, onAddRule, onAutoMotions, onAutoPacing, pronunciationHits, roleNames, ruleDraft, rulePopoverOpen, savingBeats, scriptFilter, scriptFilterState, scriptQuery, setBatchMenuOpen, setBgmDrawerOpen, setBulkBarOpen, setBulkFind, setBulkReplace, setBulkRoleFrom, setBulkRoleTo, setBulkScope, setCalibrateFields, setCalibratePanelOpen, setCalibrateRespectLocks, setRuleDraft, setRulePopoverOpen, setScriptQuery, suggestBgmLoading } = props;
  return (
    <>
          {activeTab === 'script' && (
            <>
            {/* Patch v4.45：全话批量核查与替换（轻量可折叠，默认收起）。
                只改草稿：保存与从 S5 重跑配音仍走下面命令栏的「保存并重配」。
                刻意不碰行内 [sfx:key] 编辑器与音效资源库页的交互。 */}
            <div className="border-b border-slate-200 bg-slate-50/70">
              <button
                type="button"
                onClick={() => setBulkBarOpen((open) => !open)}
                aria-expanded={bulkBarOpen}
                className="w-full px-5 py-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-left cursor-pointer hover:bg-slate-100/70"
              >
                <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-700">
                  <Wand2 className="w-3.5 h-3.5" />
                  全话批量核查与替换
                </span>
                <span className="text-[11px] text-slate-500">
                  多音字命中 {pronunciationHits.beatCount} 句 ·{' '}
                  {pronunciationHits.ruleCount} 条规则
                </span>
                <span className="ml-auto text-[11px] text-slate-400">
                  {bulkBarOpen ? '收起' : '展开'}
                </span>
                {bulkBarOpen ? (
                  <ChevronUp className="w-3.5 h-3.5 text-slate-400" />
                ) : (
                  <ChevronDown className="w-3.5 h-3.5 text-slate-400" />
                )}
              </button>
              {bulkBarOpen && (
                <div className="px-5 pb-3 space-y-2">
                  {/* ① 多音字命中概览 + 一键定位 */}
                  <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-600">
                    <span className="font-medium text-slate-700">多音字命中概览</span>
                    <span className="font-mono-tabular">
                      {pronunciationHits.beatCount} 句 / {pronunciationHits.ruleCount} 条规则
                    </span>
                    <button
                      type="button"
                      disabled={!pronunciationHits.firstBeatId}
                      onClick={() => {
                        if (pronunciationHits.firstBeatId) {
                          jumpToBeatInScript(pronunciationHits.firstBeatId);
                        }
                      }}
                      className="inline-flex items-center gap-1 px-2 py-1 text-[11px] text-blue-700 bg-blue-50 border border-blue-200 rounded-lg hover:bg-blue-100 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      <Search className="w-3 h-3" />
                      跳到第一处
                    </button>
                    <span className="text-slate-400">
                      口径与行内送音一致（只影响送音，不改字幕）
                    </span>
                  </div>

                  {/* ② 全话查找替换（作用域可选） */}
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[11px] font-medium text-slate-700">查找替换</span>
                    <input
                      value={bulkFind}
                      onChange={(event) => setBulkFind(event.target.value)}
                      placeholder="查找（按字面量匹配）"
                      aria-label="全话查找文字"
                      className="w-[180px] px-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                    />
                    <input
                      value={bulkReplace}
                      onChange={(event) => setBulkReplace(event.target.value)}
                      placeholder="替换为（可留空 = 删除）"
                      aria-label="全话替换文字"
                      className="w-[180px] px-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                    />
                    <select
                      value={bulkScope}
                      onChange={(event) =>
                        setBulkScope(event.target.value as 'narration' | 'tts' | 'both')
                      }
                      aria-label="替换作用域"
                      className="px-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg cursor-pointer"
                    >
                      <option value="narration">仅字幕</option>
                      <option value="tts">仅送音</option>
                      <option value="both">字幕+送音</option>
                    </select>
                    <button
                      type="button"
                      onClick={applyBulkReplace}
                      disabled={!bulkFind}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-lg cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      全话替换
                    </button>
                  </div>

                  {/* ③ 全话说话人批改 */}
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[11px] font-medium text-slate-700">说话人批改</span>
                    <select
                      value={bulkRoleFrom}
                      onChange={(event) => setBulkRoleFrom(event.target.value)}
                      aria-label="要批改的原角色"
                      className="px-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg cursor-pointer"
                    >
                      <option value="">原角色…</option>
                      <option value={BULK_ROLE_UNMARKED}>（未标记）</option>
                      {roleNames.map((name) => (
                        <option key={name} value={name}>
                          {name}
                        </option>
                      ))}
                    </select>
                    <input
                      value={bulkRoleTo}
                      onChange={(event) => setBulkRoleTo(event.target.value)}
                      placeholder="批改为…"
                      aria-label="批改后的说话角色"
                      list="bulk-speaker-role-options"
                      className="w-[140px] px-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                    />
                    <datalist id="bulk-speaker-role-options">
                      {roleNames.map((name) => (
                        <option key={name} value={name} />
                      ))}
                    </datalist>
                    <button
                      type="button"
                      onClick={applyBulkSpeaker}
                      disabled={!bulkRoleFrom || !bulkRoleTo.trim()}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      批改说话人
                    </button>
                    <span className="text-slate-400 text-[11px]">
                      改角色会同时清掉这句的逐句音色，避免串味
                    </span>
                  </div>

                  {bulkNotice && (
                    <p className="text-[11px] text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg px-2 py-1">
                      {bulkNotice}
                    </p>
                  )}
                </div>
              )}
            </div>
            {/* Patch v4.35：吸顶双区命令栏。
               左区＝定位（搜索 / 筛选 / 展开折叠），右区＝落盘（未保存计数 + 两个保存按钮），
               第二行＝批量处理与辅助入口。sticky 让长表格滚动时命令栏始终在手边，
               也修掉了 v4.34「按钮全挤成图标、标题看不出功能」的可用性问题。 */}
            <div className="sticky top-0 z-20 px-5 py-2.5 bg-white/95 backdrop-blur border-b border-slate-200">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                {/* 左区：即时搜索 */}
                <div className="relative">
                  <Search className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none" />
                  <input
                    type="search"
                    value={scriptQuery}
                    onChange={(event) => setScriptQuery(event.target.value)}
                    placeholder="搜索 beat_id / 字幕 / 角色 / 分镜"
                    aria-label="搜索解说句"
                    className="w-[240px] pl-8 pr-2 py-1.5 text-xs bg-white border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                  />
                </div>
                {/* 左区：轻量筛选（带计数） */}
                <div className="flex items-center gap-1" role="group" aria-label="解说句筛选">
                  {SCRIPT_FILTER_ORDER.map((key) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => handleSelectScriptFilter(key)}
                      aria-pressed={scriptFilter === key}
                      className={`inline-flex items-center gap-1 px-2 py-1 text-[11px] rounded-lg border cursor-pointer transition-colors ${
                        scriptFilter === key
                          ? 'text-blue-700 bg-blue-50 border-blue-300'
                          : 'text-slate-600 bg-white border-slate-200 hover:bg-slate-50'
                      }`}
                    >
                      {SCRIPT_FILTER_LABELS[key]}
                      <span className="font-mono-tabular text-slate-400">
                        {scriptFilterState.counts[key]}
                      </span>
                    </button>
                  ))}
                </div>
                {/* 左区：展开 / 折叠（带文字，v4.25 起保留的能力） */}
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={expandAllScenes}
                    title="展开全部幕，逐句审核解说与多音字"
                    className="inline-flex items-center gap-1 px-2.5 py-1 text-[11px] text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 cursor-pointer"
                  >
                    <ChevronDown className="w-3.5 h-3.5" />
                    展开全部
                  </button>
                  <button
                    type="button"
                    onClick={collapseAllScenes}
                    title="全部折叠，只保留幕标题与要点"
                    className="inline-flex items-center gap-1 px-2.5 py-1 text-[11px] text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 cursor-pointer"
                  >
                    <ChevronRight className="w-3.5 h-3.5" />
                    全部折叠
                  </button>
                </div>
                {/* 右区：未保存计数 + 保存 */}
                <div className="ml-auto flex items-center gap-2">
                  <span
                    title={dirtyBeatCount > 0 ? '这些句子还没保存到磁盘' : '所有改动都已保存'}
                    className={`text-xs ${dirtyBeatCount > 0 ? 'text-amber-700' : 'text-slate-400'}`}
                  >
                    {dirtyBeatCount > 0 ? `${dirtyBeatCount} 处未保存` : '已全部保存'}
                  </span>
                  <button
                    type="button"
                    disabled={savingBeats || characterCheckBusy}
                    onClick={() => void handleSaveBeats(false)}
                    title={characterCheckBusy ? '正在预检角色名写法，请稍候…' : '保存解说稿（Cmd/Ctrl+S）'}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer disabled:opacity-60 disabled:cursor-not-allowed"
                  >
                    {savingBeats ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <FileText className="w-3.5 h-3.5" />
                    )}
                    保存草稿
                    <kbd className="text-[10px] text-slate-400 font-sans">⌘S</kbd>
                  </button>
                  <button
                    type="button"
                    disabled={savingBeats || characterCheckBusy}
                    onClick={() => void handleSaveBeats(true)}
                    title="保存并从 Stage 5 重跑配音（会作废旧配音重新合成）"
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-lg cursor-pointer disabled:opacity-60 disabled:cursor-not-allowed"
                  >
                    {savingBeats ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <RotateCcw className="w-3.5 h-3.5" />
                    )}
                    保存并重配
                    <kbd className="text-[10px] text-blue-200 font-sans">⇧⌘S</kbd>
                  </button>
                </div>
              </div>

              {/* 第二行：批量处理 + 辅助入口 */}
              <div className="flex flex-wrap items-center gap-2 mt-2">
                <div className="relative">
                  <button
                    type="button"
                    onClick={() => setBatchMenuOpen((open) => !open)}
                    aria-haspopup="menu"
                    aria-expanded={batchMenuOpen}
                    className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer"
                  >
                    <Wand2 className="w-3.5 h-3.5" />
                    批量处理
                    <ChevronDown className="w-3.5 h-3.5" />
                  </button>
                  {batchMenuOpen && (
                    <div
                      role="menu"
                      className="absolute left-0 top-full z-30 mt-1 w-[340px] rounded-xl border border-slate-200 bg-white shadow-lg py-1"
                    >
                      {(
                        [
                          {
                            key: 'add',
                            icon: Plus,
                            title: '新增解说句',
                            hint: '在末尾加一句新解说；新句要重新配音，需从 S5 起重跑',
                            run: () => handleAddBeat(),
                            disabled: false,
                          },
                          {
                            key: 'pacing',
                            icon: Clock,
                            title: '自动节奏留白',
                            hint: '按叙事节奏优化句间停顿；仅需重跑 S6~S7，0 TTS 费用',
                            run: () => void handleRunAutoPacing(),
                            disabled: autoPacingLoading || !onAutoPacing,
                          },
                          {
                            key: 'motion',
                            icon: Wand2,
                            title: '自动分配动效',
                            hint: '按分镜尺寸与情绪自动挑运镜；仅需重跑 S6~S7，0 TTS 费用',
                            run: () => void handleRunAutoMotions(),
                            disabled: autoMotionLoading || !onAutoMotions,
                          },
                          {
                            key: 'collapse',
                            icon: Film,
                            title: '全部按主画面',
                            hint: '把「一句多格画面」收敛为只播主画面；仅需重跑 S6~S7，0 TTS 费用',
                            run: () => handleCollapseToMainPanel(),
                            disabled: false,
                          },
                          {
                            key: 'bgm',
                            icon: Sparkles,
                            title: '补全各幕 AI 配乐建议',
                            hint: 'AI 推断各幕配乐情绪与搜歌关键词；仅需重跑 S7，0 TTS 费用',
                            run: () => void handleSuggestBgm(),
                            disabled: suggestBgmLoading,
                          },
                        ] as const
                      ).map((item) => {
                        const ItemIcon = item.icon;
                        return (
                          <button
                            key={item.key}
                            type="button"
                            role="menuitem"
                            disabled={item.disabled}
                            onClick={() => {
                              setBatchMenuOpen(false);
                              item.run();
                            }}
                            className="w-full px-3 py-2 text-left hover:bg-slate-50 flex gap-2.5 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                          >
                            <ItemIcon className="w-4 h-4 mt-0.5 shrink-0 text-slate-500" />
                            <span className="min-w-0">
                              <span className="block text-xs font-medium text-slate-800">
                                {item.title}
                              </span>
                              <span className="block text-[11px] text-slate-500">{item.hint}</span>
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => setBgmDrawerOpen(true)}
                  className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer"
                >
                  <Music className="w-3.5 h-3.5" />
                  BGM 曲库
                </button>
                {/* Patch v4.47：AI 一键校正（情绪 / 声场 / 语气停顿 / 句中音效 / 留白 / 运镜）。 */}
                <div className="relative">
                  <button
                    type="button"
                    onClick={() => setCalibratePanelOpen((open) => !open)}
                    aria-expanded={calibratePanelOpen}
                    aria-label="AI 一键校正设置"
                    className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer"
                  >
                    {calibrateBusy ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <Sparkles className="w-3.5 h-3.5" />
                    )}
                    AI 一键校正
                    <ChevronDown className="w-3.5 h-3.5" />
                  </button>
                  {calibratePanelOpen && (
                    <div className="absolute left-0 top-full z-30 mt-1 w-[320px] rounded-xl border border-slate-200 bg-white shadow-lg p-3 space-y-2">
                      <p className="text-[11px] text-slate-500 leading-relaxed">
                        用「AI 校正模型」把这一话统一精修一遍：情绪、声场、语气停顿、句中音效、留白与运镜一次过完。
                        字幕正文不会被改，人工锁定的字段也不会被覆盖。
                      </p>
                      <p className="text-[10px] text-slate-400 leading-relaxed">
                        三分类口径：旁白句不给情绪 / 声场；带引号对白按台词给情绪，电话 / 广播 / 机械语境才用对应声场；
                        回忆与内心独白优先回忆回声。
                      </p>
                      <div className="grid grid-cols-2 gap-1">
                        {CALIBRATION_FIELD_OPTIONS.map((option) => {
                          const checked = calibrateFields.includes(option.value);
                          return (
                            <label
                              key={option.value}
                              className="inline-flex items-center gap-1.5 text-[11px] text-slate-700 cursor-pointer"
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={(event) =>
                                  setCalibrateFields((prev) =>
                                    event.target.checked
                                      ? [...prev, option.value]
                                      : prev.filter((item) => item !== option.value)
                                  )
                                }
                                aria-label={`校正字段 ${option.label}`}
                                className="accent-blue-600"
                              />
                              {option.label}
                            </label>
                          );
                        })}
                      </div>
                      <label className="flex items-center gap-2 text-[11px] text-slate-700 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={calibrateRespectLocks}
                          onChange={(event) => setCalibrateRespectLocks(event.target.checked)}
                          aria-label="保留人工锁定"
                          className="accent-blue-600"
                        />
                        保留人工锁定（不改被手动改过的句子）
                      </label>
                      <div className="text-[10px] text-slate-400">
                        当前生效校正模型：
                        {config.calibratorModel?.trim()
                          ? config.calibratorModel
                          : '（留空：沿用脚本模型）'}
                      </div>
                      {calibrateNotice && (
                        <div className="text-[11px] text-slate-600 leading-relaxed">
                          {calibrateNotice}
                        </div>
                      )}
                      <button
                        type="button"
                        disabled={calibrateBusy || calibrateFields.length === 0}
                        onClick={() => void handleRunCalibrate()}
                        className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-lg cursor-pointer disabled:opacity-60 disabled:cursor-not-allowed"
                      >
                        {calibrateBusy ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Sparkles className="w-3.5 h-3.5" />
                        )}
                        {calibrateBusy ? '校正中…' : '开始校正'}
                      </button>
                    </div>
                  )}
                </div>
                <div className="relative">
                  <button
                    type="button"
                    onClick={() => setRulePopoverOpen((open) => !open)}
                    aria-expanded={rulePopoverOpen}
                    className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer"
                  >
                    <BookOpen className="w-3.5 h-3.5" />
                    多音字规则
                  </button>
                  {rulePopoverOpen && (
                    <div className="absolute left-0 top-full z-30 mt-1 w-[300px] rounded-xl border border-slate-200 bg-white shadow-lg p-3 space-y-2">
                      <p className="text-[11px] text-slate-500 leading-relaxed">
                        就地新增一条送音替换规则（只影响送音文本，不改字幕）。添加后规则列表立即刷新。
                      </p>
                      <input
                        value={ruleDraft.source}
                        onChange={(event) =>
                          setRuleDraft((prev) => ({ ...prev, source: event.target.value }))
                        }
                        placeholder="原字，如 旻知"
                        aria-label="多音字原字"
                        className="w-full px-2 py-1.5 text-xs border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                      />
                      <input
                        value={ruleDraft.replacement}
                        onChange={(event) =>
                          setRuleDraft((prev) => ({ ...prev, replacement: event.target.value }))
                        }
                        placeholder="送音字，如 闵智"
                        aria-label="多音字送音字"
                        className="w-full px-2 py-1.5 text-xs border border-slate-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-600/20"
                      />
                      <div className="flex items-center justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => {
                            setRuleDraft({ source: '', replacement: '' });
                            setRulePopoverOpen(false);
                          }}
                          className="px-2.5 py-1 text-xs text-slate-600 hover:text-slate-900 cursor-pointer"
                        >
                          取消
                        </button>
                        <button
                          type="button"
                          onClick={commitRule}
                          disabled={!ruleDraft.source.trim() || !ruleDraft.replacement.trim() || !onAddRule}
                          className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-lg cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          <Plus className="w-3.5 h-3.5" />
                          添加规则
                        </button>
                      </div>
                    </div>
                  )}
                </div>
                {/* Patch v4.35：配音模型只在这里展示一次，不再在 120 行里重复。 */}
                <span className="ml-auto text-[11px] text-slate-500">
                  配音模型：{config.ttsModel}
                </span>
              </div>
            </div>
            </>
          )}
    </>
  );
};

export const ScriptReviewTab = React.memo(ScriptReviewTabImpl);
ScriptReviewTab.displayName = 'ScriptReviewTab';

export type ScriptReviewTableProps = Pick<
  StudioController,
  | 'activeTab'
  | 'auditionBusyBeatId'
  | 'bgmLibrary'
  | 'bgmPlayingSceneId'
  | 'compressingSceneId'
  | 'config'
  | 'dirtySceneKeys'
  | 'expandedSceneKeys'
  | 'handleApplySfxSuggestion'
  | 'handleCompressMontage'
  | 'handleDeleteBeat'
  | 'handleInsertBeat'
  | 'handlePreviewAudio'
  | 'handlePreviewBeatVoice'
  | 'handleRemoveSfxTag'
  | 'handleRowAddPanelAt'
  | 'handleRowChangeEmotion'
  | 'handleRowChangeMotion'
  | 'handleRowChangePanel'
  | 'handleRowChangePanelAt'
  | 'handleRowChangePause'
  | 'handleRowChangePitch'
  | 'handleRowChangeRole'
  | 'handleRowChangeScene'
  | 'handleRowChangeText'
  | 'handleRowChangeVoiceEffect'
  | 'handleRowChangeVoiceOverride'
  | 'handleRowNudgeSpeed'
  | 'handleRowPickTag'
  | 'handleRowRegenerate'
  | 'handleRowRemovePanelAt'
  | 'handleRowResetPerformanceField'
  | 'handleRowResetSpeed'
  | 'handleRowToggleTagPicker'
  | 'isBeatAiCalibrated'
  | 'isFilteringBeats'
  | 'panelMap'
  | 'panelOptions'
  | 'persistSceneBgm'
  | 'playingBeatId'
  | 'roleNames'
  | 'rules'
  | 'sceneBgmSavingId'
  | 'sceneOptions'
  | 'scopePanelIds'
  | 'scriptFilter'
  | 'scriptQuery'
  | 'seriesTts'
  | 'setScriptFilter'
  | 'setScriptQuery'
  | 'setZoomBeatId'
  | 'tagPickerBeatId'
  | 'toggleBgmPreview'
  | 'toggleScene'
  | 'ttsSelections'
  | 'ttsTextareaRefs'
  | 'visibleSceneGroups'
  | 'voiceGroups'
  | 'voiceOptionMap'
  | 'voiceOptions'
  | 'regenerateEnabled'
  | 'sfxLibrary'
>;

const ScriptReviewTableImpl: React.FC<ScriptReviewTableProps> = (props) => {
  const { activeTab, auditionBusyBeatId, bgmLibrary, bgmPlayingSceneId, compressingSceneId, config, dirtySceneKeys, expandedSceneKeys, handleApplySfxSuggestion, handleCompressMontage, handleDeleteBeat, handleInsertBeat, handlePreviewAudio, handlePreviewBeatVoice, handleRemoveSfxTag, handleRowAddPanelAt, handleRowChangeEmotion, handleRowChangeMotion, handleRowChangePanel, handleRowChangePanelAt, handleRowChangePause, handleRowChangePitch, handleRowChangeRole, handleRowChangeScene, handleRowChangeText, handleRowChangeVoiceEffect, handleRowChangeVoiceOverride, handleRowNudgeSpeed, handleRowPickTag, handleRowRegenerate, handleRowRemovePanelAt, handleRowResetPerformanceField, handleRowResetSpeed, handleRowToggleTagPicker, isBeatAiCalibrated, isFilteringBeats, panelMap, panelOptions, persistSceneBgm, playingBeatId, roleNames, rules, sceneBgmSavingId, sceneOptions, scopePanelIds, scriptFilter, scriptQuery, seriesTts, setScriptFilter, setScriptQuery, setZoomBeatId, tagPickerBeatId, toggleBgmPreview, toggleScene, ttsSelections, ttsTextareaRefs, visibleSceneGroups, voiceGroups, voiceOptionMap, voiceOptions, regenerateEnabled, sfxLibrary } = props;
  return (
    <>
            {/* TAB 2: Script & Polyphone Editor */}
            {activeTab === 'script' && (
              <div className="space-y-5">
                {/* Patch v4.50：筛选 / 搜索真正生效——只渲染命中的分句，
                    0 命中的空幕自动隐藏；没有命中时给出空状态与一键重置。 */}
                {visibleSceneGroups.length === 0 ? (
                  <div className="bg-white border border-slate-200 rounded-xl p-8 text-center space-y-3">
                    <p className="text-sm text-slate-600">
                      当前筛选「{SCRIPT_FILTER_LABELS[scriptFilter]}」
                      {scriptQuery.trim() ? `（关键词：${scriptQuery.trim()}）` : ''}
                      暂无匹配的分镜头
                    </p>
                    <button
                      type="button"
                      onClick={() => {
                        setScriptFilter('all');
                        setScriptQuery('');
                      }}
                      className="px-3 py-1.5 text-xs font-medium text-blue-700 bg-blue-50 border border-blue-200 rounded-lg hover:bg-blue-100 cursor-pointer"
                    >
                      显示全部分镜
                    </button>
                  </div>
                ) : (
                visibleSceneGroups.map((group) => {
                  const scene = group.scene;
                  // Patch v4.25：这一幕当前是否展开（折叠态不挂载表格 DOM）。
                  const isExpanded = expandedSceneKeys.has(group.key);
                  const sceneDurationMs = group.beats.reduce(
                    (sum, beat) => sum + (beat.audio_duration_ms || 0),
                    0
                  );
                  const explicitTrack = scene?.bgm
                    ? bgmLibrary?.tracks.find((track) => track.filename === scene.bgm)
                    : undefined;
                  // 自动匹配：本幕未显式选曲时，按情绪档同名曲目（去后缀）尝试命中，
                  // 与后端 resolve_scene_bgm_path 的 mood 同名匹配口径一致。
                  const autoMatchedTrack =
                    scene && !scene.bgm && scene.bgm_mood
                      ? bgmLibrary?.tracks.find(
                          (track) => track.filename.replace(/\.[^.]+$/, '') === scene.bgm_mood
                        )
                      : undefined;
                  const selectedTrack = explicitTrack ?? autoMatchedTrack;
                  const isAutoMatched = !explicitTrack && !!autoMatchedTrack;
                  return (
                    <section
                      key={group.key}
                      className="bg-white border border-slate-200 rounded-xl overflow-hidden"
                    >
                      {/* Patch v4.25：幕头部兼折叠开关。
                          折叠态只渲染这一行（<table> / <tr> 完全不挂载），
                          200~300 分镜的一话才不会在打开审核台时卡住。 */}
                      <div
                        role="button"
                        tabIndex={0}
                        aria-expanded={isExpanded}
                        onClick={() => toggleScene(group.key)}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter' || event.key === ' ') {
                            event.preventDefault();
                            toggleScene(group.key);
                          }
                        }}
                        title={isExpanded ? '点击收起本幕' : '点击展开本幕'}
                        className="flex flex-wrap items-center gap-x-3 gap-y-2 px-4 py-3 border-b border-slate-100 bg-slate-50/60 cursor-pointer hover:bg-slate-100/70"
                      >
                        <span className="inline-flex items-center justify-center w-5 h-5 rounded text-slate-500">
                          {isExpanded ? (
                            <ChevronDown className="h-4 w-4" />
                          ) : (
                            <ChevronRight className="h-4 w-4" />
                          )}
                        </span>
                        <span className="inline-flex items-center justify-center min-w-[3.5rem] px-2 py-1 rounded-md bg-slate-900 text-white text-xs font-semibold">
                          {scene ? `第 ${scene.scene_index} 幕` : '未归幕'}
                        </span>
                        <div className="min-w-[10rem]">
                          <p className="text-sm font-semibold text-slate-800">
                            {scene ? scene.title || '未命名幕' : '未归幕的解说句'}
                            {scene?.location && (
                              <span className="ml-2 text-xs font-normal text-slate-500">
                                · {scene.location}
                              </span>
                            )}
                          </p>
                          <p className="text-[11px] text-slate-500">
                            {/* Patch v4.50：筛选态显示「命中 N 句」，避免把过滤后的
                                句数误读成整幕总量。 */}
                            {isFilteringBeats ? `命中 ${group.beats.length} 句` : `${group.beats.length} 句`} · 配音合计{' '}
                            {(sceneDurationMs / 1000).toFixed(1)}s
                          </p>
                          {/* Patch v4.35：去掉「未保存 / bgm_mood」胶囊徽标，
                              改成一行纯文本 + 圆点分隔，别把幕头部撑成两行。 */}
                          {(dirtySceneKeys.has(group.key) ||
                            (scene && (scene.bgm_mood || scene.bgm_suggestion))) && (
                            <p className="text-[11px] text-slate-500 flex items-center gap-1.5 flex-wrap mt-0.5">
                              {dirtySceneKeys.has(group.key) && (
                                <span className="text-amber-600" title="这一幕有未保存的改动">
                                  未保存
                                </span>
                              )}
                              {scene?.bgm_mood && (
                                <span className="inline-flex items-center gap-1 text-violet-600">
                                  <Music className="h-3 w-3" />
                                  {scene.bgm_mood}
                                </span>
                              )}
                              {scene?.bgm_suggestion && (
                                <span className="truncate max-w-[16rem]" title={scene.bgm_suggestion}>
                                  {scene.bgm_suggestion}
                                </span>
                              )}
                            </p>
                          )}
                        </div>
                        {scene && (
                          // Patch v4.25：点 BGM 控件不能顺手把幕折叠掉。
                          <div
                            className="flex items-center gap-2 ml-auto"
                            onClick={(event) => event.stopPropagation()}
                            onKeyDown={(event) => event.stopPropagation()}
                          >
                            {/* Patch v4.44：把这一幕里连续的动作解说压成多镜蒙太奇 */}
                            <button
                              type="button"
                              onClick={() => void handleCompressMontage(scene.scene_id)}
                              disabled={compressingSceneId === scene.scene_id}
                              aria-label={`压缩第 ${scene.scene_index} 幕的连招`}
                              title="把这一幕里连续的动作解说压成一条多镜蒙太奇（只动这一幕）"
                              className="inline-flex items-center gap-1 px-2 py-1.5 text-[11px] text-slate-600 bg-white border border-slate-200 rounded-lg hover:border-slate-400 hover:text-slate-900 disabled:opacity-50 cursor-pointer whitespace-nowrap"
                            >
                              {compressingSceneId === scene.scene_id ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : (
                                <Scissors className="h-3 w-3" />
                              )}
                              压缩连招
                            </button>
                            <select
                              value={scene.bgm ?? ''}
                              disabled={sceneBgmSavingId === scene.scene_id}
                              onChange={(event) =>
                                void persistSceneBgm(scene.scene_id, {
                                  bgm: event.target.value === '' ? null : event.target.value,
                                })
                              }
                              title="本幕 BGM：自动按情绪匹配 / 显式静音 / 指定曲目"
                              className="max-w-[11rem] px-2 py-1.5 text-[11px] bg-white border border-slate-200 rounded-lg"
                            >
                              <option value="">自动匹配（按情绪/作品默认）</option>
                              <option value="none">本幕静音（none）</option>
                              {(bgmLibrary?.tracks ?? []).map((track) => (
                                <option key={`${track.scope}-${track.filename}`} value={track.filename}>
                                  {track.scope === 'series' ? '作品' : '全局'}·{track.filename}
                                </option>
                              ))}
                            </select>
                            <select
                              value={scene.bgm_gain_db ?? ''}
                              disabled={sceneBgmSavingId === scene.scene_id}
                              onChange={(event) =>
                                void persistSceneBgm(scene.scene_id, {
                                  bgm_gain_db:
                                    event.target.value === '' ? null : Number(event.target.value),
                                })
                              }
                              title="本幕 BGM 音量增益"
                              className="px-2 py-1.5 text-[11px] bg-white border border-slate-200 rounded-lg"
                            >
                              <option value="">默认音量</option>
                              <option value={-10}>-10 dB</option>
                              <option value={-12}>-12 dB</option>
                              <option value={-14}>-14 dB</option>
                              <option value={-16}>-16 dB</option>
                              <option value={-18}>-18 dB</option>
                            </select>
                            {isAutoMatched && autoMatchedTrack && (
                              <span
                                className="text-[11px] text-emerald-700 whitespace-nowrap"
                                title="本幕未显式选曲，按情绪档自动命中的曲目"
                              >
                                自动命中：{autoMatchedTrack.filename}
                              </span>
                            )}
                            {selectedTrack && (
                              /* Patch v4.35：原生 <audio controls>（160px）换成迷你按钮，
                                 全局单一 Audio 实例，点谁停谁。 */
                              <button
                                type="button"
                                onClick={() =>
                                  toggleBgmPreview(scene.scene_id, selectedTrack.url)
                                }
                                aria-label={
                                  isAutoMatched ? '试听自动命中的曲目' : '试听本幕曲目'
                                }
                                title={isAutoMatched ? '试听自动命中的曲目' : '试听本幕曲目'}
                                className="w-7 h-7 flex items-center justify-center rounded border border-slate-200 bg-white text-slate-500 hover:border-slate-400 hover:text-slate-900 cursor-pointer"
                              >
                                {bgmPlayingSceneId === scene.scene_id ? (
                                  <Square className="w-3 h-3" />
                                ) : (
                                  <Play className="w-3 h-3" />
                                )}
                              </button>
                            )}
                            {sceneBgmSavingId === scene.scene_id && (
                              <Loader2 className="h-4 w-4 animate-spin text-blue-600" />
                            )}
                          </div>
                        )}
                      </div>
                      {isExpanded && (
                        <div className="overflow-x-auto">
                          <table className="w-full text-left border-collapse">
                            <thead>
                              <tr className="bg-slate-50 border-b border-slate-200 text-xs font-medium text-slate-500">
                                <th className="py-3 pl-5 pr-2 w-20">分镜</th>
                                <th className="py-3 px-3 min-w-[260px]">
                                  字幕原文 (narration_text · 屏幕显示)
                                </th>
                                <th className="py-3 px-3 min-w-[220px]">
                                  TTS 送音文本（整句 · 不改字幕）
                                </th>
                                <th className="py-3 px-3 min-w-[185px]">
                                  配音角色与语速
                                </th>
                                {/* Patch v4.29：加宽「运镜与停顿」列，保证停顿数字框不被挤扁。 */}
                                <th className="py-3 px-3 w-44 min-w-[176px]">运镜与停顿</th>
                                <th className="py-3 pl-3 pr-5 w-32 text-right">试听 / 插入 / 删</th>
                              </tr>
                            </thead>
                            <tbody className="divide-y divide-slate-100 text-xs align-top">
                              {group.beats.map((beat) => (
                                <ScriptBeatRow
                                  key={beat.beat_id}
                                  beat={beat}
                                  panel={panelMap.get(beat.target_panel_ids[0])}
                                  panelOptions={panelOptions}
                                  sceneOptions={sceneOptions}
                                  rules={rules}
                                  ttsModel={config.ttsModel}
                                  seriesTts={seriesTts}
                                  roleNames={roleNames}
                                  voiceGroups={voiceGroups}
                                  voiceOptions={voiceOptions}
                                  voiceOptionMap={voiceOptionMap}
                                  regenerateEnabled={regenerateEnabled}
                                  playingBeatId={playingBeatId}
                                  /* Patch v4.49：AI 校正高亮 + 即时试听忙碌态。 */
                                  aiCalibrated={isBeatAiCalibrated(beat)}
                                  auditionBusyBeatId={auditionBusyBeatId}
                                  tagPickerOpen={tagPickerBeatId === beat.beat_id}
                                  ttsTextareaRefs={ttsTextareaRefs}
                                  ttsSelections={ttsSelections}
                                  onChangeText={handleRowChangeText}
                                  onChangeRole={handleRowChangeRole}
                                  onChangeVoiceOverride={handleRowChangeVoiceOverride}
                                  onPreviewVoice={handlePreviewBeatVoice}
                                  onNudgeSpeed={handleRowNudgeSpeed}
                                  onResetSpeed={handleRowResetSpeed}
                                  onChangeMotion={handleRowChangeMotion}
                                  onChangePause={handleRowChangePause}
                                  onChangePanel={handleRowChangePanel}
                                  onChangePanelAt={handleRowChangePanelAt}
                                  onRemovePanelAt={handleRowRemovePanelAt}
                                  scopePanelIds={scopePanelIds}
                                  panelsById={panelMap}
                                  onAddPanelAt={handleRowAddPanelAt}
                                  sfxLibrary={sfxLibrary}
                                  onApplySfxSuggestion={handleApplySfxSuggestion}
                                  onRemoveSfxTag={handleRemoveSfxTag}
                                  onChangeScene={handleRowChangeScene}
                                  onToggleTagPicker={handleRowToggleTagPicker}
                                  onPickTag={handleRowPickTag}
                                  onPreview={handlePreviewAudio}
                                  onRegenerate={handleRowRegenerate}
                                  onInsert={handleInsertBeat}
                                  onDelete={handleDeleteBeat}
                                  onZoom={setZoomBeatId}
                                  onChangeEmotion={handleRowChangeEmotion}
                                  onChangeVoiceEffect={handleRowChangeVoiceEffect}
                                  onChangePitch={handleRowChangePitch}
                                  onResetPerformanceField={handleRowResetPerformanceField}
                                />
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </section>
                  );
                })
                )}
              </div>
            )}
    </>
  );
};

export const ScriptReviewTable = React.memo(ScriptReviewTableImpl);
ScriptReviewTable.displayName = 'ScriptReviewTable';

