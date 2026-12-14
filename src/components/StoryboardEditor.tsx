import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  CheckCircle2,
  Check,
  ChevronDown,
  ChevronRight,
  Expand,
  Film,
  FileText,
  Loader2,
  Lock,
  Merge,
  Music,
  Pencil,
  Plus,
  RotateCcw,
  Save,
  Scissors,
  UserCheck,
  X,
} from 'lucide-react';
import type {
  CharacterProfile,
  DialogueBubble,
  EpisodeItem,
  EpisodeStoryboard,
  PanelVisionUpdatePayload,
  PanelVisionUpdateResponse,
  ReplaceVisionSpeakerResponse,
  StoryboardGenerateResponse,
  StoryboardPanelInfo,
  StoryboardScene,
} from '../types/studio';
import {
  clearPanelNarration,
  setPanelNarration,
  setPanelReviewed,
} from '../api/studioApi';
import {
  PanelInspectorModal,
  type InspectorSceneInfo,
} from './PanelInspectorModal';

/**
 * Patch v4.25：缩略图 URL 助手。
 *
 * 后端提供 `GET /api/episodes/{id}/panels/{filename}?w=<像素>` 缩略图接口（返回 JPEG），
 * 原图 URL 没有 `?` 用 `?w=`，有 `?` 用 `&w=`；已有 w 参数时直接替换。
 */
function panelThumbUrl(url: string, width: number): string {
  if (!url) return url;
  if (/[?&]w=\d+/.test(url)) return url.replace(/([?&])w=\d+/, `$1w=${width}`);
  return `${url}${url.includes('?') ? '&' : '?'}w=${width}`;
}

/** Patch v4.58：说话人后缀（独白 / 回忆）——批量纠偏时按主名汇总候选。 */
const SPEAKER_SUFFIX_RE = /\s*[（(](内心独白|回忆)[）)]\s*$/;

/**
 * Patch v4.76：卡片网格的逐格筛选项。
 *
 * 一话常有 150~300 格，逐格核对时真正需要细看的往往只有一部分：
 * 没核过的、识图存疑的、有对白的。这里只影响**卡片显示**，
 * 不影响弹窗的翻页顺序（弹窗永远按整话自然序走，与用户要求一致）。
 */
export type PanelFilter = 'all' | 'unreviewed' | 'warned' | 'dialogue';

/** 某一格是否命中当前筛选。 */
function matchesPanelFilter(
  filter: PanelFilter,
  info?: StoryboardPanelInfo
): boolean {
  if (filter === 'all') return true;
  if (filter === 'unreviewed') return !info?.reviewed;
  if (filter === 'warned') return (info?.vision_warnings?.length ?? 0) > 0;
  return (info?.dialogues?.length ?? 0) > 0;
}

/**
 * Patch v4.76：按原图真实长宽比算缩略图显示高度。
 *
 * 旧实现固定 `h-56 + object-cover`，条漫的超长格子会被上下裁掉一大截——
 * 恰恰是核对画面时最不能丢的部分。这里按宽度等比算高度并夹在
 * 96~360px 之间：长格看得见全貌，短格也不会塌成一条线。
 */
function thumbHeight(width?: number | null, height?: number | null): number {
  if (!width || !height || width <= 0 || height <= 0) return 224;
  return Math.round(Math.min(360, Math.max(96, (176 * height) / width)));
}

/** 去掉「(内心独白)」这类后缀，取说话人主名。 */
function baseSpeakerName(speaker: string): string {
  return speaker.replace(SPEAKER_SUFFIX_RE, '').trim();
}

/**
 * Patch v4.58：汇总本幕所有对白里出现过的说话人主名（去后缀、去重）。
 *
 * 用于「批量纠偏角色」的下拉候选——用户在截图里看到连续 3 格都把短发男
 * 认成了同一个人名，选一次就能一次改掉整幕。
 */
function collectSceneSpeakerNames(
  scene: StoryboardScene,
  panelIndex: Record<string, StoryboardPanelInfo>
): string[] {
  const names: string[] = [];
  scene.panel_ids.forEach((panelId) => {
    (panelIndex[panelId]?.dialogues ?? []).forEach((d) => {
      const base = baseSpeakerName(d.speaker_guess ?? '');
      if (base && !names.includes(base)) names.push(base);
    });
  });
  return names;
}

interface StoryboardEditorProps {
  episode: EpisodeItem;
  /** 后台任务已提交（S4 重生成或 S4→S7 一键制片）。 */
  onJobSubmitted: (job: StoryboardGenerateResponse['job']) => void;
  /** 切换到「解说与多音字审核」Tab 查看任务进度。 */
  onSwitchToScriptTab: () => void;
  /** 首屏镜头组数加载完成后回传，用于父组件 Tab 标题显示计数。 */
  onScenesLoaded?: (count: number) => void;
  /**
   * Patch v4.58：作品已登记角色名列表，用于「改认人 / 批量纠偏」的候选下拉。
   */
  knownCharacters?: string[];
  /**
   * Patch v4.58：单格识图修正（画面摘要 / 对白说话人）。
   */
  onUpdatePanelVision?: (
    episodeId: string,
    panelId: string,
    payload: PanelVisionUpdatePayload
  ) => Promise<PanelVisionUpdateResponse | null>;
  /**
   * Patch v4.58：本幕 / 整话一键替换错认名字。
   */
  onReplaceVisionSpeaker?: (
    episodeId: string,
    fromName: string,
    toName: string,
    panelIds?: string[],
    replaceInSummary?: boolean
  ) => Promise<ReplaceVisionSpeakerResponse | null>;
  /**
   * Patch v4.58：纠偏落盘后把受影响面板快照同步回父级 EpisodeItem.panels。
   */
  onVisionPanelsPatched?: (updatedPanels: PanelVisionUpdateResponse[]) => void;
  /**
   * Patch v4.76：作品角色档案（含外貌锚点）。
   *
   * 逐格检视器用它把 `speaker_guess` 展开成「这个人是谁」（性别 + 外貌），
   * 便于判断画面里的人与说话人是否对得上——认错人是识图最大的一类错误。
   */
  characterProfiles?: CharacterProfile[];
}

type BusyKind = '' | 'loading' | 'saving' | 'reset' | 'phase1' | 'full';

/** 拆分 / 合并 / 移动后重排 scene_index 与 scene_id，保持其他编辑字段不丢。 */
function renumber(scenes: StoryboardScene[]): StoryboardScene[] {
  // 与后端 s3b_scenes 约定对齐：scene_index 为 1-based，scene_id 前缀 sc_。
  return scenes.map((scene, index) => ({
    ...scene,
    scene_index: index + 1,
    scene_id: `sc_${String(index + 1).padStart(3, '0')}`,
  }));
}

/** 在 sceneIdx 幕的第 panelLocalIdx 格之前拆出新幕（该格成为新幕首格）。 */
function splitSceneAt(
  scenes: StoryboardScene[],
  sceneIdx: number,
  panelLocalIdx: number
): StoryboardScene[] {
  const target = scenes[sceneIdx];
  if (!target || panelLocalIdx <= 0 || panelLocalIdx >= target.panel_ids.length) {
    return scenes;
  }
  const leftIds = target.panel_ids.slice(0, panelLocalIdx);
  const rightIds = target.panel_ids.slice(panelLocalIdx);
  const next = [...scenes];
  // Patch v4.29：拆幕后左半幕的分镜组合已经变了，旧「画面复核」摘要必然过期，
  // 必须清空，否则 Stage 4 会拿着过期摘要去讲已经拆走的画面。
  next[sceneIdx] = { ...target, panel_ids: leftIds, visual_recap: '' };
  next.splice(sceneIdx + 1, 0, {
    scene_id: '',
    scene_index: 0, // 占位，renumber 会按 1-based 重排
    title: '',
    location: target.location,
    panel_ids: rightIds,
    enabled: true,
    must_cover: true,
    user_note: '',
    locked_quotes: [],
    visual_recap: '',
    // 新幕不带配乐配置，等待 AI 建议或人工选择（后端按自动模式解析）。
    bgm_mood: '',
    bgm_suggestion: '',
    bgm: null,
    bgm_gain_db: null,
  });
  return renumber(next);
}

/** 把 sceneIdx 幕整体并入上一幕。 */
function mergeIntoPrevious(scenes: StoryboardScene[], sceneIdx: number): StoryboardScene[] {
  if (sceneIdx <= 0) return scenes;
  const prev = scenes[sceneIdx - 1];
  const target = scenes[sceneIdx];
  const merged: StoryboardScene = {
    ...prev,
    panel_ids: [...prev.panel_ids, ...target.panel_ids],
    // 合并后必保台词取并集，避免人工锁定被静默丢弃。
    locked_quotes: Array.from(new Set([...prev.locked_quotes, ...target.locked_quotes])),
    user_note: [prev.user_note, target.user_note].filter(Boolean).join('\n'),
    // Patch v4.29：合并后分镜组合变了，画面复核摘要过期，必须清空。
    visual_recap: '',
  };
  const next = [...scenes];
  next[sceneIdx - 1] = merged;
  next.splice(sceneIdx, 1);
  return renumber(next);
}

/** 把某幕的第 localIdx 格移到上一幕（作为上一幕末格）或下一幕（作为下一幕首格）。 */
function movePanel(
  scenes: StoryboardScene[],
  sceneIdx: number,
  localIdx: number,
  dir: 'prev' | 'next'
): StoryboardScene[] {
  const target = scenes[sceneIdx];
  const neighbourIdx = dir === 'prev' ? sceneIdx - 1 : sceneIdx + 1;
  if (!target || !scenes[neighbourIdx]) return scenes;
  if (localIdx < 0 || localIdx >= target.panel_ids.length) return scenes;
  const panelId = target.panel_ids[localIdx];
  const next = scenes.map((scene) => ({ ...scene, panel_ids: [...scene.panel_ids] }));
  // 只搬走被点的那一格：同一分镜在本幕出现多次时（分句复用同一画面是合法的），
  // 其余副本必须留在原位，所以这里按索引 splice，不能按 id filter。
  next[sceneIdx].panel_ids.splice(localIdx, 1);
  if (dir === 'prev') {
    next[neighbourIdx].panel_ids.push(panelId);
  } else {
    next[neighbourIdx].panel_ids.unshift(panelId);
  }
  // Patch v4.29：源幕（被移出）与目标幕（被移入）的分镜组合都变了，
  // 两边的画面复核摘要都过期，必须清空。
  next[sceneIdx].visual_recap = '';
  next[neighbourIdx].visual_recap = '';
  // 源幕被搬空时删除空幕，避免出现零分镜镜头组。
  const compact = next.filter((scene) => scene.panel_ids.length > 0);
  return renumber(compact);
}

/** 分镜自然序键（与后端 core/panel_ids.py 的 panel_sort_key 对齐）。 */
function panelOrderKey(panelId: string): [string, number, string] {
  const match = /(\d+)$/.exec(panelId ?? '');
  if (match) {
    return [panelId.slice(0, match.index), Number(match[1]), panelId];
  }
  return [panelId, -1, panelId];
}

/** 比较两个自然序键（后端用 tuple 比较，这里逐项比较保持一致）。 */
function comparePanelOrder(a: [string, number, string], b: [string, number, string]): number {
  if (a[0] !== b[0]) return a[0] < b[0] ? -1 : 1;
  if (a[1] !== b[1]) return a[1] - b[1];
  if (a[2] !== b[2]) return a[2] < b[2] ? -1 : 1;
  return 0;
}

/** 分镜清单按自然序排列（p_2 排在 p_10 前面），选择面板用它排序。 */
function sortPanelIds(panelIds: string[]): string[] {
  return [...panelIds].sort((a, b) => comparePanelOrder(panelOrderKey(a), panelOrderKey(b)));
}

/**
 * 幕内相邻两格能否换序。
 *
 * 后端 `_validate_storyboard_scenes` 要求幕内分镜的 `panel_sort_key` 单调不减，
 * 而幕内本来就得按剧情时间序排列，所以只有「同一张分镜的两个副本」互换才不会
 * 破坏该约束（两者 sort key 相同）；不同分镜互换必然逆序，保存时会被后端 400
 * 拒绝（`第 X 幕的分镜顺序必须单调不减`）。据此隐藏会触发后端报错的换序按钮。
 */
function canSwapWithinScene(
  panelIds: string[],
  localIdx: number,
  dir: 'up' | 'down'
): boolean {
  const neighbourIdx = dir === 'up' ? localIdx - 1 : localIdx + 1;
  if (neighbourIdx < 0 || neighbourIdx >= panelIds.length) return false;
  return panelIds[localIdx] === panelIds[neighbourIdx];
}

/**
 * 在幕内把第 localIdx 格上移 / 下移。
 * 按索引换序而不是按 id 查找：同一分镜在本幕可能重复出现多次，
 * 按 id 换序会连带影响所有副本，与「只动被点的那一格」的语义冲突。
 */
function movePanelWithinScene(
  scenes: StoryboardScene[],
  sceneIdx: number,
  localIdx: number,
  dir: 'up' | 'down'
): StoryboardScene[] {
  const target = scenes[sceneIdx];
  if (!target) return scenes;
  const neighbourIdx = dir === 'up' ? localIdx - 1 : localIdx + 1;
  if (neighbourIdx < 0 || neighbourIdx >= target.panel_ids.length) return scenes;
  // 守卫：只有同一张分镜的副本之间才允许换序，否则会破坏幕内单调不减校验。
  if (!canSwapWithinScene(target.panel_ids, localIdx, dir)) return scenes;
  const next = scenes.map((scene, index) =>
    index === sceneIdx ? { ...scene, panel_ids: [...scene.panel_ids] } : scene
  );
  const ids = next[sceneIdx].panel_ids;
  const current = ids[localIdx];
  ids[localIdx] = ids[neighbourIdx];
  ids[neighbourIdx] = current;
  // Patch v4.29：幕内换序同样改变了 panel_ids 序列（后端比较的是列表），
  // 画面复核摘要按同一规则失效，前后端口径一致。
  next[sceneIdx].visual_recap = '';
  // 幕内换序不改变幕的数量与先后，scene_index / scene_id 保持不变。
  return next;
}

/**
 * 往幕里加一格分镜：允许与本幕已有分镜重复（同一张漫画被多句解说复用）。
 * 插入位置取自然序有序的位置，这样常态下不会破坏幕内「顺序单调不减」的约定。
 */
function addPanelToScene(
  scenes: StoryboardScene[],
  sceneIdx: number,
  panelId: string
): StoryboardScene[] {
  const target = scenes[sceneIdx];
  if (!target || !panelId) return scenes;
  const key = panelOrderKey(panelId);
  const ids = [...target.panel_ids];
  let insertAt = ids.length;
  for (let index = 0; index < ids.length; index += 1) {
    if (comparePanelOrder(panelOrderKey(ids[index]), key) > 0) {
      insertAt = index;
      break;
    }
  }
  ids.splice(insertAt, 0, panelId);
  return scenes.map((scene, index) =>
    // Patch v4.29：加格后分镜组合变了，画面复核摘要过期，必须清空。
    index === sceneIdx ? { ...scene, panel_ids: ids, visual_recap: '' } : scene
  );
}

/** 从幕里移除第 localIdx 格：同一分镜出现多次时只移除被点的那一个。 */
function removePanelFromScene(
  scenes: StoryboardScene[],
  sceneIdx: number,
  localIdx: number
): StoryboardScene[] {
  const target = scenes[sceneIdx];
  // 硬约束：每幕至少保留 1 个分镜，禁止把某一幕清空。
  if (!target || target.panel_ids.length <= 1) return scenes;
  if (localIdx < 0 || localIdx >= target.panel_ids.length) return scenes;
  const ids = target.panel_ids.filter((_, index) => index !== localIdx);
  return scenes.map((scene, index) =>
    // Patch v4.29：删格后分镜组合变了，画面复核摘要过期，必须清空。
    index === sceneIdx ? { ...scene, panel_ids: ids, visual_recap: '' } : scene
  );
}

/**
 * 镜像后端 _validate_storyboard_scenes 的三条顺序校验，给出逐幕的行内提示。
 * 只提示不阻断：后端才是最终裁决方，规则若被放宽这里也不会把人卡住。
 */
function findSceneOrderIssues(scenes: StoryboardScene[]): Map<string, string[]> {
  const issues = new Map<string, string[]>();
  const push = (sceneId: string, text: string) => {
    const list = issues.get(sceneId) ?? [];
    if (!list.includes(text)) list.push(text);
    issues.set(sceneId, list);
  };
  // 同一分镜出现在多个幕：后端不允许跨幕重复引用。
  const owners = new Map<string, number[]>();
  scenes.forEach((scene, sceneIdx) => {
    scene.panel_ids.forEach((panelId) => {
      const list = owners.get(panelId) ?? [];
      if (!list.includes(sceneIdx)) list.push(sceneIdx);
      owners.set(panelId, list);
    });
  });
  owners.forEach((sceneIdxs, panelId) => {
    if (sceneIdxs.length < 2) return;
    const names = sceneIdxs.map((index) => `第 ${index + 1} 幕`).join('、');
    sceneIdxs.forEach((index) => {
      push(scenes[index].scene_id, `分镜 ${panelId} 同时出现在${names}，后端不允许跨幕重复引用`);
    });
  });
  let previousLastKey: [string, number, string] | null = null;
  scenes.forEach((scene) => {
    const keys = scene.panel_ids.map(panelOrderKey);
    keys.forEach((key, index) => {
      if (index > 0 && comparePanelOrder(keys[index - 1], key) > 0) {
        push(scene.scene_id, '幕内分镜顺序必须单调不减（与后端校验一致），保存时可能被拒绝');
      }
    });
    if (previousLastKey !== null && keys.length > 0 && comparePanelOrder(keys[0], previousLastKey) <= 0) {
      push(scene.scene_id, '与上一幕的分镜顺序交叉，后端要求各幕按剧情时间先后排列');
    }
    if (keys.length > 0) previousLastKey = keys[keys.length - 1];
  });
  return issues;
}

/**
 * Patch v4.25：单幕卡片抽成 memo 子组件。
 *
 * 一话 200~300 个分镜时，幕卡片里塞满了缩略图；只要任意一格变了就整片重画太浪费。
 * 这里把卡片隔离成独立组件 + content-visibility，浏览器会跳过屏外卡片的渲染。
 */
interface SceneCardProps {
  scene: StoryboardScene;
  sceneIdx: number;
  sceneCount: number;
  panelIndex: Record<string, StoryboardPanelInfo>;
  recapOpen: boolean;
  issues: string[];
  pickerOpen: boolean;
  allPanelIds: string[];
  panelOwners: Map<string, number[]>;
  quoteDraft: string;
  patchScene: (sceneId: string, patch: Partial<StoryboardScene>) => void;
  togglePicker: (sceneId: string) => void;
  setPickerSceneId: (sceneId: string | null) => void;
  setScenes: React.Dispatch<React.SetStateAction<StoryboardScene[]>>;
  handleRemovePanel: (sceneId: string, localIdx: number) => void;
  handleRemovePanelAll: (sceneId: string, panelId: string) => void;
  handleAddPanel: (sceneId: string, panelId: string) => void;
  handleMoveWithinScene: (sceneId: string, localIdx: number, dir: 'up' | 'down') => void;
  toggleQuote: (sceneId: string, quote: string) => void;
  addManualQuote: (sceneId: string) => void;
  setQuoteDraft: React.Dispatch<React.SetStateAction<Record<string, string>>>;
  toggleRecap: (sceneIndex: number) => void;
  // ---- Patch v4.58：识图纠偏 ----
  knownCharacters: string[];
  onUpdatePanelVision?: (
    panelId: string,
    payload: PanelVisionUpdatePayload
  ) => Promise<PanelVisionUpdateResponse | null>;
  onReplaceVisionSpeaker?: (
    fromName: string,
    toName: string,
    panelIds: string[],
    replaceInSummary: boolean
  ) => Promise<ReplaceVisionSpeakerResponse | null>;
  onVisionPanelsPatched?: (updatedPanels: PanelVisionUpdateResponse[]) => void;
  // ---- Patch v4.76：逐格检视 ----
  /** 打开逐格检视器（传入被点的分镜 ID）。 */
  onOpenInspector: (panelId: string) => void;
  /** 卡片网格的逐格筛选。 */
  panelFilter: PanelFilter;
}

const SceneCard = React.memo(function SceneCard({
  scene,
  sceneIdx,
  sceneCount,
  panelIndex,
  recapOpen,
  issues,
  pickerOpen,
  allPanelIds,
  panelOwners,
  quoteDraft,
  patchScene,
  togglePicker,
  setPickerSceneId,
  setScenes,
  handleRemovePanel,
  handleRemovePanelAll,
  handleAddPanel,
  handleMoveWithinScene,
  toggleQuote,
  addManualQuote,
  setQuoteDraft,
  toggleRecap,
  knownCharacters,
  onUpdatePanelVision,
  onReplaceVisionSpeaker,
  onVisionPanelsPatched,
  onOpenInspector,
  panelFilter,
}: SceneCardProps) {
  // Patch v4.58：单格内联纠偏 + 本幕批量纠偏。
  // 一次只展开一格，避免 200~300 格的话次把页面撑爆。
  const [editingPanelId, setEditingPanelId] = useState<string | null>(null);
  const [draftSummary, setDraftSummary] = useState('');
  const [draftDialogues, setDraftDialogues] = useState<DialogueBubble[]>([]);
  const [savingPanel, setSavingPanel] = useState(false);
  const [bulkOpen, setBulkOpen] = useState(false);
  const [bulkFrom, setBulkFrom] = useState('');
  const [bulkTo, setBulkTo] = useState('');
  const [bulkReplaceSummary, setBulkReplaceSummary] = useState(true);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkNotice, setBulkNotice] = useState('');

  /** 本幕所有对白中出现过的说话人主名（批量纠偏的原错认名候选）。 */
  const sceneSpeakerNames = useMemo(
    () => collectSceneSpeakerNames(scene, panelIndex),
    [scene, panelIndex]
  );

  /** Patch v4.76：本幕已核对的格数（按幕内格子计，含同一格的重复引用）。 */
  const reviewedCount = useMemo(
    () => scene.panel_ids.filter((id) => panelIndex[id]?.reviewed).length,
    [scene.panel_ids, panelIndex]
  );

  /**
   * Patch v4.76：当前筛选下本幕可见的格子。
   *
   * 先带真实 `localIdx` 展开再过滤——这样「移除 / 上移 / 拆新幕」拿到的仍是
   * 幕内真实下标，不会有"筛掉两格之后点移除删错了格"的问题。
   */
  const visiblePanels = useMemo(
    () =>
      scene.panel_ids
        .map((panelId, localIdx) => ({ panelId, localIdx }))
        .filter(({ panelId }) =>
          matchesPanelFilter(panelFilter, panelIndex[panelId])
        ),
    [scene.panel_ids, panelIndex, panelFilter]
  );

  const startEdit = (panelId: string) => {
    const info = panelIndex[panelId];
    if (!info) return;
    setEditingPanelId((prev) => (prev === panelId ? null : panelId));
    setDraftSummary(info.scene_summary ?? '');
    setDraftDialogues((info.dialogues ?? []).map((d) => ({ ...d })));
  };

  const savePanelEdit = async (panelId: string) => {
    if (!onUpdatePanelVision) return;
    setSavingPanel(true);
    try {
      const res = await onUpdatePanelVision(panelId, {
        scene_summary: draftSummary,
        dialogues: draftDialogues,
        clear_warnings: true,
      });
      if (res) {
        onVisionPanelsPatched?.([res]);
        setEditingPanelId(null);
      }
    } finally {
      setSavingPanel(false);
    }
  };

  const applyBulkReplace = async () => {
    if (!onReplaceVisionSpeaker) return;
    const from = bulkFrom.trim();
    const to = bulkTo.trim();
    if (!from || !to || from === to) {
      setBulkNotice('请填写「原错认名」与「替换为」，且两者不能相同');
      return;
    }
    setBulkBusy(true);
    setBulkNotice('');
    try {
      const res = await onReplaceVisionSpeaker(from, to, scene.panel_ids, bulkReplaceSummary);
      if (res) {
        onVisionPanelsPatched?.(res.updated_panels);
        setBulkNotice(
          `已替换 ${res.replaced_dialogues} 条对白、${res.replaced_summaries} 处画面描述`
        );
      }
    } finally {
      setBulkBusy(false);
    }
  };

  return (
    <section
      className={`bg-white border rounded-xl overflow-hidden [content-visibility:auto] [contain-intrinsic-size:auto_600px] ${
        scene.enabled ? 'border-slate-200' : 'border-slate-200 opacity-60'
      }`}
    >
      {/* 幕头部 */}
      <div className="px-4 py-3 border-b border-slate-100 flex flex-wrap items-center gap-3">
        <span className="inline-flex items-center justify-center min-w-[3.5rem] px-2 py-1 rounded-md bg-slate-900 text-white text-xs font-semibold">
          第 {scene.scene_index} 幕
        </span>
        {/* Patch v4.76：本幕核对进度——逐格核对时最需要的"我还剩几格"。 */}
        <button
          type="button"
          onClick={() => {
            // 点进度条直接进入本幕第一格未核对的分镜，省去手动找位置。
            const target =
              scene.panel_ids.find((id) => !panelIndex[id]?.reviewed) ??
              scene.panel_ids[0];
            if (target) onOpenInspector(target);
          }}
          className={`inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-medium border cursor-pointer ${
            reviewedCount === scene.panel_ids.length
              ? 'bg-emerald-50 text-emerald-700 border-emerald-200 hover:bg-emerald-100'
              : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
          }`}
          title="点击进入本幕第一格未核对的分镜"
        >
          <Check className="w-3 h-3" />
          已核 {reviewedCount}/{scene.panel_ids.length}
        </button>
        <input
          value={scene.title}
          onChange={(e) => patchScene(scene.scene_id, { title: e.target.value })}
          placeholder="幕标题（如：病房决裂）"
          className="flex-1 min-w-[10rem] px-2.5 py-1.5 text-sm font-medium border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500/30 focus:border-blue-500"
        />
        <input
          value={scene.location}
          onChange={(e) => patchScene(scene.scene_id, { location: e.target.value })}
          placeholder="地点"
          className="w-32 px-2.5 py-1.5 text-xs border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500/30 focus:border-blue-500"
        />
        <label className="inline-flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer">
          <input
            type="checkbox"
            checked={scene.enabled}
            onChange={(e) => patchScene(scene.scene_id, { enabled: e.target.checked })}
            className="rounded border-slate-300"
          />
          参与讲述
        </label>
        <label className="inline-flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer">
          <input
            type="checkbox"
            checked={scene.must_cover}
            onChange={(e) => patchScene(scene.scene_id, { must_cover: e.target.checked })}
            className="rounded border-slate-300"
          />
          必讲不可漏
        </label>
        <button
          type="button"
          onClick={() => togglePicker(scene.scene_id)}
          className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs text-slate-600 border border-slate-200 rounded-lg hover:bg-slate-50 cursor-pointer"
          title="从本话全部分镜中勾选，添加到本幕"
        >
          {pickerOpen ? (
            <ChevronDown className="w-3.5 h-3.5" />
          ) : (
            <Plus className="w-3.5 h-3.5" />
          )}
          添加分镜
        </button>
        {sceneIdx > 0 && (
          <button
            type="button"
            onClick={() => {
              // 合幕会改变 scene_id 序列，先收起勾选面板避免指向错幕。
              setPickerSceneId(null);
              setScenes((prev) => mergeIntoPrevious(prev, sceneIdx));
            }}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs text-slate-600 border border-slate-200 rounded-lg hover:bg-slate-50 cursor-pointer"
            title="把本幕所有分镜并入上一幕"
          >
            <Merge className="w-3.5 h-3.5" />
            合并到上一幕
          </button>
        )}
        {/* Patch v4.58：本幕一键批量纠偏角色（识图把陌生人认成熟人时用）。 */}
        <button
          type="button"
          onClick={() => {
            setBulkOpen((prev) => !prev);
            setBulkNotice('');
          }}
          className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs text-amber-700 border border-amber-200 bg-amber-50 rounded-lg hover:bg-amber-100 cursor-pointer"
          title="把本幕对白里认错的名字一次性改掉"
        >
          <UserCheck className="w-3.5 h-3.5" />
          批量纠偏角色
        </button>
        {(scene.bgm_mood || scene.bgm_suggestion) && (
          <span
            className="inline-flex items-center gap-1.5 rounded-full border border-violet-200 bg-violet-50 px-2.5 py-1 text-[11px] text-violet-700"
            title="AI 配乐建议（在解说审核页可为本幕选择具体曲目）"
          >
            <Music className="h-3.5 w-3.5" />
            {scene.bgm_mood && <span className="font-medium">{scene.bgm_mood}</span>}
            {scene.bgm_suggestion && (
              <span className="max-w-[22rem] truncate">{scene.bgm_suggestion}</span>
            )}
          </span>
        )}
      </div>

      {/* Patch v4.58：本幕批量纠偏行内条 */}
      {bulkOpen && (
        <div className="px-4 py-3 border-b border-amber-100 bg-amber-50/60 space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="text-amber-900 font-medium">批量纠偏角色</span>
            <label className="inline-flex items-center gap-1 text-slate-600">
              原错认名
              <input
                list="v458-bulk-from"
                value={bulkFrom}
                onChange={(e) => setBulkFrom(e.target.value)}
                placeholder="如：恩彗"
                className="w-28 px-2 py-1 text-xs border border-amber-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-amber-500/30"
              />
            </label>
            <datalist id="v458-bulk-from">
              {sceneSpeakerNames.map((name) => (
                <option key={name} value={name} />
              ))}
            </datalist>
            <label className="inline-flex items-center gap-1 text-slate-600">
              替换为
              <input
                list="v458-bulk-to"
                value={bulkTo}
                onChange={(e) => setBulkTo(e.target.value)}
                placeholder="如：道振 / 未知短发男子"
                className="w-40 px-2 py-1 text-xs border border-amber-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-amber-500/30"
              />
            </label>
            <datalist id="v458-bulk-to">
              {knownCharacters.map((name) => (
                <option key={name} value={name} />
              ))}
              <option value="未知角色" />
            </datalist>
            <label className="inline-flex items-center gap-1 text-slate-600 cursor-pointer">
              <input
                type="checkbox"
                checked={bulkReplaceSummary}
                onChange={(e) => setBulkReplaceSummary(e.target.checked)}
                className="rounded border-slate-300"
              />
              同时替换本幕画面描述中的该名字
            </label>
            <button
              type="button"
              onClick={() => void applyBulkReplace()}
              disabled={bulkBusy}
              className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium text-white bg-amber-600 rounded-lg hover:bg-amber-700 cursor-pointer disabled:opacity-50"
            >
              {bulkBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <UserCheck className="w-3 h-3" />}
              应用到本幕
            </button>
          </div>
          {sceneSpeakerNames.length > 0 && (
            <p className="text-[11px] text-amber-800/80">
              本幕出现过的说话人：
              {sceneSpeakerNames.map((name) => (
                <button
                  key={name}
                  type="button"
                  onClick={() => setBulkFrom(name)}
                  className="mx-1 px-1.5 py-0.5 rounded bg-white border border-amber-200 hover:bg-amber-100 cursor-pointer"
                >
                  {name}
                </button>
              ))}
            </p>
          )}
          {bulkNotice && <p className="text-[11px] text-amber-900">{bulkNotice}</p>}
        </div>
      )}

      {/* 幕内换序规则提示：不同分镜不可互换（后端要求幕内单调不减） */}
      {scene.panel_ids.length > 1 && (
        <p className="px-4 pt-3 text-[11px] text-slate-500">
          同一幕内按剧情时间序排列；跨句复用同一格请通过「添加分镜」插入。
        </p>
      )}

      {/* 缩略图网格
          Patch v4.76：改 `object-cover` 为按真实长宽比 `object-contain`——条漫的
          超长格子以前会被上下裁掉，恰恰是核对画面时最不能丢的部分。
          图片本身现在也是「逐格检视器」的入口。 */}
      <div className="p-4 flex gap-3 overflow-x-auto">
        {visiblePanels.length === 0 && (
          <p className="px-1 py-6 text-xs text-slate-400">
            本幕 {scene.panel_ids.length} 格都不符合当前筛选
          </p>
        )}
        {visiblePanels.map(({ panelId, localIdx }) => {
          const info = panelIndex[panelId];
          const isLastPanel = scene.panel_ids.length <= 1;
          const isEditing = editingPanelId === panelId;
          const warnings = info?.vision_warnings ?? [];
          const reviewed = Boolean(info?.reviewed);
          const imageHeight = thumbHeight(info?.width, info?.height);
          return (
            // 同一分镜可以在本幕出现多次（多句解说复用同一画面），
            // 所以 key 必须带索引，否则 React 会报重复 key。
            <div
              key={`${panelId}-${localIdx}`}
              className={`shrink-0 space-y-1.5 ${isEditing ? 'w-[22rem]' : 'w-44'}`}
            >
              <div className="relative group">
                <button
                  type="button"
                  onClick={() => onOpenInspector(panelId)}
                  title="点击逐格检视：大图 + 画面描述 + 角色 + 对白原文"
                  className="block w-44 cursor-zoom-in rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500"
                >
                  <img
                    src={panelThumbUrl(info?.image_url ?? '', 360)}
                    alt={panelId}
                    referrerPolicy="no-referrer"
                    loading="lazy"
                    decoding="async"
                    style={{ height: imageHeight }}
                    className="w-44 object-contain rounded-lg border border-slate-200 bg-slate-100"
                  />
                </button>
                <span className="absolute top-1.5 left-1.5 px-1.5 py-0.5 rounded bg-slate-900/80 text-white text-[10px] font-mono-tabular pointer-events-none">
                  {panelId}
                </span>
                {/* Patch v4.76：已核对角标——放顶部居中，避开左上序号、
                    右上「移除」与左下的识图存疑角标。 */}
                {reviewed && (
                  <span className="absolute top-1.5 left-1/2 -translate-x-1/2 inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-emerald-600/95 text-white text-[10px] font-medium shadow-xs pointer-events-none">
                    <Check className="w-3 h-3" />
                    已核对
                  </span>
                )}
                {/* 悬浮提示：把"可点击"讲清楚，否则用户不会想到点图 */}
                <span className="pointer-events-none absolute inset-0 flex items-end justify-center pb-9 opacity-0 group-hover:opacity-100 transition-opacity">
                  <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-slate-900/75 text-white text-[10px]">
                    <Expand className="w-3 h-3" />
                    检视
                  </span>
                </span>
                {/* Patch v4.58：识图存疑告警角标（性别/外貌冲突、未出场说话人）。
                    Patch v4.58 修复：原位置 top-1.5 right-1.5 与「移除」按钮重叠，
                    移到左上角序号下方，两块都清晰可见可点。 */}
                {warnings.length > 0 && (
                  <span
                    className="absolute top-7 left-1.5 inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-amber-500/95 text-white text-[10px] font-medium shadow-xs"
                    title={warnings.join('\n')}
                  >
                    <AlertCircle className="w-3 h-3" />
                    识图存疑
                  </span>
                )}
                {/* 移除本幕的这一格：只剩 1 格时禁用，避免把幕清空 */}
                <button
                  type="button"
                  onClick={() => handleRemovePanel(scene.scene_id, localIdx)}
                  disabled={isLastPanel}
                  title={isLastPanel ? '每幕至少保留 1 个分镜' : '从本幕移除这一格'}
                  className="absolute top-1.5 right-1.5 inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-white/95 text-red-600 text-[10px] font-medium shadow-xs hover:bg-red-50 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  <X className="w-3 h-3" />
                  移除
                </button>
                <div className="absolute inset-x-1.5 bottom-1.5 flex flex-wrap gap-1">
                  {localIdx === 0 && sceneIdx > 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        setPickerSceneId(null);
                        setScenes((prev) => movePanel(prev, sceneIdx, localIdx, 'prev'));
                      }}
                      className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-white/95 text-slate-700 text-[10px] font-medium shadow-xs hover:bg-white cursor-pointer"
                      title="移到上一幕末尾"
                    >
                      <ArrowLeft className="w-3 h-3" />
                      上一幕
                    </button>
                  )}
                  {localIdx > 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        // 拆幕会重排 scene_id，先收起勾选面板避免指向错幕。
                        setPickerSceneId(null);
                        setScenes((prev) => splitSceneAt(prev, sceneIdx, localIdx));
                      }}
                      className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-blue-600/95 text-white text-[10px] font-medium shadow-xs hover:bg-blue-600 cursor-pointer"
                      title="从这一格之前拆出新幕"
                    >
                      <Scissors className="w-3 h-3" />
                      拆新幕
                    </button>
                  )}
                  {localIdx === scene.panel_ids.length - 1 && sceneIdx < sceneCount - 1 && (
                    <button
                      type="button"
                      onClick={() => {
                        setPickerSceneId(null);
                        setScenes((prev) => movePanel(prev, sceneIdx, localIdx, 'next'));
                      }}
                      className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-white/95 text-slate-700 text-[10px] font-medium shadow-xs hover:bg-white cursor-pointer"
                      title="移到下一幕开头"
                    >
                      下一幕
                      <ArrowRight className="w-3 h-3" />
                    </button>
                  )}
                  {/* 幕内换序：仅同一分镜的两个副本之间可换（不同分镜互换会破坏后端单调序校验） */}
                  {localIdx > 0 && canSwapWithinScene(scene.panel_ids, localIdx, 'up') && (
                    <button
                      type="button"
                      onClick={() => handleMoveWithinScene(scene.scene_id, localIdx, 'up')}
                      className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-white/95 text-slate-700 text-[10px] font-medium shadow-xs hover:bg-white cursor-pointer"
                      title="在本幕内上移一格（同一分镜的副本，交换不影响后端顺序校验）"
                    >
                      <ArrowUp className="w-3 h-3" />
                      上移
                    </button>
                  )}
                  {localIdx < scene.panel_ids.length - 1 &&
                    canSwapWithinScene(scene.panel_ids, localIdx, 'down') && (
                      <button
                        type="button"
                        onClick={() => handleMoveWithinScene(scene.scene_id, localIdx, 'down')}
                        className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-white/95 text-slate-700 text-[10px] font-medium shadow-xs hover:bg-white cursor-pointer"
                        title="在本幕内下移一格（同一分镜的副本，交换不影响后端顺序校验）"
                      >
                        下移
                        <ArrowDown className="w-3 h-3" />
                      </button>
                    )}
                </div>
              </div>
              {isEditing ? (
                /* Patch v4.58：单格内联纠偏面板（画面摘要 + 逐条对白说话人/台词）。 */
                <div className="space-y-2 rounded-lg border border-amber-200 bg-amber-50/50 p-2">
                  <textarea
                    value={draftSummary}
                    onChange={(e) => setDraftSummary(e.target.value)}
                    rows={3}
                    placeholder="画面描述"
                    className="w-full px-2 py-1.5 text-[11px] leading-snug border border-amber-200 rounded-md bg-white focus:outline-none focus:ring-2 focus:ring-amber-500/30"
                  />
                  {draftDialogues.map((d, dIdx) => (
                    <div key={dIdx} className="space-y-1">
                      <input
                        list="v458-speaker-candidates"
                        value={d.speaker_guess}
                        onChange={(e) =>
                          setDraftDialogues((prev) =>
                            prev.map((item, idx) =>
                              idx === dIdx ? { ...item, speaker_guess: e.target.value } : item
                            )
                          )
                        }
                        placeholder="说话人"
                        className="w-full px-2 py-1 text-[11px] border border-amber-200 rounded-md bg-white focus:outline-none focus:ring-2 focus:ring-amber-500/30"
                      />
                      <textarea
                        value={d.text}
                        onChange={(e) =>
                          setDraftDialogues((prev) =>
                            prev.map((item, idx) =>
                              idx === dIdx ? { ...item, text: e.target.value } : item
                            )
                          )
                        }
                        rows={2}
                        placeholder="台词"
                        className="w-full px-2 py-1 text-[11px] leading-snug border border-amber-200 rounded-md bg-white focus:outline-none focus:ring-2 focus:ring-amber-500/30"
                      />
                    </div>
                  ))}
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void savePanelEdit(panelId)}
                      disabled={savingPanel}
                      className="inline-flex items-center gap-1 px-2 py-1 text-[11px] font-medium text-white bg-amber-600 rounded-md hover:bg-amber-700 cursor-pointer disabled:opacity-50"
                    >
                      {savingPanel ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <Save className="w-3 h-3" />
                      )}
                      保存修正
                    </button>
                    <button
                      type="button"
                      onClick={() => setEditingPanelId(null)}
                      className="px-2 py-1 text-[11px] text-slate-600 border border-slate-200 rounded-md hover:bg-white cursor-pointer"
                    >
                      取消
                    </button>
                  </div>
                </div>
              ) : (
                <>
                  <p className="text-[11px] text-slate-500 line-clamp-2 leading-snug">
                    {info?.scene_summary || '（无画面描述）'}
                  </p>
                  {/* Patch v4.58：单格快捷纠偏入口。 */}
                  {onUpdatePanelVision && (
                    <button
                      type="button"
                      onClick={() => startEdit(panelId)}
                      className={`inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-medium cursor-pointer ${
                        warnings.length > 0
                          ? 'bg-amber-100 text-amber-800 border border-amber-300'
                          : 'bg-slate-100 text-slate-600 border border-slate-200 hover:bg-slate-200'
                      }`}
                      title="修正该格的画面描述与对白说话人"
                    >
                      <Pencil className="w-3 h-3" />
                      改认人/摘要
                    </button>
                  )}
                  {warnings.length > 0 && (
                    <p className="text-[10px] leading-snug text-amber-800 line-clamp-3">
                      {warnings.join('；')}
                    </p>
                  )}
                  {/* 气泡：点击加入 / 移出必保台词 */}
                  {info?.dialogues?.length ? (
                    <div className="space-y-1">
                      {info.dialogues.map((d, dIdx) => {
                        const locked = scene.locked_quotes.includes(d.text);
                        return (
                          <button
                            key={dIdx}
                            type="button"
                            onClick={() => toggleQuote(scene.scene_id, d.text)}
                            className={`w-full text-left px-2 py-1 rounded-md border text-[11px] leading-snug transition-colors cursor-pointer ${
                              locked
                                ? 'border-amber-300 bg-amber-50 text-amber-900'
                                : 'border-slate-200 bg-slate-50 text-slate-600 hover:border-slate-300'
                            }`}
                            title={locked ? '点击移出必保台词' : '点击锁定为必保台词'}
                          >
                            <span className="flex items-start gap-1">
                              {locked ? <Lock className="w-3 h-3 mt-0.5 shrink-0" /> : <Plus className="w-3 h-3 mt-0.5 shrink-0" />}
                              <span>
                                <span className="font-medium">{d.speaker_guess}：</span>
                                {d.text}
                              </span>
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  ) : null}
                </>
              )}
            </div>
          );
        })}
      </div>
      {/* Patch v4.58：说话人候选（作品已知角色 + 未知角色 + 旁白）。 */}
      <datalist id="v458-speaker-candidates">
        {knownCharacters.map((name) => (
          <option key={name} value={name} />
        ))}
        <option value="未知角色" />
        <option value="旁白" />
      </datalist>

      {/* 行内提示：本幕只剩 1 格（硬约束） + 与后端校验冲突的顺序/重复提示 */}
      {(scene.panel_ids.length <= 1 || issues.length > 0) && (
        <div className="px-4 pb-3 space-y-2">
          {scene.panel_ids.length <= 1 && (
            <p className="flex items-start gap-1.5 px-2.5 py-1.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-900 text-[11px]">
              <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              本幕只有 1 个分镜，每幕至少保留 1 个分镜，无法再移除。
            </p>
          )}
          {issues.map((issue) => (
            <p
              key={issue}
              className="flex items-start gap-1.5 px-2.5 py-1.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-900 text-[11px]"
            >
              <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              {issue}
            </p>
          ))}
        </div>
      )}

      {/* 幕内勾选添加分镜：同一格可重复加入，供多句解说复用同一画面 */}
      {pickerOpen && (
        <div className="px-4 pb-4">
          <div className="flex items-center justify-between gap-2 mb-2">
            <div className="text-xs font-medium text-slate-700">
              选择分镜加入本幕（同一格可重复加入，供多句解说复用同一画面）
            </div>
            <button
              type="button"
              onClick={() => setPickerSceneId(null)}
              className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] text-slate-500 hover:text-slate-800 hover:bg-slate-100 cursor-pointer"
              title="收起选择面板"
            >
              <ChevronDown className="w-3.5 h-3.5" />
              收起
            </button>
          </div>
          {allPanelIds.length === 0 ? (
            <p className="text-[11px] text-slate-400">本话没有可用分镜（缺少 Stage 3 视觉结果）。</p>
          ) : (
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2 max-h-72 overflow-y-auto pr-1">
              {allPanelIds.map((panelId) => {
                const info = panelIndex[panelId];
                const inSceneCount = scene.panel_ids.filter((pid) => pid === panelId).length;
                // 其它幕已经用过的分镜不能再引到本幕：后端会判「跨幕重复引用」并 400。
                const otherSceneIdxs = (panelOwners.get(panelId) ?? []).filter((idx) => idx !== sceneIdx);
                const crossSceneUsed = otherSceneIdxs.length > 0;
                return (
                  <div
                    key={panelId}
                    className={`flex gap-2 p-1.5 rounded-lg border ${
                      crossSceneUsed
                        ? 'border-slate-200 bg-slate-50'
                        : inSceneCount > 0
                          ? 'border-blue-300 bg-blue-50'
                          : 'border-slate-200 bg-white'
                    }`}
                  >
                    <img
                      src={panelThumbUrl(info?.image_url ?? '', 140)}
                      alt={panelId}
                      referrerPolicy="no-referrer"
                      loading="lazy"
                      decoding="async"
                      className="w-10 h-14 object-cover rounded bg-slate-100 shrink-0"
                    />
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={inSceneCount > 0}
                          disabled={crossSceneUsed && inSceneCount === 0}
                          onChange={() => {
                            if (inSceneCount > 0) handleRemovePanelAll(scene.scene_id, panelId);
                            else handleAddPanel(scene.scene_id, panelId);
                          }}
                          title={crossSceneUsed ? '该分镜已在其它幕使用，不能跨幕重复引用' : '加入/移出本幕'}
                          className="rounded border-slate-300 cursor-pointer disabled:cursor-not-allowed"
                        />
                        <span className="text-[10px] font-mono-tabular text-slate-600 truncate">{panelId}</span>
                      </div>
                      {crossSceneUsed ? (
                        <p className="mt-0.5 text-[10px] leading-tight text-slate-500">
                          已在第 {otherSceneIdxs.map((idx) => idx + 1).join('、')} 幕使用
                          {inSceneCount > 0 ? `（本幕也有 ${inSceneCount} 格）` : ''}
                        </p>
                      ) : inSceneCount > 0 ? (
                        <p className="mt-0.5 text-[10px] leading-tight text-blue-700">
                          本幕已有 {inSceneCount} 格
                        </p>
                      ) : (
                        <p className="mt-0.5 text-[10px] leading-tight text-slate-400">未使用</p>
                      )}
                      {inSceneCount > 0 && (
                        <button
                          type="button"
                          onClick={() => handleAddPanel(scene.scene_id, panelId)}
                          className="mt-1 text-[10px] font-medium text-blue-700 underline cursor-pointer"
                          title="同一张漫画再加入一格，供另一句解说复用"
                        >
                          再加一格
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
          <p className="mt-2 text-[11px] text-slate-500">
            勾选即把该分镜加入本幕；已在本幕的分镜可以重复加入（取消勾选会移除本幕里的该分镜）。
            已在其它幕使用的分镜会置灰，因为同一分镜不能跨幕重复引用。
          </p>
        </div>
      )}

      {/* 必保台词 + 必讲要点 */}
      <div className="px-4 pb-4 grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div>
          <div className="text-xs font-medium text-slate-700 mb-1.5">必保台词（locked_quotes）</div>
          <div className="flex flex-wrap gap-1.5 mb-2">
            {scene.locked_quotes.map((quote) => (
              <span
                key={quote}
                className="inline-flex items-center gap-1 pl-2 pr-1 py-0.5 rounded-full bg-amber-50 border border-amber-200 text-amber-900 text-[11px]"
              >
                {quote}
                <button
                  type="button"
                  onClick={() => toggleQuote(scene.scene_id, quote)}
                  className="p-0.5 rounded-full hover:bg-amber-100 cursor-pointer"
                  title="移出必保台词"
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}
            {scene.locked_quotes.length === 0 && (
              <span className="text-[11px] text-slate-400">暂无，点击上方气泡或手动输入</span>
            )}
          </div>
          <input
            value={quoteDraft}
            onChange={(e) =>
              setQuoteDraft((prev) => ({ ...prev, [scene.scene_id]: e.target.value }))
            }
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                addManualQuote(scene.scene_id);
              }
            }}
            placeholder="手动输入必保台词，回车添加"
            className="w-full px-2.5 py-1.5 text-xs border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500/30 focus:border-blue-500"
          />
        </div>
        <div>
          <div className="text-xs font-medium text-slate-700 mb-1.5">本幕必讲要点（user_note）</div>
          <textarea
            value={scene.user_note}
            onChange={(e) => patchScene(scene.scene_id, { user_note: e.target.value })}
            rows={3}
            placeholder="纠正识图误差、补充因果关系或编导特别要求…"
            className="w-full px-2.5 py-1.5 text-xs border border-slate-200 rounded-lg resize-y focus:outline-none focus:ring-2 focus:ring-blue-500/30 focus:border-blue-500"
          />
        </div>
      </div>

      {/* 整幕视觉联看摘要（折叠） */}
      {scene.visual_recap && (
        <div className="px-4 pb-4">
          <button
            type="button"
            onClick={() => toggleRecap(scene.scene_index)}
            className="inline-flex items-center gap-1 text-xs font-medium text-slate-500 hover:text-slate-800 cursor-pointer"
          >
            {recapOpen ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            整幕视觉联看摘要（visual_recap）
          </button>
          {recapOpen && (
            <p className="mt-2 p-3 bg-slate-50 border border-slate-100 rounded-lg text-xs text-slate-600 leading-relaxed whitespace-pre-wrap">
              {scene.visual_recap}
            </p>
          )}
        </div>
      )}
    </section>
  );
});

export const StoryboardEditor: React.FC<StoryboardEditorProps> = ({
  episode,
  onJobSubmitted,
  onSwitchToScriptTab,
  onScenesLoaded,
  knownCharacters = [],
  onUpdatePanelVision,
  onReplaceVisionSpeaker,
  onVisionPanelsPatched,
  characterProfiles,
}) => {
  const [data, setData] = useState<EpisodeStoryboard | null>(null);
  const [scenes, setScenes] = useState<StoryboardScene[]>([]);
  const [busy, setBusy] = useState<BusyKind>('loading');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmReset, setConfirmReset] = useState(false);
  const [jobNotice, setJobNotice] = useState('');
  const [openRecap, setOpenRecap] = useState<Set<number>>(new Set());
  const [quoteDraft, setQuoteDraft] = useState<Record<string, string>>({});
  // 展开「幕内勾选添加分镜」面板的幕（scene_id）；拆幕/合幕会改变 scene_id，届时关闭面板。
  const [pickerSceneId, setPickerSceneId] = useState<string | null>(null);

  const basePath = `/api/episodes/${encodeURIComponent(episode.episode_id)}/storyboard`;

  /**
   * Patch v4.58：识图纠偏后的本地覆盖。
   *
   * 后端 storyboard 接口不会自动回带最新 vision.json，这里把纠偏结果
   * 合并进本地索引，做到「点完即见」，不用整页刷新。
   *
   * Patch v4.58 修复：状态必须声明在 `load()` 之前，否则切换话次时
   * 旧话次的纠偏结果会残留到新话次（跨话次串数据）。
   */
  const [visionPatches, setVisionPatches] = useState<Record<string, StoryboardPanelInfo>>({});

  // ---- Patch v4.76：逐格检视 ----
  /** 弹窗是否打开。 */
  const [inspectorOpen, setInspectorOpen] = useState(false);
  /** 当前正在检视的分镜 ID（弹窗的下标由它派生，避免两份状态不同步）。 */
  const [inspectorPanelId, setInspectorPanelId] = useState('');
  /** 核对进度的本地覆盖（后端已落盘，这里只为「点完即见」，不重复拉整份 storyboard）。 */
  const [reviewedOverrides, setReviewedOverrides] = useState<Record<string, boolean>>({});
  /**
   * Patch v4.79：本格旁白标注的本地覆盖。
   *
   * `null` = 撤销标注（该格回到「按 AI 判断」）；空串 = 只标记让 AI 补；
   * 有文字 = 人工原话。与核对状态同理，只为「点完即见」，不重复拉整份编排。
   */
  const [narrationOverrides, setNarrationOverrides] = useState<
    Record<string, string | null>
  >({});
  /** 卡片网格的逐格筛选。 */
  const [panelFilter, setPanelFilter] = useState<PanelFilter>('all');

  const request = useCallback(
    async (suffix: string, init?: RequestInit): Promise<EpisodeStoryboard | StoryboardGenerateResponse> => {
      const res = await fetch(`${basePath}${suffix}`, {
        headers: { 'Content-Type': 'application/json' },
        ...init,
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const body = (await res.json()) as { detail?: string };
          if (body?.detail) detail = body.detail;
        } catch {
          // 非 JSON 错误响应时保留 HTTP 状态码。
        }
        throw new Error(detail);
      }
      return (await res.json()) as EpisodeStoryboard | StoryboardGenerateResponse;
    },
    [basePath]
  );

  const load = useCallback(async () => {
    setBusy('loading');
    setError('');
    try {
      const payload = (await request('')) as EpisodeStoryboard;
      setData(payload);
      setScenes(payload.scenes);
      // Patch v4.58 修复：拿到新的 storyboard 时清掉上一份本地纠偏覆盖，
      // 否则旧话次/旧数据的纠偏结果会残留（跨话次串数据）。
      setVisionPatches({});
      // Patch v4.76：核对进度覆盖同理，必须随话次一起清掉。
      setReviewedOverrides({});
      // Patch v4.79：本格旁白覆盖同理（标注本身已由后端随编排下发）。
      setNarrationOverrides({});
      setInspectorOpen(false);
      setInspectorPanelId('');
      onScenesLoaded?.(payload.scenes.length);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy('');
    }
  }, [request, onScenesLoaded]);

  useEffect(() => {
    // Patch v4.58 修复：切换话次时先清空本地纠偏覆盖，避免上一话次的
    // 纠偏结果串到新话次（load() 成功时也会清一次，覆盖加载失败的场景）。
    setVisionPatches({});
    // Patch v4.76：核对进度与检视器状态同样按话次隔离。
    setReviewedOverrides({});
    setNarrationOverrides({});
    setInspectorOpen(false);
    setInspectorPanelId('');
    void load();
    // 切换话次时重新拉取；onScenesLoaded 引用稳定即可。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [episode.episode_id]);

  // Patch v4.0 Patch 20.1：二次确认 3 秒后自动复位。
  // 否则「恢复自动分组」按钮会一直停在「确认恢复？」状态，
  // 用户忘记点取消就只能一直看着危险提示。
  useEffect(() => {
    if (!confirmReset) return;
    const timer = window.setTimeout(() => setConfirmReset(false), 3000);
    return () => window.clearTimeout(timer);
  }, [confirmReset]);

  const dirty = useMemo(() => {
    if (!data) return false;
    return JSON.stringify(data.scenes) !== JSON.stringify(scenes);
  }, [data, scenes]);

  const totalPanels = useMemo(
    () => scenes.reduce((sum, scene) => sum + scene.panel_ids.length, 0),
    [scenes]
  );

  /**
   * 本话全部分镜清单：后端 GET /storyboard 下发的 panels_index 覆盖本话全部视觉分镜，
   * 是「幕外可选分镜」的唯一数据源（totalPanels 只是幕内格数统计，不是清单）。
   */
  const allPanelIds = useMemo(
    () => sortPanelIds(Object.keys(data?.panels_index ?? {})),
    [data]
  );

  /** 每个分镜当前落在哪些幕（选择面板用它标注「本幕已有 / 第 N 幕已有」）。 */
  const panelOwners = useMemo(() => {
    const map = new Map<string, number[]>();
    scenes.forEach((scene, sceneIdx) => {
      scene.panel_ids.forEach((panelId) => {
        const list = map.get(panelId) ?? [];
        if (!list.includes(sceneIdx)) list.push(sceneIdx);
        map.set(panelId, list);
      });
    });
    return map;
  }, [scenes]);

  /**
   * Patch v4.58：识图纠偏后的本地覆盖状态声明在组件上方（`load()` 之前），
   * 合并逻辑见下方 `applyVisionPatches` / `panelIndex`。
   */

  /** 把纠偏结果合并进本地覆盖表。 */
  const applyVisionPatches = useCallback(
    (updatedPanels: PanelVisionUpdateResponse[]) => {
      if (updatedPanels.length === 0) return;
      setVisionPatches((prev) => {
        const next = { ...prev };
        updatedPanels.forEach((upd) => {
          const base = next[upd.panel_id];
          // Patch v4.58 修复：纠偏接口只回摘要/对白/告警，不带缩略图地址。
          // 这里必须沿用 storyboard 原始 image_url（回退到上一次覆盖里的值），
          // 否则缩略图会被空串覆盖成空白框。
          const originalImageUrl =
            data?.panels_index?.[upd.panel_id]?.image_url ?? base?.image_url ?? '';
          next[upd.panel_id] = {
            // 覆盖表只放「这一格被改过的字段」，其余（尺寸/音效/核对状态）由
            // panelIndex 从 data.panels_index 回落——所以 characters 必须显式带上，
            // 否则弹窗保存后角色区会退回「还没有标记人物」。
            panel_id: upd.panel_id,
            image_url: originalImageUrl,
            scene_summary: upd.scene_summary,
            dialogues: upd.dialogues,
            vision_warnings: upd.vision_warnings,
            characters: upd.characters ?? base?.characters ?? [],
          };
        });
        return next;
      });
      onVisionPanelsPatched?.(updatedPanels);
    },
    [onVisionPanelsPatched, data]
  );

  /**
   * Patch v4.77：检视器里保存「描述 / 出镜人物 / 对白归属」。
   *
   * 走与编排卡片同一条 PATCH 端点，成功后立刻并入本地覆盖表，
   * 这样关掉弹窗时卡片上的摘要与对白已经是新的，不用整页刷新。
   */
  const savePanelInline = useCallback(
    async (panelId: string, patch: PanelVisionUpdatePayload) => {
      if (!onUpdatePanelVision) return null;
      const res = await onUpdatePanelVision(episode.episode_id, panelId, patch);
      if (res) applyVisionPatches([res]);
      return res;
    },
    [onUpdatePanelVision, episode.episode_id, applyVisionPatches]
  );

  /** 面板索引（幕卡片要共享同一份引用，否则 memo 会失效）。 */
  const panelIndex = useMemo(() => {
    const base = data?.panels_index ?? {};
    const hasPatches = Object.keys(visionPatches).length > 0;
    const hasReviewed = Object.keys(reviewedOverrides).length > 0;
    if (!hasPatches && !hasReviewed) return base;
    const merged: Record<string, StoryboardPanelInfo> = { ...base };
    // Patch v4.58 修复：覆盖项若没有缩略图地址，绝不能用空串盖掉原图的。
    Object.keys(visionPatches).forEach((panelId) => {
      const original = base[panelId];
      const patched = visionPatches[panelId];
      merged[panelId] = {
        // Patch v4.77 修复：纠偏响应只回「摘要/对白/告警/人物」，若只展开
        // patched，这一格的尺寸、音效、时空标签、非剧情类型会整片消失
        // （检视器的大图长宽比与角标都读这些字段）。先铺原始项再盖上改过的。
        ...original,
        ...patched,
        image_url: patched.image_url || original?.image_url || '',
        // Patch v4.76：纠偏响应不带核对状态，沿用原值否则一改摘要角标就消失。
        reviewed: reviewedOverrides[panelId] ?? original?.reviewed,
      };
    });
    // Patch v4.76：核对状态覆盖（不改其它字段）。
    Object.keys(reviewedOverrides).forEach((panelId) => {
      const current = merged[panelId];
      if (!current) return;
      merged[panelId] = { ...current, reviewed: reviewedOverrides[panelId] };
    });
    // Patch v4.79：本格旁白覆盖（`null` 表示已撤销，即"没标注"）。
    Object.keys(narrationOverrides).forEach((panelId) => {
      const current = merged[panelId];
      if (!current) return;
      const text = narrationOverrides[panelId];
      merged[panelId] = {
        ...current,
        manual_narration: text === null ? undefined : text,
      };
    });
    return merged;
  }, [data, visionPatches, reviewedOverrides, narrationOverrides]);

  /** 逐幕的顺序/重复引用提示（镜像后端校验，只提示不阻断保存）。 */
  const sceneIssues = useMemo(() => findSceneOrderIssues(scenes), [scenes]);

  /**
   * Patch v4.76：整话自然序的分镜清单——逐格检视器的翻页主轴。
   *
   * 与 `allPanelIds`（按 ID 排序）不同，这里按**编排顺序**（幕序 → 幕内顺序）
   * 排，因为用户核对时要顺着剧情走。同一格在一幕里被复用多次只保留首次出现，
   * 否则翻页会在同一格上停两次；编排里还没归幕的格子追加在末尾，
   * 保证每一格都能被检视到。
   */
  const inspectorPanelIds = useMemo(() => {
    const ordered: string[] = [];
    const seen = new Set<string>();
    scenes.forEach((scene) => {
      scene.panel_ids.forEach((panelId) => {
        if (seen.has(panelId)) return;
        seen.add(panelId);
        ordered.push(panelId);
      });
    });
    allPanelIds.forEach((panelId) => {
      if (seen.has(panelId)) return;
      seen.add(panelId);
      ordered.push(panelId);
    });
    return ordered;
  }, [scenes, allPanelIds]);

  /** `panel_id` → 所属幕（检视器显示「第 k 幕 · 本幕第 i/n 格」并画胶片条）。 */
  const sceneOfPanel = useMemo(() => {
    const map: Record<string, InspectorSceneInfo> = {};
    scenes.forEach((scene) => {
      scene.panel_ids.forEach((panelId) => {
        // 跨幕重复引用后端本来就不允许；万一有，以首次出现的幕为准。
        if (map[panelId]) return;
        map[panelId] = {
          sceneIndex: scene.scene_index,
          title: scene.title,
          panelIds: scene.panel_ids,
        };
      });
    });
    return map;
  }, [scenes]);

  const inspectedIndex = Math.max(0, inspectorPanelIds.indexOf(inspectorPanelId));
  const reviewedTotal = useMemo(
    () => inspectorPanelIds.filter((id) => panelIndex[id]?.reviewed).length,
    [inspectorPanelIds, panelIndex]
  );

  /** 打开逐格检视器。 */
  const openInspector = useCallback((panelId: string) => {
    if (!panelId) return;
    setInspectorPanelId(panelId);
    setInspectorOpen(true);
  }, []);

  /**
   * Patch v4.76：标记 / 取消单格核对。
   *
   * 落盘在后端（`panel_review_marks.json`），本地只做覆盖以免整份 storyboard
   * 重拉。失败时把错误抛给检视器显示，绝不静默吞掉——用户以为核过了其实没存
   * 是最糟的情况。
   */
  const handleToggleReviewed = useCallback(
    async (panelId: string, reviewed: boolean) => {
      const res = await setPanelReviewed(episode.episode_id, panelId, reviewed);
      setReviewedOverrides((prev) => ({ ...prev, [res.panel_id]: res.reviewed }));
    },
    [episode.episode_id]
  );

  /**
   * Patch v4.79：保存本格旁白（`null` = 撤销标注）。
   *
   * 与识图纠偏分开走：旁白写在话次根目录 ``panel_narration.json``，
   * 重跑 Stage 3 不会把它冲掉，所以不能塞进 vision 的 PATCH 里。
   */
  const handleSaveNarration = useCallback(
    async (panelId: string, text: string | null) => {
      const res =
        text === null
          ? await clearPanelNarration(episode.episode_id, panelId)
          : await setPanelNarration(episode.episode_id, panelId, text);
      setNarrationOverrides((prev) => ({
        ...prev,
        [res.panel_id]: text === null ? null : res.text,
      }));
    },
    [episode.episode_id]
  );

  /** 检视器里的「钉入本幕原话」——定位到该格所属的幕（见下方 toggleQuote 之后）。 */

  const patchScene = useCallback((sceneId: string, patch: Partial<StoryboardScene>) => {
    setScenes((prev) => prev.map((scene) => (scene.scene_id === sceneId ? { ...scene, ...patch } : scene)));
  }, []);

  /** 展开/收起某幕的「添加分镜」勾选面板。 */
  const togglePicker = useCallback((sceneId: string) => {
    setPickerSceneId((prev) => (prev === sceneId ? null : sceneId));
  }, []);

  /** 往幕里加一格分镜（允许重复）。 */
  const handleAddPanel = useCallback((sceneId: string, panelId: string) => {
    setScenes((prev) => {
      const sceneIdx = prev.findIndex((scene) => scene.scene_id === sceneId);
      if (sceneIdx < 0) return prev;
      return addPanelToScene(prev, sceneIdx, panelId);
    });
  }, []);

  /** 从幕里移除指定那一格（幕内只剩 1 格时后端会拒收，这里直接拒绝）。 */
  const handleRemovePanel = useCallback((sceneId: string, localIdx: number) => {
    setScenes((prev) => {
      const sceneIdx = prev.findIndex((scene) => scene.scene_id === sceneId);
      if (sceneIdx < 0) return prev;
      return removePanelFromScene(prev, sceneIdx, localIdx);
    });
  }, []);

  /**
   * 取消勾选：把某个分镜从本幕整体移除（含重复副本）。
   * 与缩略图上的「移除」不同——后者只删被点的那一格，这里是勾选框的「是否在本幕」语义。
   */
  const handleRemovePanelAll = useCallback((sceneId: string, panelId: string) => {
    setScenes((prev) => {
      const sceneIdx = prev.findIndex((scene) => scene.scene_id === sceneId);
      if (sceneIdx < 0) return prev;
      const target = prev[sceneIdx];
      const ids = target.panel_ids.filter((pid) => pid !== panelId);
      // 移除后为空说明这一格就是本幕唯一分镜，禁止清空某一幕。
      if (ids.length === 0 || ids.length === target.panel_ids.length) return prev;
      // Patch v4.29：整格移除后分镜组合变了，画面复核摘要过期，必须清空。
      return prev.map((scene, index) =>
        index === sceneIdx ? { ...scene, panel_ids: ids, visual_recap: '' } : scene
      );
    });
  }, []);

  /** 幕内上移 / 下移一格。 */
  const handleMoveWithinScene = useCallback(
    (sceneId: string, localIdx: number, dir: 'up' | 'down') => {
      setScenes((prev) => {
        const sceneIdx = prev.findIndex((scene) => scene.scene_id === sceneId);
        if (sceneIdx < 0) return prev;
        return movePanelWithinScene(prev, sceneIdx, localIdx, dir);
      });
    },
    []
  );

  const toggleQuote = useCallback((sceneId: string, quote: string) => {
    const text = quote.trim();
    if (!text) return;
    setScenes((prev) =>
      prev.map((scene) => {
        if (scene.scene_id !== sceneId) return scene;
        const locked = scene.locked_quotes.includes(text)
          ? scene.locked_quotes.filter((q) => q !== text)
          : [...scene.locked_quotes, text];
        return { ...scene, locked_quotes: locked };
      })
    );
  }, []);

  const addManualQuote = useCallback((sceneId: string) => {
    const text = (quoteDraft[sceneId] ?? '').trim();
    if (!text) return;
    setScenes((prev) =>
      prev.map((scene) =>
        scene.scene_id === sceneId && !scene.locked_quotes.includes(text)
          ? { ...scene, locked_quotes: [...scene.locked_quotes, text] }
          : scene
      )
    );
    setQuoteDraft((prev) => ({ ...prev, [sceneId]: '' }));
  }, [quoteDraft]);

  /** Patch v4.76：检视器里的「钉入本幕原话」——定位到该格所属的幕。 */
  const toggleQuoteForPanel = useCallback(
    (panelId: string, quote: string) => {
      const target = scenes.find((scene) => scene.panel_ids.includes(panelId));
      if (!target) return;
      toggleQuote(target.scene_id, quote);
    },
    [scenes, toggleQuote]
  );

  const isQuoteLockedForPanel = useCallback(
    (panelId: string, quote: string) => {
      const target = scenes.find((scene) => scene.panel_ids.includes(panelId));
      const text = quote.trim();
      return Boolean(target?.locked_quotes.includes(text));
    },
    [scenes]
  );

  const handleSave = useCallback(async () => {
    setBusy('saving');
    setError('');
    setNotice('');
    try {
      const payload = (await request('', {
        method: 'PUT',
        body: JSON.stringify({ scenes }),
      })) as EpisodeStoryboard;
      setData(payload);
      setScenes(payload.scenes);
      setNotice('镜头组已保存为人工编排（source = human），后续自动重建不会覆盖。');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy('');
    }
  }, [request, scenes]);

  const handleReset = useCallback(async () => {
    if (!confirmReset) {
      setConfirmReset(true);
      return;
    }
    setConfirmReset(false);
    setBusy('reset');
    setError('');
    setNotice('');
    try {
      const payload = (await request('/reset', { method: 'POST' })) as EpisodeStoryboard;
      setData(payload);
      setScenes(payload.scenes);
      onScenesLoaded?.(payload.scenes.length);
      setNotice('已按视觉抽取结果重新自动分组（source = auto）。');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy('');
    }
  }, [confirmReset, request, onScenesLoaded]);

  const handleGenerate = useCallback(
    async (mode: 'phase1_only' | 'full_video') => {
      setBusy(mode === 'phase1_only' ? 'phase1' : 'full');
      setError('');
      setNotice('');
      setJobNotice('');
      try {
        // 有未保存的人工编排先落盘，保证后台任务读到的就是当前版本。
        if (dirty) {
          const saved = (await request('', {
            method: 'PUT',
            body: JSON.stringify({ scenes }),
          })) as EpisodeStoryboard;
          setData(saved);
          setScenes(saved.scenes);
        }
        const payload = (await request('/generate', {
          method: 'POST',
          body: JSON.stringify({ mode }),
        })) as StoryboardGenerateResponse;
        setData(payload.storyboard);
        setScenes(payload.storyboard.scenes);
        onScenesLoaded?.(payload.storyboard.scenes.length);
        // 只保留一条任务通知（jobNotice 横幅），避免同时渲染两条绿色提示。
        setJobNotice(
          mode === 'phase1_only'
            ? `镜头组剧本重生成任务已提交（job_id=${payload.job.job_id}）。`
            : `镜头组一键制片任务已提交（job_id=${payload.job.job_id}）。`
        );
        onJobSubmitted(payload.job);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy('');
      }
    },
    [dirty, request, scenes, onJobSubmitted, onScenesLoaded]
  );

  const toggleRecap = useCallback((sceneIndex: number) => {
    setOpenRecap((prev) => {
      const next = new Set(prev);
      if (next.has(sceneIndex)) next.delete(sceneIndex);
      else next.add(sceneIndex);
      return next;
    });
  }, []);

  if (busy === 'loading') {
    return (
      <div className="p-12 flex items-center justify-center text-slate-500 text-sm">
        <Loader2 className="w-4 h-4 animate-spin mr-2" />
        正在加载镜头编排…
      </div>
    );
  }

  return (
    <div className="p-5 space-y-4">
      {/* 顶部操作栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3 p-4 bg-white border border-slate-200 rounded-xl">
        <div className="flex items-center gap-2.5 text-xs">
          <span
            className={`inline-flex items-center px-2 py-0.5 rounded-full font-medium ${
              data?.source === 'human'
                ? 'bg-amber-100 text-amber-800'
                : 'bg-blue-50 text-blue-700'
            }`}
          >
            {data?.source === 'human' ? '人工编排' : '自动分组'}
          </span>
          <span className="text-slate-600">
            {scenes.length} 幕 · {totalPanels} 格
          </span>
          {dirty && <span className="text-amber-600 font-medium">有未保存的改动</span>}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={handleReset}
            disabled={busy !== ''}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
          >
            {busy === 'reset' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RotateCcw className="w-3.5 h-3.5" />}
            {confirmReset ? '确认恢复？未保存编排将丢失' : '恢复自动分组'}
          </button>
          {confirmReset && (
            <button
              type="button"
              onClick={() => setConfirmReset(false)}
              className="px-2.5 py-1.5 text-xs text-slate-500 hover:text-slate-800 cursor-pointer"
            >
              取消
            </button>
          )}
          <button
            type="button"
            onClick={handleSave}
            disabled={busy !== '' || !dirty}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
          >
            {busy === 'saving' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
            保存镜头组
          </button>
          <button
            type="button"
            onClick={() => handleGenerate('phase1_only')}
            disabled={busy !== ''}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
          >
            {busy === 'phase1' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <FileText className="w-3.5 h-3.5" />}
            {episode.beats.length === 0
              ? '按镜头组生成剧本 (S4)'
              : '按镜头组重生成剧本 (S4)'}
          </button>
          <button
            type="button"
            onClick={() => handleGenerate('full_video')}
            disabled={busy !== ''}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-slate-900 rounded-lg hover:bg-slate-800 disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
          >
            {busy === 'full' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Film className="w-3.5 h-3.5" />}
            {episode.beats.length === 0
              ? '一键制片 (S4→S7)'
              : '按镜头组一键制片 (S4→S7)'}
          </button>
        </div>
      </div>

      {error && (
        <div className="flex items-start gap-2 p-3 text-xs text-red-700 bg-red-50 border border-red-200 rounded-lg">
          <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
          <div className="flex-1">
            <p className="font-medium">操作失败：{error}</p>
            <button type="button" onClick={() => void load()} className="mt-1 underline cursor-pointer">
              重新加载
            </button>
          </div>
        </div>
      )}
      {notice && !error && (
        <div className="flex items-start gap-2 p-3 text-xs text-emerald-800 bg-emerald-50 border border-emerald-200 rounded-lg">
          <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
          <div className="flex-1">
            <p>{notice}</p>
            <button
              type="button"
              onClick={onSwitchToScriptTab}
              className="mt-1 font-medium underline cursor-pointer"
            >
              前往剧本审核 →
            </button>
          </div>
        </div>
      )}

      {jobNotice && !error && (
        <div className="flex items-start gap-2 p-3 text-xs text-emerald-800 bg-emerald-50 border border-emerald-200 rounded-lg">
          <Film className="w-4 h-4 shrink-0 mt-0.5" />
          <div className="flex-1 flex flex-wrap items-center gap-3">
            <p>{jobNotice}</p>
            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={onSwitchToScriptTab}
                className="font-medium underline cursor-pointer"
              >
                前往剧本审核 →
              </button>
              <button
                type="button"
                onClick={() => setJobNotice('')}
                className="text-emerald-700/70 hover:text-emerald-900 cursor-pointer"
              >
                知道了
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Patch v4.76：逐格核对工具条。
          外语原版漫画必须一格一格核对译文，所以这里给的是"工作队列"入口：
          从第一个没核过的格子开始，配筛选与进度，核过的格子随时可点回来复查。 */}
      <div className="flex flex-wrap items-center gap-2 px-3 py-2 bg-white border border-slate-200 rounded-xl">
        <button
          type="button"
          onClick={() => {
            const next =
              inspectorPanelIds.find((id) => !panelIndex[id]?.reviewed) ??
              inspectorPanelIds[0];
            if (next) openInspector(next);
          }}
          disabled={inspectorPanelIds.length === 0}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
          title="打开逐格检视器，从第一个未核对的分镜开始"
        >
          <Expand className="w-3.5 h-3.5" />
          逐格核对
        </button>
        <span className="font-mono-tabular text-[11px] text-slate-600">
          已核 {reviewedTotal}/{inspectorPanelIds.length}
          {reviewedTotal === inspectorPanelIds.length && inspectorPanelIds.length > 0
            ? ' · 全部核完'
            : ''}
        </span>
        <span className="flex-1" />
        {(
          [
            ['all', '全部'],
            ['unreviewed', '只看未核对'],
            ['warned', '只看识图存疑'],
            ['dialogue', '只看有对白'],
          ] as [PanelFilter, string][]
        ).map(([value, label]) => (
          <button
            key={value}
            type="button"
            onClick={() => setPanelFilter(value)}
            className={`px-2 py-1 rounded-md text-[11px] border cursor-pointer ${
              panelFilter === value
                ? 'bg-slate-900 text-white border-slate-900'
                : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* 场景卡片流 */}
      <div className="space-y-4">
        {scenes.map((scene, sceneIdx) => (
          <SceneCard
            key={scene.scene_id}
            scene={scene}
            sceneIdx={sceneIdx}
            sceneCount={scenes.length}
            panelIndex={panelIndex}
            recapOpen={openRecap.has(scene.scene_index)}
            issues={sceneIssues.get(scene.scene_id) ?? []}
            pickerOpen={pickerSceneId === scene.scene_id}
            allPanelIds={allPanelIds}
            panelOwners={panelOwners}
            quoteDraft={quoteDraft[scene.scene_id] ?? ''}
            patchScene={patchScene}
            togglePicker={togglePicker}
            setPickerSceneId={setPickerSceneId}
            setScenes={setScenes}
            handleRemovePanel={handleRemovePanel}
            handleRemovePanelAll={handleRemovePanelAll}
            handleAddPanel={handleAddPanel}
            handleMoveWithinScene={handleMoveWithinScene}
            toggleQuote={toggleQuote}
            addManualQuote={addManualQuote}
            setQuoteDraft={setQuoteDraft}
            toggleRecap={toggleRecap}
            knownCharacters={knownCharacters}
            onUpdatePanelVision={
              onUpdatePanelVision
                ? (panelId, payload) => onUpdatePanelVision(episode.episode_id, panelId, payload)
                : undefined
            }
            onReplaceVisionSpeaker={
              onReplaceVisionSpeaker
                ? (fromName, toName, panelIds, replaceInSummary) =>
                    onReplaceVisionSpeaker(
                      episode.episode_id,
                      fromName,
                      toName,
                      panelIds,
                      replaceInSummary
                    )
                : undefined
            }
            onVisionPanelsPatched={applyVisionPatches}
            onOpenInspector={openInspector}
            panelFilter={panelFilter}
          />
        ))}
      </div>

      {/* Patch v4.76：逐格检视器（大图 + 描述 + 角色 + 对白原文） */}
      <PanelInspectorModal
        open={inspectorOpen && inspectorPanelIds.length > 0}
        onClose={() => setInspectorOpen(false)}
        panelIds={inspectorPanelIds}
        index={inspectedIndex}
        onSelectIndex={(next) => {
          const target = inspectorPanelIds[next];
          if (target) setInspectorPanelId(target);
        }}
        panelIndex={panelIndex}
        sceneOfPanel={sceneOfPanel}
        characterProfiles={characterProfiles}
        onToggleReviewed={handleToggleReviewed}
        isQuoteLocked={isQuoteLockedForPanel}
        onToggleQuote={toggleQuoteForPanel}
        onSavePanel={onUpdatePanelVision ? savePanelInline : undefined}
        onSaveNarration={handleSaveNarration}
      />
    </div>
  );
};
