import React, { useEffect, useRef, useState } from 'react';
import {
  ChevronDown,
  Eye,
  Image as ImageIcon,
  Loader2,
  Save,
  Trash2,
  Upload,
} from 'lucide-react';
import type {
  CoverTextSpec,
  CoverTitleSpec,
  SeriesBrandingResponse,
  SeriesDefaultOutroMode,
} from '../types/studio';

/**
 * 作品级片包面板（Patch v4.5）。
 *
 * 三块能力：
 * 1. 三张片包图上传（通用封页 / 待续结尾 / 完结结尾），Base64 走 JSON 接口；
 * 2. 9:16 封页可视化编辑器：点击/拖拽定位话次文字，滑块与坐标双向同步，
 *    并可调后端 /cover-preview 做 Pillow 真实渲染校验；
 * 3. 片头/片尾时长与作品默认结尾策略，保存进 series_config.yaml。
 *
 * 样式与 SeriesTtsPanel 对齐：默认折叠的圆角白卡片 + 蓝色主按钮 + 红色错误条。
 */

interface SeriesBrandingPanelProps {
  seriesId: string;
}

type SlotKey =
  | 'cover'
  | 'outro_continue'
  | 'outro_final'
  | 'cover_landscape'
  | 'outro_continue_landscape'
  | 'outro_final_landscape';

/** Patch v4.71：封页文字按画幅各存一套，编辑区用这个开关切换。 */
type TextOrientation = 'portrait' | 'landscape';

const SLOT_META: Record<SlotKey, { title: string; hint: string; urlField: keyof SeriesBrandingResponse }> = {
  cover: { title: '竖屏封页底图', hint: '9:16 · 每话开场自动写话次标题', urlField: 'cover_url' },
  outro_continue: { title: '竖屏待续结尾图', hint: '9:16 · 连载中各话默认片尾', urlField: 'outro_continue_url' },
  outro_final: { title: '竖屏完结结尾图', hint: '9:16 · 大结局话次使用', urlField: 'outro_final_url' },
  cover_landscape: { title: '横屏封页底图', hint: '16:9 · 横屏成片每话开场', urlField: 'cover_landscape_url' },
  outro_continue_landscape: {
    title: '横屏待续结尾图',
    hint: '16:9 · 横屏连载默认片尾',
    urlField: 'outro_continue_landscape_url',
  },
  outro_final_landscape: {
    title: '横屏完结结尾图',
    hint: '16:9 · 横屏大结局使用',
    urlField: 'outro_final_landscape_url',
  },
};

/** 横屏槽位（上传区按画幅分组渲染）。 */
const LANDSCAPE_SLOT_SET: ReadonlySet<SlotKey> = new Set([
  'cover_landscape',
  'outro_continue_landscape',
  'outro_final_landscape',
]);

const CN_DIGITS = ['零', '一', '二', '三', '四', '五', '六', '七', '八', '九'];
const CN_UNITS = ['', '十', '百', '千'];

/** 与后端 int_to_chinese 同口径的前端预览版（1~9999，超出回退阿拉伯数字）。 */
function intToChinese(n: number): string {
  if (!Number.isInteger(n) || n < 1 || n > 9999) return String(n);
  const chars = String(n).split('').map(Number);
  let result = '';
  let zeroPending = false;
  for (let i = 0; i < chars.length; i += 1) {
    const digit = chars[i];
    const unit = CN_UNITS[chars.length - 1 - i];
    if (digit === 0) {
      if (result.length > 0) zeroPending = true;
    } else {
      if (zeroPending) {
        result += '零';
        zeroPending = false;
      }
      result += CN_DIGITS[digit] + unit;
    }
  }
  // 口语修正：10~19 「一十X」→「十X」。
  if (result.startsWith('一十')) result = result.slice(1);
  return result;
}

/** 与后端 format_cover_label 同口径的模板格式化（仅用于前端实时预览）。 */
function formatCoverLabel(template: string, episodeNo: number, useChinese: boolean): string {
  const ep = useChinese ? intToChinese(episodeNo) : String(episodeNo);
  return template
    .replaceAll('{ep}', ep)
    .replaceAll('{ep_no}', String(episodeNo));
}

/** 毫秒滑块控件：左标题、右数值，与配音面板滑块同一样式。 */
const MsSlider: React.FC<{
  label: string;
  value: number;
  min: number;
  max: number;
  step?: number;
  suffix?: string;
  onChange: (value: number) => void;
}> = ({ label, value, min, max, step = 50, suffix = 'ms', onChange }) => (
  <label className="block">
    <span className="flex items-center justify-between text-xs text-slate-500 mb-1">
      <span>{label}</span>
      <span className="font-mono-tabular text-slate-700">
        {value}
        {suffix}
      </span>
    </span>
    <input
      type="range"
      min={min}
      max={max}
      step={step}
      value={value}
      onChange={(e) => onChange(Number(e.target.value))}
      className="w-full accent-blue-600 cursor-pointer"
      aria-label={label}
    />
  </label>
);

export const SeriesBrandingPanel: React.FC<SeriesBrandingPanelProps> = ({ seriesId }) => {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<SeriesBrandingResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [savedAt, setSavedAt] = useState<string | null>(null);
  const [uploadingSlot, setUploadingSlot] = useState<SlotKey | null>(null);
  const [episodeNo, setEpisodeNo] = useState(1);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [dragging, setDragging] = useState(false);
  /** Patch v4.71：封页文字编辑的画幅（竖屏 9:16 / 横屏 16:9 各自一套规格）。 */
  const [textOrientation, setTextOrientation] = useState<TextOrientation>('portrait');
  /** Patch v4.74：编辑「片头封页」还是「发布成品封面」的排版。 */
  const [editorMode, setEditorMode] = useState<'video' | 'publish'>('video');
  /** Patch v4.74：发布封面里当前选中的文字块（话次 / 标题）。 */
  const [activeElement, setActiveElement] = useState<'label' | 'title'>('label');
  /** Patch v4.74：发布封面预览用的示例标题（仅前端预览，不参与保存）。 */
  const [previewPublishTitle, setPreviewPublishTitle] = useState('雨夜里的陌生来客');
  const previewBoxRef = useRef<HTMLDivElement | null>(null);
  const fileInputs = useRef<Record<SlotKey, HTMLInputElement | null>>({
    cover: null,
    outro_continue: null,
    outro_final: null,
    cover_landscape: null,
    outro_continue_landscape: null,
    outro_final_landscape: null,
  });

  const base = `/api/series/${encodeURIComponent(seriesId)}/branding`;

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(base);
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      setData((await res.json()) as SeriesBrandingResponse);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open && data === null && !loading) {
      void load();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // 卸载时释放预览图对象 URL。
  useEffect(() => {
    return () => {
      if (previewUrl) URL.revokeObjectURL(previewUrl);
    };
  }, [previewUrl]);

  const patchData = (patch: Partial<SeriesBrandingResponse>) => {
    if (!data) return;
    setData({ ...data, ...patch });
    setDirty(true);
  };

  const patchCoverText = (patch: Partial<CoverTextSpec>) => {
    if (!data) return;
    if (textOrientation === 'landscape') {
      setData({ ...data, cover_landscape_text: { ...data.cover_landscape_text, ...patch } });
    } else {
      setData({ ...data, cover_text: { ...data.cover_text, ...patch } });
    }
    setDirty(true);
  };

  /** Patch v4.74：发布封面「标题」排版（竖屏 / 横屏各自一套）。 */
  const patchCoverTitle = (patch: Partial<CoverTitleSpec>) => {
    if (!data) return;
    if (textOrientation === 'landscape') {
      setData({
        ...data,
        cover_landscape_title: { ...data.cover_landscape_title, ...patch },
      });
    } else {
      setData({ ...data, cover_title: { ...data.cover_title, ...patch } });
    }
    setDirty(true);
  };

  /** 上传图片：FileReader 转 Base64（带 data: 前缀）后走 JSON 接口。 */
  const handleFile = async (slot: SlotKey, file: File | undefined) => {
    if (!file || !data) return;
    if (!/^image\/(png|jpe?g|webp)$/.test(file.type)) {
      setError('仅支持 PNG / JPEG / WebP 图片');
      return;
    }
    setUploadingSlot(slot);
    setError(null);
    try {
      const contentBase64 = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(new Error('文件读取失败'));
        reader.readAsDataURL(file);
      });
      const res = await fetch(`${base}/upload`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slot, content_base64: contentBase64, filename: file.name }),
      });
      if (!res.ok) {
        let detail = `${res.status} ${res.statusText}`;
        try {
          const payload = await res.json();
          if (typeof payload?.detail === 'string') detail = payload.detail;
        } catch {
          /* 非 JSON 响应保留状态码 */
        }
        throw new Error(detail);
      }
      setData((await res.json()) as SeriesBrandingResponse);
      setDirty(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setUploadingSlot(null);
      const input = fileInputs.current[slot];
      if (input) input.value = '';
    }
  };

  const handleClear = async (slot: SlotKey) => {
    if (!data) return;
    setError(null);
    try {
      const res = await fetch(`${base}/${slot}`, { method: 'DELETE' });
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      setData((await res.json()) as SeriesBrandingResponse);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  /** 拖拽/点击封页预览盒：把指针位置归一化成 0.05~0.95 的坐标。 */
  const updateAnchorFromPointer = (clientX: number, clientY: number) => {
    const box = previewBoxRef.current;
    if (!box) return;
    const rect = box.getBoundingClientRect();
    const x = Math.min(0.95, Math.max(0.05, (clientX - rect.left) / rect.width));
    const y = Math.min(0.95, Math.max(0.05, (clientY - rect.top) / rect.height));
    const patch = { x_ratio: Number(x.toFixed(3)), y_ratio: Number(y.toFixed(3)) };
    // Patch v4.74：发布封面模式下拖拽的是当前选中的文字块；
    // 标题一旦被拖动就写入显式坐标（从此不再自动跟随话次）。
    if (editorMode === 'publish' && activeElement === 'title') {
      patchCoverTitle(patch);
    } else {
      patchCoverText(patch);
    }
  };

  const save = async () => {
    if (!data) return;
    setSaving(true);
    setError(null);
    try {
      const body = {
        cover_text: data.cover_text,
        cover_landscape_text: data.cover_landscape_text,
        // Patch v4.74：发布封面标题排版（x/y 传 null 即恢复自动跟随话次）。
        cover_title: data.cover_title,
        cover_landscape_title: data.cover_landscape_title,
        cover_duration_ms: data.cover_duration_ms,
        cover_fade_in_ms: data.cover_fade_in_ms,
        cover_fade_out_ms: data.cover_fade_out_ms,
        outro_duration_ms: data.outro_duration_ms,
        outro_fade_in_ms: data.outro_fade_in_ms,
        outro_fade_out_ms: data.outro_fade_out_ms,
        default_outro_mode: data.default_outro_mode,
      };
      const res = await fetch(base, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        let detail = `${res.status} ${res.statusText}`;
        try {
          const payload = await res.json();
          if (typeof payload?.detail === 'string') detail = payload.detail;
        } catch {
          /* 非 JSON 响应保留状态码 */
        }
        throw new Error(detail);
      }
      setData((await res.json()) as SeriesBrandingResponse);
      setDirty(false);
      setSavedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  /** 调后端 Pillow 真实渲染，返回 blob 在内联预览区展示。 */
  const requestBackendPreview = async () => {
    if (!data) return;
    setPreviewLoading(true);
    setError(null);
    try {
      const res = await fetch(`${base}/cover-preview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          episode_no: episodeNo,
          cover_text: activeCoverText,
          orientation: textOrientation,
          // Patch v4.74：发布封面模式渲染「话次 + 标题」的成品版式。
          mode: editorMode,
          publish_title: editorMode === 'publish' ? previewTitleText : undefined,
          cover_title: editorMode === 'publish' ? activeCoverTitle : undefined,
        }),
      });
      if (!res.ok) {
        let detail = `${res.status} ${res.statusText}`;
        try {
          const payload = await res.json();
          if (typeof payload?.detail === 'string') detail = payload.detail;
        } catch {
          /* 非 JSON 响应保留状态码 */
        }
        throw new Error(detail);
      }
      const blob = await res.blob();
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      setPreviewUrl(URL.createObjectURL(blob));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPreviewLoading(false);
    }
  };

  const activeCoverText =
    textOrientation === 'landscape' ? data?.cover_landscape_text : data?.cover_text;
  const activeCoverTitle =
    textOrientation === 'landscape' ? data?.cover_landscape_title : data?.cover_title;
  const activeCoverUrl =
    textOrientation === 'landscape' ? data?.cover_landscape_url : data?.cover_url;
  const isLandscapeText = textOrientation === 'landscape';
  /** 预览盒宽度与排版缩放：横屏底图 1920 宽，竖屏 1080 宽。 */
  const previewBoxWidth = isLandscapeText ? 360 : 240;
  const canvasWidth = isLandscapeText ? 1920 : 1080;
  const canvasHeight = isLandscapeText ? 1080 : 1920;
  const previewScale = previewBoxWidth / canvasWidth;
  const previewBoxHeight = previewBoxWidth * (canvasHeight / canvasWidth);
  const previewLabel = activeCoverText
    ? formatCoverLabel(
        activeCoverText.template,
        episodeNo,
        activeCoverText.use_chinese_numeral,
      )
    : '';

  // ---- Patch v4.74：发布封面排版预览（与后端 auto-follow 同口径的近似值）----
  const isPublishMode = editorMode === 'publish';
  const previewTitleText = previewPublishTitle.trim() || '示例标题：她把秘密说出口';
  const labelFontPx = (activeCoverText?.font_size ?? 72) * previewScale;
  const titleFontPx = (activeCoverTitle?.font_size ?? 64) * previewScale;
  const labelYpx = (activeCoverText?.y_ratio ?? 0.78) * previewBoxHeight;
  const titleMaxWidthPx = (isLandscapeText ? 0.84 : 0.86) * previewBoxWidth;
  const approxCharsPerLine = Math.max(
    1,
    Math.floor(titleMaxWidthPx / Math.max(8, titleFontPx)),
  );
  const approxTitleLines = Math.min(
    activeCoverTitle?.max_lines ?? 3,
    Math.max(1, Math.ceil(previewTitleText.length / approxCharsPerLine)),
  );
  const titleBlockPx = titleFontPx * 1.22 * approxTitleLines;
  const labelGapPx = 0.28 * labelFontPx;
  /** 标题未显式定位时的近似 Y（像素，预览盒坐标）。 */
  const autoTitleYpx = (() => {
    if (!isPublishMode) return 0;
    if (activeCoverTitle?.y_ratio != null) {
      return activeCoverTitle.y_ratio * previewBoxHeight;
    }
    if (!(activeCoverText?.enabled ?? true)) return labelYpx;
    const below = labelYpx + labelFontPx / 2 + labelGapPx + titleBlockPx / 2;
    if (below + titleBlockPx / 2 <= previewBoxHeight) return below;
    const above = labelYpx - labelFontPx / 2 - labelGapPx - titleBlockPx / 2;
    return above - titleBlockPx / 2 >= 0 ? above : below;
  })();
  const effectiveTitleX = activeCoverTitle?.x_ratio ?? activeCoverText?.x_ratio ?? 0.5;
  const effectiveTitleY =
    activeCoverTitle?.y_ratio ?? (previewBoxHeight > 0 ? autoTitleYpx / previewBoxHeight : 0.5);
  /** 当前在发布封面里选中的文字块对应的规格。 */
  const anchorSpec = activeElement === 'title' ? activeCoverTitle : activeCoverText;
  const patchAnchor = (
    patch: Partial<CoverTextSpec> | Partial<CoverTitleSpec>,
  ) => {
    if (activeElement === 'title') patchCoverTitle(patch as Partial<CoverTitleSpec>);
    else patchCoverText(patch as Partial<CoverTextSpec>);
  };
  const isTitleAuto = activeCoverTitle?.x_ratio == null || activeCoverTitle?.y_ratio == null;
  const anchorX = activeElement === 'title' ? effectiveTitleX : activeCoverText?.x_ratio ?? 0.5;
  const anchorY = activeElement === 'title' ? effectiveTitleY : activeCoverText?.y_ratio ?? 0.78;
  /** 当前画布下能否拖动（发布封面按选中的文字块判断）。 */
  const canDrag = isPublishMode
    ? activeElement === 'title'
      ? activeCoverTitle?.enabled ?? true
      : activeCoverText?.enabled ?? true
    : activeCoverText?.enabled ?? true;

  return (
    <section className="rounded-xl border border-slate-200 bg-white overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        className="w-full flex items-center justify-between gap-3 px-5 py-3.5 text-left hover:bg-slate-50 transition-colors cursor-pointer"
        aria-expanded={open}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <ImageIcon className="w-4 h-4 text-blue-600 shrink-0" />
          <div className="min-w-0">
            <div className="text-sm font-semibold text-slate-900">作品封页与结尾片包</div>
            <div className="text-xs text-slate-500 mt-0.5">
              竖屏 9:16 / 横屏 16:9 双版封页与结尾图 · 各自独立写字 · 淡入淡出转场时长
            </div>
          </div>
        </div>
        <div className="flex items-center gap-3 shrink-0">
          {savedAt && !dirty && <span className="text-xs text-emerald-600">已保存 {savedAt}</span>}
          {dirty && <span className="text-xs text-amber-600">有未保存修改</span>}
          <ChevronDown
            className={`w-4 h-4 text-slate-400 transition-transform ${open ? 'rotate-180' : ''}`}
          />
        </div>
      </button>

      {open && (
        <div className="border-t border-slate-200 px-5 py-4 space-y-5">
          {loading && (
            <div className="flex items-center gap-2 text-sm text-slate-500 py-6 justify-center">
              <Loader2 className="w-4 h-4 animate-spin" />
              正在加载片包配置…
            </div>
          )}

          {error && (
            <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
              {error}
            </div>
          )}

          {data && !loading && (
            <>
              {/* ---- 六图上传区（竖屏 9:16 / 横屏 16:9 各三张） ---- */}
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                {(Object.keys(SLOT_META) as SlotKey[]).map((slot) => {
                  const meta = SLOT_META[slot];
                  const url = data[meta.urlField] as string | null;
                  const busy = uploadingSlot === slot;
                  const isLandscapeSlot = LANDSCAPE_SLOT_SET.has(slot);
                  return (
                    <div
                      key={slot}
                      className="rounded-lg border border-slate-200 bg-slate-50/60 p-3 space-y-2"
                    >
                      <div className="flex items-baseline justify-between gap-2">
                        <span className="text-xs font-semibold text-slate-800">{meta.title}</span>
                        <span className="text-[11px] text-slate-400 text-right">{meta.hint}</span>
                      </div>
                      <div
                        className={`${
                          isLandscapeSlot ? 'aspect-[16/9]' : 'aspect-[9/16] max-h-44'
                        } w-full rounded-md border border-slate-200 bg-white overflow-hidden flex items-center justify-center`}
                      >
                        {url ? (
                          <img src={url} alt={meta.title} className="w-full h-full object-contain" />
                        ) : (
                          <span className="text-[11px] text-slate-400 px-2 text-center">
                            未上传（PNG / JPEG / WebP）
                          </span>
                        )}
                      </div>
                      <input
                        ref={(el) => {
                          fileInputs.current[slot] = el;
                        }}
                        type="file"
                        accept="image/png,image/jpeg,image/webp"
                        className="hidden"
                        onChange={(e) => void handleFile(slot, e.target.files?.[0])}
                      />
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => fileInputs.current[slot]?.click()}
                          className="inline-flex flex-1 items-center justify-center gap-1.5 px-2.5 py-1.5 text-[11px] font-medium text-blue-700 bg-blue-50 rounded-md hover:bg-blue-100 transition-colors disabled:opacity-50 cursor-pointer"
                        >
                          {busy ? (
                            <Loader2 className="w-3 h-3 animate-spin" />
                          ) : (
                            <Upload className="w-3 h-3" />
                          )}
                          {url ? '重新上传' : '上传图片'}
                        </button>
                        {url && (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void handleClear(slot)}
                            className="inline-flex items-center justify-center p-1.5 text-slate-400 hover:text-red-600 transition-colors disabled:opacity-50 cursor-pointer"
                            aria-label={`清除${meta.title}`}
                            title="清除图片"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>

              {/* ---- 封页写字可视化编辑器 ---- */}
              <div className="rounded-lg border border-slate-200 p-4 space-y-4">
                <div className="flex items-center justify-between gap-3 flex-wrap">
                  <div className="flex items-center gap-2">
                    <h4 className="text-sm font-semibold text-slate-900">封面文字排版</h4>
                    <div className="inline-flex rounded-md border border-slate-200 overflow-hidden">
                      {(
                        [
                          ['video', '片头封页'],
                          ['publish', '发布成品封面'],
                        ] as Array<['video' | 'publish', string]>
                      ).map(([value, label]) => (
                        <button
                          key={value}
                          type="button"
                          onClick={() => {
                            setEditorMode(value);
                            setPreviewUrl(null);
                          }}
                          className={`px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer ${
                            editorMode === value
                              ? 'bg-slate-800 text-white'
                              : 'bg-white text-slate-600 hover:bg-slate-50'
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                    </div>
                    <div className="inline-flex rounded-md border border-slate-200 overflow-hidden">
                      {(
                        [
                          ['portrait', '竖屏 9:16'],
                          ['landscape', '横屏 16:9'],
                        ] as Array<[TextOrientation, string]>
                      ).map(([value, label]) => (
                        <button
                          key={value}
                          type="button"
                          onClick={() => {
                            setTextOrientation(value);
                            setPreviewUrl(null);
                          }}
                          className={`px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer ${
                            textOrientation === value
                              ? 'bg-blue-600 text-white'
                              : 'bg-white text-slate-600 hover:bg-slate-50'
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                    </div>
                  </div>
                  <label className="inline-flex items-center gap-2 text-xs text-slate-600 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={activeCoverText?.enabled ?? true}
                      onChange={(e) => patchCoverText({ enabled: e.target.checked })}
                      className="accent-blue-600 cursor-pointer"
                    />
                    在封面自动写话次文字
                  </label>
                </div>
                <p className="text-[11px] text-slate-400">
                  {isPublishMode
                    ? '发布成品封面 =「第X话」+ 已确认的发布标题。两段文字各自定位，位置与字号按作品设置渲染；「第X话」位置与片头封页共用。'
                    : '片头封页只写「第X话」，位置与字号同时作用于发布成品封面的话次文字。'}
                </p>

                {/*
                  列宽必须跟着画幅走：预览盒是 360px 宽的 16:9（横屏）还是 240px 宽的
                  9:16（竖屏），与 previewScale = 盒宽 / 目标宽 严格对应。列宽留 240px 时
                  横屏盒会被压到 240px，但字号仍按 360 计算，预览里的文字和真渲染对不上。
                */}
                <div
                  className={`grid grid-cols-1 gap-5 ${
                    isLandscapeText
                      ? 'lg:grid-cols-[360px_minmax(0,1fr)]'
                      : 'lg:grid-cols-[240px_minmax(0,1fr)]'
                  }`}
                >
                  {/* 交互预览盒（竖屏 9:16 / 横屏 16:9） */}
                  <div className="space-y-2">
                    <div
                      ref={previewBoxRef}
                      onPointerDown={(e) => {
                        if (!canDrag) return;
                        setDragging(true);
                        e.currentTarget.setPointerCapture(e.pointerId);
                        updateAnchorFromPointer(e.clientX, e.clientY);
                      }}
                      onPointerMove={(e) => {
                        if (dragging) updateAnchorFromPointer(e.clientX, e.clientY);
                      }}
                      onPointerUp={() => setDragging(false)}
                      onPointerCancel={() => setDragging(false)}
                      className={`relative ${
                        isLandscapeText ? 'aspect-[16/9] max-w-[360px]' : 'aspect-[9/16] max-w-[240px]'
                      } w-full rounded-lg border border-slate-200 bg-slate-100 overflow-hidden ${
                        canDrag ? 'cursor-crosshair touch-none' : 'opacity-60'
                      }`}
                    >
                      {activeCoverUrl ? (
                        <img
                          src={activeCoverUrl}
                          alt="封页底图"
                          className="absolute inset-0 w-full h-full object-contain pointer-events-none"
                          draggable={false}
                        />
                      ) : (
                        <div className="absolute inset-0 flex items-center justify-center p-3">
                          <span className="text-[11px] text-slate-400 text-center">
                            {isLandscapeText
                              ? '上传横屏封页底图后在此预览'
                              : '上传竖屏封页底图后在此预览'}
                          </span>
                        </div>
                      )}
                      {activeCoverText?.enabled && (
                        <span
                          className={`absolute whitespace-nowrap select-none pointer-events-none ${
                            isPublishMode && activeElement === 'label'
                              ? 'outline outline-2 outline-blue-400/80'
                              : ''
                          }`}
                          style={{
                            left: `${activeCoverText.x_ratio * 100}%`,
                            top: `${activeCoverText.y_ratio * 100}%`,
                            transform: 'translate(-50%, -50%)',
                            fontSize: `${Math.max(10, activeCoverText.font_size * previewScale)}px`,
                            color: activeCoverText.color,
                            WebkitTextStroke:
                              activeCoverText.stroke_width > 0
                                ? `${Math.max(0.5, activeCoverText.stroke_width * previewScale)}px ${activeCoverText.stroke_color}`
                                : undefined,
                          }}
                        >
                          {previewLabel}
                        </span>
                      )}
                      {isPublishMode && activeCoverTitle?.enabled && (
                        <span
                          className={`absolute select-none pointer-events-none text-center ${
                            activeElement === 'title'
                              ? 'outline outline-2 outline-blue-400/80'
                              : ''
                          }`}
                          style={{
                            left: `${effectiveTitleX * 100}%`,
                            top: `${effectiveTitleY * 100}%`,
                            width: `${(isLandscapeText ? 84 : 86)}%`,
                            transform: 'translate(-50%, -50%)',
                            fontSize: `${Math.max(
                              9,
                              (activeCoverTitle.font_size ?? 64) * previewScale,
                            )}px`,
                            lineHeight: 1.22,
                            color: activeCoverTitle.color,
                            WebkitTextStroke:
                              activeCoverTitle.stroke_width > 0
                                ? `${Math.max(
                                    0.5,
                                    activeCoverTitle.stroke_width * previewScale,
                                  )}px ${activeCoverTitle.stroke_color}`
                                : undefined,
                          }}
                        >
                          {previewTitleText}
                        </span>
                      )}
                    </div>
                    <p className="text-[11px] text-slate-400">
                      点击或拖拽移动文字位置，与滑块双向同步（坐标夹在 5%~95%）。
                    </p>
                    {isPublishMode && (
                      <>
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-[11px] text-slate-500">编辑对象</span>
                          <div className="inline-flex rounded-md border border-slate-200 overflow-hidden">
                            {(
                              [
                                ['label', '第X话'],
                                ['title', '标题'],
                              ] as Array<['label' | 'title', string]>
                            ).map(([value, label]) => (
                              <button
                                key={value}
                                type="button"
                                onClick={() => setActiveElement(value)}
                                className={`px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer ${
                                  activeElement === value
                                    ? 'bg-blue-600 text-white'
                                    : 'bg-white text-slate-600 hover:bg-slate-50'
                                }`}
                              >
                                {label}
                              </button>
                            ))}
                          </div>
                          {activeElement === 'title' && (
                            <button
                              type="button"
                              disabled={!isTitleAuto}
                              onClick={() => patchCoverTitle({ x_ratio: null, y_ratio: null })}
                              className="px-2 py-1 text-[11px] text-slate-600 border border-slate-300 rounded-md hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                              title="清空显式坐标，回到「自动排在话次下方/上方」"
                            >
                              恢复自动跟随
                            </button>
                          )}
                          <label className="ml-auto inline-flex items-center gap-2 text-[11px] text-slate-600 cursor-pointer">
                            <input
                              type="checkbox"
                              checked={activeCoverTitle?.enabled ?? true}
                              onChange={(e) => patchCoverTitle({ enabled: e.target.checked })}
                              className="accent-blue-600 cursor-pointer"
                            />
                            显示标题
                          </label>
                        </div>
                        <label className="flex items-center gap-2 text-[11px] text-slate-500">
                          预览标题
                          <input
                            type="text"
                            value={previewPublishTitle}
                            onChange={(e) => setPreviewPublishTitle(e.target.value)}
                            className="flex-1 min-w-0 rounded-md border border-slate-300 px-2 py-1 text-xs"
                            placeholder="输入一个标题看排版效果"
                          />
                        </label>
                      </>
                    )}
                    <div className="flex items-center gap-2">
                      <label className="text-[11px] text-slate-500">预览话次</label>
                      <input
                        type="number"
                        min={1}
                        max={9999}
                        value={episodeNo}
                        onChange={(e) => setEpisodeNo(Math.max(1, Number(e.target.value) || 1))}
                        className="w-20 rounded-md border border-slate-300 px-2 py-1 text-xs"
                      />
                      <button
                        type="button"
                        disabled={previewLoading || !activeCoverUrl}
                        onClick={() => void requestBackendPreview()}
                        className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-[11px] font-medium text-white bg-slate-700 rounded-md hover:bg-slate-800 transition-colors disabled:opacity-50 cursor-pointer"
                        title={activeCoverUrl ? '调用后端 Pillow 真实渲染' : '请先上传对应画幅的封页底图'}
                      >
                        {previewLoading ? (
                          <Loader2 className="w-3 h-3 animate-spin" />
                        ) : (
                          <Eye className="w-3 h-3" />
                        )}
                        后端真实渲染校验
                      </button>
                    </div>
                    {previewUrl && (
                      <img
                        src={previewUrl}
                        alt="后端真实渲染预览"
                        className="w-full max-w-[360px] rounded-lg border border-slate-200"
                      />
                    )}
                  </div>

                  {/* 排版控件 */}
                  <div className="space-y-3 min-w-0">
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                      <label className="block">
                        <span className="flex items-center justify-between text-xs text-slate-500 mb-1">
                          <span>X 位置</span>
                          <span className="font-mono-tabular text-slate-700">
                            {Math.round(anchorX * 100)}%
                          </span>
                        </span>
                        <input
                          type="range"
                          min={0.05}
                          max={0.95}
                          step={0.01}
                          value={anchorX}
                          onChange={(e) => patchAnchor({ x_ratio: Number(e.target.value) })}
                          className="w-full accent-blue-600 cursor-pointer"
                          aria-label="文字横坐标"
                        />
                      </label>
                      <label className="block">
                        <span className="flex items-center justify-between text-xs text-slate-500 mb-1">
                          <span>
                            Y 位置
                            {activeElement === 'title' && isTitleAuto && (
                              <span className="ml-1.5 text-[10px] text-blue-600">自动跟随</span>
                            )}
                          </span>
                          <span className="font-mono-tabular text-slate-700">
                            {Math.round(anchorY * 100)}%
                          </span>
                        </span>
                        <input
                          type="range"
                          min={0.05}
                          max={0.95}
                          step={0.01}
                          value={anchorY}
                          onChange={(e) => patchAnchor({ y_ratio: Number(e.target.value) })}
                          className="w-full accent-blue-600 cursor-pointer"
                          aria-label="文字纵坐标"
                        />
                      </label>
                    </div>
                    <p className="text-[11px] text-slate-400">
                      {activeElement === 'title'
                        ? '标题默认自动排在「第X话」下方，放不下会自动翻到上方；拖动或调滑块后改为固定坐标。'
                        : '这个位置同时作用于片头封页与发布成品封面的「第X话」。'}
                    </p>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                      <label className="block">
                        <span className="flex items-center justify-between text-xs text-slate-500 mb-1">
                          <span>字号</span>
                          <span className="font-mono-tabular text-slate-700">
                            {anchorSpec?.font_size ??
                              (activeElement === 'title'
                                ? isLandscapeText
                                  ? 58
                                  : 64
                                : isLandscapeText
                                  ? 96
                                  : 72)}
                            px
                          </span>
                        </span>
                        <input
                          type="range"
                          min={20}
                          max={160}
                          step={1}
                          value={
                            anchorSpec?.font_size ??
                            (activeElement === 'title'
                              ? isLandscapeText
                                ? 58
                                : 64
                              : isLandscapeText
                                ? 96
                                : 72)
                          }
                          onChange={(e) => patchAnchor({ font_size: Number(e.target.value) })}
                          className="w-full accent-blue-600 cursor-pointer"
                          aria-label="字号"
                        />
                      </label>
                      <label className="block">
                        <span className="flex items-center justify-between text-xs text-slate-500 mb-1">
                          <span>描边宽度</span>
                          <span className="font-mono-tabular text-slate-700">
                            {anchorSpec?.stroke_width ?? 0}px
                          </span>
                        </span>
                        <input
                          type="range"
                          min={0}
                          max={16}
                          step={1}
                          value={anchorSpec?.stroke_width ?? 0}
                          onChange={(e) => patchAnchor({ stroke_width: Number(e.target.value) })}
                          className="w-full accent-blue-600 cursor-pointer"
                          aria-label="描边宽度"
                        />
                      </label>
                    </div>

                    <div
                      className={`grid grid-cols-1 gap-3 ${
                        activeElement === 'label' ? 'sm:grid-cols-4' : 'sm:grid-cols-3'
                      }`}
                    >
                      {activeElement === 'label' && (
                        <label className="block">
                          <span className="block text-xs text-slate-500 mb-1">文案模板</span>
                          <input
                            type="text"
                            value={activeCoverText?.template ?? ''}
                            onChange={(e) => patchCoverText({ template: e.target.value })}
                            placeholder="第{ep}话"
                            className="w-full rounded-md border border-slate-300 px-2.5 py-1.5 text-xs"
                          />
                          <span className="block text-[11px] text-slate-400 mt-1">
                            占位符：{'{ep}'} / {'{ep_no}'}
                          </span>
                        </label>
                      )}
                      <label className="block">
                        <span className="block text-xs text-slate-500 mb-1">文字颜色</span>
                        <input
                          type="color"
                          value={anchorSpec?.color ?? '#FFFFFF'}
                          onChange={(e) => patchAnchor({ color: e.target.value })}
                          className="w-full h-8 rounded-md border border-slate-300 cursor-pointer bg-white"
                          aria-label="文字颜色"
                        />
                      </label>
                      <label className="block">
                        <span className="block text-xs text-slate-500 mb-1">描边颜色</span>
                        <input
                          type="color"
                          value={anchorSpec?.stroke_color ?? '#000000'}
                          onChange={(e) => patchAnchor({ stroke_color: e.target.value })}
                          className="w-full h-8 rounded-md border border-slate-300 cursor-pointer bg-white"
                          aria-label="描边颜色"
                        />
                      </label>
                      {activeElement === 'title' && (
                        <label className="block">
                          <span className="block text-xs text-slate-500 mb-1">最多行数</span>
                          <input
                            type="number"
                            min={1}
                            max={4}
                            value={activeCoverTitle?.max_lines ?? 3}
                            onChange={(e) =>
                              patchCoverTitle({
                                max_lines: Math.min(
                                  4,
                                  Math.max(1, Number(e.target.value) || 3),
                                ),
                              })
                            }
                            className="w-full rounded-md border border-slate-300 px-2.5 py-1.5 text-xs"
                          />
                        </label>
                      )}
                    </div>

                    {activeElement === 'label' && (
                      <label className="inline-flex items-center gap-2 text-xs text-slate-600 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={activeCoverText?.use_chinese_numeral ?? true}
                          onChange={(e) =>
                            patchCoverText({ use_chinese_numeral: e.target.checked })
                          }
                          className="accent-blue-600 cursor-pointer"
                        />
                        中文数字（第一话）；关闭则用阿拉伯数字（第1话）
                      </label>
                    )}
                  </div>
                </div>
              </div>

              {/* ---- 时长与默认结尾策略 ---- */}
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
                <div className="rounded-lg border border-slate-200 p-4 space-y-3">
                  <h4 className="text-sm font-semibold text-slate-900">片头转场</h4>
                  <MsSlider
                    label="封面停顿总时长"
                    value={data.cover_duration_ms}
                    min={500}
                    max={8000}
                    onChange={(v) => patchData({ cover_duration_ms: v })}
                  />
                  <MsSlider
                    label="黑场淡入时长"
                    value={data.cover_fade_in_ms}
                    min={0}
                    max={2000}
                    onChange={(v) => patchData({ cover_fade_in_ms: v })}
                  />
                  <MsSlider
                    label="叠化到正文时长"
                    value={data.cover_fade_out_ms}
                    min={0}
                    max={2000}
                    onChange={(v) => patchData({ cover_fade_out_ms: v })}
                  />
                </div>
                <div className="rounded-lg border border-slate-200 p-4 space-y-3">
                  <h4 className="text-sm font-semibold text-slate-900">片尾转场</h4>
                  <MsSlider
                    label="结尾停留总时长"
                    value={data.outro_duration_ms}
                    min={500}
                    max={10000}
                    onChange={(v) => patchData({ outro_duration_ms: v })}
                  />
                  <MsSlider
                    label="结尾图浮现时长"
                    value={data.outro_fade_in_ms}
                    min={0}
                    max={2500}
                    onChange={(v) => patchData({ outro_fade_in_ms: v })}
                  />
                  <MsSlider
                    label="淡出至黑场时长"
                    value={data.outro_fade_out_ms}
                    min={0}
                    max={2500}
                    onChange={(v) => patchData({ outro_fade_out_ms: v })}
                  />
                </div>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
                <div className="space-y-1.5">
                  <span className="block text-xs text-slate-500">作品默认结尾图</span>
                  <div className="inline-flex rounded-lg border border-slate-300 p-0.5 bg-slate-50">
                    {(
                      [
                        ['continue', '待续'],
                        ['final', '完结'],
                        ['none', '不加结尾'],
                      ] as Array<[SeriesDefaultOutroMode, string]>
                    ).map(([mode, label]) => (
                      <button
                        key={mode}
                        type="button"
                        onClick={() => patchData({ default_outro_mode: mode })}
                        className={`px-3 py-1.5 text-xs rounded-md transition-colors cursor-pointer ${
                          data.default_outro_mode === mode
                            ? 'bg-blue-600 text-white font-medium'
                            : 'text-slate-600 hover:bg-slate-200'
                        }`}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </div>
                <button
                  type="button"
                  disabled={!dirty || saving}
                  onClick={() => void save()}
                  className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
                >
                  {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                  保存片包配置
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
};
