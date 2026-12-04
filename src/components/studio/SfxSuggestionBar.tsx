import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Volume2,
} from 'lucide-react';
import type {
  ScriptBeat,
  SfxLibraryItem,
} from '../../types/studio';
import {
  inlineSfxKeys,
} from './studioHelpers';

export interface SfxSuggestionBarProps {
  beat: ScriptBeat;
  sfxLibrary?: SfxLibraryItem[];
  onApply?: (
    beatId: string,
    key: string,
    reason: string,
    anchorText: string,
    legacy: boolean
  ) => void;
  onRemove?: (beatId: string, key: string) => void;
  onPreview?: (sfxKey: string) => void;
}

/**
 * Patch v4.43：「AI 音效建议栏」。
 *
 * 方案 B 之后音效只有一条入口（送音文本里的 `[sfx:key]` 标签），
 * 审核台不再有整句级的音效下拉；这一栏把**可用的候选**摆在每句下面：
 *
 * - 模型自己给的建议（`source="llm"`）；
 * - 后端按台词关键词 / 画面拟声词 / 切幕语境补的建议（`source="context_rule"`）；
 * - 历史遗留的整句级 `sfx_cue`（标注「历史」，插入后会自动清掉那个旧字段）。
 *
 * 点标签 = 把 `[sfx:key]` 插进这句送音文本（光标处 → 触发词前 → 句末）；
 * 已经插进去的标签显示 `✓`，再点一次即移除。
 */
export const SfxSuggestionBar = React.memo(function SfxSuggestionBar({
  beat,
  sfxLibrary,
  onApply,
  onRemove,
  onPreview,
}: SfxSuggestionBarProps) {
  const libraryMap = useMemo(() => {
    const map = new Map<string, SfxLibraryItem>();
    for (const item of sfxLibrary ?? []) map.set(item.key, item);
    return map;
  }, [sfxLibrary]);

  const suggestions = useMemo(() => {
    const present = inlineSfxKeys(beat.tts_text ?? '');
    const list: Array<{
      key: string;
      reason: string;
      anchorText: string;
      legacy: boolean;
      present: boolean;
    }> = [];
    const seen = new Set<string>();
    for (const item of beat.sfx_suggestions ?? []) {
      const key = (item?.key ?? '').trim().toLowerCase();
      if (!key || seen.has(key)) continue;
      seen.add(key);
      list.push({
        key,
        reason: item.reason ?? '',
        anchorText: item.anchor_text ?? '',
        legacy: false,
        present: present.includes(key),
      });
    }
    const legacy = (beat.sfx_cue ?? '').trim().toLowerCase();
    if (legacy && !seen.has(legacy)) {
      seen.add(legacy);
      list.push({
        key: legacy,
        reason: '历史音效（整句级）',
        anchorText: '',
        legacy: true,
        present: present.includes(legacy),
      });
    }
    // 已经写进送音文本里的标签一律补进列表：否则「历史音效」被插入并清空
    // sfx_cue 之后，这一条就从栏里消失了，用户再也点不到它、也没法一键移除。
    for (const key of present) {
      if (seen.has(key)) continue;
      seen.add(key);
      list.push({
        key,
        reason: '已写入送音文本的音效标签',
        anchorText: '',
        legacy: false,
        present: true,
      });
    }
    return list;
  }, [beat.sfx_suggestions, beat.sfx_cue, beat.tts_text]);

  if (suggestions.length === 0) return null;

  return (
    <div className="mt-1 flex flex-wrap items-center gap-1">
      <span className="shrink-0 text-[10px] text-slate-400">音效建议</span>
      {suggestions.map((item) => {
        const meta = libraryMap.get(item.key);
        const title = [
          item.reason,
          meta ? `中文名：${meta.label}` : '',
          item.legacy ? '这是历史遗留的整句级音效，插入后会清掉旧字段' : '',
          item.present ? '已插入，点一下移除' : '点一下插入到这句送音文本',
        ]
          .filter(Boolean)
          .join(' · ');
        return (
          <span
            key={item.key}
            className={`inline-flex items-center gap-0.5 rounded-md border px-1.5 py-0.5 text-[10px] ${
              item.present
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-blue-200 bg-blue-50 text-blue-700'
            }`}
          >
            <button
              type="button"
              onClick={() =>
                item.present
                  ? onRemove?.(beat.beat_id, item.key)
                  : onApply?.(
                      beat.beat_id,
                      item.key,
                      item.reason,
                      item.anchorText,
                      item.legacy
                    )
              }
              aria-label={`${beat.beat_id} ${item.present ? '移除' : '插入'}音效 ${item.key}`}
              title={title}
              className="font-mono hover:underline"
            >
              {item.present ? '✓ ' : ''}[sfx:{item.key}]
            </button>
            {meta && <span className="text-slate-500">{meta.label}</span>}
            <button
              type="button"
              onClick={() => onPreview?.(item.key)}
              disabled={!meta?.available}
              aria-label={`${beat.beat_id} 试听音效 ${item.key}`}
              title={meta?.available ? '试听这个音效' : '盘面暂无该音效素材'}
              className="shrink-0 flex items-center justify-center text-slate-500 hover:text-slate-800 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Volume2 className="w-3 h-3" />
            </button>
          </span>
        );
      })}
    </div>
  );
});

/**
 * Patch v4.25：审核表的一行（独立 memo 子组件）。
 *
 * 一话 200~300 分镜时整表重绘会明显卡顿，因此把「一行」拆成独立组件：
 * 编辑其中一句时，只有那一行会因为 beat 引用变化而重绘，其余行直接复用。
 */
