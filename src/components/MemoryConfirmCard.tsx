/**
 * Patch v4.57：单话记忆 10 秒确认卡。
 *
 * S4 出稿后记忆先落到 ``04_script/memory_draft.json``（pending），不直接写
 * story_bible / 快照。本卡片让人工在一个面板里完成：
 *   1. 看体检（memory_audit）红 / 黄 / 绿告警；
 *   2. 改 hook、详摘、出场名单、关键词、角色档案、伏笔；
 *   3. 三动作：重新归纳（refresh）/ 暂存复检（save）/ 确认入库（confirm）。
 *
 * 体检有 error 时「确认入库」会被后端 422 拦下，卡片改用页面内二次确认条
 * 引导「强制入库」（force_ignore_errors），全程不使用 window.confirm。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  ShieldCheck,
  Trash2,
} from 'lucide-react';
import type {
  CharacterProfile,
  EpisodeMemoryDraftResponse,
  MemoryAuditIssue,
  MemoryStatus,
  PlotThread,
} from '../types/studio';
import {
  MemoryRequestError,
  confirmEpisodeMemory,
  fetchEpisodeMemoryDraft,
  refreshEpisodeMemory,
  saveEpisodeMemoryDraft,
} from '../api/studioApi';

interface MemoryConfirmCardProps {
  episodeId: string;
  /** 确认入库 / 重新归纳后通知父组件刷新系列与话次数据。 */
  onCommitted?: () => void;
  /** 利用后端返回的 next_episode_id 跳到下一话确认卡。 */
  onNavigateNext?: (nextEpisodeId: string) => void;
  /**
   * Patch v4.72：外部刷新信号。
   *
   * 同话「清理重置 S4」或「重跑 S4」完成后，父组件把这个值改成新的
   * （例如带上 memory_status / beats 条数 / S4 阶段状态），卡片便重新拉一次
   * ``/memory-draft``，让摘要、角色、伏笔与最新后端产物对齐——否则卡片会
   * 一直停留在旧数据上，看起来像「清理没生效」。
   */
  refreshKey?: string | number;
}

type Gender = 'male' | 'female' | 'unknown';

const GENDER_LABELS: Record<Gender, string> = {
  male: '男',
  female: '女',
  unknown: '未知',
};

const STATUS_STYLES: Record<MemoryStatus, string> = {
  pending: 'bg-amber-100 text-amber-800 border-amber-200',
  confirmed: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  none: 'bg-slate-100 text-slate-600 border-slate-200',
};

const STATUS_LABELS: Record<MemoryStatus, string> = {
  pending: '待确认',
  confirmed: '已入库',
  none: '无记忆',
};

/** 逗号 / 顿号 / 分号分隔的标签输入 <-> 字符串数组。 */
function splitTags(value: string): string[] {
  return value
    .split(/[,，、;；]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function joinTags(values: string[]): string {
  return values.join('，');
}

/** 体检告警条：红（error）> 琥珀（warning）> 翠绿（通过）。 */
const AuditBanner: React.FC<{ issues: MemoryAuditIssue[]; errorCount: number; warningCount: number }> = ({
  issues,
  errorCount,
  warningCount,
}) => {
  if (errorCount > 0) {
    return (
      <div className="rounded-lg border border-red-200 bg-red-50 p-3 space-y-1.5">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-red-700">
          <AlertTriangle className="w-4 h-4" />
          体检发现 {errorCount} 个错误、{warningCount} 个警告，确认入库前请处理
        </div>
        <IssueList issues={issues.filter((item) => item.severity === 'error')} tone="red" />
      </div>
    );
  }
  if (warningCount > 0) {
    return (
      <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 space-y-1.5">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-amber-700">
          <AlertTriangle className="w-4 h-4" />
          无阻断错误，{warningCount} 个警告建议人工过目
        </div>
        <IssueList issues={issues.filter((item) => item.severity === 'warning')} tone="amber" />
      </div>
    );
  }
  return (
    <div className="flex items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-xs font-semibold text-emerald-700">
      <CheckCircle2 className="w-4 h-4" />
      体检通过，记忆可确认入库
    </div>
  );
};

const IssueList: React.FC<{ issues: MemoryAuditIssue[]; tone: 'red' | 'amber' }> = ({ issues, tone }) => {
  const color = tone === 'red' ? 'text-red-700' : 'text-amber-700';
  if (issues.length === 0) return null;
  return (
    <ul className="space-y-1">
      {issues.map((issue, index) => (
        <li key={`${issue.code}-${index}`} className={`text-xs ${color}`}>
          <span className="font-mono opacity-70">[{issue.code}]</span> {issue.message}
          {issue.target ? <span className="opacity-70">（{issue.target}）</span> : null}
        </li>
      ))}
    </ul>
  );
};

export const MemoryConfirmCard: React.FC<MemoryConfirmCardProps> = ({
  episodeId,
  onCommitted,
  onNavigateNext,
  refreshKey,
}) => {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [data, setData] = useState<EpisodeMemoryDraftResponse | null>(null);
  const [collapsed, setCollapsed] = useState(false);

  // 本地编辑态（与后端草稿同构的五段）。
  const [hookTitle, setHookTitle] = useState('');
  const [oneLineHook, setOneLineHook] = useState('');
  const [summary, setSummary] = useState('');
  const [keywordsText, setKeywordsText] = useState('');
  const [presentText, setPresentText] = useState('');
  const [characters, setCharacters] = useState<CharacterProfile[]>([]);
  /**
   * 角色行的稳定 React key（Patch v4.80）。
   *
   * 原实现用 ``key={`${character.name}-${index}`}``：名字一改 key 就变，React 会把
   * 整行输入框卸载重建，打一个字就丢焦点，人工反馈是「增加角色时输入不了文字」
   * （实测 4 个字只进 1 个、activeElement 掉到 BODY）。key 只能随「行」稳定，
   * 不能随输入内容变。
   */
  const characterKeySeq = useRef(0);
  const makeCharacterKey = useCallback(() => `ch_${characterKeySeq.current++}`, []);
  const [characterKeys, setCharacterKeys] = useState<string[]>([]);
  /**
   * 新增伏笔行的稳定 React key（Patch v4.84 / P2-9）。
   *
   * 空白新伏笔行的 ``thread_id`` 都是空串，原来用 ``key={`${thread_id}-${index}`}``：
   * 删除中间任意一行时，索引顺移会让后面行的 key 全部变化，React 卸载重建整行，
   * 正在输入的内容与焦点随之错位。沿用角色行的做法，key 只随「行」稳定。
   */
  const threadKeySeq = useRef(0);
  const makeThreadKey = useCallback(() => `th_${threadKeySeq.current++}`, []);
  const [threadKeys, setThreadKeys] = useState<string[]>([]);
  const [newThreads, setNewThreads] = useState<PlotThread[]>([]);
  const [resolvedIds, setResolvedIds] = useState<string[]>([]);

  const [busyAction, setBusyAction] = useState<'refresh' | 'save' | 'confirm' | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [auditFromError, setAuditFromError] = useState<MemoryAuditIssue[] | null>(null);
  const [forceConfirmOpen, setForceConfirmOpen] = useState(false);

  const hydrate = useCallback((next: EpisodeMemoryDraftResponse) => {
    setData(next);
    const { draft } = next;
    setHookTitle(draft.hook_title ?? '');
    setOneLineHook(draft.episode_digest?.one_line_hook ?? '');
    setSummary(draft.episode_digest?.summary ?? '');
    setKeywordsText(joinTags(draft.episode_digest?.keywords ?? []));
    setPresentText(joinTags(draft.episode_digest?.characters_present ?? []));
    const nextCharacters = (draft.character_updates ?? []).map((item) => ({
      ...item,
      aliases: [...item.aliases],
    }));
    setCharacters(nextCharacters);
    // 每次水合都重新发一批 key：行是全新的，旧 key 不该复用。
    setCharacterKeys(nextCharacters.map(() => makeCharacterKey()));
    const nextThreads = (draft.new_plot_threads ?? []).map((item) => ({ ...item }));
    setNewThreads(nextThreads);
    // 空列表也重置为空数组，避免旧 key 残留。
    setThreadKeys(nextThreads.map(() => makeThreadKey()));
    setResolvedIds([...(draft.resolved_thread_ids ?? [])]);
    setForceConfirmOpen(false);
    setAuditFromError(null);
    // Patch v4.57.1：已确认且体检无错 → 默认折叠；待确认或体检有错 → 默认展开。
    setCollapsed(
      next.memory_status === 'confirmed' &&
        (next.memory_audit?.error_count ?? 0) === 0
    );
  }, [makeCharacterKey, makeThreadKey]);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const resp = await fetchEpisodeMemoryDraft(episodeId);
      hydrate(resp);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [episodeId, hydrate]);

  useEffect(() => {
    void load();
    // Patch v4.72：refreshKey 变化（同话清理重置 S4 / 重跑 S4 完成）时重新拉取，
    // 让卡片同步到最新后端产物；切话时 load 本身已变化，effect 仍只跑一次。
  }, [load, refreshKey]);

  /** 收集当前编辑态为后端草稿更新载荷。 */
  const buildPayload = useCallback(() => {
    if (!data) return null;
    return {
      hook_title: hookTitle,
      episode_digest: {
        episode_no: data.draft.episode_no,
        one_line_hook: oneLineHook,
        summary,
        keywords: splitTags(keywordsText),
        characters_present: splitTags(presentText),
      },
      character_updates: characters,
      new_plot_threads: newThreads,
      resolved_thread_ids: resolvedIds,
    };
  }, [data, hookTitle, oneLineHook, summary, keywordsText, presentText, characters, newThreads, resolvedIds]);

  const auditIssues = useMemo<MemoryAuditIssue[]>(
    () => auditFromError ?? data?.memory_audit?.issues ?? [],
    [auditFromError, data],
  );
  const errorCount = auditFromError ? auditFromError.filter((i) => i.severity === 'error').length : (data?.memory_audit?.error_count ?? 0);
  const warningCount = auditFromError
    ? auditFromError.filter((i) => i.severity === 'warning').length
    : (data?.memory_audit?.warning_count ?? 0);

  const runAction = useCallback(
    async (action: 'refresh' | 'save' | 'confirm', force = false) => {
      if (!data) return;
      setBusyAction(action);
      setNotice(null);
      setActionError(null);
      setAuditFromError(null);
      try {
        if (action === 'refresh') {
          const resp = await refreshEpisodeMemory(episodeId, { use_llm: true, apply_to_bible: false });
          if (resp.memory_draft) {
            await load();
          }
          setNotice('已按当前定稿重新归纳记忆，请复检后再确认入库');
          onCommitted?.();
          return;
        }
        // Patch v4.80：人工新增的伏笔行必须填标题，否则拒绝对后端提交。
        const blankThread = newThreads.findIndex((thread) => !thread.title.trim());
        if (blankThread >= 0) {
          setActionError(`第 ${blankThread + 1} 条「新增伏笔」还没填标题（描述可留空）`);
          return;
        }
        const payload = buildPayload();
        if (!payload) return;
        if (action === 'save') {
          const resp = await saveEpisodeMemoryDraft(episodeId, payload);
          // Patch v4.80：暂存后用水合回填——后端会给新增伏笔分配 tN，卡片要显示
          // 真实 id，否则下次提交还在用空 id（键值也会随 id 抖动）。
          hydrate({
            memory_status: resp.draft.status,
            draft: resp.draft,
            script_modified_since_draft: data.script_modified_since_draft,
            memory_audit: resp.memory_audit,
            open_threads: data.open_threads,
            next_episode_id: data.next_episode_id,
          });
          setNotice('草稿已暂存，体检已按最新编辑重算');
          // 同步刷新目录页的记忆徽标。
          onCommitted?.();
          return;
        }
        // confirm
        const resp = await confirmEpisodeMemory(episodeId, { ...payload, force_ignore_errors: force });
        hydrate({
          memory_status: 'confirmed',
          draft: resp.draft,
          script_modified_since_draft: false,
          memory_audit: resp.memory_audit,
          open_threads: data.open_threads,
          next_episode_id: data.next_episode_id,
        });
        setNotice('记忆已确认入库，story_bible 与后续快照已同步');
        onCommitted?.();
      } catch (err) {
        if (err instanceof MemoryRequestError && err.status === 422) {
          const detail = err.detail as { memory_audit?: { issues?: MemoryAuditIssue[] } } | null;
          setAuditFromError(detail?.memory_audit?.issues ?? []);
          setActionError('体检仍有错误，已拦下入库；可修正后复检，或在下方选择强制入库');
          setForceConfirmOpen(true);
          return;
        }
        setActionError(err instanceof Error ? err.message : String(err));
      } finally {
        setBusyAction(null);
      }
    },
    [data, episodeId, buildPayload, hydrate, load, onCommitted],
  );

  if (loading) {
    return (
      <div className="flex items-center gap-2 rounded-xl border border-slate-200 bg-white p-4 text-xs text-slate-500">
        <Loader2 className="w-4 h-4 animate-spin" />
        正在加载记忆确认卡…
      </div>
    );
  }
  if (loadError || !data) {
    return (
      <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-xs text-red-700">
        记忆确认卡加载失败：{loadError ?? '未知错误'}
      </div>
    );
  }

  const { draft, memory_status: status, script_modified_since_draft: stale, next_episode_id: nextId } = data;
  const inputCls =
    'w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-400 focus:outline-none focus:ring-1 focus:ring-blue-200';
  const labelCls = 'block text-[11px] font-medium text-slate-500 mb-1';

  const updateCharacter = (index: number, patch: Partial<CharacterProfile>) => {
    setCharacters((prev) => prev.map((item, i) => (i === index ? { ...item, ...patch } : item)));
  };
  const addCharacter = () => {
    setCharacters((prev) => [
      ...prev,
      {
        name: '',
        aliases: [],
        visual_traits: '',
        current_status: '',
        first_seen_ep: draft.episode_no,
        last_seen_ep: draft.episode_no,
        gender: 'unknown',
      },
    ]);
    setCharacterKeys((prev) => [...prev, makeCharacterKey()]);
  };
  const removeCharacter = (index: number) => {
    setCharacters((prev) => prev.filter((_, i) => i !== index));
    setCharacterKeys((prev) => prev.filter((_, i) => i !== index));
  };

  const updateThread = (index: number, patch: Partial<PlotThread>) => {
    setNewThreads((prev) => prev.map((item, i) => (i === index ? { ...item, ...patch } : item)));
  };
  /**
   * Patch v4.80：人工给「本话新增伏笔」加一条 / 删一条。
   *
   * 这张卡原先只能改标题与描述，AI 判错的伏笔删不掉、漏掉的补不进。
   * 草稿里的 ``new_plot_threads`` 就是全量待入库列表：删掉＝这条不写进记忆库，
   * 加一条＝入库时按 ``thread_id`` 追加。id 留空交给后端分配下一个空闲 ``tN``
   * （前端自己编号会撞上库里已占的 tN，把别人的伏笔改掉）。
   */
  const addThread = () => {
    setNewThreads((prev) => [
      ...prev,
      {
        thread_id: '',
        title: '',
        description: '',
        introduced_ep: data?.draft.episode_no ?? 0,
        status: 'open',
      },
    ]);
    setThreadKeys((prev) => [...prev, makeThreadKey()]);
  };
  const removeThread = (index: number) => {
    setNewThreads((prev) => prev.filter((_, i) => i !== index));
    setThreadKeys((prev) => prev.filter((_, i) => i !== index));
  };
  const toggleResolved = (threadId: string) => {
    setResolvedIds((prev) =>
      prev.includes(threadId) ? prev.filter((id) => id !== threadId) : [...prev, threadId],
    );
  };

  return (
    <section className="rounded-xl border border-slate-200 bg-white shadow-sm">
      {/* 头部（折叠态也可见） */}
      <header className="flex items-center justify-between gap-3 border-b border-slate-100 px-4 py-3">
        <button
          type="button"
          onClick={() => setCollapsed((v) => !v)}
          className="flex items-center gap-2 text-left cursor-pointer"
        >
          {collapsed ? <ChevronRight className="w-4 h-4 text-slate-400" /> : <ChevronDown className="w-4 h-4 text-slate-400" />}
          <ShieldCheck className="w-4 h-4 text-blue-600" />
          <span className="text-sm font-semibold text-slate-900">单话记忆确认卡</span>
          <span className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${STATUS_STYLES[status]}`}>
            {STATUS_LABELS[status]}
          </span>
          {stale ? (
            <span className="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] text-amber-700">
              剧本已改动，草稿待重算
            </span>
          ) : null}
        </button>
        <div className="flex items-center gap-2">
          {nextId && onNavigateNext ? (
            <button
              type="button"
              onClick={() => onNavigateNext(nextId)}
              className="rounded-lg border border-slate-200 px-2.5 py-1.5 text-[11px] font-medium text-slate-600 hover:bg-slate-50 transition-colors cursor-pointer"
            >
              下一话确认 →
            </button>
          ) : null}
        </div>
      </header>

      {!collapsed ? (
        <div className="space-y-4 px-4 py-4">
          <AuditBanner issues={auditIssues} errorCount={errorCount} warningCount={warningCount} />

          {notice ? (
            <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
              {notice}
            </div>
          ) : null}
          {actionError ? (
            <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
              {actionError}
            </div>
          ) : null}

          {/* 详摘编辑 */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div>
              <label className={labelCls}>hook 标题</label>
              <input className={inputCls} value={hookTitle} onChange={(e) => setHookTitle(e.target.value)} />
            </div>
            <div>
              <label className={labelCls}>一句话钩子</label>
              <input className={inputCls} value={oneLineHook} onChange={(e) => setOneLineHook(e.target.value)} />
            </div>
            <div className="md:col-span-2">
              <label className={labelCls}>本话摘要</label>
              <textarea
                className={`${inputCls} min-h-[72px] resize-y`}
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
              />
            </div>
            <div>
              <label className={labelCls}>关键词（逗号 / 顿号分隔）</label>
              <input className={inputCls} value={keywordsText} onChange={(e) => setKeywordsText(e.target.value)} />
            </div>
            <div>
              <label className={labelCls}>出场具名角色（逗号 / 顿号分隔）</label>
              <input className={inputCls} value={presentText} onChange={(e) => setPresentText(e.target.value)} />
            </div>
          </div>

          {/* 角色档案 */}
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <h4 className="text-xs font-semibold text-slate-700">角色档案（{characters.length}）</h4>
              <button
                type="button"
                onClick={addCharacter}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50 transition-colors cursor-pointer"
              >
                <Plus className="w-3.5 h-3.5" /> 新增角色
              </button>
            </div>
            <div className="space-y-2">
              {characters.map((character, index) => (
                <div key={characterKeys[index] ?? `fallback-${index}`} className="rounded-lg border border-slate-200 bg-slate-50/60 p-2.5 space-y-2">
                  <div className="grid grid-cols-12 gap-2">
                    <input
                      className={`${inputCls} col-span-4`}
                      placeholder="角色主名"
                      value={character.name}
                      onChange={(e) => updateCharacter(index, { name: e.target.value })}
                    />
                    <select
                      className={`${inputCls} col-span-2`}
                      value={character.gender ?? 'unknown'}
                      onChange={(e) => updateCharacter(index, { gender: e.target.value as Gender })}
                    >
                      {(Object.keys(GENDER_LABELS) as Gender[]).map((g) => (
                        <option key={g} value={g}>
                          {GENDER_LABELS[g]}
                        </option>
                      ))}
                    </select>
                    <input
                      className={`${inputCls} col-span-5`}
                      placeholder="别名（逗号分隔）"
                      value={joinTags(character.aliases)}
                      onChange={(e) => updateCharacter(index, { aliases: splitTags(e.target.value) })}
                    />
                    <button
                      type="button"
                      onClick={() => removeCharacter(index)}
                      className="col-span-1 inline-flex items-center justify-center rounded-lg border border-red-200 text-red-600 hover:bg-red-50 transition-colors cursor-pointer"
                      aria-label="删除角色"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                  <input
                    className={inputCls}
                    placeholder="固有外貌锚点（不要写临时伪装 / 乔装）"
                    value={character.visual_traits}
                    onChange={(e) => updateCharacter(index, { visual_traits: e.target.value })}
                  />
                  <input
                    className={inputCls}
                    placeholder="当前状态（临时处境 / 伪装写这里）"
                    value={character.current_status}
                    onChange={(e) => updateCharacter(index, { current_status: e.target.value })}
                  />
                </div>
              ))}
            </div>
          </div>

          {/* 伏笔：本话新增（可增删）+ 开放伏笔解决勾选 */}
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <h4 className="text-xs font-semibold text-slate-700">
                伏笔推进
                <span className="ml-1.5 font-normal text-slate-400">本话新增（可增删）</span>
              </h4>
              <button
                type="button"
                onClick={addThread}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-300 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50 transition-colors cursor-pointer"
                title="AI 漏掉的伏笔可以在这补一条；标题必填，描述可留空"
              >
                <Plus className="w-3 h-3" />
                新增伏笔
              </button>
            </div>
            {newThreads.length > 0 ? (
              <div className="space-y-2">
                {newThreads.map((thread, index) => (
                  <div key={threadKeys[index] ?? `th-fallback-${index}`} className="grid grid-cols-12 gap-2">
                    <input
                      className={`${inputCls} col-span-3`}
                      placeholder="伏笔标题（必填）"
                      value={thread.title}
                      onChange={(e) => updateThread(index, { title: e.target.value })}
                    />
                    <input
                      className={`${inputCls} col-span-8`}
                      placeholder="伏笔描述（可留空）"
                      value={thread.description}
                      onChange={(e) => updateThread(index, { description: e.target.value })}
                    />
                    <button
                      type="button"
                      onClick={() => removeThread(index)}
                      className="col-span-1 inline-flex items-center justify-center rounded-lg border border-red-200 text-red-600 hover:bg-red-50 transition-colors cursor-pointer"
                      aria-label="删除伏笔"
                      title="AI 理解错了？删掉就不会写进记忆库"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-[11px] text-slate-400">
                本话无新增伏笔（AI 认定的都删掉了，或本话确实没有新伏笔）。
              </p>
            )}
            {status === 'confirmed' ? (
              <p className="text-[11px] text-amber-700">
                这一话的记忆已经入过库：这里删掉的伏笔仍在「跨话记忆库」里，删只是不再重复提交；
                要清库到「跨话记忆库与伏笔」处理。
              </p>
            ) : null}
            {data.open_threads.length > 0 ? (
              <div className="rounded-lg border border-slate-200 p-2.5 space-y-1.5">
                <p className="text-[11px] font-medium text-slate-500">勾选在本话解决的开放伏笔</p>
                {data.open_threads.map((thread) => (
                  <label key={thread.thread_id} className="flex items-center gap-2 text-xs text-slate-700 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={resolvedIds.includes(thread.thread_id)}
                      onChange={() => toggleResolved(thread.thread_id)}
                      className="rounded border-slate-300 text-blue-600 focus:ring-blue-200"
                    />
                    <span className="font-mono text-[10px] text-slate-400">{thread.thread_id}</span>
                    <span>{thread.title}</span>
                  </label>
                ))}
              </div>
            ) : null}
          </div>

          {/* 422 强制入库二次确认条（替代 window.confirm） */}
          {forceConfirmOpen ? (
            <div className="rounded-lg border border-red-300 bg-red-50 p-3 space-y-2">
              <p className="text-xs font-semibold text-red-700">强制入库确认</p>
              <p className="text-xs text-red-600">
                体检错误仍存在。强制入库会把当前记忆写入 story_bible 与快照，并放行下一话闸门，确认要继续吗？
              </p>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={busyAction === 'confirm'}
                  onClick={() => void runAction('confirm', true)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-red-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-red-700 transition-colors disabled:opacity-50 cursor-pointer"
                >
                  {busyAction === 'confirm' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <ShieldCheck className="w-3.5 h-3.5" />}
                  仍要强制入库
                </button>
                <button
                  type="button"
                  onClick={() => setForceConfirmOpen(false)}
                  className="rounded-lg border border-slate-200 px-3 py-1.5 text-xs text-slate-600 hover:bg-white transition-colors cursor-pointer"
                >
                  取消，回去修正
                </button>
              </div>
            </div>
          ) : null}

          {/* 动作条 */}
          <div className="flex flex-wrap items-center gap-2 border-t border-slate-100 pt-3">
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => void runAction('refresh')}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 transition-colors disabled:opacity-50 cursor-pointer"
            >
              {busyAction === 'refresh' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
              重新归纳
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => void runAction('save')}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 transition-colors disabled:opacity-50 cursor-pointer"
            >
              {busyAction === 'save' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
              暂存复检
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => void runAction('confirm')}
              className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white hover:bg-blue-700 transition-colors disabled:opacity-50 cursor-pointer"
            >
              {busyAction === 'confirm' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <CheckCircle2 className="w-3.5 h-3.5" />}
              确认入库
            </button>
            <span className="ml-auto text-[10px] text-slate-400">
              基线 {draft.base_source} · {draft.confirmed_by ? `确认人 ${draft.confirmed_by}` : '尚未确认'}
            </span>
          </div>
        </div>
      ) : null}
    </section>
  );
};

export default MemoryConfirmCard;
