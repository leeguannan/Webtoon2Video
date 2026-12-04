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
  CHARACTER_FIELD_LABELS,
  CHARACTER_REASON_LABELS,
  CHARACTER_SYNC_ACTION_LABELS,
  buildCharacterSyncGroups,
} from './studioHelpers';

export type CharacterSyncModalProps = Pick<
  StudioController,
  | 'charPrompt'
  | 'charSyncChoices'
  | 'handleCharPromptCancel'
  | 'handleCharPromptSaveAsIs'
  | 'handleCharPromptUnify'
  | 'setCharPrompt'
  | 'setCharSyncChoices'
>;

const CharacterSyncModalImpl: React.FC<CharacterSyncModalProps> = (props) => {
  const { charPrompt, charSyncChoices, handleCharPromptCancel, handleCharPromptSaveAsIs, handleCharPromptUnify, setCharPrompt, setCharSyncChoices } = props;
  return (
    <>
      {/* Patch v4.23：角色名写法告警的应用内确认弹窗（禁用 window.confirm / window.alert）。 */}
      {charPrompt && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-[1px] p-4"
          role="dialog"
          aria-modal="true"
          aria-label="角色名写法确认"
          onClick={() => {
            if (!charPrompt.busy) setCharPrompt(null);
          }}
        >
          <div
            className="w-full max-w-2xl max-h-[85vh] flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xl"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="flex shrink-0 items-start gap-2 border-b border-slate-100 px-4 py-3">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-amber-600" />
              <div className="flex-1 space-y-1">
                <p className="text-sm font-semibold text-slate-900">
                  这批解说里有 {charPrompt.warnings.length} 处角色名写法与规范名不一致
                </p>
                <p className="text-[11px] leading-4 text-slate-500">
                  你的修改不会被自动改写。选择「仍按我的修改保存」原样落盘；
                  选择「按建议统一为规范名并保存」才会把下面这些写法替换成规范名。
                </p>
              </div>
              {/* Patch v4.27：右上角关闭按钮（保存进行中时禁用，避免中断落盘）。 */}
              <button
                type="button"
                disabled={charPrompt.busy}
                onClick={() => setCharPrompt(null)}
                aria-label="关闭角色名写法确认"
                title="关闭"
                className="shrink-0 w-6 h-6 flex items-center justify-center rounded text-slate-400 hover:bg-slate-100 hover:text-slate-700 transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            {/* Patch v4.27：明细列表与「档案同步」合并进同一个滚动容器，
                否则下面的档案同步区会把上面的明细压扁、底部按钮被挤出屏幕。 */}
            <div className="flex-1 min-h-0 overflow-y-auto px-4 py-3 text-xs text-slate-700">
              <div className="space-y-2">
                {charPrompt.warnings.map((warning, index) => (
                  <div
                    key={`${warning.beat_id}-${warning.field}-${warning.found_name}-${index}`}
                    className="rounded-lg bg-slate-50 px-2.5 py-2"
                  >
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                      <span className="font-medium text-slate-800">
                        第 {warning.beat_index + 1} 句（{warning.beat_id}）
                      </span>
                      <span className="text-[11px] text-slate-500">
                        {CHARACTER_FIELD_LABELS[warning.field] ?? warning.field}
                      </span>
                      <span className="text-[11px] text-slate-500">
                        {CHARACTER_REASON_LABELS[warning.reason] ?? warning.reason}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-2">
                      <span className="rounded bg-white px-1.5 py-0.5 font-mono-tabular text-slate-700 ring-1 ring-slate-200">
                        {warning.found_name}
                      </span>
                      {warning.suggested_canonical ? (
                        <>
                          <span className="text-slate-400">→</span>
                          <span className="rounded bg-blue-50 px-1.5 py-0.5 font-mono-tabular text-blue-700 ring-1 ring-blue-200">
                            {warning.suggested_canonical}
                          </span>
                        </>
                      ) : (
                        <span className="text-[11px] text-slate-500">（没有建议名）</span>
                      )}
                    </div>
                    {warning.snippet && (
                      <div className="mt-1 break-words text-[11px] leading-4 text-slate-500">
                        上下文：{warning.snippet}
                      </div>
                    )}
                    <div className="mt-1 text-[11px] leading-4 text-slate-500">
                      {warning.message}
                    </div>
                  </div>
                ))}
              </div>
              {/* Patch v4.25：角色档案同步选项。
                  默认全部「仅本次放行，不改档案」——用户明确勾选后，
                  「仍按我的修改保存」才会带上 sync_character_updates 提交。 */}
              <div className="mt-4 border-t border-slate-200 pt-3 space-y-2">
                <div className="flex items-baseline gap-2">
                  <p className="text-xs font-semibold text-slate-800">
                    要不要顺手把作品角色档案一起改掉？
                  </p>
                  <p className="text-[11px] text-slate-500">
                    默认不改档案，只放行这一次保存；勾选后按「仍按我的修改保存」才会写入作品设定。
                  </p>
                </div>
                {buildCharacterSyncGroups(charPrompt.warnings).length === 0 && (
                  <p className="text-[11px] text-slate-500">没有可同步的角色名写法。</p>
                )}
                {buildCharacterSyncGroups(charPrompt.warnings).map((group, groupIndex) => (
                  <div
                    key={group.key}
                    className="rounded-lg border border-slate-200 bg-white px-2.5 py-2 space-y-1.5"
                  >
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono-tabular text-slate-700">
                        {group.found_name}
                      </span>
                      {group.suggested_canonical ? (
                        <>
                          <span className="text-slate-400">→</span>
                          <span className="rounded bg-blue-50 px-1.5 py-0.5 font-mono-tabular text-blue-700 ring-1 ring-blue-200">
                            {group.suggested_canonical}
                          </span>
                        </>
                      ) : (
                        <span className="text-[11px] text-slate-500">
                          {CHARACTER_REASON_LABELS[group.reason] ?? group.reason}（没有建议名）
                        </span>
                      )}
                      <span className="text-[11px] text-slate-500">
                        涉及 {group.beatIds.length} 句
                      </span>
                    </div>
                    <div className="space-y-1">
                      <label className="flex items-start gap-2 cursor-pointer">
                        <input
                          type="radio"
                          name={`char-sync-${groupIndex}`}
                          className="mt-0.5 accent-blue-600"
                          checked={!charSyncChoices[group.key]}
                          onChange={() =>
                            setCharSyncChoices((prev) => {
                              const next = { ...prev };
                              delete next[group.key];
                              return next;
                            })
                          }
                        />
                        <span className="text-[11px] text-slate-700">
                          仅本次放行，不改档案
                        </span>
                      </label>
                      {group.actions.map((action) => (
                        <label key={action} className="flex items-start gap-2 cursor-pointer">
                          <input
                            type="radio"
                            name={`char-sync-${groupIndex}`}
                            className="mt-0.5 accent-blue-600"
                            checked={charSyncChoices[group.key] === action}
                            onChange={() =>
                              setCharSyncChoices((prev) => ({
                                ...prev,
                                [group.key]: action,
                              }))
                            }
                          />
                          <span className="text-[11px] text-slate-700">
                            {CHARACTER_SYNC_ACTION_LABELS[action]}
                          </span>
                        </label>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
            <div className="flex shrink-0 flex-wrap items-center justify-end gap-2 bg-white border-t border-slate-100 px-4 py-3">
              <button
                type="button"
                disabled={charPrompt.busy}
                onClick={handleCharPromptCancel}
                className="px-3 py-1.5 text-xs font-medium text-slate-600 bg-white border border-slate-200 rounded hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
              >
                返回继续修改
              </button>
              <button
                type="button"
                disabled={charPrompt.busy}
                onClick={() => void handleCharPromptSaveAsIs()}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-300 rounded hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
              >
                {charPrompt.busy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                仍按我的修改保存
              </button>
              <button
                type="button"
                disabled={charPrompt.busy}
                onClick={() => void handleCharPromptUnify()}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded hover:bg-blue-700 transition-colors cursor-pointer disabled:opacity-50"
              >
                {charPrompt.busy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                按建议统一为规范名并保存
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
};

export const CharacterSyncModal = React.memo(CharacterSyncModalImpl);
CharacterSyncModal.displayName = 'CharacterSyncModal';

