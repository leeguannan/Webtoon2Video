import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Loader2,
  Plus,
  RotateCcw,
  Trash2,
  Volume2,
} from 'lucide-react';
import type {
  CameraMotion,
  PanelItem,
  PronunciationRule,
  ScriptBeat,
  SeriesTtsConfigResponse,
  SfxLibraryItem,
  VoiceOption,
} from '../../types/studio';
import { resolveSpokenText } from '../../utils/pronunciation';
import { sfxFileUrl } from '../../api/studioApi';
import { CUSTOM_VOICE, findVoiceOption } from '../VoicePicker';
import type { VoiceGroup } from '../VoicePicker';
import { TtsTagPicker } from '../TtsTagPicker';
import {
  MOTION_LABELS,
  motionOptions,
  isNarratorRole,
  EMOTION_OPTIONS,
  VOICE_EFFECT_OPTIONS,
  MANUAL_LOCK_LABELS,
  panelThumbUrl,
  roleOptionsForBeat,
  beatVoiceInfoOf,
  playSfxPreview,
} from './studioHelpers';
import { SfxSuggestionBar } from './SfxSuggestionBar';

/**
 * Patch v4.25：审核表「一行」的 props。
 *
 * 所有回调都由父组件用 useCallback 提供（引用稳定），其余派生值在行内按 beat
 * 自身的引用做 useMemo 缓存 —— 没被编辑的 beat 对象引用不变，派生值就不会重算。
 */
export interface ScriptBeatRowProps {
  beat: ScriptBeat;
  panel?: PanelItem;
  panelOptions: Array<{ value: string; label: string }>;
  sceneOptions: Array<{ value: string; label: string }>;
  rules: PronunciationRule[];
  ttsModel: string;
  seriesTts: SeriesTtsConfigResponse | null;
  roleNames: string[];
  /** Patch v4.27：MiniMax 音色分组（按供应商 · 分类渲染 optgroup），引用稳定。 */
  voiceGroups: VoiceGroup[];
  /** Patch v4.27：全部 MiniMax 音色（试听样例时按 ID 找条目），引用稳定。 */
  voiceOptions: VoiceOption[];
  /** Patch v4.27：音色 ID → 音色条目（按 voice_id / id 双索引），引用稳定。 */
  voiceOptionMap: Map<string, VoiceOption>;
  regenerateEnabled: boolean;
  playingBeatId: string | null;
  /**
   * Patch v4.49：这一句是否被 AI 校正过（行级淡紫底 + 徽标）。
   */
  aiCalibrated?: boolean;
  /**
   * Patch v4.49：正在合成试听音频的句子（按钮显示忙碌态并禁用）。
   */
  auditionBusyBeatId?: string | null;
  tagPickerOpen: boolean;
  ttsTextareaRefs: React.MutableRefObject<Record<string, HTMLTextAreaElement | null>>;
  ttsSelections: React.MutableRefObject<
    Record<string, { start: number; end: number }>
  >;
  onChangeText: (
    beatId: string,
    key: 'narration_text' | 'tts_text',
    value: string
  ) => void;
  onChangeRole: (beatId: string, role: string) => void;
  /** Patch v4.27：逐句指定 MiniMax 音色（voice_override）；传空串表示恢复按角色解析。 */
  onChangeVoiceOverride: (beatId: string, voiceId: string) => void;
  /** Patch v4.27：试听这一句的音色样例（静态样例，不消耗 API 额度）。 */
  onPreviewVoice: (beatId: string, voiceId: string, speed: number) => void;
  onNudgeSpeed: (beatId: string, delta: number) => void;
  onResetSpeed: (beatId: string) => void;
  onChangeMotion: (beatId: string, motion: CameraMotion) => void;
  onChangePause: (beatId: string, ms: number) => void;
  onChangePanel: (beatId: string, panelId: string) => void;
  /** Patch v4.32：改第 index 个目标分镜（保留其它目标格，不再一改就压成一格）。 */
  onChangePanelAt: (beatId: string, index: number, panelId: string) => void;
  /** Patch v4.32：删掉第 index 个目标分镜（至少保留一格）。 */
  onRemovePanelAt: (beatId: string, index: number) => void;
  /** Patch v4.32：镜头编排（启用幕）覆盖的分镜集合；空集合＝不限制。 */
  scopePanelIds: Set<string>;
  /** Patch v4.35：panel_id → 分镜，用于画第 2..N 格的迷你缩略图。 */
  panelsById: Map<string, PanelItem>;
  /** Patch v4.35：给这一句再加一格轮播画面。 */
  onAddPanelAt?: (beatId: string) => void;
  /** Patch v4.35：从分镜详情跳到审核台时高亮这一行。 */
  highlight?: boolean;
  /** Patch v4.38：音效曲库（24 个标准键 + 盘面可用情况）。 */
  sfxLibrary?: SfxLibraryItem[];
  /**
   * Patch v4.43：点「AI 音效建议」里的某个建议 → 把 `[sfx:key]` 插进这句送音文本。
   *
   * `legacy=true` 表示这条建议来自历史遗留的整句级 `sfx_cue`，
   * 插入后要把那个旧字段清掉（否则会响两次）。
   */
  onApplySfxSuggestion?: (
    beatId: string,
    key: string,
    reason: string,
    anchorText: string,
    legacy: boolean
  ) => void;
  /** Patch v4.43：点已插入的音效标签 → 从这句送音文本里移除它。 */
  onRemoveSfxTag?: (beatId: string, key: string) => void;
  onChangeScene: (beatId: string, sceneId: string | null) => void;
  onToggleTagPicker: (beatId: string) => void;
  onPickTag: (beatId: string, snippet: string) => void;
  onPreview: (beatId: string) => void;
  onRegenerate: (beatId: string) => void;
  onInsert: (beatId: string) => void;
  onDelete: (beatId: string) => void;
  onZoom: (beatId: string) => void;
  /** Patch v4.47：改这一句的情绪（空串＝自动，交给 AI 校正）。 */
  onChangeEmotion?: (beatId: string, emotion: string) => void;
  /** Patch v4.47：改这一句的声场特效与力度（空串＝正常；力度空＝不干预）。 */
  onChangeVoiceEffect?: (
    beatId: string,
    effect: string,
    intensity: number | null
  ) => void;
  /** Patch v4.47：改这一句的音高（-12~12，空＝不干预）。 */
  onChangePitch?: (beatId: string, pitch: number | null) => void;
  /** Patch v4.47：解锁某个字段（交回 AI 校正）或把它重置掉。 */
  onResetPerformanceField?: (
    beatId: string,
    field: string,
    mode: 'unlock' | 'reset'
  ) => void;
}

/**
 * Patch v4.43：句内音效标签的解析（与后端 core.normalize 的 INLINE_SFX_TAG_RE 同形）。
 *
 * 只用来判断「这句送音文本里已经有哪些 [sfx:key]」，不参与任何写入逻辑。
 */

export const ScriptBeatRow = React.memo(function ScriptBeatRow(props: ScriptBeatRowProps) {
  const {
    beat,
    panel,
    panelOptions,
    sceneOptions,
    rules,
    ttsModel,
    seriesTts,
    roleNames,
    voiceGroups,
    voiceOptions,
    voiceOptionMap,
    regenerateEnabled,
    playingBeatId,
    aiCalibrated,
    auditionBusyBeatId,
    tagPickerOpen,
    ttsTextareaRefs,
    ttsSelections,
    onChangeText,
    onChangeRole,
    onChangeVoiceOverride,
    onPreviewVoice,
    onNudgeSpeed,
    onResetSpeed,
    onChangeMotion,
    onChangePause,
    onChangePanel,
    onChangePanelAt,
    onRemovePanelAt,
    scopePanelIds,
    panelsById,
    onAddPanelAt,
    highlight,
    sfxLibrary,
    onApplySfxSuggestion,
    onRemoveSfxTag,
    onChangeScene,
    onToggleTagPicker,
    onPickTag,
    onPreview,
    onRegenerate,
    onInsert,
    onDelete,
    onZoom,
    onChangeEmotion,
    onChangeVoiceEffect,
    onChangePitch,
    onResetPerformanceField,
  } = props;

  const roleOptions = useMemo(
    () => roleOptionsForBeat(beat, seriesTts, roleNames),
    [beat, seriesTts, roleNames]
  );
  /* Patch v4.43：音效建议栏与标签浮层共用的试听入口（全局单一 Audio 实例）。 */
  const previewSfx = useCallback((sfxKey: string) => {
    if (!sfxKey) return;
    playSfxPreview(sfxFileUrl(sfxKey));
  }, []);
  const voiceInfo = useMemo(
    () => beatVoiceInfoOf(beat, seriesTts, roleNames, voiceOptionMap),
    [beat, seriesTts, roleNames, voiceOptionMap]
  );
  // Patch v4.27：逐句音色覆盖（voice_override）的行内控件。
  // 「跟随角色」是默认项；选了不在音色表里的 ID（自定义音色）时保留一条兜底选项，
  // 免得下拉显示空白、用户看不出这一句到底用的哪个音色。
  const [customVoiceEditing, setCustomVoiceEditing] = useState(false);
  const [customVoiceDraft, setCustomVoiceDraft] = useState('');
  const overrideVoiceId = (beat.voice_override ?? '').trim();
  const overrideKnown = !overrideVoiceId || voiceOptionMap.has(overrideVoiceId);
  /**
   * Patch v4.35：送音文本默认折叠。
   *
   * 一话 120 行，每行都挂一个 textarea 会把审核台压得没法看；
   * 已经有 tts_text 的行默认展开（用户改过的东西要看得见），
   * 其余只给一行摘要，点一下才展开。
   */
  const [ttsExpanded, setTtsExpanded] = useState(() => !!beat.tts_text?.trim());
  /**
   * Patch v4.53：AI 一键校正会**原地**写回 tts_text（`[sfx:key]` / `(sighs)` /
   * `<#0.5#>`），而 ``ScriptBeatRow`` 的 key 是 beat_id，不会重新挂载——
   * 于是 ttsExpanded 永远停在 false，校正写进去的送音内容全被折叠隐藏，
   * 折叠态还写死显示「同字幕（未改送音）」。
   *
   * 这里只在「本来没有自定义送音 → 现在有自定义送音」的跳变时自动展开一次；
   * 用户手动点「收起」之后不会被强行展开回去。
   */
  const hasCustomTts = !!(beat.tts_text ?? '').trim();
  const prevHasCustomTtsRef = useRef(hasCustomTts);
  useEffect(() => {
    if (!prevHasCustomTtsRef.current && hasCustomTts) {
      setTtsExpanded(true);
    }
    prevHasCustomTtsRef.current = hasCustomTts;
  }, [hasCustomTts]);
  /**
   * Patch v4.35：单句音色选择框默认折叠。
   *
   * 已经指定过音色的行默认展开（要让人看见「这一句被改过」），
   * 其余只显示落点音色摘要 + 试听，点「换音色」才展开下拉。
   */
  const [voicePickerOpen, setVoicePickerOpen] = useState(() => !!overrideVoiceId);
  const roleVoiceId = beat.resolved_voice?.voice ?? '';
  const roleVoiceDisplayName =
    voiceOptionMap.get(roleVoiceId)?.display_name || roleVoiceId || '按角色解析';
  const previewOption = findVoiceOption(voiceOptions, voiceInfo.voice);
  const previewReady = !!previewOption?.sample_ready;
  const commitCustomVoice = useCallback(() => {
    const next = customVoiceDraft.trim();
    setCustomVoiceEditing(false);
    if (!next || next === overrideVoiceId) return;
    onChangeVoiceOverride(beat.beat_id, next);
  }, [customVoiceDraft, overrideVoiceId, onChangeVoiceOverride, beat.beat_id]);
  const { spokenText, matchedRules } = useMemo(
    () => resolveSpokenText(beat, rules),
    [beat, rules]
  );

  /**
   * Patch v4.47：表现力设置（情绪 / 声场 / 力度 / 音高）。
   *
   * 已经设过值或被人工锁定的行默认展开（要让人看见「这一句被改过」），
   * 其余只给一个折叠按钮，避免一话 120 行全展开把审核台压垮。
   */
  const lockedFields = useMemo(() => beat.manual_locks ?? [], [beat.manual_locks]);
  // Patch v4.47e：旁白句不展示情绪 / 声场 / 力度控件（后端也会强制清空）。
  const isNarrator = isNarratorRole(beat.speaker_role);
  const [performanceOpen, setPerformanceOpen] = useState(
    () =>
      !!beat.emotion ||
      !!beat.tts_sound_effect ||
      beat.tts_intensity != null ||
      beat.tts_pitch != null ||
      (beat.manual_locks ?? []).length > 0
  );
  const emotionSource = beat.emotion_source ?? 'auto';
  // Patch v4.47：状态小标 —— llm 显示「AI」，manual 显示「已锁定」，其余「自动」。
  const emotionSourceLabel =
    emotionSource === 'manual'
      ? '已锁定'
      : emotionSource === 'llm'
        ? 'AI'
        : '自动';
  const emotionSourceTitle =
    emotionSource === 'manual'
      ? '情绪来源：人工锁定（AI 一键校正不会覆盖）'
      : emotionSource === 'llm'
        ? '情绪来源：AI 一键校正写入'
        : '情绪来源：自动';

  /**
   * Patch v4.32：这一句实际会播出的全部分镜（Stage 6 会按格数均分时长轮播）。
   *
   * 以前审核台只暴露第 1 格，成片里出现的第 2..N 格在审核台完全看不见，
   * 用户观感就是「这帧我没选过」。现在全部目标格都显式列出来、可改可删。
   */
  const targetPanelIds = beat.target_panel_ids ?? [];

  /**
   * Patch v4.32：分镜下拉只列「镜头编排范围内」的分镜。
   *
   * - 编排范围为空（还没编排 / 没有启用幕）→ 不限制，列全部分镜；
   * - 否则只列编排内的分镜，但**始终保留本句当前用到的分镜**，
   *   否则老剧本里的越界引用在下拉里会显示空白（用户看不出当前是什么）。
   */
  const scopedPanelOptions = useMemo(() => {
    if (scopePanelIds.size === 0) return panelOptions;
    const inScope = panelOptions.filter((option) => scopePanelIds.has(option.value));
    const missing = targetPanelIds.filter(
      (panelId) => !scopePanelIds.has(panelId) && !inScope.some((o) => o.value === panelId)
    );
    return [
      ...inScope,
      ...missing.map((panelId) => ({ value: panelId, label: `${panelId}（编排外）` })),
    ];
  }, [panelOptions, scopePanelIds, targetPanelIds]);

  // Patch v4.25：送音文本框的 ref 与选区记忆用 useCallback 固定下来，
  // 避免每次渲染都换 ref 回调导致 DOM ref 被反复置空。
  const setTextareaRef = useCallback(
    (el: HTMLTextAreaElement | null) => {
      ttsTextareaRefs.current[beat.beat_id] = el;
    },
    [beat.beat_id, ttsTextareaRefs]
  );
  const rememberSelection = useCallback(
    (el: HTMLTextAreaElement) => {
      ttsSelections.current[beat.beat_id] = {
        start: el.selectionStart,
        end: el.selectionEnd,
      };
      /* Patch v4.42：同时上报「用户在解说台最后碰的是哪一句、光标在哪」，
         音效资源管理器据此决定 `[sfx:key]` 插到哪一句的哪个位置。 */
    },
    [beat.beat_id, ttsSelections]
  );

  const charLen = beat.narration_text.trim().length;
  const isLengthWarn = charLen < 8 || charLen > 30;

  return (
    <tr
      data-beat-id={beat.beat_id}
      className={`hover:bg-slate-50/50 ${
        highlight ? 'bg-amber-50 ring-2 ring-inset ring-amber-300' : ''
      } ${
        // Patch v4.49：AI 校正过的句子给一道淡紫底 + 左侧紫边（不抢「跳转高亮」的琥珀色）。
        !highlight && aiCalibrated
          ? 'bg-violet-50/35 border-l-2 border-l-violet-400'
          : ''
      }`}
    >
      <td className="py-3.5 pl-5 pr-2">
        <div className="space-y-1.5">
          <div className="font-mono-tabular font-semibold text-slate-700">
            {beat.beat_id}
            {/* Patch v4.49：AI 校正徽标。 */}
            {aiCalibrated && (
              <span
                title="该句曾由 AI 校正调整"
                className="inline-block ml-1.5 px-1.5 py-0.5 text-[10px] font-medium rounded bg-violet-100 text-violet-700 align-middle"
              >
                AI 校正
              </span>
            )}
          </div>
          <div className="flex items-start gap-1.5">
            {panel && (
              <button
                type="button"
                onClick={() => onZoom(beat.beat_id)}
                title="放大查看分镜并编辑字幕原文"
                aria-label={`放大查看 ${panel.panel_id} 并编辑字幕原文`}
                className="block w-12 h-16 rounded border border-slate-200 overflow-hidden hover:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/40 cursor-pointer transition-colors shrink-0"
              >
                <img
                  src={panelThumbUrl(panel.image_url, 140)}
                  alt={panel.panel_id}
                  referrerPolicy="no-referrer"
                  loading="lazy"
                  decoding="async"
                  className="w-12 h-16 object-cover"
                />
              </button>
            )}
            {/* Patch v4.35：第 2..N 格的迷你缩略图并排跟在主图旁边，
                「第 2 格到底是哪张」不用再靠下拉猜。 */}
            {targetPanelIds.length > 1 && (
              <div className="flex flex-col gap-1">
                {targetPanelIds.slice(1).map((panelId, index) => {
                  const extra = panelsById.get(panelId);
                  if (!extra) return null;
                  return (
                    <img
                      key={`${panelId}-${index}`}
                      src={panelThumbUrl(extra.image_url, 140)}
                      alt={extra.panel_id}
                      title={`第 ${index + 2} 格：${extra.panel_id}`}
                      referrerPolicy="no-referrer"
                      loading="lazy"
                      decoding="async"
                      className="w-8 h-10 object-cover rounded border border-amber-300"
                    />
                  );
                })}
              </div>
            )}
          </div>
          {/* Patch v4.32：这一句实际会播出的每一格分镜都列出来，可改可删。 */}
          {targetPanelIds.map((panelId, index) => (
            <div key={`${panelId}-${index}`} className="flex items-center gap-1">
              <select
                value={panelId}
                onChange={(e) =>
                  index === 0
                    ? onChangePanel(beat.beat_id, e.target.value)
                    : onChangePanelAt(beat.beat_id, index, e.target.value)
                }
                title={
                  index === 0
                    ? `这一句的主画面分镜${
                        targetPanelIds.length > 1
                          ? `（本句共 ${targetPanelIds.length} 格，会按格数均分时长轮播）`
                          : ''
                      }`
                    : `这一句的第 ${index + 1} 格分镜（成片会按格数均分时长轮播）`
                }
                aria-label={`${beat.beat_id} 第 ${index + 1} 格分镜`}
                className={
                  index > 0
                    ? 'w-20 px-1 py-0.5 text-[11px] font-mono-tabular bg-amber-50/70 border border-amber-300 rounded ring-1 ring-amber-200'
                    : 'w-20 px-1 py-0.5 text-[11px] font-mono-tabular bg-white border border-slate-200 rounded'
                }
              >
                {scopedPanelOptions.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              {index > 0 && (
                <button
                  type="button"
                  onClick={() => onRemovePanelAt(beat.beat_id, index)}
                  title="删掉这一格分镜"
                  aria-label={`${beat.beat_id} 删掉第 ${index + 1} 格分镜`}
                  className="w-5 h-5 text-[11px] leading-none text-slate-400 hover:text-red-600 border border-slate-200 rounded bg-white"
                >
                  ×
                </button>
              )}
            </div>
          ))}
          {/* Patch v4.35：给这一句再加一格轮播画面。 */}
          {onAddPanelAt && scopedPanelOptions.length > 0 && (
            <button
              type="button"
              onClick={() => onAddPanelAt(beat.beat_id)}
              title="给这一句再加一格轮播画面（成片会按格数均分时长）"
              aria-label={`${beat.beat_id} 增加一格轮播分镜`}
              className="w-20 h-5 flex items-center justify-center gap-0.5 text-[10px] text-slate-500 bg-white border border-dashed border-slate-300 rounded hover:border-blue-400 hover:text-blue-700 cursor-pointer"
            >
              <Plus className="w-2.5 h-2.5" />
              加一格
            </button>
          )}
          {/* Patch v4.13：归属幕与分镜解耦，这里单独指定这一句讲哪一幕。 */}
          {sceneOptions.length > 0 && (
            <select
              value={beat.scene_id ?? ''}
              onChange={(e) =>
                onChangeScene(
                  beat.beat_id,
                  e.target.value === '' ? null : e.target.value
                )
              }
              title="这一句归属哪一幕（留空＝按分镜自动回退）"
              aria-label={`${beat.beat_id} 归属幕`}
              className="w-24 px-1 py-0.5 text-[11px] bg-white border border-slate-200 rounded"
            >
              <option value="">自动</option>
              {sceneOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          )}
        </div>
      </td>

      <td className="py-3.5 px-3">
        <textarea
          rows={2}
          value={beat.narration_text}
          onChange={(e) => onChangeText(beat.beat_id, 'narration_text', e.target.value)}
          className="w-full p-2 text-xs text-slate-900 bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600 resize-none"
        />
        <div className="flex items-center justify-between mt-1 text-[11px] font-mono-tabular">
          <span className={isLengthWarn ? 'text-amber-600' : 'text-slate-400'}>
            {charLen} 字（建议 10–28 字）
          </span>
          <span className="text-slate-400">
            时长 {(beat.audio_duration_ms / 1000).toFixed(2)}s
          </span>
        </div>
      </td>

      <td className="py-3.5 px-3">
        <div className="relative">
          {ttsExpanded ? (
            <>
              <div className="mb-1 flex items-center justify-between gap-2">
                <span className="text-[10px] text-slate-400">
                  标签只写送音文本，字幕不受影响
                </span>
                <div className="flex items-center gap-1">
                  {/* Patch v4.14：语气词 / 句中停顿标签浮层入口。 */}
                  <button
                    type="button"
                    onClick={() => onToggleTagPicker(beat.beat_id)}
                    aria-label={`${beat.beat_id} 插入标签 / 音效`}
                    title="插入 MiniMax 语气词（如 (laughs)）、句中停顿（如 <#0.5#>）或句中音效（如 [sfx:slap]）"
                    className="rounded-md border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-600 hover:border-blue-400 hover:text-blue-700 transition-colors whitespace-nowrap shrink-0"
                  >
                    + 标签 / 音效
                  </button>
                  <button
                    type="button"
                    onClick={() => setTtsExpanded(false)}
                    title="收起送音编辑"
                    aria-label={`${beat.beat_id} 收起送音编辑`}
                    className="rounded-md border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-500 hover:border-slate-400 hover:text-slate-600"
                  >
                    收起
                  </button>
                </div>
              </div>
              <textarea
                rows={2}
                value={beat.tts_text ?? ''}
                ref={setTextareaRef}
                onSelect={(e) => rememberSelection(e.currentTarget)}
                onClick={(e) => rememberSelection(e.currentTarget)}
                onKeyUp={(e) => rememberSelection(e.currentTarget)}
                onBlur={(e) => rememberSelection(e.currentTarget)}
                onFocus={(e) => rememberSelection(e.currentTarget)}
                onChange={(e) => onChangeText(beat.beat_id, 'tts_text', e.target.value)}
                placeholder="留空则自动继承字幕 + 词典替换；填写时必须是整句送音文本..."
                className="w-full p-2 text-xs text-slate-800 bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600 resize-none"
              />
            </>
          ) : (
            /* Patch v4.35：tts_text 为空时只给一行摘要，点一下才展开编辑框——
               一话 120 行表格，每行都挂一个 textarea 会把审核台压到没法看。 */
            <button
              type="button"
              onClick={() => {
                setTtsExpanded(true);
              }}
              title="展开送音文本编辑"
              aria-label={`${beat.beat_id} 展开送音文本编辑`}
              className="w-full text-left px-2 py-1.5 rounded-lg border border-slate-200 bg-slate-50 hover:border-blue-400 transition-colors"
            >
              {/* Patch v4.53：折叠态摘要必须区分「本来就没有自定义送音」与
                  「有自定义送音（AI 校正写回来的 [sfx:key] / (sighs) / <#0.5#>）」——
                  之前只看词典命中数，于是有自定义送音的行也写死显示
                  「同字幕（未改送音）」，用户完全看不到校正写了什么。 */}
              {hasCustomTts ? (
                <span className="text-[11px] leading-snug text-emerald-700">
                  已改送音 · 「{(beat.tts_text ?? '').trim()}」
                  {matchedRules.length > 0 && (
                    <>
                      {' · '}词典{' '}
                      {matchedRules.map((r) => `${r.source}→${r.replacement}`).join('、')}
                      {' · '}送音「{spokenText}」
                    </>
                  )}
                </span>
              ) : matchedRules.length > 0 ? (
                <span className="text-[11px] leading-snug text-blue-700">
                  词典 {matchedRules.map((r) => `${r.source}→${r.replacement}`).join('、')}
                  {' · '}送音「{spokenText}」
                </span>
              ) : (
                <span className="text-[11px] leading-snug text-slate-500">
                  同字幕（未改送音）
                </span>
              )}
              <span className="mt-0.5 block text-[10px] text-blue-600">
                改送音 / 加标签
              </span>
            </button>
          )}
          {tagPickerOpen && (
            <div data-tts-tag-popover className="absolute right-0 top-full z-40 mt-1">
              <TtsTagPicker
                value={beat.tts_text ?? ''}
                selection={ttsSelections.current[beat.beat_id] ?? null}
                ttsModel={ttsModel}
                sfxLibrary={sfxLibrary}
                onPreviewSfx={(sfxKey) => previewSfx(sfxKey)}
                onPick={(snippet) => onPickTag(beat.beat_id, snippet)}
                onClose={() => onToggleTagPicker(beat.beat_id)}
              />
            </div>
          )}
        </div>
        {ttsExpanded && (
          <div className="mt-1 text-[11px] text-slate-500 leading-snug">
            {matchedRules.length > 0 ? (
              <span className="text-blue-700">
                词典命中：{matchedRules.map((r) => `${r.source}→${r.replacement}`).join('、')}
                {' · '}实际送音：{spokenText}
              </span>
            ) : (
              <span className="text-slate-400">无词典替换 · 直接按字幕语义合成</span>
            )}
          </div>
        )}
        {/* Patch v4.43：AI 音效建议栏。折叠 / 展开态都可见——
            建议来自模型（llm）、后端上下文规则（context_rule）与历史遗留的
            整句级 sfx_cue；点一下即把 [sfx:key] 插进这句送音文本。 */}
        <SfxSuggestionBar
          beat={beat}
          sfxLibrary={sfxLibrary}
          onApply={onApplySfxSuggestion}
          onRemove={onRemoveSfxTag}
          onPreview={previewSfx}
        />
      </td>

      <td className="py-3.5 px-3">
        {/* Patch v4.18：移除情绪指令输入框——情绪指令不再由前端设置，
            合成侧固定使用后端契约里的默认/继承值。
            Patch v4.35：默认只展示「角色 + 落点音色 + 语速」，
            单句音色选择框点「换音色」再展开；ttsModel 提到审核台顶部展示一次。 */}
        <div className="space-y-1.5">
          {/* Patch v3.4：显示「本句配音」（角色 + 音色），并可就地改角色。 */}
          <select
            value={beat.speaker_role ?? ''}
            onChange={(e) => onChangeRole(beat.beat_id, e.target.value)}
            aria-label={`${beat.beat_id} 配音角色`}
            className="w-full px-2 py-1 text-[11px] bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
          >
            {roleOptions.map((option) => (
              <option key={option.value || '__none__'} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
          <div className="flex items-center gap-1 text-[11px]">
            <span
              className="text-slate-600 truncate"
              title={`本句配音：${voiceInfo.label} · ${voiceInfo.voiceName} · ${voiceInfo.speed.toFixed(2)}x`}
            >
              {voiceInfo.label} · {voiceInfo.voiceName}
            </span>
            <button
              type="button"
              onClick={() => setVoicePickerOpen(true)}
              title="改这一句的音色（只影响这一句）"
              aria-label={`${beat.beat_id} 换音色`}
              className="shrink-0 rounded border border-slate-200 bg-white px-1 py-0.5 text-[10px] text-slate-500 hover:border-slate-400 hover:text-slate-800"
            >
              换音色
            </button>
            <button
              type="button"
              onClick={() => onPreviewVoice(beat.beat_id, voiceInfo.voice, voiceInfo.speed)}
              disabled={!previewReady}
              aria-label={`${beat.beat_id} 试听当前音色样例`}
              title="播放 MiniMax 静态样例（不消耗 API 额度）"
              className="shrink-0 w-5 h-5 flex items-center justify-center rounded border border-slate-200 bg-white text-slate-500 hover:border-slate-400 hover:text-slate-900 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Volume2 className="w-3 h-3" />
            </button>
          </div>
          {(voiceInfo.pending || voiceInfo.speedOverridden) && (
            <div className="text-[10px] leading-snug text-slate-400">
              {voiceInfo.pending && (
                <span className="text-amber-600">（保存重跑后生效）</span>
              )}
              {voiceInfo.speedOverridden && (
                <span>（已微调，默认 {voiceInfo.roleSpeed.toFixed(2)}x）</span>
              )}
            </div>
          )}
          {voiceInfo.hint && (
            <div className="text-[10px] leading-snug text-slate-400">
              {voiceInfo.hint}
            </div>
          )}
          {voicePickerOpen && (
            /* Patch v4.27：单句音色覆盖 —— 给一次性 / 龙套角色单独指定 MiniMax 音色。
               只改这一句的 voice_override，不动角色，也不影响其它句。 */
            <div className="space-y-1">
              <div className="flex items-center justify-between gap-1 text-[10px] text-slate-400">
                <span>单句音色覆盖</span>
                <div className="flex items-center gap-1">
                  {overrideVoiceId && (
                    <button
                      type="button"
                      onClick={() => onChangeVoiceOverride(beat.beat_id, '')}
                      aria-label={`${beat.beat_id} 清除单句音色`}
                      title="清除单句指定，恢复按角色解析音色"
                      className="rounded border border-slate-200 bg-white px-1 py-0.5 text-[10px] text-slate-500 hover:border-slate-400 hover:text-slate-800"
                    >
                      清除
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => setVoicePickerOpen(false)}
                    title="收起单句音色选择"
                    aria-label={`${beat.beat_id} 收起单句音色选择`}
                    className="rounded border border-slate-200 bg-white px-1 py-0.5 text-[10px] text-slate-500 hover:border-slate-400 hover:text-slate-800"
                  >
                    收起
                  </button>
                </div>
              </div>
              {customVoiceEditing ? (
                <div className="flex items-center gap-1">
                  <input
                    value={customVoiceDraft}
                    autoFocus
                    onChange={(e) => setCustomVoiceDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        commitCustomVoice();
                      } else if (e.key === 'Escape') {
                        e.preventDefault();
                        setCustomVoiceEditing(false);
                      }
                    }}
                    onBlur={() => commitCustomVoice()}
                    placeholder="填写 MiniMax 音色 ID"
                    aria-label={`${beat.beat_id} 自定义音色 ID`}
                    className="w-full px-1.5 py-0.5 text-[11px] bg-white border border-slate-200 rounded focus:outline-none focus:border-blue-600"
                  />
                  <button
                    type="button"
                    onClick={() => setCustomVoiceEditing(false)}
                    aria-label={`${beat.beat_id} 返回下拉选择音色`}
                    title="← 返回下拉选择"
                    className="shrink-0 rounded border border-slate-200 bg-white px-1 py-0.5 text-[10px] text-slate-500 hover:border-slate-400 hover:text-slate-800"
                  >
                    ←
                  </button>
                </div>
              ) : (
                <div className="flex items-center gap-1">
                  <select
                    value={customVoiceEditing ? CUSTOM_VOICE : overrideVoiceId}
                    onChange={(e) => {
                      const next = e.target.value;
                      if (next === CUSTOM_VOICE) {
                        setCustomVoiceDraft(overrideVoiceId);
                        setCustomVoiceEditing(true);
                        return;
                      }
                      setCustomVoiceEditing(false);
                      onChangeVoiceOverride(beat.beat_id, next);
                    }}
                    aria-label={`${beat.beat_id} 单句音色`}
                    className="w-full px-1.5 py-0.5 text-[11px] bg-white border border-slate-200 rounded focus:outline-none focus:border-blue-600"
                  >
                    <option value="">跟随角色（{roleVoiceDisplayName}）</option>
                    {overrideVoiceId && !overrideKnown && (
                      <option value={overrideVoiceId}>自定义：{overrideVoiceId}</option>
                    )}
                    {voiceGroups.map((group) => (
                      <optgroup
                        key={`${group.provider}-${group.category}`}
                        label={group.label}
                      >
                        {group.items.map((item) => {
                          const id = item.voice_id || item.id;
                          return (
                            <option key={id} value={id}>
                              {item.display_name} ·{' '}
                              {item.gender === 'female' ? '女' : '男'}
                            </option>
                          );
                        })}
                      </optgroup>
                    ))}
                    <option value={CUSTOM_VOICE}>✎ 自定义音色 ID…</option>
                  </select>
                </div>
              )}
              {overrideVoiceId && (
                <div className="text-[10px] leading-snug text-blue-700">
                  已单独指定：{voiceInfo.voiceName}
                </div>
              )}
            </div>
          )}
          {/* Patch v4.13：表格行紧凑语速微调（-/+ 步进 + 数字 + 恢复默认）。 */}
          <div className="flex items-center gap-1 text-[11px] font-mono-tabular">
            <span className="text-slate-400">语速</span>
            <button
              type="button"
              onClick={() => onNudgeSpeed(beat.beat_id, -0.02)}
              aria-label={`${beat.beat_id} 语速降低`}
              className="w-5 h-5 rounded border border-slate-200 bg-white text-slate-600 leading-none hover:border-slate-400 hover:text-slate-900"
            >
              −
            </button>
            <span
              className={`w-12 text-center ${
                voiceInfo.speedOverridden
                  ? 'text-blue-700 font-semibold'
                  : 'text-slate-500'
              }`}
              title={
                voiceInfo.speedOverridden
                  ? `已逐句微调，角色默认 ${voiceInfo.roleSpeed.toFixed(2)}x`
                  : `跟随角色默认 ${voiceInfo.roleSpeed.toFixed(2)}x`
              }
            >
              {voiceInfo.speed.toFixed(2)}x
            </span>
            <button
              type="button"
              onClick={() => onNudgeSpeed(beat.beat_id, 0.02)}
              aria-label={`${beat.beat_id} 语速提高`}
              className="w-5 h-5 rounded border border-slate-200 bg-white text-slate-600 leading-none hover:border-slate-400 hover:text-slate-900"
            >
              +
            </button>
            {voiceInfo.speedOverridden && (
              <button
                type="button"
                onClick={() => onResetSpeed(beat.beat_id)}
                aria-label={`${beat.beat_id} 语速恢复默认`}
                title="恢复为角色默认语速"
                className="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-500 hover:border-slate-400 hover:text-slate-800"
              >
                恢复默认
              </button>
            )}
          </div>
          {/* Patch v4.47：表现力（情绪 / 声场 / 力度 / 音高）。
              人工改动会自动追加进 manual_locks —— AI 一键校正看到锁定就不再覆盖这一句。 */}
          <div className="pt-1 border-t border-slate-100 space-y-1">
            <div className="flex items-center justify-between gap-1 text-[10px]">
              <button
                type="button"
                onClick={() => setPerformanceOpen((v) => !v)}
                aria-label={`${beat.beat_id} ${performanceOpen ? '收起' : '展开'}表现力设置`}
                className="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-slate-600 hover:border-slate-400 hover:text-slate-900"
              >
                {performanceOpen ? '收起表现力' : '表现力'}
              </button>
              <span
                className={`truncate ${
                  emotionSource === 'manual'
                    ? 'text-amber-600'
                    : emotionSource === 'llm'
                      ? 'text-blue-600'
                      : 'text-slate-400'
                }`}
                title={emotionSourceTitle}
              >
                {emotionSourceLabel}
              </span>
            </div>
            {performanceOpen && (
              <div className="space-y-1">
                {isNarrator ? (
                  /* Patch v4.47e：旁白仅作客观叙述，不配置情绪与声场；音高仍可调。 */
                  <p className="rounded-lg bg-slate-50 px-2 py-1.5 text-[10px] leading-relaxed text-slate-400">
                    旁白仅作客观叙述，不配置情绪与声场
                  </p>
                ) : (
                  <>
                    <div>
                      <div className="text-[10px] text-slate-400">情绪</div>
                      <select
                        value={beat.emotion ?? ''}
                        onChange={(e) => onChangeEmotion?.(beat.beat_id, e.target.value)}
                        aria-label={`${beat.beat_id} 情绪`}
                        className="w-full px-2 py-1 text-[11px] bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
                      >
                        {EMOTION_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <div className="text-[10px] text-slate-400">声场</div>
                      <select
                        value={beat.tts_sound_effect ?? ''}
                        onChange={(e) =>
                          // 选回「正常」（空值）时连力度一起清空，避免残留失效力度。
                          onChangeVoiceEffect?.(
                            beat.beat_id,
                            e.target.value,
                            e.target.value === '' ? null : (beat.tts_intensity ?? null)
                          )
                        }
                        aria-label={`${beat.beat_id} 声场特效`}
                        className="w-full px-2 py-1 text-[11px] bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
                      >
                        {VOICE_EFFECT_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="flex items-center gap-1">
                      <span className="text-[10px] text-slate-400 shrink-0">力度</span>
                      <input
                        type="number"
                        min={-100}
                        max={100}
                        step={1}
                        value={beat.tts_intensity ?? ''}
                        onChange={(e) =>
                          onChangeVoiceEffect?.(
                            beat.beat_id,
                            beat.tts_sound_effect ?? '',
                            e.target.value === '' ? null : Number(e.target.value)
                          )
                        }
                        aria-label={`${beat.beat_id} 表现力度`}
                        placeholder="自动"
                        className="w-16 px-1.5 py-0.5 text-[11px] bg-white border border-slate-200 rounded focus:outline-none focus:border-blue-600"
                      />
                    </div>
                  </>
                )}
                <div className="flex items-center gap-1">
                  <span className="text-[10px] text-slate-400 shrink-0">音高</span>
                  <input
                    type="number"
                    min={-12}
                    max={12}
                    step={1}
                    value={beat.tts_pitch ?? ''}
                    onChange={(e) =>
                      onChangePitch?.(
                        beat.beat_id,
                        e.target.value === '' ? null : Number(e.target.value)
                      )
                    }
                    aria-label={`${beat.beat_id} 音高`}
                    placeholder="自动"
                    className="w-16 px-1.5 py-0.5 text-[11px] bg-white border border-slate-200 rounded focus:outline-none focus:border-blue-600"
                  />
                </div>
                {lockedFields.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="text-[10px] text-amber-600">已锁定</span>
                    {lockedFields.map((field) => (
                      <span
                        key={field}
                        className="inline-flex items-center gap-1 rounded border border-amber-200 bg-amber-50 px-1 py-0.5 text-[10px] text-amber-700"
                      >
                        {MANUAL_LOCK_LABELS[field] ?? field}
                        <button
                          type="button"
                          onClick={() =>
                            onResetPerformanceField?.(beat.beat_id, field, 'unlock')
                          }
                          aria-label={`${beat.beat_id} 解锁 ${MANUAL_LOCK_LABELS[field] ?? field}`}
                          title="解锁：交回 AI 校正接管"
                          className="rounded border border-amber-300 bg-white px-1 hover:border-amber-500"
                        >
                          解锁
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            onResetPerformanceField?.(beat.beat_id, field, 'reset')
                          }
                          aria-label={`${beat.beat_id} 重置 ${MANUAL_LOCK_LABELS[field] ?? field}`}
                          title="重置：清掉人工值并解锁"
                          className="rounded border border-amber-300 bg-white px-1 hover:border-amber-500"
                        >
                          重置
                        </button>
                      </span>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </td>

      <td className="py-3.5 px-3 space-y-2">
        <select
          value={beat.motion}
          onChange={(e) =>
            onChangeMotion(beat.beat_id, e.target.value as CameraMotion)
          }
          className="w-full px-2 py-1.5 text-[11px] font-mono-tabular bg-white border border-slate-200 rounded-lg"
        >
          {motionOptions(beat.motion).map((val) => (
            <option key={val} value={val}>
              {MOTION_LABELS[val]}
            </option>
          ))}
        </select>

        <div className="flex items-center gap-1.5">
          <span className="text-[11px] text-slate-500 whitespace-nowrap">停顿ms</span>
          <input
            type="number"
            step={50}
            min={0}
            max={2000}
            value={beat.pause_after_ms}
            onChange={(e) =>
              onChangePause(
                beat.beat_id,
                // Patch v4.8：整数 + 0~2000ms 钳位，避免越界值让时间轴算崩。
                Math.max(0, Math.min(2000, Math.round(Number(e.target.value) || 0)))
              )
            }
            // Patch v4.29：数字框太窄时 Chrome 的上下微调箭头会把数字整段挤掉，
            // 用户只能看到一个「‹」。这里给足最小宽度并让输入框吃掉剩余空间，
            // 同时用 hide-spinner 隐藏箭头（见 index.css），保证 0~2000 的数字完整可见。
            className="hide-spinner flex-1 min-w-[76px] w-auto px-2 py-1 text-[11px] font-mono-tabular bg-white border border-slate-200 rounded"
          />
        </div>
      </td>

      <td className="py-3.5 pl-3 pr-5 text-right">
        <div className="flex items-center justify-end gap-1.5">
          <button
            type="button"
            onClick={() => onPreview(beat.beat_id)}
            disabled={auditionBusyBeatId === beat.beat_id}
            title={
              auditionBusyBeatId === beat.beat_id
                ? '正在按当前参数合成这一句的试听音频…'
                : '试听这一句（尚未跑 Stage 5 时会即时合成，命中缓存不重复计费）'
            }
            className={`inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-[11px] font-medium whitespace-nowrap shrink-0 transition-colors ${
              auditionBusyBeatId === beat.beat_id
                ? 'border-blue-600 bg-blue-50 text-blue-700 cursor-progress'
                : playingBeatId === beat.beat_id
                ? 'border-blue-600 bg-blue-50 text-blue-700 cursor-pointer'
                : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50 cursor-pointer'
            }`}
          >
            {auditionBusyBeatId === beat.beat_id ? (
              <>
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                合成中…
              </>
            ) : (
              <>
                <Volume2 className="w-3.5 h-3.5" />
                {playingBeatId === beat.beat_id ? '试听中' : '试听'}
              </>
            )}
          </button>
          {regenerateEnabled && (
            <button
              type="button"
              onClick={() => onRegenerate(beat.beat_id)}
              title="只重新合成这一句的配音，其它句子不受影响"
              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-[11px] font-medium whitespace-nowrap shrink-0 cursor-pointer transition-colors border-slate-200 bg-white text-slate-700 hover:bg-amber-50 hover:border-amber-300 hover:text-amber-700"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              重配
            </button>
          )}
          <button
            type="button"
            onClick={() => onInsert(beat.beat_id)}
            title="在本格之后插入一条解说句"
            aria-label={`在 ${beat.beat_id} 之后插入解说句`}
            className="p-1.5 text-slate-400 hover:text-blue-600 cursor-pointer"
          >
            <Plus className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => onDelete(beat.beat_id)}
            aria-label={`删除 ${beat.beat_id}`}
            className="p-1.5 text-slate-400 hover:text-red-600 cursor-pointer"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </button>
        </div>
      </td>
    </tr>
  );
});

