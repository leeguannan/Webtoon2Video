import React, { useEffect, useState } from 'react';
import { Plus, Trash2, Save, Check } from 'lucide-react';
import type {
  PronunciationRule,
  SceneTransitionKind,
  StudioConfig,
  VideoEncoder,
  VoiceOption,
} from '../types/studio';
import { VoicePreviewButton, VoiceSelect, VoiceSyncButton, findVoiceOption, useVoicePreview } from './VoicePicker';

interface ConfigDictViewProps {
  config: StudioConfig;
  rules: PronunciationRule[];
  onSaveConfig: (cfg: StudioConfig) => void;
  onAddRule: (rule: Omit<PronunciationRule, 'id'>) => void;
  onDeleteRule: (id: string) => void;
}

/** Patch v3.3 Patch 15：Stage 4 撰稿模型候选（后端未给选项时的兜底）。 */
const FALLBACK_SCRIPT_MODEL_OPTIONS = [
  'qwen3.7-plus',
  'qwen3-max',
  'qwen-plus',
  'deepseek-v3',
  'deepseek-v4.1-flash-1017',
];

/** Patch v3.3 Patch 15：Stage 4A 说书体模型候选（后端未给选项时的兜底）。 */
const FALLBACK_STORY_MODEL_OPTIONS = [
  'qwen4-max',
  'qwen3.8-max',
  'qwen3.7-plus',
  'qwen-plus',
  'deepseek-v4.1-flash-1017',
];

/** Patch v3.4 Patch 16：Stage 5 TTS 模型候选（后端未给选项时的兜底）。 */
const FALLBACK_TTS_MODEL_OPTIONS = [
  'qwen3-tts-flash',
  'qwen-audio-3.1-tts-plus',
  'speech-2.8-hd',
  'speech-2.8-turbo',
  'edge-tts',
];

/** Patch v4.22：识图（视觉抽取）模型候选（后端未给选项时的兜底）。 */
const FALLBACK_VISION_MODEL_OPTIONS = [
  'qwen3.7-plus',
  'qwen-vl-max',
  'qwen3-vl-plus',
  'deepseek-v4.1-flash-1017',
];

/**
 * Patch v4.22：识图模型下拉标签。
 * qwen3.7-plus 原生多图 + 长上下文，Stage 3 走批窗抽取（主力推荐）；
 * qwen-vl-max 密集小字 / 气泡归属更强，但百炼该模型 ID 已下线（404）；
 * qwen3-vl-plus 经典视觉线（单图模型，逐格抽取）；
 * deepseek-v4.1-flash-1017 实测对图片输入返回空内容（仅作对比测试）。
 */
const VISION_MODEL_LABELS: Record<string, string> = {
  'qwen3.7-plus': 'qwen3.7-plus (原生多模态 · 主力推荐)',
  'qwen-vl-max': 'qwen-vl-max (密集小字增强 · 百炼已下线 404)',
  'qwen3-vl-plus': 'qwen3-vl-plus (经典视觉线)',
  'deepseek-v4.1-flash-1017': 'deepseek-v4.1-flash-1017 (百炼多模态 · 对比测试)',
};

const SCRIPT_MODEL_LABELS: Record<string, string> = {
  'qwen3.7-plus': 'qwen3.7-plus (新版主力)',
  'qwen3.8-max': 'qwen3.8-max (长篇精修)',
  'qwen3-max': 'qwen3-max (长篇精修)',
  'qwen-plus': 'qwen-plus (高性价比)',
  'deepseek-v3': 'deepseek-v3 (百炼内置)',
  'deepseek-v4.1-flash-1017': 'deepseek-v4.1-flash-1017 (百炼 · DeepSeek 高性价比)',
};

const STORY_MODEL_LABELS: Record<string, string> = {
  'qwen4-max': 'qwen4-max (最新说书体)',
  'qwen3.8-max': 'qwen3.8-max (备选)',
  'qwen3.7-plus': 'qwen3.7-plus (备选)',
  'qwen-plus': 'qwen-plus (兜底)',
  'deepseek-v4.1-flash-1017': 'deepseek-v4.1-flash-1017 (百炼 · DeepSeek 高性价比)',
};

/** Patch v3.4 Patch 16：TTS 模型下拉标签（百炼 / MiniMax / Edge 三套 provider）。 */
const TTS_MODEL_LABELS: Record<string, string> = {
  'qwen3-tts-flash': 'qwen3-tts-flash (百炼 · 指令情绪)',
  'qwen-audio-3.1-tts-plus': 'qwen-audio-3.1-tts-plus (百炼 · 支持 SSML)',
  'speech-2.8-hd': 'speech-2.8-hd (MiniMax · 高清)',
  'speech-2.8-turbo': 'speech-2.8-turbo (MiniMax · 快速)',
  'edge-tts': 'edge-tts (微软 Edge · 免费)',
};

/**
 * Patch v4.47：AI 校正模型候选（后端未给选项时的兜底）。
 *
 * 后端 `calibratorModelOptions` 缺失时退回脚本模型候选（校正与撰稿同源最稳）。
 */
const FALLBACK_CALIBRATOR_MODEL_OPTIONS = FALLBACK_SCRIPT_MODEL_OPTIONS;

/** Patch v4.47：AI 校正模型下拉标签。 */
const CALIBRATOR_MODEL_LABELS: Record<string, string> = {
  'qwen4-max': 'qwen4-max (旗舰 · 校正质量最好)',
  'qwen3.8-max': 'qwen3.8-max (长篇精修)',
  'qwen3.7-plus': 'qwen3.7-plus (新版主力)',
  'qwen-plus': 'qwen-plus (高性价比)',
  'deepseek-v4.1-flash-1017': 'deepseek-v4.1-flash-1017 (百炼 · DeepSeek 高性价比)',
};

/**
 * Patch v4.51：Stage 7 视频编码器候选（与后端 ``RenderConfig.video_encoder`` 对齐）。
 *
 * auto = 自动探测 h264_videotoolbox / h264_nvenc，两者都不可用时回退 libx264。
 */
const VIDEO_ENCODER_OPTIONS: Array<{ value: VideoEncoder; label: string }> = [
  { value: 'auto', label: '自动（优先硬件加速，不可用时回退软编码）' },
  { value: 'libx264', label: 'libx264（软编码，兼容性最好）' },
  { value: 'h264_videotoolbox', label: 'h264_videotoolbox（Apple 硬件加速）' },
  { value: 'h264_nvenc', label: 'h264_nvenc（NVIDIA 硬件加速）' },
];

/**
 * Patch v4.60：S7 幕间转场候选（与后端 ``RenderConfig.scene_transition_default`` 对齐）。
 *
 * none = 不转场直接硬切；fadeblack = 淡出到黑再淡入（默认，遮住幕与幕的硬接缝）；
 * fadewhite = 淡出到白（回忆 / 独白的时间跳跃）；dissolve = 溶解。
 */
const SCENE_TRANSITION_OPTIONS: Array<{ value: SceneTransitionKind; label: string }> = [
  { value: 'none', label: 'none（不转场，直接硬切）' },
  { value: 'fade', label: 'fade（交叉淡入淡出）' },
  { value: 'fadeblack', label: 'fadeblack（淡出到黑再淡入 · 默认）' },
  { value: 'fadewhite', label: 'fadewhite（淡出到白 · 回忆 / 独白）' },
  { value: 'dissolve', label: 'dissolve（溶解）' },
];

export const ConfigDictView: React.FC<ConfigDictViewProps> = ({
  config,
  rules,
  onSaveConfig,
  onAddRule,
  onDeleteRule,
}) => {
  const [draft, setDraft] = useState<StudioConfig>(config);
  const [savedNotice, setSavedNotice] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  /** Patch v4.47：AI 校正模型（下拉选中值 / 自定义输入值）。 */
  const [calibratorSelect, setCalibratorSelect] = useState<string>(config.calibratorModel ?? '');
  const [calibratorCustom, setCalibratorCustom] = useState<string>('');

  /** Patch v4.47：后端候选清单（用字符串键做依赖，避免数组引用抖动导致重复同步）。 */
  const calibratorOptionsKey = (config.calibratorModelOptions ?? []).join('|');

  /**
   * Patch v4.47：父组件传入新 config 时同步「AI 校正模型」相关状态。
   *
   * 只同步本次新增的字段，不动其它字段的既有行为；值若不在候选清单内，
   * 视为自定义模型名，回填到自定义输入框。
   */
  useEffect(() => {
    const value = config.calibratorModel ?? '';
    const options = calibratorOptionsKey ? calibratorOptionsKey.split('|') : [];
    setDraft((prev) => ({
      ...prev,
      calibratorModel: value,
      calibratorModelOptions: options.length > 0 ? options : undefined,
    }));
    if (value && !options.includes(value)) {
      setCalibratorCustom(value);
      setCalibratorSelect('');
    } else {
      setCalibratorSelect(value);
      setCalibratorCustom('');
    }
  }, [config.calibratorModel, calibratorOptionsKey]);

  /**
   * Patch v4.47：校正模型最终取值 —— 自定义输入框非空 > 下拉选中值 > 空串（沿用脚本模型）。
   */
  const calibratorValue = calibratorCustom.trim() || calibratorSelect.trim();

  /** Patch v3.4 Patch 16：试听静态样例（不调用 TTS 合成）。 */
  const { playingKey, preview, stop } = useVoicePreview((message) => setPreviewError(message));

  const [newSource, setNewSource] = useState('');
  const [newReplacement, setNewReplacement] = useState('');
  const [newNote, setNewNote] = useState('');

  const handleSaveCfg = (e: React.FormEvent) => {
    e.preventDefault();
    /* Patch v4.47：保存时用「自定义 > 下拉 > 空串」的最终值覆盖 draft。 */
    const next: StudioConfig = { ...draft, calibratorModel: calibratorValue };
    setDraft(next);
    onSaveConfig(next);
    setSavedNotice(true);
    setTimeout(() => setSavedNotice(false), 2000);
  };

  const handleAddRule = (e: React.FormEvent) => {
    e.preventDefault();
    if (!newSource.trim() || !newReplacement.trim()) return;
    onAddRule({
      source: newSource.trim(),
      replacement: newReplacement.trim(),
      note: newNote.trim() || '自定义多音字纠偏',
    });
    setNewSource('');
    setNewReplacement('');
    setNewNote('');
  };

  // Patch v3.3 Patch 15：模型下拉以服务端候选为准，并把当前值兜底进列表避免回退丢值。
  const scriptModelOptions = React.useMemo(() => {
    const base =
      draft.scriptModelOptions && draft.scriptModelOptions.length > 0
        ? draft.scriptModelOptions
        : FALLBACK_SCRIPT_MODEL_OPTIONS;
    return base.includes(draft.scriptModel) ? base : [draft.scriptModel, ...base];
  }, [draft.scriptModelOptions, draft.scriptModel]);

  const storyModelOptions = React.useMemo(() => {
    const base =
      draft.storyModelOptions && draft.storyModelOptions.length > 0
        ? draft.storyModelOptions
        : FALLBACK_STORY_MODEL_OPTIONS;
    const current = draft.storyModel ?? '';
    return current && !base.includes(current) ? [current, ...base] : base;
  }, [draft.storyModelOptions, draft.storyModel]);

  /** Patch v3.4 Patch 16：TTS 模型候选（后端为准，当前值兜底进列表避免回退丢值）。 */
  const ttsModelOptions = React.useMemo(() => {
    const base =
      draft.ttsModelOptions && draft.ttsModelOptions.length > 0
        ? draft.ttsModelOptions
        : FALLBACK_TTS_MODEL_OPTIONS;
    return base.includes(draft.ttsModel) ? base : [draft.ttsModel, ...base];
  }, [draft.ttsModelOptions, draft.ttsModel]);

  /** Patch v4.22：识图模型候选（后端为准，当前值兜底进列表避免回退丢值）。 */
  const visionModelOptions = React.useMemo(() => {
    const base =
      draft.visionModelOptions && draft.visionModelOptions.length > 0
        ? draft.visionModelOptions
        : FALLBACK_VISION_MODEL_OPTIONS;
    return base.includes(draft.visionModel) ? base : [draft.visionModel, ...base];
  }, [draft.visionModelOptions, draft.visionModel]);

  /** Patch v4.47：AI 校正模型候选（后端为准，当前下拉值兜底进列表避免回退丢值）。 */
  const calibratorModelOptions = React.useMemo(() => {
    const base =
      draft.calibratorModelOptions && draft.calibratorModelOptions.length > 0
        ? draft.calibratorModelOptions
        : FALLBACK_CALIBRATOR_MODEL_OPTIONS;
    const current = calibratorSelect;
    return current && !base.includes(current) ? [current, ...base] : base;
  }, [draft.calibratorModelOptions, calibratorSelect]);

  /** Patch v4.15：音色选择仅保留 MiniMax（剔除百炼 / 阿里音色）。 */
  const voiceOptions: VoiceOption[] = React.useMemo(
    () => [...(draft.minimaxVoiceOptions ?? [])],
    [draft.minimaxVoiceOptions],
  );
  const currentVoice = findVoiceOption(voiceOptions, draft.ttsVoice);
  const minimaxModel = draft.ttsModel.startsWith('speech-');
  const voiceProviderMismatch = minimaxModel && currentVoice?.provider === 'qwen';

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
      {/* Left: Bailian & Video Config */}
      <form
        onSubmit={handleSaveCfg}
        className="lg:col-span-6 bg-white border border-slate-200 rounded-xl p-6 space-y-5"
      >
        <div className="flex items-center justify-between border-b border-slate-100 pb-4">
          <div>
            <h2 className="text-base font-semibold text-slate-900">
              阿里云百炼与合成参数（config.yaml）
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              视觉理解、剧本生成与 Qwen TTS 共用 DASHSCOPE_API_KEY
            </p>
          </div>
          <button
            type="submit"
            className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
          >
            {savedNotice ? <Check className="w-3.5 h-3.5" /> : <Save className="w-3.5 h-3.5" />}
            {savedNotice ? '已更新配置' : '保存配置'}
          </button>
        </div>

        <div className="space-y-4">
          <div>
            <label className="block text-xs font-medium text-slate-700 mb-1">
              百炼兼容模式 Base URL
            </label>
            <input
              type="text"
              value={draft.bailianBaseUrl}
              onChange={(e) => setDraft({ ...draft, bailianBaseUrl: e.target.value })}
              className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                视觉抽取模型 (Stage 3)
              </label>
              <select
                value={draft.visionModel}
                onChange={(e) => setDraft({ ...draft, visionModel: e.target.value })}
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              >
                {visionModelOptions.map((model) => (
                  <option key={model} value={model}>
                    {VISION_MODEL_LABELS[model] ?? model}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                解说撰稿模型 (Stage 4)
              </label>
              <select
                value={draft.scriptModel}
                onChange={(e) => setDraft({ ...draft, scriptModel: e.target.value })}
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              >
                {scriptModelOptions.map((model) => (
                  <option key={model} value={model}>
                    {SCRIPT_MODEL_LABELS[model] ?? model}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div>
            <label className="block text-xs font-medium text-slate-700 mb-1">
              说书体模型 (Stage 4A · 故事反写)
            </label>
            <select
              value={draft.storyModel ?? ''}
              onChange={(e) => setDraft({ ...draft, storyModel: e.target.value })}
              className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
            >
              {storyModelOptions.map((model) => (
                <option key={model} value={model}>
                  {STORY_MODEL_LABELS[model] ?? model}
                </option>
              ))}
            </select>
            <p className="text-[11px] text-slate-400 mt-1">
              账号未开通该模型时自动降级：qwen4-max → qwen3.8-max → qwen3.7-plus → qwen-plus；
              选用 deepseek-v4.1-flash-1017 前需先在百炼控制台开通该模型的调用权限
            </p>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                AI 校正模型（情绪 / 声场 / 音效）
              </label>
              <select
                value={calibratorSelect}
                onChange={(e) => {
                  // Patch v4.47b：选定下拉模型时清空自定义输入，避免旧自定义值静默覆盖。
                  setCalibratorSelect(e.target.value);
                  setCalibratorCustom('');
                }}
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              >
                <option value="">（留空：沿用脚本模型）</option>
                {calibratorModelOptions.map((model) => (
                  <option key={model} value={model}>
                    {CALIBRATOR_MODEL_LABELS[model] ?? model}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                自定义校正模型 ID（可选）
              </label>
              <input
                type="text"
                value={calibratorCustom}
                onChange={(e) => {
                  // Patch v4.47b：自定义值非空时清空下拉选中，避免两套取值互相静默覆盖；
                  // 清空自定义输入时保留下拉选择（最终取值回落到下拉）。
                  setCalibratorCustom(e.target.value);
                  if (e.target.value.trim()) {
                    setCalibratorSelect('');
                  }
                }}
                placeholder="留空则以上方下拉为准，例如 qwen4-max"
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
            </div>
          </div>
          <p className="text-[11px] text-slate-400 -mt-2">
            用于「AI 校正」时改写情绪 / 声场 / 音效 / 停顿 / 动效；留空即沿用「脚本模型」。
            最终取值：自定义输入框非空 &gt; 下拉选中的值 &gt; 空串（沿用脚本模型）；
            当前生效：{calibratorValue || '沿用脚本模型'}
          </p>

          {/* Patch v4.47c：AI 校正时机开关，默认关闭，人工改完稿再在审校台手动触发。 */}
          <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
            <input
              type="checkbox"
              checked={draft.autoCalibrateAfterS4 ?? false}
              onChange={(e) =>
                setDraft({ ...draft, autoCalibrateAfterS4: e.target.checked })
              }
              className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
            />
            <span className="text-xs text-slate-700 leading-relaxed">
              S4 出稿后自动运行 AI 校正
              <span className="block text-[11px] text-slate-400 mt-0.5">
                默认关闭：建议先人工调整分镜和台词，再在审校台点「AI 一键校正」，复核确认后才进 Stage 5 配音。
              </span>
            </span>
          </label>

          {/* Patch v4.57：跨话记忆确认门禁，默认开启；关闭后 S4 出稿直接写 story_bible（全自动旧行为）。 */}
          <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
            <input
              type="checkbox"
              checked={draft.requireMemoryConfirmation ?? true}
              onChange={(e) =>
                setDraft({ ...draft, requireMemoryConfirmation: e.target.checked })
              }
              className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
            />
            <span className="text-xs text-slate-700 leading-relaxed">
              跨话推进前人工确认单话记忆
              <span className="block text-[11px] text-slate-400 mt-0.5">
                默认开启：S4 出稿先存为待确认草稿，不直接写 story_bible；上一话未确认时闸门拦截后续话次的 S3/S4。关闭则恢复全自动入库。
              </span>
            </span>
          </label>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                TTS 语音模型 (Stage 5)
              </label>
              <select
                value={draft.ttsModel}
                onChange={(e) => setDraft({ ...draft, ttsModel: e.target.value })}
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              >
                {ttsModelOptions.map((model) => (
                  <option key={model} value={model}>
                    {TTS_MODEL_LABELS[model] ?? model}
                  </option>
                ))}
              </select>
              <p className="text-[11px] text-slate-400 mt-1">
                MiniMax 走 speech-2.8 系列（需 .env 里配置 MINIMAX_API_KEY）
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                音色 ID (Voice)
              </label>
              <div className="flex items-start gap-2">
                <div className="flex-1 min-w-0">
                  <VoiceSelect
                    value={draft.ttsVoice}
                    voices={voiceOptions}
                    ariaLabel="默认音色"
                    placeholder="输入音色 ID，例如 Chinese (Mandarin)_Radio_Host"
                    className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
                    onChange={(voice) => setDraft({ ...draft, ttsVoice: voice })}
                  />
                  <p className="text-[11px] text-slate-400 mt-1">
                    {currentVoice
                      ? `${currentVoice.provider === 'minimax' ? 'MiniMax' : '百炼'} · ${currentVoice.description}`
                      : `目录外音色 ID：${draft.ttsVoice}（无静态样例，无法试听）`}
                  </p>
                </div>
                <VoicePreviewButton
                  playing={playingKey === 'ttsVoice'}
                  sampleReady={currentVoice?.sample_ready ?? false}
                  onPreview={() => preview('ttsVoice', { voice: draft.ttsVoice, speed: 1 }, voiceOptions)}
                  onStop={stop}
                />
              </div>
              {voiceProviderMismatch && (
                <p className="text-[11px] text-amber-600 mt-1">
                  当前音色属于百炼，MiniMax 模型会自动替换为 MiniMax 旁白音色（保存后回显）。
                </p>
              )}
              {/* Patch v4.64：账户克隆音色同步。只换候选清单，不动已填音色 ID。 */}
              <VoiceSyncButton
                className="mt-2"
                onSynced={(result) =>
                  setDraft((prev) => ({ ...prev, minimaxVoiceOptions: result.minimax_voices }))
                }
              />
              {previewError && (
                <p className="text-[11px] text-red-600 mt-1">试听失败：{previewError}</p>
              )}
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                送图最大长边 (px)
              </label>
              <input
                type="number"
                value={draft.maxImageLongEdge}
                onChange={(e) =>
                  setDraft({ ...draft, maxImageLongEdge: Number(e.target.value) || 1280 })
                }
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                输出视频画幅（已锁定）
              </label>
              <div className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-100 border border-slate-200 rounded-lg text-slate-700">
                成片画幅（默认 16:9 · 1920×1080）
              </div>
              <p className="text-[11px] text-slate-400 mt-1">
                契合条漫竖向构图，保留完整分镜不裁切
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                BGM 闪避压低 (dB)
              </label>
              <input
                type="number"
                value={draft.bgmDuckingDb}
                onChange={(e) =>
                  setDraft({ ...draft, bgmDuckingDb: Number(e.target.value) || -18 })
                }
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
            </div>
          </div>

          {/* Patch v4.51：Stage 7 渲染参数（config.yaml 的 render 段）。 */}
          <div className="border-t border-slate-100 pt-4 space-y-4">
            <div>
              <h3 className="text-xs font-semibold text-slate-700">渲染参数（Stage 7）</h3>
              <p className="text-[11px] text-slate-400 mt-0.5">
                写入 config.yaml 的 render 段：视频编码器与分段缓存开关
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                视频编码器 (Stage 7)
              </label>
              <select
                value={draft.videoEncoder ?? 'auto'}
                onChange={(e) =>
                  setDraft({ ...draft, videoEncoder: e.target.value as VideoEncoder })
                }
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              >
                {VIDEO_ENCODER_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <p className="text-[11px] text-slate-400 mt-1">
                自动模式先探测 h264_videotoolbox / h264_nvenc，两者都不可用时回退 libx264 软编码
              </p>
            </div>

            <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
              <input
                type="checkbox"
                checked={draft.enableSegmentCache ?? true}
                onChange={(e) =>
                  setDraft({ ...draft, enableSegmentCache: e.target.checked })
                }
                className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span className="text-xs text-slate-700 leading-relaxed">
                启用 Stage 7 分段缓存（改配音/BGM 时复用未改画面分段）
                <span className="block text-[11px] text-slate-400 mt-0.5">
                  缓存目录 07_out/_seg_cache/：画面没变的分段直接复用，只重渲染改动部分。
                </span>
              </span>
            </label>
          </div>

          {/* Patch v4.60：画面 / 运镜 / 字幕表现力增强（config.yaml 的 render 段）。 */}
          <div className="border-t border-slate-100 pt-4 space-y-4">
            <div>
              <h3 className="text-xs font-semibold text-slate-700">表现力增强（画面 / 运镜 / 字幕）</h3>
              <p className="text-[11px] text-slate-400 mt-0.5">
                写入 config.yaml 的 render 段：默认全部关闭，开启前不影响既有渲染链路
              </p>
            </div>

            {/* S3：本地面部焦点精修 */}
            <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
              <input
                type="checkbox"
                checked={draft.enableLocalFaceFocus ?? false}
                onChange={(e) =>
                  setDraft({ ...draft, enableLocalFaceFocus: e.target.checked })
                }
                className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span className="text-xs text-slate-700 leading-relaxed">
                本地面部焦点精修（S3）
                <span className="block text-[11px] text-slate-400 mt-0.5">
                  用本地 ONNX 漫画面部检测给 VLM 给出的 focus_region 做兜底纠偏；缺权重或未装 onnxruntime 时静默跳过。
                </span>
              </span>
            </label>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                面部检测权重路径 (yolov8n_animeface.onnx)
              </label>
              <input
                type="text"
                value={draft.localFaceModelPath ?? ''}
                onChange={(e) =>
                  setDraft({ ...draft, localFaceModelPath: e.target.value })
                }
                placeholder="~/models/yolov8n_animeface.onnx"
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                本机任意目录下的权重绝对路径；留空 = 不启用面部检测
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                气泡检测权重路径 (comic-text-detector.onnx)
              </label>
              <input
                type="text"
                value={draft.localTextDetectorModelPath ?? ''}
                onChange={(e) =>
                  setDraft({ ...draft, localTextDetectorModelPath: e.target.value })
                }
                placeholder="~/models/comic-text-detector.onnx"
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                本机任意目录下的权重绝对路径；留空 = 不做气泡检测
              </p>
            </div>

            {/* S7：自动幕间转场 */}
            <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
              <input
                type="checkbox"
                checked={draft.enableSceneTransitions ?? false}
                onChange={(e) =>
                  setDraft({ ...draft, enableSceneTransitions: e.target.checked })
                }
                className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span className="text-xs text-slate-700 leading-relaxed">
                自动幕间转场（S7）
                <span className="block text-[11px] text-slate-400 mt-0.5">
                  幕与幕之间自动插入转场，遮住硬接缝；回忆 / 独白转折可用 fadewhite。
                </span>
              </span>
            </label>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                跨幕转场类型
              </label>
              <select
                value={draft.sceneTransitionDefault ?? 'fadeblack'}
                onChange={(e) =>
                  setDraft({
                    ...draft,
                    sceneTransitionDefault: e.target.value as SceneTransitionKind,
                  })
                }
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              >
                {SCENE_TRANSITION_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <p className="text-[11px] text-slate-400 mt-1">
                缺省 fadeblack（淡出到黑再淡入），兼容既有成片观感
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                转场时长 (毫秒)
              </label>
              <input
                type="number"
                min={0}
                max={5000}
                step={10}
                value={draft.sceneTransitionDurationMs ?? 250}
                onChange={(e) => {
                  const next = Number(e.target.value);
                  setDraft({
                    ...draft,
                    sceneTransitionDurationMs: Number.isFinite(next)
                      ? Math.min(5000, Math.max(0, Math.round(next)))
                      : 250,
                  });
                }}
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                单次转场毫秒数（0~5000，默认 250）。时长越长，幕与幕的过渡越明显。
              </p>
            </div>

            {/* S7：亚像素平滑运镜 */}
            <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
              <input
                type="checkbox"
                checked={draft.enableSubpixelMotion ?? false}
                onChange={(e) =>
                  setDraft({ ...draft, enableSubpixelMotion: e.target.checked })
                }
                className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span className="text-xs text-slate-700 leading-relaxed">
                亚像素平滑运镜（S7）
                <span className="block text-[11px] text-slate-400 mt-0.5">
                  用 OpenCV 亚像素缓动引擎替代 FFmpeg zoompan，消除逐帧缩放的抖动与跳变。
                </span>
              </span>
            </label>

            {/* S7：2.5D 景深视差 */}
            <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
              <input
                type="checkbox"
                checked={draft.enableDepthParallax ?? false}
                onChange={(e) =>
                  setDraft({ ...draft, enableDepthParallax: e.target.checked })
                }
                className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span className="text-xs text-slate-700 leading-relaxed">
                2.5D 景深视差（S7）
                <span className="block text-[11px] text-slate-400 mt-0.5">
                  按深度图做前后景错位，产生轻微的立体感；需本地深度模型 ONNX 权重。
                </span>
              </span>
            </label>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                深度模型路径 (depth_anything_v2_small.onnx)
              </label>
              <input
                type="text"
                value={draft.depthModelPath ?? ''}
                onChange={(e) => setDraft({ ...draft, depthModelPath: e.target.value })}
                placeholder="~/models/depth_anything_v2_small.onnx"
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                本机任意目录下的权重绝对路径；留空 = 不启用景深视差
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                景深视差错位强度 (0 ~ 0.05)
              </label>
              <input
                type="number"
                min={0}
                max={0.05}
                step={0.002}
                value={draft.depthParallaxStrength ?? 0.012}
                onChange={(e) =>
                  setDraft({ ...draft, depthParallaxStrength: Number(e.target.value) })
                }
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                越大前后景错位越明显；默认 0.012，过大会显得画面“错位”而非立体
              </p>
            </div>

            {/* 动态逐字字幕 */}
            <label className="flex items-start gap-2.5 px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg cursor-pointer">
              <input
                type="checkbox"
                checked={draft.enableDynamicSubtitles ?? false}
                onChange={(e) =>
                  setDraft({ ...draft, enableDynamicSubtitles: e.target.checked })
                }
                className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span className="text-xs text-slate-700 leading-relaxed">
                动态逐字字幕（扫色高亮）
                <span className="block text-[11px] text-slate-400 mt-0.5">
                  生成 {'{\\kf}'} 逐字扫色高亮字幕；需本机 ffmpeg 含 libass 才能烧录，否则保持原有静态字幕。
                </span>
              </span>
            </label>

            {/* FFmpeg 路径（切 ffmpeg-full 才有 libass 烧录能力） */}
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                FFmpeg 可执行文件路径
              </label>
              <input
                type="text"
                value={draft.ffmpegBin ?? ''}
                onChange={(e) => setDraft({ ...draft, ffmpegBin: e.target.value })}
                placeholder="留空 = PATH 里的 ffmpeg；Homebrew 可填 /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                Homebrew 的 ffmpeg 与 ffmpeg-full 是两套独立 formula：默认的 ffmpeg
                <span className="font-mono-tabular"> 不含 libass</span>，动态字幕只能走静态 PNG 叠加；
                指向 ffmpeg-full 才会用单个 ass= 滤镜烧录（省掉分段内几十路字幕输入）。
              </p>
            </div>

            <div className="px-3 py-2.5 bg-slate-50 border border-slate-200 rounded-lg">
              <p className="text-xs font-medium text-slate-700">轻量权重获取指引</p>
              <ul className="mt-1 space-y-1 text-[11px] text-slate-500 leading-relaxed list-disc pl-4">
                <li>
                  <span className="font-mono-tabular">yolov8n_animeface.onnx</span> /{' '}
                  <span className="font-mono-tabular">comic-text-detector.onnx</span> /{' '}
                  <span className="font-mono-tabular">depth_anything_v2_small.onnx</span>{' '}
                  均为本地文件，需自行放到本机任意目录，再把绝对路径填到上面的输入框。
                </li>
                <li>
                  推理依赖 <span className="font-mono-tabular">onnxruntime</span>（安装{' '}
                  <span className="font-mono-tabular">pip install "backend[vision]"</span> 或{' '}
                  <span className="font-mono-tabular">pip install onnxruntime</span>）；
                  未安装时相关能力静默跳过，不影响既有链路。
                </li>
                <li>全部走 CPU / CoreML 轻量推理：不下载权重、不引入 PyTorch，本页也不会自动联网拉取。</li>
              </ul>
            </div>
          </div>

          {/* Patch v4.51 收尾：Stage 4B 章节并发（config.yaml 的 concurrency 段）。 */}
          <div className="border-t border-slate-100 pt-4 space-y-4">
            <div>
              <h3 className="text-xs font-semibold text-slate-700">并发设置（Stage 4B）</h3>
              <p className="text-[11px] text-slate-400 mt-0.5">
                写入 config.yaml 的 concurrency 段：单话内章节 / 幕的并发拆拍上限
              </p>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1">
                章节并发数 (Stage 4B)
              </label>
              <input
                type="number"
                min={1}
                max={16}
                step={1}
                value={draft.s4Chapters ?? 4}
                onChange={(e) => {
                  const next = Number(e.target.value);
                  setDraft({
                    ...draft,
                    s4Chapters: Number.isFinite(next) ? Math.min(16, Math.max(1, Math.round(next))) : 4,
                  });
                }}
                className="w-full px-3 py-2 text-xs font-mono-tabular bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
              />
              <p className="text-[11px] text-slate-400 mt-1">
                同时拆拍的幕数（1~16，默认 4）。出错时只重跑出错的那一幕，已通过的幕零重复请求。
              </p>
            </div>
          </div>
        </div>
      </form>

      {/* Right: Polyphone Dictionary */}
      <div className="lg:col-span-6 bg-white border border-slate-200 rounded-xl p-6 space-y-5">
        <div className="border-b border-slate-100 pb-4">
          <h2 className="text-base font-semibold text-slate-900">
            多音字与人名发音纠偏词典（pronunciation_dict.yaml）
          </h2>
          <p className="text-xs text-slate-500 mt-0.5">
            仅作用于发送给 Qwen TTS 的 spoken_text，屏幕 ASS 字幕保持原字面显示，零错别字
          </p>
          <p className="text-[11px] text-slate-400 mt-1.5 leading-relaxed">
            条目支持两种写法：① <span className="font-mono-tabular">汉字替换</span>（如「银行 → 银杭」，
            TTS 读替换后的字）；② <span className="font-mono-tabular">MiniMax 原生拼音声调</span>
            （如「银行/(yin2)(hang2)」的括号形式）—— 声调词条会保留原汉字，并作为 pronunciation_dict
            原样下发给 MiniMax，不做字符替换。
          </p>
        </div>

        <form onSubmit={handleAddRule} className="grid grid-cols-1 sm:grid-cols-12 gap-2.5">
          <input
            type="text"
            value={newSource}
            onChange={(e) => setNewSource(e.target.value)}
            placeholder="原词（如：校尉）"
            className="sm:col-span-3 px-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
          />
          <input
            type="text"
            value={newReplacement}
            onChange={(e) => setNewReplacement(e.target.value)}
            placeholder="同音替换（如：叫尉）或 MiniMax 声调（如：银行/(yin2)(hang2)）"
            className="sm:col-span-3 px-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
          />
          <input
            type="text"
            value={newNote}
            onChange={(e) => setNewNote(e.target.value)}
            placeholder="备注（如：官职读音）"
            className="sm:col-span-4 px-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-blue-600"
          />
          <button
            type="submit"
            className="sm:col-span-2 inline-flex items-center justify-center gap-1 px-3 py-2 text-xs font-medium text-white bg-slate-900 rounded-lg hover:bg-slate-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
          >
            <Plus className="w-3.5 h-3.5" />
            添加
          </button>
        </form>

        <div className="border border-slate-200 rounded-lg overflow-hidden">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="bg-slate-50 border-b border-slate-200 text-slate-500 font-medium">
                <th className="py-2.5 px-3">字幕原词</th>
                <th className="py-2.5 px-3">TTS 读音替换</th>
                <th className="py-2.5 px-3">说明</th>
                <th className="py-2.5 px-3 w-12 text-right">删</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rules.map((r) => (
                <tr key={r.id} className="hover:bg-slate-50">
                  <td className="py-2.5 px-3 font-medium text-slate-900">{r.source}</td>
                  <td className="py-2.5 px-3 font-mono-tabular text-blue-700">{r.replacement}</td>
                  <td className="py-2.5 px-3 text-slate-500">{r.note}</td>
                  <td className="py-2.5 px-3 text-right">
                    <button
                      type="button"
                      onClick={() => onDeleteRule(r.id)}
                      aria-label={`删除规则 ${r.source}`}
                      className="text-slate-400 hover:text-red-600 transition-colors cursor-pointer"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </td>
                </tr>
              ))}
              {rules.length === 0 && (
                <tr>
                  <td colSpan={4} className="py-6 text-center text-slate-400">
                    暂无自定义多音字替换规则
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
