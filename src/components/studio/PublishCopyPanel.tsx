/**
 * Patch v4.67：单话「AI 发布文案」面板。
 *
 * 发布文案是**发布阶段**的交付物，**不参与渲染链路**：它既不影响 S4~S7 的
 * 任何产物，也不因为缺失就让审核台报错。本面板只做三件事：
 *   1. 按需调后端生成 / 重新生成发布文案（标题 + 简介 + 标签）；
 *   2. 人工编辑后保存（标签不足 4 个时**阻止保存**，与后端硬下限一致）；
 *   3. 一键复制（标题 / 简介 / # 标签 / 全套），格式与后端导出文本一致。
 *
 * 与「单话记忆确认卡」同风格：组件自己调 `studioApi`、自己管编辑态，
 * 生成 / 保存成功后通过 `onCommitted` 通知父级刷新话次状态。
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  Check,
  Copy,
  Download,
  Image as ImageIcon,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Sparkles,
  X,
} from 'lucide-react';
import type { EpisodeItem, EpisodePublishCopy } from '../../types/studio';
import {
  episodePublishCoverDownloadUrl,
  fetchEpisodePublishCopy,
  fetchEpisodePublishCovers,
  generateEpisodePublishCopy,
  generateEpisodePublishCovers,
  saveEpisodePublishCopy,
  type PublishCoverOrientation,
  type PublishCoverVariant,
} from '../../api/studioApi';

/** 后端硬下限：发布标签至少 4 个（对齐 core/publish_copy.py 的 MIN_TAG_COUNT）。 */
const MIN_TAG_COUNT = 4;
/** 后端硬上限：发布标签最多 8 个（对齐 MAX_TAG_COUNT）。 */
const MAX_TAG_COUNT = 8;
/** 单个标签的字数区间（不含前导 #）。 */
const MIN_TAG_LENGTH = 2;
const MAX_TAG_LENGTH = 8;
/** 成对包裹的引号 / 书名号（对齐后端 _WRAPPING_QUOTES）。 */
const WRAPPING_QUOTES = '"\'“”‘’《》「」『』';

export interface PublishCopyPanelProps {
  /** 当前话次（面板据此判断有没有 Stage 4 剧本）。 */
  episode: EpisodeItem;
  /** 生成 / 保存成功后通知父级刷新话次状态（让别处也能看到最新 publish_copy）。 */
  onCommitted?: () => void;
  /** 导出发布文案纯文本（复用既有导出通道）。 */
  onExportPublishText?: (episodeId: string) => void;
}

/** 剥掉首尾成对包裹的引号 / 书名号（对齐后端 _strip_wrapping_quotes）。 */
function stripWrappingQuotes(text: string): string {
  let value = text.trim();
  while (
    value.length >= 2 &&
    WRAPPING_QUOTES.includes(value[0]) &&
    WRAPPING_QUOTES.includes(value[value.length - 1])
  ) {
    value = value.slice(1, -1).trim();
  }
  return value;
}

/** 单条标签清洗：剥前导 #、去空白、去包裹引号、超长截断（对齐后端 normalize_tags）。 */
export function normalizePublishTag(raw: string): string {
  let value = raw.trim().replace(/^#+\s*/, '');
  value = value.replace(/\s+/g, '');
  value = stripWrappingQuotes(value);
  value = value.replace(/^#+\s*/, '');
  if (value.length > MAX_TAG_LENGTH) value = value.slice(0, MAX_TAG_LENGTH);
  return value;
}

/** 整组标签清洗：逐条清洗 + 大小写不敏感去重保序 + 截到上限。 */
export function normalizePublishTags(raw: string[]): string[] {
  const items: string[] = [];
  for (const entry of raw) {
    const value = normalizePublishTag(entry);
    if (!value || value.length < MIN_TAG_LENGTH) continue;
    if (items.some((item) => item.toLowerCase() === value.toLowerCase())) continue;
    items.push(value);
    if (items.length >= MAX_TAG_COUNT) break;
  }
  return items;
}

/** 复制到剪贴板：优先 Clipboard API，失败退回 execCommand 兜底。 */
async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* 继续走兜底方案 */
  }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

export const PublishCopyPanel: React.FC<PublishCopyPanelProps> = ({
  episode,
  onCommitted,
  onExportPublishText,
}) => {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  /** 后端已保存的那份（null = 还没生成过）。 */
  const [saved, setSaved] = useState<EpisodePublishCopy | null>(null);
  /** 本地编辑态。 */
  const [title, setTitle] = useState('');
  const [summary, setSummary] = useState('');
  const [tags, setTags] = useState<string[]>([]);
  const [tagDraft, setTagDraft] = useState('');
  const [busy, setBusy] = useState<'generate' | 'save' | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  /** 刚复制完的按钮（用于「已复制」反馈）。 */
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  /** Patch v4.71：两版发布封面（null=还没生成过）。 */
  const [covers, setCovers] = useState<{
    portrait: PublishCoverVariant | null;
    landscape: PublishCoverVariant | null;
  }>({ portrait: null, landscape: null });
  const [coverBusy, setCoverBusy] = useState(false);
  const [coverWarning, setCoverWarning] = useState<string | null>(null);
  /** Patch v4.74：作品级封面排版改过，现有 PNG 还是旧版式。 */
  const [coverLayoutStale, setCoverLayoutStale] = useState(false);
  /**
   * Patch v4.71 收口：当前缩略图/下载链接对应的标题。
   *
   * 后端每版封面都是「某个标题的快照」，标题一旦改过，旧图就直接过期。
   * 用它和已保存标题比对，才能拦住「改了标题还去下载旧封面」这种防呆漏洞。
   */
  const [coverTitle, setCoverTitle] = useState<string | null>(null);

  const hydrate = useCallback((copy: EpisodePublishCopy | null) => {
    setSaved(copy);
    setTitle(copy?.title ?? '');
    setSummary(copy?.summary ?? '');
    setTags(copy?.tags ?? []);
    setTagDraft('');
  }, []);

  // 切换话次 / 重新进入审核台时重新拉一次，保证看到的是后端最新版本。
  useEffect(() => {
    let alive = true;
    setLoading(true);
    setLoadError(null);
    setActionError(null);
    setNotice(null);
    fetchEpisodePublishCopy(episode.episode_id)
      .then((res) => {
        if (!alive) return;
        hydrate(res.publish_copy ?? null);
      })
      .catch((err) => {
        if (!alive) return;
        // 读取失败时降级用话次列表里带来的那份，别让整块面板崩掉。
        hydrate(episode.publish_copy ?? null);
        setLoadError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    // Patch v4.71：封面图是独立产物，读取失败不能让文案面板报错。
    setCovers({ portrait: null, landscape: null });
    setCoverWarning(null);
    setCoverTitle(null);
    setCoverLayoutStale(false);
    fetchEpisodePublishCovers(episode.episode_id)
      .then((res) => {
        if (!alive) return;
        setCovers(res.covers);
        setCoverTitle(res.title ?? null);
        setCoverLayoutStale(Boolean(res.layout_stale));
      })
      .catch(() => {
        /* 忽略：没生成过封面是常态 */
      });
    return () => {
      alive = false;
    };
  }, [episode.episode_id, hydrate]);

  /** 本话有没有 Stage 4 剧本（沿用既有信号：beats 非空 或 S4 阶段已完成）。 */
  const hasScript = useMemo(
    () =>
      episode.beats.length > 0 ||
      episode.stages.some((stage) => stage.id === 's4_scriptwriter' && stage.status === 'done'),
    [episode.beats.length, episode.stages],
  );

  const handleGenerate = useCallback(async () => {
    setBusy('generate');
    setActionError(null);
    setNotice(null);
    try {
      const res = await generateEpisodePublishCopy(episode.episode_id);
      hydrate(res.publish_copy ?? null);
      setNotice('已生成新的发布文案');
      onCommitted?.();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }, [episode.episode_id, hydrate, onCommitted]);

  const handleSave = useCallback(async () => {
    // 保存前按后端同一套规则清洗标签，不足 4 个直接拦下（后端也会 400）。
    const cleanTags = normalizePublishTags(tags);
    if (cleanTags.length < MIN_TAG_COUNT) {
      setActionError(`发布标签至少保留 ${MIN_TAG_COUNT} 个（当前 ${cleanTags.length} 个）`);
      return;
    }
    setBusy('save');
    setActionError(null);
    setNotice(null);
    try {
      const res = await saveEpisodePublishCopy(episode.episode_id, {
        title: title.trim(),
        summary: summary.trim(),
        tags: cleanTags,
      });
      hydrate(res.publish_copy ?? null);
      setNotice('发布文案已保存');
      onCommitted?.();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }, [episode.episode_id, hydrate, onCommitted, summary, tags, title]);

  /** Patch v4.71：用已确认的发布标题生成竖屏 + 横屏两版成品封面。 */
  const handleGenerateCovers = useCallback(async () => {
    setCoverBusy(true);
    setActionError(null);
    setNotice(null);
    setCoverWarning(null);
    try {
      const res = await generateEpisodePublishCovers(episode.episode_id, {
        orientation: 'both',
      });
      setCovers(res.covers);
      setCoverTitle(res.title ?? null);
      setCoverWarning(res.warning ?? null);
      setCoverLayoutStale(false);
      const count = [res.covers.portrait, res.covers.landscape].filter(Boolean).length;
      setNotice(`已生成 ${count} 版发布封面`);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setCoverBusy(false);
    }
  }, [episode.episode_id]);

  /**
   * Patch v4.71 收口：封面有效性与标题的一致性判断。
   *
   * ``titleDirty``：输入框里有没保存的修改（后端只会用已保存标题出图）。
   * ``coverStale``：画面上摆着的封面是旧标题快照——既不能拿去下载，
   * 也不能拿它继续复用，必须先重新生成。
   */
  const savedTitle = (saved?.title ?? '').trim();
  const titleDirty = title.trim() !== savedTitle;
  const hasCovers = Boolean(covers.portrait || covers.landscape);
  const coverStale = hasCovers && (coverTitle === null || coverTitle !== savedTitle || titleDirty);

  const handleAddTag = useCallback(() => {
    const value = normalizePublishTag(tagDraft);
    if (!value) {
      setActionError('标签不能为空');
      return;
    }
    if (value.length < MIN_TAG_LENGTH) {
      setActionError(`标签至少 ${MIN_TAG_LENGTH} 个字`);
      return;
    }
    if (tags.length >= MAX_TAG_COUNT) {
      setActionError(`标签最多 ${MAX_TAG_COUNT} 个`);
      return;
    }
    if (tags.some((tag) => tag.toLowerCase() === value.toLowerCase())) {
      setActionError('标签已存在');
      return;
    }
    setTags((prev) => [...prev, value]);
    setTagDraft('');
    setActionError(null);
  }, [tagDraft, tags]);

  const removeTag = useCallback((index: number) => {
    setTags((prev) => prev.filter((_, i) => i !== index));
  }, []);

  /** 「#tag1 #tag2」格式（空格分隔）。 */
  const tagsText = useMemo(() => tags.map((tag) => `#${tag}`).join(' '), [tags]);
  /** 全套文案：标题 + 空行 + 简介 + 空行 + # 标签行（与后端导出文本一致）。 */
  const fullText = useMemo(() => {
    const blocks = [title.trim(), '', summary.trim(), '', tagsText];
    return `${blocks.join('\n').trim()}\n`;
  }, [summary, tagsText, title]);

  const handleCopy = useCallback(async (key: string, text: string, label: string) => {
    const ok = await copyToClipboard(text);
    if (!ok) {
      setActionError('复制失败：浏览器拒绝了剪贴板访问，请手动选中内容复制');
      return;
    }
    setCopiedKey(key);
    setNotice(`已复制${label}`);
    window.setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 2000);
  }, []);

  const inputCls =
    'w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-400 focus:outline-none focus:ring-1 focus:ring-blue-200';
  const labelCls = 'block text-[11px] font-medium text-slate-500 mb-1';
  const ghostBtnCls =
    'inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-[11px] font-medium text-slate-700 hover:bg-slate-50 transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer';
  const primaryBtnCls =
    'inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white hover:bg-blue-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer';

  const renderCopyButton = (key: string, label: string, onClick: () => void) => (
    <button type="button" onClick={onClick} className={ghostBtnCls}>
      {copiedKey === key ? <Check className="w-3.5 h-3.5 text-emerald-600" /> : <Copy className="w-3.5 h-3.5" />}
      {copiedKey === key ? '已复制' : label}
    </button>
  );

  return (
    <section className="rounded-xl border border-slate-200 bg-white shadow-sm">
      <header className="flex items-center justify-between gap-3 border-b border-slate-100 px-4 py-3">
        <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
          <Sparkles className="w-4 h-4 text-blue-600" />
          AI 发布文案
        </div>
        <span className="text-[11px] text-slate-400">
          {saved ? (saved.edited_by_user ? '人工稿' : 'AI 稿') : '尚未生成'}
        </span>
      </header>

      <div className="space-y-3 px-4 py-4">
        {loading ? (
          <div className="flex items-center gap-2 text-xs text-slate-500">
            <Loader2 className="w-4 h-4 animate-spin" />
            正在加载发布文案…
          </div>
        ) : null}

        {loadError ? (
          <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
            发布文案读取失败：{loadError}
          </div>
        ) : null}

        {notice ? (
          <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
            {notice}
          </div>
        ) : null}

        {actionError ? (
          <div className="flex items-start gap-1.5 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
            <AlertCircle className="w-3.5 h-3.5 mt-px shrink-0" />
            <span>{actionError}</span>
          </div>
        ) : null}

        {/* 还没生成过：引导 + 生成入口 */}
        {!loading && !saved ? (
          <div className="space-y-2 rounded-lg border border-slate-200 bg-slate-50 p-3">
            <p className="text-xs leading-relaxed text-slate-600">
              这一话还没有发布文案。AI 会基于本话已定稿的剧本提炼发布标题、含开头钩子与结尾关注钩子的介绍文案，
              以及一组发布标签；生成后可直接复制到发布平台，也可以在下面手动改。
            </p>
            {!hasScript ? (
              <p className="text-[11px] text-amber-700">请先生成剧本：本话还没有 Stage 4 解说稿，AI 没有可提炼的素材。</p>
            ) : null}
            <button
              type="button"
              disabled={busy !== null || !hasScript}
              onClick={() => void handleGenerate()}
              className={primaryBtnCls}
            >
              {busy === 'generate' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Sparkles className="w-3.5 h-3.5" />}
              AI 生成发布文案
            </button>
          </div>
        ) : null}

        {/* 已有文案：可编辑 + 复制 */}
        {!loading && saved ? (
          <div className="space-y-3">
            {/* 发布标题 */}
            <div>
              <div className="flex items-center justify-between">
                <label className={labelCls}>发布标题</label>
                <span className="text-[11px] text-slate-400">
                  {title.length} 字（建议 12~26 字）
                </span>
              </div>
              <input
                className={inputCls}
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="发布标题"
              />
            </div>

            {/* 介绍文案 */}
            <div>
              <div className="flex items-center justify-between">
                <label className={labelCls}>介绍文案（含钩子）</label>
                <span className="text-[11px] text-slate-400">{summary.length} 字</span>
              </div>
              <textarea
                className={`${inputCls} min-h-[120px] resize-y`}
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
                placeholder="开头钩子 + 剧情简介 + 结尾关注钩子"
              />
            </div>

            {/* 发布标签 */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label className={labelCls}>发布标签（至少 {MIN_TAG_COUNT} 个）</label>
                <span className="text-[11px] text-slate-400">
                  {tags.length} / {MAX_TAG_COUNT}
                </span>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {tags.map((tag, index) => (
                  <span
                    key={`${tag}-${index}`}
                    className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-1 text-[11px] text-slate-700"
                  >
                    #{tag}
                    <button
                      type="button"
                      onClick={() => removeTag(index)}
                      aria-label={`删除标签 ${tag}`}
                      className="text-slate-400 transition-colors hover:text-red-500 cursor-pointer"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </span>
                ))}
                {tags.length === 0 ? (
                  <span className="text-[11px] text-slate-400">还没有标签</span>
                ) : null}
              </div>
              <div className="flex items-center gap-2">
                <input
                  className={`${inputCls} min-w-0 flex-1`}
                  value={tagDraft}
                  onChange={(e) => setTagDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      handleAddTag();
                    }
                  }}
                  placeholder="新增标签（不带 #）"
                />
                <button type="button" onClick={handleAddTag} className={ghostBtnCls}>
                  <Plus className="w-3.5 h-3.5" />
                  添加
                </button>
              </div>
              {tags.length < MIN_TAG_COUNT ? (
                <p className="text-[11px] text-amber-700">
                  还差 {MIN_TAG_COUNT - tags.length} 个标签才能保存（后端要求至少保留 {MIN_TAG_COUNT} 个）。
                </p>
              ) : null}
            </div>

            {/* 快捷操作 */}
            <div className="flex flex-wrap items-center gap-2 border-t border-slate-100 pt-3">
              <button
                type="button"
                disabled={busy !== null || !hasScript}
                onClick={() => void handleGenerate()}
                className={ghostBtnCls}
              >
                {busy === 'generate' ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <RefreshCw className="w-3.5 h-3.5" />
                )}
                AI 重新生成
              </button>
              <button
                type="button"
                disabled={busy !== null || tags.length < MIN_TAG_COUNT}
                onClick={() => void handleSave()}
                className={primaryBtnCls}
              >
                {busy === 'save' ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                保存修改
              </button>
              {renderCopyButton('title', '复制标题', () => void handleCopy('title', title.trim(), '发布标题'))}
              {renderCopyButton('summary', '复制简介', () => void handleCopy('summary', summary.trim(), '介绍文案'))}
              {renderCopyButton('tags', '复制 #标签', () => void handleCopy('tags', tagsText, '发布标签'))}
              {renderCopyButton('all', '复制全套发布文案', () => void handleCopy('all', fullText, '全套发布文案'))}
              {onExportPublishText ? (
                <button
                  type="button"
                  onClick={() => onExportPublishText(episode.episode_id)}
                  className={ghostBtnCls}
                >
                  <Download className="w-3.5 h-3.5" />
                  下载 .txt
                </button>
              ) : null}
            </div>

            {/* Patch v4.71：发布成品封面（竖屏 1080×1920 / 横屏 1920×1080） */}
            <div className="space-y-2 rounded-lg border border-slate-200 bg-slate-50/70 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[11px] font-medium text-slate-600">发布封面图</span>
                <span className="text-[11px] text-slate-400">
                  竖屏 1080×1920 · 横屏 1920×1080
                </span>
              </div>
              <p className="text-[11px] leading-relaxed text-slate-500">
                用**已保存**的发布标题叠在作品封页底图上，竖版与横版各取自己画幅的底图；
                某一画幅没上传底图就跳过那一版，绝不拿一张硬裁成两版。
                文字位置与字号在「作品封页与结尾片包 → 封面文字排版 → 发布成品封面」里调整。
              </p>
              {coverLayoutStale ? (
                <p className="text-[11px] text-amber-700">
                  封面文字排版（位置 / 字号）已在作品设置里更新，当前封面还是旧版式，请重新生成。
                </p>
              ) : null}
              {titleDirty ? (
                <p className="text-[11px] text-amber-700">
                  当前标题有未保存修改：请先点「保存修改」，封面图才会用确认后的标题。
                </p>
              ) : null}
              {coverStale ? (
                <p className="text-[11px] text-amber-700">
                  标题已修改，当前封面已过期，请重新生成。
                  {coverTitle ? `（画面上这版对应「${coverTitle}」）` : ''}
                </p>
              ) : null}
              {coverWarning ? (
                <p className="text-[11px] text-amber-700">{coverWarning}</p>
              ) : null}
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={coverBusy || savedTitle === '' || titleDirty}
                  onClick={() => void handleGenerateCovers()}
                  className={primaryBtnCls}
                  title={
                    savedTitle === ''
                      ? '请先保存本话发布标题'
                      : titleDirty
                        ? '标题有未保存修改：请先点「保存修改」，否则封面会和标题对不上'
                        : '按已保存标题生成两版封面'
                  }
                >
                  {coverBusy ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <ImageIcon className="w-3.5 h-3.5" />
                  )}
                  生成双版封面
                </button>
                {(['portrait', 'landscape'] as PublishCoverOrientation[]).map((orientation) =>
                  covers[orientation] ? (
                    coverStale ? (
                      // 旧标题的图按住不给下载：宁可多一次生成，也不让运营发错标题的封面。
                      <span
                        key={orientation}
                        className={`${ghostBtnCls} cursor-not-allowed opacity-50`}
                        title="封面已过期，请按当前标题重新生成后再下载"
                      >
                        <Download className="w-3.5 h-3.5" />
                        下载{orientation === 'portrait' ? '竖版' : '横版'} PNG
                      </span>
                    ) : (
                      <a
                        key={orientation}
                        href={episodePublishCoverDownloadUrl(episode.episode_id, orientation)}
                        className={ghostBtnCls}
                        download
                      >
                        <Download className="w-3.5 h-3.5" />
                        下载{orientation === 'portrait' ? '竖版' : '横版'} PNG
                      </a>
                    )
                  ) : null,
                )}
              </div>
              {(covers.portrait || covers.landscape) && (
                <div className="flex flex-wrap items-start gap-3 pt-1">
                  {(['portrait', 'landscape'] as PublishCoverOrientation[]).map((orientation) => {
                    const cover = covers[orientation];
                    if (!cover) return null;
                    return (
                      <figure key={orientation} className="space-y-1">
                        <img
                          src={cover.url}
                          alt={orientation === 'portrait' ? '竖版发布封面' : '横版发布封面'}
                          className="h-40 w-auto rounded-md border border-slate-200"
                        />
                        <figcaption className="text-[10px] text-slate-400">
                          {cover.width}×{cover.height}
                        </figcaption>
                      </figure>
                    );
                  })}
                </div>
              )}
            </div>

            <p className="text-[10px] text-slate-400">
              {saved.model ? `模型 ${saved.model}` : '模型未记录'}
              {saved.generated_at ? ` · 生成于 ${saved.generated_at}` : ''}
              {saved.edited_by_user ? ' · 已人工编辑，后端自动生成不会覆盖' : ''}
            </p>
          </div>
        ) : null}
      </div>
    </section>
  );
};

export default PublishCopyPanel;
