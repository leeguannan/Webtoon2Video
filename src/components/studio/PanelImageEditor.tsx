import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Crop, Loader2, RotateCcw, Scissors, Undo2, X } from 'lucide-react';

import type { PanelItem } from '../../types/studio';

/**
 * 审图台的预览区（Patch v4.70）。
 *
 * 这里是 Stage 2 之后、Stage 3 之前的**唯一改图入口**：
 *
 * * 「框选裁剪主体」：在图上按住拖出红框 → 确认后后端物理裁剪
 *   `02_panels/{id}.png`（首次裁剪会备份原图，可随时还原）；
 * * 「横向一刀切分」：鼠标移动时显示跟随的水平虚线，点击固定切分点，
 *   确认后把粘连格一分为二，并对整目录重新编号；
 * * 三种改图动作都会让 `03_vision` 及下游失效，因此**S3 曾经跑过**时
 *   先弹行内确认，避免一键点掉人工校对好的识图与剧本。
 *
 * 说明：裁剪坐标必须按预览容器 `getBoundingClientRect()` 换算。容器
 * `aspect-ratio` 与原图一致、图片是 `object-contain`，所以容器矩形就是
 * 画面矩形，不存在 letterbox 偏移。
 */

export interface PanelImageEditorProps {
  panel: PanelItem;
  /** 本话是否存在可撤销的拆分快照。 */
  canUndoSplit?: boolean;
  /** 本话是否已经有 Stage 3 识图结果（决定改图前是否二次确认）。 */
  hasVisionResults?: boolean;
  showFocusOverlay: boolean;
  setShowFocusOverlay: (value: boolean) => void;
  /** 确认裁剪；返回 true 表示后端已改写原图。 */
  onCrop: (box: [number, number, number, number]) => Promise<boolean>;
  /** 恢复首次裁剪前的原图。 */
  onRestore: () => Promise<boolean>;
  /** 确认一分为二；`splitY` 是归一化切分点。 */
  onSplit: (splitY: number) => Promise<boolean>;
  /** 撤销上一次拆分（整目录回滚）。 */
  onUndoSplit: () => Promise<boolean>;
}

type EditMode = 'view' | 'crop' | 'split';
type PendingKind = 'crop' | 'restore' | 'split';
/** 选框的八个调整手柄（四角 + 四边中点）。 */
type CropHandle = 'nw' | 'n' | 'ne' | 'e' | 'se' | 's' | 'sw' | 'w';
/** 选框的最小归一化边长（再小就等于没框）。 */
const MIN_BOX_SPAN = 0.02;
/** 与后端 panel_edit.MIN_PANEL_EDGE_PX 一致（裁剪完任一边不足 32px 后端会 400）。 */
const MIN_PANEL_EDGE_PX = 32;

const clamp01 = (value: number) => Math.min(1, Math.max(0, value));

/** 八个调整手柄的位置类名与光标（`key` 同时作为面积调整的方向标记）。 */
const CROP_HANDLES: { key: CropHandle; className: string; cursor: string }[] = [
  { key: 'nw', className: '-left-1.5 -top-1.5', cursor: 'nwse-resize' },
  { key: 'n', className: 'left-1/2 -translate-x-1/2 -top-1.5', cursor: 'ns-resize' },
  { key: 'ne', className: '-right-1.5 -top-1.5', cursor: 'nesw-resize' },
  { key: 'e', className: '-right-1.5 top-1/2 -translate-y-1/2', cursor: 'ew-resize' },
  { key: 'se', className: '-right-1.5 -bottom-1.5', cursor: 'nwse-resize' },
  { key: 's', className: 'left-1/2 -translate-x-1/2 -bottom-1.5', cursor: 'ns-resize' },
  { key: 'sw', className: '-left-1.5 -bottom-1.5', cursor: 'nesw-resize' },
  { key: 'w', className: '-left-1.5 top-1/2 -translate-y-1/2', cursor: 'ew-resize' },
];

/** 默认内缩 10% 的选框（该格没有可用 focus_region 时的起点）。 */
const DEFAULT_BOX: [number, number, number, number] = [0.1, 0.1, 0.9, 0.9];

const initialBoxOf = (panel: PanelItem): [number, number, number, number] => {
  const region = panel.focus_region;
  if (
    Array.isArray(region) &&
    region.length === 4 &&
    region.every((v) => Number.isFinite(v)) &&
    region[2] - region[0] > 0.02 &&
    region[3] - region[1] > 0.02
  ) {
    // focus_region 是整格归一化坐标，恰好可以直接当裁剪框的起点。
    return [region[0], region[1], region[2], region[3]] as [
      number,
      number,
      number,
      number,
    ];
  }
  return DEFAULT_BOX;
};

export const PanelImageEditor: React.FC<PanelImageEditorProps> = ({
  panel,
  canUndoSplit,
  hasVisionResults,
  showFocusOverlay,
  setShowFocusOverlay,
  onCrop,
  onRestore,
  onSplit,
  onUndoSplit,
}) => {
  const [mode, setMode] = useState<EditMode>('view');
  const [box, setBox] = useState<[number, number, number, number] | null>(null);
  const [dragging, setDragging] = useState(false);
  const [splitY, setSplitY] = useState<number | null>(null);
  const [splitHover, setSplitHover] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<PendingKind | null>(null);
  const anchorRef = useRef<{ x: number; y: number } | null>(null);
  const handleRef = useRef<CropHandle | null>(null);

  // 换格（或换话）时把编辑态清干净，别把上一格的选框带过来。
  useEffect(() => {
    setMode('view');
    setBox(null);
    setDragging(false);
    setSplitY(null);
    setSplitHover(null);
    setPending(null);
    anchorRef.current = null;
    handleRef.current = null;
  }, [panel.panel_id]);

  const pointOf = useCallback(
    (event: React.PointerEvent<HTMLDivElement>): [number, number] => {
      const rect = event.currentTarget.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return [0, 0];
      return [
        clamp01((event.clientX - rect.left) / rect.width),
        clamp01((event.clientY - rect.top) / rect.height),
      ];
    },
    []
  );

  const handlePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (mode !== 'crop' || busy) return;
    event.preventDefault();
    const [x, y] = pointOf(event);

    // 落在手柄上 → 微调已有选框；否则开一个新框。
    const rawHandle = (event.target as HTMLElement).dataset?.cropHandle as
      | CropHandle
      | undefined;
    if (rawHandle) {
      handleRef.current = rawHandle;
      anchorRef.current = null;
      setDragging(true);
      setBox((prev) => prev ?? [x, y, x, y]);
      event.currentTarget.setPointerCapture?.(event.pointerId);
      return;
    }

    handleRef.current = null;
    anchorRef.current = { x, y };
    setDragging(true);
    setBox([x, y, x, y]);
    event.currentTarget.setPointerCapture?.(event.pointerId);
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (mode === 'split') {
      setSplitHover(pointOf(event)[1]);
      return;
    }
    if (mode !== 'crop' || !dragging) return;
    const [x, y] = pointOf(event);
    const handle = handleRef.current;
    if (handle) {
      setBox((prev) => {
        if (!prev) return prev;
        let [x1, y1, x2, y2] = prev;
        if (handle.includes('w')) x1 = Math.min(x, x2 - MIN_BOX_SPAN);
        if (handle.includes('e')) x2 = Math.max(x, x1 + MIN_BOX_SPAN);
        if (handle.includes('n')) y1 = Math.min(y, y2 - MIN_BOX_SPAN);
        if (handle.includes('s')) y2 = Math.max(y, y1 + MIN_BOX_SPAN);
        return [clamp01(x1), clamp01(y1), clamp01(x2), clamp01(y2)];
      });
      return;
    }
    const anchor = anchorRef.current;
    if (!anchor) return;
    setBox([
      Math.min(anchor.x, x),
      Math.min(anchor.y, y),
      Math.max(anchor.x, x),
      Math.max(anchor.y, y),
    ]);
  };

  const handlePointerUp = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!dragging) return;
    setDragging(false);
    anchorRef.current = null;
    handleRef.current = null;
    event.currentTarget.releasePointerCapture?.(event.pointerId);
  };

  const handleClick = (event: React.MouseEvent<HTMLDivElement>) => {
    if (mode !== 'split' || busy) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.height <= 0) return;
    setSplitY(clamp01((event.clientY - rect.top) / rect.height));
  };

  const openCropMode = () => {
    setPending(null);
    setSplitY(null);
    setBox(initialBoxOf(panel));
    setMode('crop');
  };

  const openSplitMode = () => {
    setPending(null);
    setBox(null);
    setSplitY(null);
    setSplitHover(null);
    setMode('split');
  };

  const askOrRun = (kind: PendingKind) => {
    // Stage 3 的识图结果会被清掉，重跑要花真金白银 → 有结果时先问一句。
    if (hasVisionResults) {
      setPending(kind);
      return;
    }
    void run(kind);
  };

  const run = async (kind: PendingKind) => {
    setPending(null);
    setBusy(true);
    try {
      let ok = false;
      if (kind === 'crop') {
        if (!box) return;
        ok = await onCrop(box);
      } else if (kind === 'split') {
        if (splitY === null) return;
        ok = await onSplit(splitY);
      } else {
        ok = await onRestore();
      }
      if (ok) {
        setMode('view');
        setBox(null);
        setSplitY(null);
        setSplitHover(null);
      }
    } catch {
      // 后端报错已由上层 toast 呈现，这里只负责收拾编辑态，别让异常冒泡打断渲染。
    } finally {
      setBusy(false);
    }
  };

  // 与后端 panel_edit.MIN_PANEL_EDGE_PX 对齐：按像素判断，比归一化阈值更准。
  const cropPxW = box ? Math.round((box[2] - box[0]) * panel.width) : 0;
  const cropPxH = box ? Math.round((box[3] - box[1]) * panel.height) : 0;
  const cropReady = Boolean(box && cropPxW >= MIN_PANEL_EDGE_PX && cropPxH >= MIN_PANEL_EDGE_PX);
  const splitLine = mode === 'split' ? splitY ?? splitHover : null;
  const aspectRatio = `${panel.width || 1} / ${panel.height || 1}`;
  const splitPixels = splitLine === null ? 0 : Math.round(splitLine * panel.height);

  return (
    <div className="w-full flex flex-col items-center">
      <div className="flex w-full max-w-[320px] items-center justify-between gap-2 mb-2">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={openCropMode}
            disabled={busy}
            aria-pressed={mode === 'crop'}
            className={`inline-flex items-center gap-1 px-2 py-1 text-[11px] rounded-lg border cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
              mode === 'crop'
                ? 'text-red-700 bg-red-50 border-red-300'
                : 'text-slate-300 bg-slate-800 border-slate-700 hover:text-white'
            }`}
          >
            <Crop className="w-3 h-3" />
            框选裁剪主体
          </button>
          <button
            type="button"
            onClick={openSplitMode}
            disabled={busy}
            aria-pressed={mode === 'split'}
            className={`inline-flex items-center gap-1 px-2 py-1 text-[11px] rounded-lg border cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
              mode === 'split'
                ? 'text-red-700 bg-red-50 border-red-300'
                : 'text-slate-300 bg-slate-800 border-slate-700 hover:text-white'
            }`}
          >
            <Scissors className="w-3 h-3" />
            横向一刀切分
          </button>
        </div>
        <button
          type="button"
          onClick={() => {
            setMode('view');
            setBox(null);
            setSplitY(null);
            setSplitHover(null);
            setPending(null);
          }}
          className="inline-flex items-center gap-1 px-1.5 py-1 text-[11px] text-slate-400 hover:text-white cursor-pointer"
        >
          <X className="w-3 h-3" />
          退出编辑
        </button>
      </div>

      <div
        role={mode === 'view' ? undefined : 'application'}
        aria-label={mode === 'crop' ? '拖拽框选裁剪区域' : mode === 'split' ? '点击确定切分位置' : undefined}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerLeave={() => {
          if (mode === 'split') setSplitHover(null);
        }}
        onClick={handleClick}
        className={`relative w-full max-w-[320px] overflow-hidden rounded-lg ${
          mode === 'crop' ? 'cursor-crosshair' : mode === 'split' ? 'cursor-row-resize' : ''
        }`}
        style={{ aspectRatio, maxHeight: '68vh', touchAction: mode === 'view' ? undefined : 'none' }}
      >
        <img
          src={panel.image_url}
          alt={panel.panel_id}
          referrerPolicy="no-referrer"
          draggable={false}
          className="w-full h-full object-contain select-none"
        />
        {showFocusOverlay && mode === 'view' && (
          <div
            className="absolute border-2 border-amber-400 bg-amber-400/10 pointer-events-none"
            style={{
              left: `${panel.focus_region[0] * 100}%`,
              top: `${panel.focus_region[1] * 100}%`,
              width: `${(panel.focus_region[2] - panel.focus_region[0]) * 100}%`,
              height: `${(panel.focus_region[3] - panel.focus_region[1]) * 100}%`,
            }}
          >
            <span className="inline-block bg-amber-400 text-slate-950 text-[10px] font-mono-tabular font-semibold px-1">
              focus_region
            </span>
          </div>
        )}
        {mode === 'crop' && box && (
          <div
            className="absolute border-2 border-dashed border-red-500 bg-red-500/10"
            style={{
              left: `${box[0] * 100}%`,
              top: `${box[1] * 100}%`,
              width: `${(box[2] - box[0]) * 100}%`,
              height: `${(box[3] - box[1]) * 100}%`,
            }}
          >
            <span className="absolute -top-5 left-0 bg-red-600 text-white text-[10px] font-mono-tabular px-1 rounded-sm whitespace-nowrap pointer-events-none">
              {cropPxW}×{cropPxH}px
            </span>
            {/* 四角 + 四边中点共八个手柄：按住可微调已有选框，不必重画。 */}
            {CROP_HANDLES.map(({ key, className, cursor }) => (
              <span
                key={key}
                data-crop-handle={key}
                className={`absolute w-2.5 h-2.5 bg-white border border-red-500 rounded-sm ${className}`}
                style={{ cursor }}
              />
            ))}
          </div>
        )}
        {mode === 'split' && splitLine !== null && (
          <div
            className="absolute left-0 right-0 border-t-2 border-dashed border-red-500 pointer-events-none"
            style={{ top: `${splitLine * 100}%` }}
          >
            <span className="absolute right-1 -top-5 bg-red-600 text-white text-[10px] font-mono-tabular px-1 rounded-sm whitespace-nowrap">
              Y = {Math.round(splitLine * 100)}% · {splitPixels}px
            </span>
          </div>
        )}
      </div>

      {/* 编辑态的行内操作条（不弹模态，避免审图时视线离开画面）。 */}
      {mode === 'crop' && (
        <div className="w-full max-w-[320px] mt-2 space-y-1.5">
          <p className="text-[11px] text-slate-400 leading-snug">
            在图上按住拖拽画出要保留的主体区域；松开后可继续拖拽重画。
          </p>
          <button
            type="button"
            onClick={() => askOrRun('crop')}
            disabled={busy || !cropReady}
            className="w-full py-1.5 text-[11px] font-medium text-white bg-red-600 rounded-lg hover:bg-red-700 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {busy ? '正在裁剪…' : '确认裁剪替换原图'}
          </button>
        </div>
      )}
      {mode === 'split' && (
        <div className="w-full max-w-[320px] mt-2 space-y-1.5">
          <p className="text-[11px] text-slate-400 leading-snug">
            鼠标移动预览切分线，点击固定；确认后本话全部画格会按新顺序重新编号。
          </p>
          <button
            type="button"
            onClick={() => askOrRun('split')}
            disabled={busy || splitY === null}
            className="w-full py-1.5 text-[11px] font-medium text-white bg-red-600 rounded-lg hover:bg-red-700 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {busy ? '正在拆分…' : '确认一分为二'}
          </button>
        </div>
      )}

      {pending && (
        <div className="w-full max-w-[320px] mt-2 rounded-lg border border-amber-300 bg-amber-50 p-2 space-y-1.5">
          <p className="text-[11px] text-amber-900 leading-snug">
            修改原图将重置本话 Stage 3 及下游识图结果，需重跑 Stage 3。
          </p>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => void run(pending)}
              disabled={busy}
              className="flex-1 py-1 text-[11px] font-medium text-white bg-amber-600 rounded-lg hover:bg-amber-700 cursor-pointer disabled:opacity-40"
            >
              {busy ? '处理中…' : '仍要继续'}
            </button>
            <button
              type="button"
              onClick={() => setPending(null)}
              disabled={busy}
              className="flex-1 py-1 text-[11px] text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 cursor-pointer disabled:opacity-40"
            >
              取消
            </button>
          </div>
        </div>
      )}

      <div className="w-full max-w-[320px] flex items-center justify-between gap-2 mt-3 pt-3 border-t border-slate-800 text-xs text-slate-300">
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
          [{panel.focus_region.map((n) => n.toFixed(2)).join(', ')}]
        </span>
      </div>

      <div className="w-full max-w-[320px] flex flex-wrap items-center gap-1.5 mt-2">
        {panel.has_original_backup && (
          <button
            type="button"
            onClick={() => askOrRun('restore')}
            disabled={busy}
            className="inline-flex items-center gap-1 px-2 py-1 text-[11px] text-slate-200 bg-slate-800 border border-slate-700 rounded-lg hover:text-white cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {busy ? <Loader2 className="w-3 h-3 animate-spin" /> : <RotateCcw className="w-3 h-3" />}
            恢复原图
          </button>
        )}
        {canUndoSplit && (
          <button
            type="button"
            onClick={() => void onUndoSplit()}
            disabled={busy}
            className="inline-flex items-center gap-1 px-2 py-1 text-[11px] text-slate-200 bg-slate-800 border border-slate-700 rounded-lg hover:text-white cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <Undo2 className="w-3 h-3" />
            撤销上次拆分
          </button>
        )}
      </div>
    </div>
  );
};

export default PanelImageEditor;
