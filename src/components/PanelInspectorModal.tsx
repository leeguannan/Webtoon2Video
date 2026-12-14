/**
 * PATCH v4.76 —— 镜头编排「逐格检视器」。
 *
 * 为什么单独做一个弹窗，而不是把编排卡片放大：
 * 编排卡片是**编辑工具**（切幕 / 换序 / 钉原话），一屏要看几十格，天然只能是
 * 小图 + 两行摘要。但真正耗时间的工作是**逐格核对译文**——漫画可能不是中文，
 * 每一格都要把「画面 / 画面描述 / 谁在说话 / 每句原文与译文」摆在一起看，
 * 卡片形态做不了这件事。
 *
 * 因此这里的取舍与编排页相反：
 * - 一屏只放一格，图**完整不裁切**（`object-contain`，取高清原图，不走缩略图）；
 * - 左图右文，右侧独立滚动，长对话时图片不跟着滚走；
 * - 键盘优先：`←/→` 翻格、`↑/↓` 翻幕、`空格` 标记已核对并前进、`Esc` 关闭。
 *
 * Patch v4.77：本弹窗**可以改内容**了（描述 / 出镜人物 / 对白归属），但只改
 * 「一格之内」的三个字段，编排结构（切幕 / 换序 / 拆分 / 删除）仍然只在卡片上动：
 * 逐格核对时最需要的是「看错了就顺手改掉」，不是重排幕。
 *
 * 「标记人物」按用户口径实现：**保留描述性称呼，在其后补括号真名**——
 * `金发西装男子` → `金发西装男子（白昌宇）`。这样既不改原描述，又让
 * `s4_memory_sync`（用「角色名是否出现在摘要里」判定在场）与撰稿 Prompt
 * 都拿到确定的名字。
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  ImageOff,
  Lock,
  Maximize2,
  Pencil,
  Pin,
  Plus,
  Save,
  UserPlus,
  ZoomIn,
  ZoomOut,
  X,
} from 'lucide-react';
import type {
  CharacterProfile,
  DialogueBubble,
  PanelVisionUpdatePayload,
  PanelVisionUpdateResponse,
  StoryboardPanelInfo,
} from '../types/studio';

/** 与 `StoryboardEditor` 同一套说话人后缀口径：`角色(内心独白)` → `角色`。 */
const SPEAKER_SUFFIX_RE = /\s*[（(](内心独白|回忆)[）)]\s*$/;

/** 后端 `non_story_type` 的中文说明（解释「这一格为什么会被跳过」）。 */
const NON_STORY_LABEL: Record<string, string> = {
  transition_blank: '过渡空页',
  copyright_notice: '版权/分级页',
  promo_banner: '推广尾页',
  sfx_only: '纯音效格',
};

const TIMELINE_LABEL: Record<string, string> = {
  flashback: '回忆 / 闪回',
  dream: '梦境',
  unknown: '时空未知',
};

/** 本幕在弹窗里需要的定位信息（由编排页算好传入，弹窗不重复推导）。 */
export interface InspectorSceneInfo {
  /** 幕序号（1 起）。 */
  sceneIndex: number;
  /** 幕标题（可能为空）。 */
  title: string;
  /** 本幕分镜 ID（按幕内顺序，可能含重复格）。 */
  panelIds: string[];
}

interface PanelInspectorModalProps {
  open: boolean;
  onClose: () => void;
  /** 整话自然序的分镜 ID（跨幕，重复格只保留首次出现）。 */
  panelIds: string[];
  /** 当前格在 `panelIds` 里的下标。 */
  index: number;
  onSelectIndex: (next: number) => void;
  panelIndex: Record<string, StoryboardPanelInfo>;
  /** `panel_id` → 所属幕信息（用于「第 k 幕 · 本幕第 i/n 格」与胶片条）。 */
  sceneOfPanel: Record<string, InspectorSceneInfo>;
  /** 作品角色档案；命中后展示性别与外貌锚点，帮人工判断"这个人是谁"。 */
  characterProfiles?: CharacterProfile[];
  /** 标记 / 取消核对。成功由编排页刷新，失败会抛错。 */
  onToggleReviewed?: (panelId: string, reviewed: boolean) => Promise<void> | void;
  /** 该句是否已钉入本幕原话。 */
  isQuoteLocked?: (panelId: string, quote: string) => boolean;
  /** 钉入 / 移出本幕原话。 */
  onToggleQuote?: (panelId: string, quote: string) => void;
  /**
   * Patch v4.77：保存本格的描述 / 出镜人物 / 对白（同一个 PATCH 端点）。
   * 成功返回后端最新状态，失败抛错——弹窗据此决定是否退出编辑态。
   */
  onSavePanel?: (
    panelId: string,
    patch: PanelVisionUpdatePayload
  ) => Promise<PanelVisionUpdateResponse | null>;
  /**
   * Patch v4.79：保存「本格旁白」标注。空串 = 只标记「这一格要讲」，
   * 句子由 Stage 4 让 AI 补；`null` = 撤销标注（回到按 AI 判断）。
   */
  onSaveNarration?: (
    panelId: string,
    text: string | null
  ) => Promise<void> | void;
}

/** 把说话人匹配到作品角色档案（主名 → 别名 → 包含匹配）。 */
function matchCharacter(
  speaker: string,
  profiles: CharacterProfile[]
): CharacterProfile | undefined {
  const raw = (speaker || '').trim();
  const base = raw.replace(SPEAKER_SUFFIX_RE, '').trim();
  if (!base || base === '旁白' || base === '未知角色') return undefined;
  for (const profile of profiles) {
    if (profile.name === base || profile.name === raw) return profile;
    if ((profile.aliases ?? []).some((alias) => alias === base || alias === raw)) {
      return profile;
    }
  }
  // 兜底：模型偶尔给出「李泰琳的影子」这类带修饰的写法。
  return profiles.find(
    (profile) =>
      (profile.name.length >= 2 && base.includes(profile.name)) ||
      (profile.aliases ?? []).some((alias) => alias.length >= 2 && base.includes(alias))
  );
}

function genderLabel(gender?: string): string {
  if (gender === 'male') return '男';
  if (gender === 'female') return '女';
  return '';
}

function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value));
}

/**
 * Patch v4.77：角色选择器。
 *
 * 只做一件事——把一个**描述性称呼**（「金发西装男子」）落到某个**确定角色**上。
 * 候选来自作品角色档案（主名 + 别名可搜），并同时显示性别与外貌锚点，
 * 因为逐格核对时最常见的困惑正是「这个金发男到底是谁」。档案里没有的角色
 * 允许直接输入（新角色先标上，稍后补档案）。
 */
const CharacterPicker: React.FC<{
  profiles: CharacterProfile[];
  title: string;
  onPick: (name: string) => void;
  onClose: () => void;
}> = ({ profiles, title, onPick, onClose }) => {
  const [query, setQuery] = useState('');
  const keyword = query.trim().toLowerCase();
  const matched = profiles.filter((profile) => {
    if (!keyword) return true;
    if (profile.name.toLowerCase().includes(keyword)) return true;
    return (profile.aliases ?? []).some((alias) =>
      alias.toLowerCase().includes(keyword)
    );
  });
  const typed = query.trim();
  const typedIsNew = Boolean(typed) && !profiles.some((p) => p.name === typed);
  return (
    <div className="absolute z-30 left-0 top-full mt-1 w-80 rounded-lg border border-slate-300 bg-white shadow-xl p-2">
      <div className="flex items-center justify-between gap-2 mb-1.5">
        <span className="text-[11px] font-semibold text-slate-500">{title}</span>
        <button
          type="button"
          onClick={onClose}
          className="p-0.5 text-slate-400 hover:text-slate-700 cursor-pointer"
          aria-label="关闭角色选择"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>
      <input
        // eslint-disable-next-line jsx-a11y/no-autofocus
        autoFocus
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        placeholder="搜索角色名 / 别名，回车确认"
        className="w-full rounded border border-slate-300 px-2 py-1 text-xs text-slate-800 focus:outline-none focus:ring-1 focus:ring-blue-500"
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            event.preventDefault();
            const first = matched[0];
            if (first) onPick(first.name);
            else if (typed) onPick(typed);
          }
        }}
      />
      <div className="mt-1 max-h-56 overflow-y-auto">
        {matched.length === 0 && !typed && (
          <p className="px-1 py-2 text-[11px] text-slate-400">
            作品还没有登记角色档案，可直接输入名字
          </p>
        )}
        {matched.map((profile) => (
          <button
            key={profile.name}
            type="button"
            onClick={() => onPick(profile.name)}
            className="w-full text-left rounded px-1.5 py-1 hover:bg-slate-100 cursor-pointer"
          >
            <span className="text-xs font-medium text-slate-800">{profile.name}</span>
            {(profile.aliases ?? []).length > 0 && (
              <span className="ml-1 text-[10px] text-slate-400">
                （{profile.aliases!.slice(0, 3).join('、')}）
              </span>
            )}
            <span className="ml-1 text-[10px] text-slate-500">
              {[genderLabel(profile.gender), profile.visual_traits]
                .filter(Boolean)
                .join(' · ')}
            </span>
          </button>
        ))}
        {typedIsNew && (
          <button
            type="button"
            onClick={() => onPick(typed)}
            className="w-full text-left rounded px-1.5 py-1 text-[11px] text-amber-700 hover:bg-amber-50 cursor-pointer"
          >
            用「{typed}」（档案里还没有这个名字）
          </button>
        )}
      </div>
    </div>
  );
};

/**
 * Patch v4.77：编辑态「有没有改动」的比较键。
 *
 * 只比人工能改到的字段（描述 / 出镜人物 / 说话人+译文+原文），不比音效、告警、
 * 尺寸这些本弹窗不让改的东西——否则一次「打开又关掉」也会被当成未保存修改。
 */
function charactersKey(list?: string[]): string {
  return (list ?? []).join('\u0000');
}

function dialoguesKey(list?: DialogueBubble[]): string {
  return (list ?? [])
    .map(
      (item) =>
        `${item.speaker_guess ?? ''}\u0001${item.text ?? ''}\u0001${item.original_text ?? ''}`
    )
    .join('\u0000');
}

export const PanelInspectorModal: React.FC<PanelInspectorModalProps> = ({
  open,
  onClose,
  panelIds,
  index,
  onSelectIndex,
  panelIndex,
  sceneOfPanel,
  characterProfiles,
  onToggleReviewed,
  isQuoteLocked,
  onToggleQuote,
  onSavePanel,
  onSaveNarration,
}) => {
  const panelId = panelIds[index] ?? '';
  const info = panelIndex[panelId];
  const scene = sceneOfPanel[panelId];

  /** 缩放与平移（1 = 适应窗口）。换格自动复位，避免上一格的缩放"传染"下一格。 */
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);
  const dragRef = useRef<{ x: number; y: number; panX: number; panY: number } | null>(null);
  /** 原图是否已解码完成——没完成前先显示缩略图，避免大片空白。 */
  const [fullLoaded, setFullLoaded] = useState(false);
  /** 切换中（防连点导致的抖动提示）。 */
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');
  const stageRef = useRef<HTMLDivElement | null>(null);

  // ---- Patch v4.77：一格之内的内容编辑（描述 / 出镜人物 / 对白归属）----
  const [editing, setEditing] = useState(false);
  const [summaryDraft, setSummaryDraft] = useState('');
  const [charactersDraft, setCharactersDraft] = useState<string[]>([]);
  const [dialoguesDraft, setDialoguesDraft] = useState<DialogueBubble[]>([]);
  const [savingEdit, setSavingEdit] = useState(false);
  /** Patch v4.79：本格旁白草稿。`null` = 没标注，空串 = 只标记让 AI 补。 */
  const [narrationDraft, setNarrationDraft] = useState<string | null>(null);
  /** 角色选择器开在哪：描述区的「标记角色」/ 角色区的「标记出镜人物」。 */
  const [pickerFor, setPickerFor] = useState<'summary' | 'characters' | null>(null);
  const summaryRef = useRef<HTMLTextAreaElement | null>(null);
  /** 描述区当前选中的片段（非空时才允许「标记为角色」）。 */
  const [summarySelection, setSummarySelection] = useState('');

  const dirty =
    editing &&
    (summaryDraft.trim() !== (info?.scene_summary ?? '').trim() ||
      charactersKey(charactersDraft) !== charactersKey(info?.characters) ||
      dialoguesKey(dialoguesDraft) !== dialoguesKey(info?.dialogues) ||
      narrationDraft !== (info?.manual_narration ?? null));

  useEffect(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setFullLoaded(false);
    setNotice('');
    // Patch v4.77：换格一律退出编辑态（翻格时有未保存改动会被 go() 拦住，
    // 走到这里说明要么已保存、要么用户明确放弃）。
    setEditing(false);
    setPickerFor(null);
    setSummarySelection('');
    setNarrationDraft(null);
  }, [panelId]);

  const canPrev = index > 0;
  const canNext = index < panelIds.length - 1;

  const go = useCallback(
    (next: number) => {
      if (next < 0 || next >= panelIds.length) return;
      // Patch v4.77：编辑态下不许直接翻走——草稿留在弹窗里，翻走就再也拿不回来。
      if (dirty) {
        setNotice('这一格有未保存的修改：先「保存」或「放弃」再翻格');
        return;
      }
      onSelectIndex(next);
    },
    [onSelectIndex, panelIds.length, dirty]
  );

  /** 跳到同一幕里的上/下一幕的首格（`↑/↓`）。 */
  const goScene = useCallback(
    (direction: -1 | 1) => {
      const current = scene?.sceneIndex ?? 0;
      if (!current) return;
      const target = current + direction;
      const owner = panelIds.find((id) => sceneOfPanel[id]?.sceneIndex === target);
      if (!owner) return;
      go(panelIds.indexOf(owner));
    },
    [scene, panelIds, sceneOfPanel, go]
  );

  /** 跳到下一格"还没核对"的分镜（`n`），没有则停在原地并提示。 */
  const goNextUnreviewed = useCallback(() => {
    for (let i = index + 1; i < panelIds.length; i += 1) {
      if (!panelIndex[panelIds[i]]?.reviewed) {
        go(i);
        return;
      }
    }
    setNotice('后面没有未核对的分镜了');
  }, [index, panelIds, panelIndex, go]);

  const toggleReviewed = useCallback(
    async (nextReviewed?: boolean) => {
      if (!onToggleReviewed || !panelId) return;
      const reviewed =
        typeof nextReviewed === 'boolean' ? nextReviewed : !info?.reviewed;
      setSaving(true);
      try {
        await onToggleReviewed(panelId, reviewed);
      } catch (err) {
        setNotice(`标记失败：${(err as Error)?.message ?? '未知错误'}`);
      } finally {
        setSaving(false);
      }
    },
    [onToggleReviewed, panelId, info?.reviewed]
  );

  const copyPanelText = useCallback(async () => {
    if (!info) return;
    const lines = [
      `${info.panel_id}${scene ? `（第 ${scene.sceneIndex} 幕 · 本幕第 ${
        scene.panelIds.indexOf(panelId) + 1
      }/${scene.panelIds.length} 格）` : ''}`,
      `画面：${info.scene_summary || '（无描述）'}`,
      ...(info.dialogues ?? []).map(
        (d) =>
          `${d.speaker_guess || '未知'}：${d.text}${
            d.original_text ? `　[原文] ${d.original_text}` : ''
          }`
      ),
      ...(info.sfx_list?.length ? [`音效：${info.sfx_list.join('、')}`] : []),
      ...(info.vision_warnings?.length ? [`存疑：${info.vision_warnings.join('；')}`] : []),
    ];
    const text = lines.join('\n');
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        // 非安全上下文（http + 非 localhost）时 clipboard API 不可用。
        const area = document.createElement('textarea');
        area.value = text;
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        document.body.removeChild(area);
      }
      setNotice('已复制本格文本');
    } catch {
      setNotice('复制失败，请手动选择文本');
    }
  }, [info, panelId, scene]);

  // ---- Patch v4.77：编辑动作 ----
  const beginEdit = useCallback(() => {
    setSummaryDraft(info?.scene_summary ?? '');
    setCharactersDraft([...(info?.characters ?? [])]);
    setDialoguesDraft((info?.dialogues ?? []).map((item) => ({ ...item })));
    setNarrationDraft(info?.manual_narration ?? null);
    setSummarySelection('');
    setPickerFor(null);
    setEditing(true);
    setNotice('编辑中：改完按「保存」或 ⌘/Ctrl+Enter');
  }, [
    info?.scene_summary,
    info?.characters,
    info?.dialogues,
    // Patch v4.79 修复：漏了它，进编辑态读到的是保存前的旧 info，本格旁白会显示成「未标注」。
    info?.manual_narration,
  ]);

  const cancelEdit = useCallback(() => {
    if (dirty && !window.confirm('放弃这一格的修改？')) return;
    setEditing(false);
    setPickerFor(null);
    setSummarySelection('');
    setNotice('');
  }, [dirty]);

  const saveEdit = useCallback(async () => {
    if (!onSavePanel || !panelId) return;
    setSavingEdit(true);
    try {
      const patch: PanelVisionUpdatePayload = {
        scene_summary: summaryDraft,
        characters: charactersDraft,
        dialogues: dialoguesDraft.map((item) => ({
          speaker_guess: item.speaker_guess ?? '',
          text: item.text ?? '',
          emotion: item.emotion ?? 'calm',
          original_text: item.original_text ?? '',
        })),
        // 人工刚亲手校对过这一格 → 清掉识图存疑告警（与编排卡片的保存口径一致）。
        clear_warnings: true,
      };
      const res = await onSavePanel(panelId, patch);
      // Patch v4.79：旁白标注走独立端点（写在 panel_narration.json，重跑
      // Stage 3 不会丢）。只有真的改过才发请求，避免每次保存都写一遍盘。
      if (onSaveNarration && narrationDraft !== (info?.manual_narration ?? null)) {
        await onSaveNarration(panelId, narrationDraft);
      }
      if (res) {
        setEditing(false);
        setPickerFor(null);
        setNotice('已保存：出镜人物与本格旁白都会带进 Stage 4');
      }
    } catch (err) {
      setNotice(`保存失败：${(err as Error)?.message ?? '未知错误'}`);
    } finally {
      setSavingEdit(false);
    }
  }, [
    onSavePanel,
    onSaveNarration,
    panelId,
    summaryDraft,
    charactersDraft,
    dialoguesDraft,
    narrationDraft,
    info?.manual_narration,
  ]);

  const addCharacter = useCallback((name: string) => {
    const clean = name.trim();
    if (!clean) {
      setPickerFor(null);
      return;
    }
    setCharactersDraft((prev) => (prev.includes(clean) ? prev : [...prev, clean]));
    setPickerFor(null);
  }, []);

  const removeCharacter = useCallback((name: string) => {
    setCharactersDraft((prev) => prev.filter((item) => item !== name));
  }, []);

  /**
   * 把描述里选中的一段标记成确定角色：**保留原描述、在后面补括号真名**。
   *
   * 用户口径：`金发西装男子` → `金发西装男子（白昌宇）`。之所以不直接把
   * 描述性称呼替换成名字，是因为那样一改就丢掉了「长什么样」这条
   * `s4_memory_sync` 用来认外貌锚点的线索。
   */
  const markCharacterInSummary = useCallback(
    (name: string) => {
      const clean = name.trim();
      if (!clean) {
        setPickerFor(null);
        return;
      }
      const area = summaryRef.current;
      const start = area?.selectionStart ?? summaryDraft.length;
      const end = area?.selectionEnd ?? start;
      const selected = summaryDraft.slice(start, end).trim();
      // Patch v4.79：没选中片段时也补全角括号——用户口径是「选一个角色到描述里，
      // 自动变成（角色名）」，两种入口（标记选中片段 / 光标处插入）产物必须一致。
      const snippet = selected ? `${selected}（${clean}）` : `（${clean}）`;
      setSummaryDraft(
        summaryDraft.slice(0, start) + snippet + summaryDraft.slice(end)
      );
      setCharactersDraft((prev) => (prev.includes(clean) ? prev : [...prev, clean]));
      setSummarySelection('');
      setPickerFor(null);
      requestAnimationFrame(() => {
        if (!area) return;
        area.focus();
        const caret = start + snippet.length;
        area.setSelectionRange(caret, caret);
      });
    },
    [summaryDraft]
  );

  const updateDialogue = useCallback(
    (index: number, patch: Partial<DialogueBubble>) => {
      setDialoguesDraft((prev) =>
        prev.map((item, i) => (i === index ? { ...item, ...patch } : item))
      );
    },
    []
  );

  /**
   * 追踪描述区当前选中的片段。
   *
   * 不能只靠 textarea 的 `onSelect`：受控 textarea 上它并不总触发（实测键盘
   * 框选后事件没到 React），而「选中一段 → 标成角色」正是这里的核心交互。
   * 用 document 级 `selectionchange` 兜底，只在焦点确实落在描述框里时记录。
   */
  useEffect(() => {
    if (!editing) return;
    const onSelectionChange = () => {
      const el = summaryRef.current;
      if (!el || document.activeElement !== el) return;
      setSummarySelection(
        el.value.slice(el.selectionStart, el.selectionEnd).trim()
      );
    };
    document.addEventListener('selectionchange', onSelectionChange);
    return () => document.removeEventListener('selectionchange', onSelectionChange);
  }, [editing]);

  // ---- 键盘 ----
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const tag = target?.tagName;
      // Patch v4.77：编辑态只保留 ⌘/Ctrl+Enter 保存与 Esc 放弃，其余快捷键让路——
      // 否则「刚点完角色 chip、焦点离开输入框」时按空格会把格子误标成已核对。
      if (editing) {
        if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
          event.preventDefault();
          void saveEdit();
          return;
        }
        if (event.key === 'Escape') {
          event.preventDefault();
          cancelEdit();
        }
        return;
      }
      // 焦点在输入框里时全部让给光标。
      if (tag === 'TEXTAREA' || tag === 'INPUT' || target?.isContentEditable) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;

      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === 'ArrowLeft') {
        event.preventDefault();
        if (canPrev) go(index - 1);
        return;
      }
      if (event.key === 'ArrowRight') {
        event.preventDefault();
        if (canNext) go(index + 1);
        return;
      }
      if (event.key === 'ArrowUp') {
        event.preventDefault();
        goScene(-1);
        return;
      }
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        goScene(1);
        return;
      }
      if (event.key === ' ') {
        // 空格 = 标记已核对并前进（逐格核对的主循环动作）。
        event.preventDefault();
        void (async () => {
          await toggleReviewed(true);
          if (canNext) go(index + 1);
        })();
        return;
      }
      if (event.key === 'n' || event.key === 'N') {
        event.preventDefault();
        goNextUnreviewed();
        return;
      }
      if (event.key === '+' || event.key === '=') {
        event.preventDefault();
        setZoom((prev) => clamp(prev * 1.25, 1, 5));
        return;
      }
      if (event.key === '-' || event.key === '_') {
        event.preventDefault();
        setZoom((prev) => {
          const next = clamp(prev / 1.25, 1, 5);
          if (next === 1) setPan({ x: 0, y: 0 });
          return next;
        });
        return;
      }
      if (event.key === '0') {
        event.preventDefault();
        setZoom(1);
        setPan({ x: 0, y: 0 });
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    open,
    onClose,
    canPrev,
    canNext,
    index,
    go,
    goScene,
    goNextUnreviewed,
    toggleReviewed,
    editing,
    saveEdit,
    cancelEdit,
  ]);

  // ---- 滚轮缩放（必须用非 passive 的原生监听，否则 preventDefault 会被忽略）----
  useEffect(() => {
    if (!open) return;
    const node = stageRef.current;
    if (!node) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.15 : 1 / 1.15;
      setZoom((prev) => {
        const next = clamp(prev * factor, 1, 5);
        if (next === 1) setPan({ x: 0, y: 0 });
        return next;
      });
    };
    node.addEventListener('wheel', onWheel, { passive: false });
    return () => node.removeEventListener('wheel', onWheel);
  }, [open]);

  // ---- 相邻格原图预加载：连翻时几乎没有白屏 ----
  useEffect(() => {
    if (!open) return;
    for (const delta of [-2, -1, 1, 2]) {
      const id = panelIds[index + delta];
      const url = id ? panelIndex[id]?.image_url : '';
      if (!url) continue;
      const img = new Image();
      img.src = url;
    }
  }, [open, index, panelIds, panelIndex]);

  const speakers = useMemo(() => {
    const seen = new Map<string, { name: string; profile?: CharacterProfile }>();
    for (const dialogue of info?.dialogues ?? []) {
      const name = (dialogue.speaker_guess || '未知角色').trim();
      if (seen.has(name)) continue;
      seen.set(name, {
        name,
        profile: characterProfiles
          ? matchCharacter(name, characterProfiles)
          : undefined,
      });
    }
    return Array.from(seen.values());
  }, [info?.dialogues, characterProfiles]);

  if (!open || !panelId) return null;

  const fullUrl = info?.image_url ?? '';
  const thumbUrl = fullUrl ? `${fullUrl}${fullUrl.includes('?') ? '&' : '?'}w=800` : '';
  const aspect =
    info?.width && info?.height ? `${info.width} / ${info.height}` : undefined;
  const scenePosition = scene ? scene.panelIds.indexOf(panelId) + 1 : 0;
  // 自动切幕产出的幕标题本身常以「第 2 幕 · 白天城市街道」开头，
  // 再前置一次「第 2 幕」会变成「第 2 幕 · 第 2 幕 · …」。有就只显示标题。
  const sceneTitle = (scene?.title ?? '').trim();
  const sceneLabel = scene
    ? sceneTitle.startsWith('第') && sceneTitle.includes('幕')
      ? sceneTitle
      : `第 ${scene.sceneIndex} 幕${sceneTitle ? ` · ${sceneTitle}` : ''}`
    : '';
  const dialogueCount = info?.dialogues?.length ?? 0;
  const missingOriginalCount = (info?.dialogues ?? []).filter(
    (item) => !(item.original_text ?? '').trim()
  ).length;
  const blank = Boolean(info?.is_transition_blank);
  const nonStoryLabel = info?.non_story_type && info.non_story_type !== 'none'
    ? NON_STORY_LABEL[info.non_story_type]
    : '';
  const timelineLabel = info?.timeline_type && info.timeline_type !== 'present'
    ? TIMELINE_LABEL[info.timeline_type]
    : '';

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-3 bg-slate-900/85 backdrop-blur-sm"
      onClick={onClose}
      role="presentation"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="逐格检视：分镜大图、画面描述、角色与对白原文"
        className="w-full max-w-[1600px] h-[94vh] bg-white rounded-xl shadow-2xl overflow-hidden flex flex-col"
        onClick={(event) => event.stopPropagation()}
      >
        {/* 顶栏：定位 + 核对状态 */}
        <div className="flex items-center justify-between gap-3 px-4 py-2.5 border-b border-slate-200 shrink-0">
          <div className="flex items-center gap-2 min-w-0 flex-wrap">
            <span className="font-mono-tabular text-sm font-semibold text-slate-900">
              {panelId}
            </span>
            {scene && (
              <span className="text-xs text-slate-600">
                {sceneLabel} · 本幕第 {scenePosition}/{scene.panelIds.length} 格
              </span>
            )}
            <span className="text-xs text-slate-400 font-mono-tabular">
              全话第 {index + 1} / {panelIds.length} 格
            </span>
            {timelineLabel && (
              <span className="px-1.5 py-0.5 rounded bg-violet-50 text-violet-700 text-[11px] border border-violet-200">
                {timelineLabel}
              </span>
            )}
            {info?.is_tall_panel && (
              <span className="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 text-[11px] border border-slate-200">
                超长格
              </span>
            )}
            {blank && (
              <span className="px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 text-[11px] border border-amber-200">
                {nonStoryLabel || '过渡空页'} · 下游跳过
              </span>
            )}
            {!blank && nonStoryLabel && (
              <span className="px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 text-[11px] border border-amber-200">
                {nonStoryLabel}
              </span>
            )}
            {info?.is_pure_text_card && (
              <span className="px-1.5 py-0.5 rounded bg-sky-50 text-sky-700 text-[11px] border border-sky-200">
                纯字卡
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {editing ? (
              <>
                <button
                  type="button"
                  onClick={() => void saveEdit()}
                  disabled={savingEdit}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-medium bg-blue-600 text-white border border-blue-600 hover:bg-blue-700 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                  title="保存本格修改（⌘/Ctrl+Enter）"
                >
                  <Save className="w-3.5 h-3.5" />
                  {savingEdit ? '保存中…' : '保存'}
                </button>
                <button
                  type="button"
                  onClick={cancelEdit}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-medium bg-white text-slate-700 border border-slate-300 hover:bg-slate-50 cursor-pointer"
                  title="放弃本格修改（Esc）"
                >
                  放弃
                </button>
              </>
            ) : (
              onSavePanel && (
                <button
                  type="button"
                  onClick={beginEdit}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-medium bg-white text-slate-700 border border-slate-300 hover:bg-slate-50 cursor-pointer"
                  title="编辑这一格的画面描述、出镜人物与对白归属"
                >
                  <Pencil className="w-3.5 h-3.5" />
                  编辑
                </button>
              )
            )}
            <button
              type="button"
              onClick={() => void toggleReviewed()}
              disabled={!onToggleReviewed || saving}
              className={`inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-medium border cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                info?.reviewed
                  ? 'bg-emerald-600 text-white border-emerald-600 hover:bg-emerald-700'
                  : 'bg-white text-slate-700 border-slate-300 hover:bg-slate-50'
              }`}
              title="标记这一格已逐格核对（快捷键：空格）"
            >
              <Check className="w-3.5 h-3.5" />
              {info?.reviewed ? '已核对' : '标记已核对'}
            </button>
            <button
              type="button"
              onClick={() => void copyPanelText()}
              className="p-1.5 text-slate-400 hover:text-slate-700 cursor-pointer"
              title="复制本格文本（描述 + 对白 + 原文）"
              aria-label="复制本格文本"
            >
              <Copy className="w-4 h-4" />
            </button>
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 text-slate-400 hover:text-slate-700 cursor-pointer"
              aria-label="关闭检视器"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        <div className="flex-1 min-h-0 grid grid-cols-1 grid-rows-[auto_minmax(0,1fr)] lg:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)] lg:grid-rows-1">
          {/* 左：大图。完整不裁切 + 可缩放拖拽 */}
          <div
            ref={stageRef}
            className="relative min-h-0 bg-slate-900 overflow-hidden flex items-center justify-center select-none"
            onMouseDown={(event) => {
              if (zoom <= 1) return;
              dragRef.current = { x: event.clientX, y: event.clientY, panX: pan.x, panY: pan.y };
              setDragging(true);
            }}
            onMouseMove={(event) => {
              const start = dragRef.current;
              if (!start) return;
              setPan({
                x: start.panX + (event.clientX - start.x),
                y: start.panY + (event.clientY - start.y),
              });
            }}
            onMouseUp={() => {
              dragRef.current = null;
              setDragging(false);
            }}
            onMouseLeave={() => {
              dragRef.current = null;
              setDragging(false);
            }}
            onDoubleClick={() => {
              setZoom((prev) => (prev === 1 ? 2 : 1));
              setPan({ x: 0, y: 0 });
            }}
          >
            {info ? (
              <div
                className="relative max-h-full max-w-full"
                style={{
                  transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
                  transition: dragging ? 'none' : 'transform 120ms ease-out',
                  cursor: zoom > 1 ? (dragging ? 'grabbing' : 'grab') : 'default',
                }}
              >
                {/* 缩略图占位：原图解码前先给个能看的画面，避免长时间白屏 */}
                {!fullLoaded && thumbUrl && (
                  <img
                    src={thumbUrl}
                    alt=""
                    aria-hidden="true"
                    referrerPolicy="no-referrer"
                    className="max-h-[42vh] lg:max-h-[calc(94vh-9rem)] max-w-full object-contain rounded opacity-60"
                  />
                )}
                <img
                  src={fullUrl}
                  alt={`${panelId} 分镜原图`}
                  referrerPolicy="no-referrer"
                  onLoad={() => setFullLoaded(true)}
                  onError={() => setFullLoaded(true)}
                  className={`max-h-[42vh] lg:max-h-[calc(94vh-9rem)] max-w-full object-contain rounded ${
                    fullLoaded ? '' : 'absolute inset-0 opacity-0'
                  }`}
                  draggable={false}
                />
              </div>
            ) : (
              <div className="flex flex-col items-center gap-2 text-slate-400">
                <ImageOff className="w-8 h-8" />
                <p className="text-xs">该格没有图片或还没有识图结果</p>
              </div>
            )}

            {/* 图片操作条 */}
            <div className="absolute left-3 bottom-3 flex items-center gap-1 rounded-lg bg-slate-900/75 px-1.5 py-1 text-white">
              <button
                type="button"
                onClick={() => setZoom((prev) => clamp(prev / 1.25, 1, 5))}
                className="p-1 rounded hover:bg-white/15 cursor-pointer"
                aria-label="缩小"
                title="缩小（-）"
              >
                <ZoomOut className="w-3.5 h-3.5" />
              </button>
              <span className="font-mono-tabular text-[11px] w-9 text-center">
                {Math.round(zoom * 100)}%
              </span>
              <button
                type="button"
                onClick={() => setZoom((prev) => clamp(prev * 1.25, 1, 5))}
                className="p-1 rounded hover:bg-white/15 cursor-pointer"
                aria-label="放大"
                title="放大（+）"
              >
                <ZoomIn className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                onClick={() => {
                  setZoom(1);
                  setPan({ x: 0, y: 0 });
                }}
                className="p-1 rounded hover:bg-white/15 cursor-pointer"
                aria-label="复位"
                title="适应窗口（0）"
              >
                <Maximize2 className="w-3.5 h-3.5" />
              </button>
            </div>
            {aspect && (
              <span className="absolute right-3 top-3 font-mono-tabular text-[11px] text-slate-300 bg-slate-900/70 rounded px-1.5 py-0.5">
                {info?.width}×{info?.height}
              </span>
            )}
          </div>

          {/* 右：文字信息（独立滚动，图片不跟着滚） */}
          <div className="min-h-0 overflow-y-auto border-t lg:border-t-0 lg:border-l border-slate-200 bg-slate-50">
            <section className="px-4 py-3 bg-white border-b border-slate-200">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-[11px] font-semibold text-slate-500 tracking-wide">
                  画面描述
                </h3>
                {editing && (
                  <span className="text-[11px] text-slate-400">
                    改完记得保存（会影响 Stage 4 旁白）
                  </span>
                )}
              </div>
              {editing ? (
                <div className="relative mt-1.5 space-y-1.5">
                  <textarea
                    ref={summaryRef}
                    value={summaryDraft}
                    onChange={(event) => setSummaryDraft(event.target.value)}
                    onSelect={(event) => {
                      const el = event.currentTarget;
                      setSummarySelection(
                        summaryDraft.slice(el.selectionStart, el.selectionEnd).trim()
                      );
                    }}
                    rows={5}
                    className="w-full rounded border border-slate-300 px-2 py-1.5 text-sm leading-relaxed text-slate-800 focus:outline-none focus:ring-1 focus:ring-blue-500"
                    placeholder="这一格画的是什么、谁在做什么"
                  />
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() =>
                        setPickerFor(pickerFor === 'summary' ? null : 'summary')
                      }
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-medium border border-emerald-300 bg-emerald-50 text-emerald-800 hover:bg-emerald-100 cursor-pointer"
                      title="先在上面选中「金发西装男子」这类称呼，再点这里选确定角色；没选中就在光标处插入（角色名）"
                    >
                      <UserPlus className="w-3 h-3" />
                      {summarySelection
                        ? `标记「${summarySelection.slice(0, 12)}${summarySelection.length > 12 ? '…' : ''}」为角色`
                        : '插入（角色名）'}
                    </button>
                    <span className="text-[11px] text-slate-400">
                      标注写成「描述（角色名）」，原描述不删
                    </span>
                  </div>
                  {pickerFor === 'summary' && (
                    <CharacterPicker
                      profiles={characterProfiles ?? []}
                      title="这一段说的是哪个角色？"
                      onPick={markCharacterInSummary}
                      onClose={() => setPickerFor(null)}
                    />
                  )}
                </div>
              ) : (
                <p className="mt-1 text-sm leading-relaxed text-slate-800 whitespace-pre-wrap">
                  {info?.scene_summary?.trim() || (
                    <span className="text-slate-400">（这一格还没有画面描述）</span>
                  )}
                </p>
              )}
            </section>

            <section className="px-4 py-3 bg-white border-b border-slate-200">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-[11px] font-semibold text-slate-500 tracking-wide">
                  角色
                </h3>
                {editing && (
                  <span className="text-[11px] text-slate-400">
                    出镜人物会写进 Stage 4 Prompt
                  </span>
                )}
              </div>

              {/* 出镜人物：人工标记的确定角色（没有对白的画面格也看得到） */}
              {editing ? (
                <div className="relative mt-1.5 flex flex-wrap items-center gap-1.5">
                  {charactersDraft.length === 0 && (
                    <span className="text-xs text-slate-400">还没有标记出镜人物</span>
                  )}
                  {charactersDraft.map((name) => {
                    const profile = characterProfiles
                      ? matchCharacter(name, characterProfiles)
                      : undefined;
                    return (
                      <span
                        key={name}
                        className="inline-flex items-center gap-1 rounded-full border border-emerald-300 bg-emerald-50 pl-2 pr-1 py-0.5"
                      >
                        <span className="text-xs font-medium text-emerald-800">
                          {name}
                        </span>
                        {profile && (
                          <span className="text-[10px] text-emerald-700">
                            {[genderLabel(profile.gender), profile.visual_traits]
                              .filter(Boolean)
                              .join(' · ')}
                          </span>
                        )}
                        <button
                          type="button"
                          onClick={() => removeCharacter(name)}
                          className="p-0.5 text-emerald-600 hover:text-emerald-900 cursor-pointer"
                          aria-label={`移除出镜人物 ${name}`}
                          title="从本格移除"
                        >
                          <X className="w-3 h-3" />
                        </button>
                      </span>
                    );
                  })}
                  <button
                    type="button"
                    onClick={() =>
                      setPickerFor(pickerFor === 'characters' ? null : 'characters')
                    }
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium border border-slate-300 text-slate-600 hover:bg-slate-50 cursor-pointer"
                    title="标记这一格画面里出现的是哪个确认角色"
                  >
                    <Plus className="w-3 h-3" />
                    标记出镜人物
                  </button>
                  {pickerFor === 'characters' && (
                    <CharacterPicker
                      profiles={characterProfiles ?? []}
                      title="这一格出镜的是谁？"
                      onPick={addCharacter}
                      onClose={() => setPickerFor(null)}
                    />
                  )}
                </div>
              ) : (
                ((info?.characters?.length ?? 0) > 0 || speakers.length === 0) && (
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                    {(info?.characters ?? []).map((name) => {
                      const profile = characterProfiles
                        ? matchCharacter(name, characterProfiles)
                        : undefined;
                      return (
                        <span
                          key={name}
                          className="inline-flex items-baseline gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5"
                        >
                          <span className="text-xs font-medium text-emerald-800">
                            {name}
                          </span>
                          {profile && (
                            <span className="text-[10px] text-emerald-700">
                              {[genderLabel(profile.gender), profile.visual_traits]
                                .filter(Boolean)
                                .join(' · ')}
                            </span>
                          )}
                        </span>
                      );
                    })}
                    {(info?.characters?.length ?? 0) === 0 && speakers.length === 0 && (
                      <span className="text-xs text-slate-400">
                        {blank ? '过渡页 / 非剧情页，没有角色' : '这一格还没有标记人物'}
                      </span>
                    )}
                  </div>
                )
              )}

              {/* 说话人：来自对白（人工改说话人会同步到对白区） */}
              {speakers.length === 0 ? (
                editing ? null : (
                  <p className="mt-1.5 text-xs text-slate-400">
                    {blank
                      ? '过渡页 / 非剧情页，没有说话人'
                      : (info?.characters?.length ?? 0) > 0
                        ? '这一格没有对白（人物已在上面标记）'
                        : '这一格没有识别到说话人'}
                  </p>
                )
              ) : (
                <ul className="mt-1.5 space-y-1.5">
                  {speakers.map((speaker) => (
                    <li key={speaker.name} className="flex items-start gap-2">
                      <span
                        className="mt-1.5 w-1.5 h-1.5 rounded-full bg-slate-400 shrink-0"
                        aria-hidden="true"
                      />
                      <div className="min-w-0">
                        <span className="text-sm font-medium text-slate-800">
                          {speaker.name}
                        </span>
                        {speaker.profile ? (
                          <span className="ml-1.5 text-[11px] text-slate-500">
                            {[genderLabel(speaker.profile.gender), speaker.profile.visual_traits]
                              .filter(Boolean)
                              .join(' · ')}
                          </span>
                        ) : (
                          <span className="ml-1.5 text-[11px] text-amber-600">
                            未收录到角色档案
                          </span>
                        )}
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            <section className="px-4 py-3 bg-white border-b border-slate-200">
              <datalist id="inspector-character-names">
                {(characterProfiles ?? []).map((profile) => (
                  <option key={profile.name} value={profile.name} />
                ))}
                {speakers
                  .filter(
                    (speaker) =>
                      !(characterProfiles ?? []).some(
                        (profile) => profile.name === speaker.name
                      )
                  )
                  .map((speaker) => (
                    <option key={`sp-${speaker.name}`} value={speaker.name} />
                  ))}
              </datalist>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-[11px] font-semibold text-slate-500 tracking-wide">
                  对白（原文 / 译文）
                </h3>
                {missingOriginalCount > 0 && (
                  <span className="text-[11px] text-slate-400">
                    {missingOriginalCount}/{dialogueCount} 句未采集原文
                  </span>
                )}
              </div>
              {editing ? (
                dialoguesDraft.length === 0 ? (
                  <p className="mt-1 text-xs text-slate-400">这一格没有对白</p>
                ) : (
                  <ul className="mt-2 space-y-2">
                    {dialoguesDraft.map((dialogue, i) => (
                      <li
                        key={`edit-${i}`}
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-2 space-y-1.5"
                      >
                        <div className="flex items-center gap-1.5">
                          <input
                            value={dialogue.speaker_guess ?? ''}
                            onChange={(event) =>
                              updateDialogue(i, { speaker_guess: event.target.value })
                            }
                            list="inspector-character-names"
                            placeholder="说话人"
                            className="w-40 rounded border border-slate-300 px-1.5 py-0.5 text-xs text-slate-800 focus:outline-none focus:ring-1 focus:ring-blue-500"
                          />
                          <span className="text-[10px] text-slate-400">
                            第 {i + 1} 句
                          </span>
                          <span className="ml-auto text-[10px] text-slate-400">
                            改说话人会改变 Stage 4/5 的角色归属
                          </span>
                        </div>
                        <textarea
                          value={dialogue.text ?? ''}
                          onChange={(event) =>
                            updateDialogue(i, { text: event.target.value })
                          }
                          rows={2}
                          placeholder="译文（字幕与配音都读这一行）"
                          className="w-full rounded border border-slate-300 px-1.5 py-1 text-sm text-slate-900 focus:outline-none focus:ring-1 focus:ring-blue-500"
                        />
                        <input
                          value={dialogue.original_text ?? ''}
                          onChange={(event) =>
                            updateDialogue(i, { original_text: event.target.value })
                          }
                          placeholder="原文（外语原句，留空表示未采集）"
                          lang="und"
                          className="w-full rounded border border-indigo-200 bg-indigo-50/40 px-1.5 py-1 text-xs text-indigo-900 focus:outline-none focus:ring-1 focus:ring-indigo-400"
                        />
                      </li>
                    ))}
                  </ul>
                )
              ) : (info?.dialogues?.length ?? 0) === 0 ? (
                <p className="mt-1 text-xs text-slate-400">这一格没有对白</p>
              ) : (
                <ul className="mt-2 space-y-2">
                  {(info?.dialogues ?? []).map((dialogue, i) => {
                    const quote = dialogue.text;
                    const locked = isQuoteLocked ? isQuoteLocked(panelId, quote) : false;
                    const original = (dialogue.original_text ?? '').trim();
                    return (
                      <li
                        key={`${i}-${quote.slice(0, 8)}`}
                        className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11px] font-medium text-slate-500">
                            {dialogue.speaker_guess || '未知角色'}
                          </span>
                          {onToggleQuote && (
                            <button
                              type="button"
                              onClick={() => onToggleQuote(panelId, quote)}
                              className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] border cursor-pointer ${
                                locked
                                  ? 'bg-blue-600 text-white border-blue-600'
                                  : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50'
                              }`}
                              title="钉入本幕必保原话（Stage 4 必须讲到这句）"
                            >
                              {locked ? <Check className="w-3 h-3" /> : <Pin className="w-3 h-3" />}
                              {locked ? '已钉入' : '钉入本幕'}
                            </button>
                          )}
                        </div>
                        <p className="mt-0.5 text-sm text-slate-900 leading-snug whitespace-pre-wrap">
                          {dialogue.text}
                        </p>
                        {original ? (
                          <p
                            className="mt-1 text-xs text-indigo-700 leading-snug whitespace-pre-wrap border-l-2 border-indigo-200 pl-2"
                            lang="und"
                          >
                            {original}
                          </p>
                        ) : (
                          <p className="mt-1 text-[11px] text-slate-400">
                            原文未采集（重跑 Stage 3 后才有）
                          </p>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>

            {/* Patch v4.79：本格旁白（人工要求「这一格必须有旁白」） */}
            <section className="px-4 py-3 bg-white border-b border-slate-200">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-[11px] font-semibold text-slate-500 tracking-wide">
                  本格旁白
                </h3>
                <span className="text-[11px] text-slate-400">
                  {info?.is_pure_text_card || blank
                    ? 'AI 判定这格不讲，写一句就会强制它出镜'
                    : '留空交给 AI，写了就按你的原话配音'}
                </span>
              </div>
              {editing ? (
                <div className="mt-1.5 space-y-1.5">
                  <textarea
                    value={narrationDraft ?? ''}
                    onChange={(event) => setNarrationDraft(event.target.value)}
                    rows={2}
                    placeholder="写一句这一格的旁白；留空表示「这一格要讲，但话由 AI 补」"
                    className="w-full rounded border border-slate-300 px-2 py-1.5 text-sm leading-relaxed text-slate-800 focus:outline-none focus:ring-1 focus:ring-blue-500"
                  />
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] text-slate-400">
                      {narrationDraft === null
                        ? '未标注（S4 按 AI 判断）'
                        : narrationDraft.trim()
                          ? '将原样用作这一格的旁白，并强制这一格出镜'
                          : '已标记：这一格要讲，话由 AI 补'}
                    </span>
                    {narrationDraft !== null && (
                      <button
                        type="button"
                        onClick={() => setNarrationDraft(null)}
                        className="ml-auto px-2 py-0.5 rounded text-[11px] border border-slate-300 text-slate-600 hover:bg-slate-50 cursor-pointer"
                        title="撤销标注，这一格回到「按 AI 判断」"
                      >
                        撤销标注
                      </button>
                    )}
                  </div>
                </div>
              ) : (info?.manual_narration ?? null) === null ? (
                <p className="mt-1 text-xs text-slate-400">
                  {info?.is_pure_text_card || blank
                    ? 'AI 判定为纯字卡 / 非剧情页：默认不配旁白，也不进画面池'
                    : '没标注：这一格讲不讲由 AI 决定'}
                </p>
              ) : (info?.manual_narration ?? '').trim() ? (
                <p className="mt-1 text-sm leading-relaxed text-slate-800 whitespace-pre-wrap">
                  {info?.manual_narration}
                </p>
              ) : (
                <p className="mt-1 text-xs text-emerald-700">
                  已标记：这一格要讲，话由 AI 补
                </p>
              )}
            </section>

            {(info?.sfx_list?.length ?? 0) > 0 && (
              <section className="px-4 py-3 bg-white border-b border-slate-200">
                <h3 className="text-[11px] font-semibold text-slate-500 tracking-wide">
                  音效
                </h3>
                <div className="mt-1.5 flex flex-wrap gap-1">
                  {(info?.sfx_list ?? []).map((sfx, i) => (
                    <span
                      // 音效常常重复（一格四个「嗒」），用值做 key 会撞车。
                      key={`${sfx}-${i}`}
                      className="px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 text-[11px] border border-slate-200"
                    >
                      {sfx}
                    </span>
                  ))}
                </div>
              </section>
            )}

            {(info?.vision_warnings?.length ?? 0) > 0 && (
              <section className="px-4 py-3 bg-amber-50 border-b border-amber-200">
                <h3 className="text-[11px] font-semibold text-amber-800 tracking-wide flex items-center gap-1">
                  <AlertTriangle className="w-3.5 h-3.5" />
                  识图存疑
                </h3>
                <ul className="mt-1 space-y-0.5">
                  {(info?.vision_warnings ?? []).map((warning) => (
                    <li key={warning} className="text-xs text-amber-900 leading-relaxed">
                      {warning}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {notice && (
              <p className="px-4 py-2 text-[11px] text-slate-600 bg-white">{notice}</p>
            )}
          </div>
        </div>

        {/* 底部：胶片条（本幕全部格子）+ 翻页 */}
        <div className="shrink-0 border-t border-slate-200 bg-white">
          <div className="flex items-center gap-2 px-3 py-2">
            <button
              type="button"
              onClick={() => go(index - 1)}
              disabled={!canPrev}
              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-300 text-xs font-medium text-slate-700 hover:bg-slate-50 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              title="上一格（←）"
            >
              <ChevronLeft className="w-4 h-4" />
              上一格
            </button>
            <div className="flex-1 min-w-0 flex items-center gap-1 overflow-x-auto">
              {(scene?.panelIds ?? []).map((id, i) => {
                const thumb = panelIndex[id]?.image_url ?? '';
                const active = id === panelId;
                const done = Boolean(panelIndex[id]?.reviewed);
                return (
                  <button
                    key={`${id}-${i}`}
                    type="button"
                    onClick={() => go(panelIds.indexOf(id))}
                    title={`${id}${done ? '（已核对）' : ''}`}
                    className={`relative shrink-0 rounded border-2 overflow-hidden cursor-pointer ${
                      active ? 'border-blue-600' : 'border-transparent hover:border-slate-300'
                    }`}
                  >
                    <img
                      src={thumb ? `${thumb}${thumb.includes('?') ? '&' : '?'}w=140` : ''}
                      alt={id}
                      referrerPolicy="no-referrer"
                      loading="lazy"
                      className="h-14 w-auto max-w-[84px] object-cover bg-slate-100"
                    />
                    <span className="absolute left-0 top-0 px-1 bg-slate-900/70 text-white text-[9px] font-mono-tabular">
                      {i + 1}
                    </span>
                    {done && (
                      <span className="absolute right-0 bottom-0 bg-emerald-600 text-white p-[1px]">
                        <Check className="w-2.5 h-2.5" />
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
            <button
              type="button"
              onClick={() => go(index + 1)}
              disabled={!canNext}
              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-300 text-xs font-medium text-slate-700 hover:bg-slate-50 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              title="下一格（→）"
            >
              下一格
              <ChevronRight className="w-4 h-4" />
            </button>
            {onToggleReviewed && (
              <button
                type="button"
                onClick={() => void toggleReviewed(true)}
                disabled={saving}
                className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-slate-900 text-white text-xs font-medium hover:bg-slate-800 cursor-pointer disabled:opacity-50"
                title="标记已核对并翻到下一格（空格）"
              >
                <Lock className="w-3.5 h-3.5" />
                核对并下一格
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};

export default PanelInspectorModal;
