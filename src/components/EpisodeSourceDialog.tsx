/**
 * Patch v4.75：单话「导入素材」弹窗。
 *
 * 用途：把某一话的原始图片（本地目录或 ZIP）导进流水线，让源站锁定 /
 * 付费的话次也能跑。导入**只做 Stage 1**——把图落到 ``01_raw/`` 并把 S1 标完成，
 * 之后的 S2~S7 由用户自己点（不自动开跑）。
 *
 * 交互顺序刻意做成「先预检、再落盘」：预检只回报张数与分辨率，不写任何文件；
 * 用户看清楚「导进来的是 57 张、宽 800」之后再确认，避免把整部下载目录误塞进
 * 一话里。已有素材时必须显式勾「覆盖」才会替换。
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  FileArchive,
  FolderOpen,
  Loader2,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import type { EpisodeItem, EpisodeSourceImportResult } from '../types/studio';
import {
  deleteEpisodeSource,
  importEpisodeSource,
  uploadEpisodeSourceZip,
} from '../api/studioApi';

interface EpisodeSourceDialogProps {
  seriesId: string;
  episode: EpisodeItem;
  onClose: () => void;
  /** 导入 / 删除成功后回调（父级用它刷新作品数据）。 */
  onChanged?: () => void | Promise<void>;
}

function formatBytes(bytes: number): string {
  if (!bytes) return '—';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = bytes;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(value >= 100 || index === 0 ? 0 : 1)} ${units[index]}`;
}

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('读取所选文件失败'));
    reader.onload = () => {
      const result = String(reader.result ?? '');
      const comma = result.indexOf(',');
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.readAsDataURL(file);
  });
}

export const EpisodeSourceDialog: React.FC<EpisodeSourceDialogProps> = ({
  seriesId,
  episode,
  onClose,
  onChanged,
}) => {
  const [path, setPath] = useState('');
  const [zipFile, setZipFile] = useState<File | null>(null);
  const [overwrite, setOverwrite] = useState(false);
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<EpisodeSourceImportResult | null>(null);
  const [imported, setImported] = useState<EpisodeSourceImportResult | null>(null);
  const [error, setError] = useState('');
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const hasSource = episode.source_type === 'manual';
  // 覆盖导入会让旧素材整目录消失，勾选框只在「已有素材」时才有意义。
  const needOverwrite = hasSource && !imported;
  const canRun = useMemo(
    () => !busy && (path.trim().length > 0 || zipFile !== null),
    [busy, path, zipFile],
  );

  useEffect(() => {
    // 换了话次来源就作废上一次的预检结果，避免状态张冠李戴。
    setPreview(null);
    setImported(null);
    setError('');
  }, [path, zipFile]);

  const call = async (dryRun: boolean) => {
    if (zipFile) {
      const contentBase64 = await readFileAsBase64(zipFile);
      return uploadEpisodeSourceZip(seriesId, episode.episode_no, {
        filename: zipFile.name,
        contentBase64,
        dryRun,
        overwrite: overwrite || imported !== null,
      });
    }
    return importEpisodeSource(seriesId, episode.episode_no, {
      path: path.trim(),
      dryRun,
      overwrite: overwrite || imported !== null,
    });
  };

  const handlePreview = async () => {
    if (!canRun) return;
    setBusy(true);
    setError('');
    setImported(null);
    try {
      setPreview(await call(true));
    } catch (err) {
      setPreview(null);
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleImport = async () => {
    if (!canRun) return;
    setBusy(true);
    setError('');
    try {
      const result = await call(false);
      setImported(result);
      setPreview(result);
      await onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    setBusy(true);
    setError('');
    try {
      await deleteEpisodeSource(seriesId, episode.episode_no);
      setImported(null);
      setPreview(null);
      await onChanged?.();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const shown = preview;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-[1px] p-4"
      role="dialog"
      aria-modal="true"
      aria-label={`导入第 ${episode.episode_no} 话素材`}
      onClick={() => {
        if (!busy) onClose();
      }}
    >
      <div
        className="w-full max-w-xl max-h-[85vh] flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xl"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="flex shrink-0 items-start gap-2 border-b border-slate-100 px-4 py-3">
          <Upload className="w-4 h-4 shrink-0 mt-0.5 text-blue-600" />
          <div className="flex-1 space-y-1">
            <p className="text-sm font-semibold text-slate-900">
              导入第 {episode.episode_no} 话素材
            </p>
            <p className="text-[11px] leading-4 text-slate-500">
              只用本机已有的图：填一个装满图片的目录，或选一个 ZIP。
              导入只完成 Stage 1（切图入库），后面的 S2~S7 由你自己点。
            </p>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            aria-label="关闭导入素材"
            title="关闭"
            className="shrink-0 w-6 h-6 flex items-center justify-center rounded text-slate-400 hover:bg-slate-100 hover:text-slate-700 transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-4 py-3 space-y-3 text-xs text-slate-700">
          {hasSource && (
            <div className="rounded-lg border border-blue-100 bg-blue-50/60 px-3 py-2 leading-4 text-blue-900">
              这一话已经导入过素材
              {episode.source_image_count ? `（${episode.source_image_count} 张）` : ''}
              {episode.source_imported_at ? `，时间 ${episode.source_imported_at}` : ''}。
              重新导入会替换掉现有素材，并清空 S2 及下游的旧产物。
            </div>
          )}

          <div className="space-y-1.5">
            <label htmlFor="source-path" className="block font-medium text-slate-700">
              本地目录 / ZIP 路径
            </label>
            <input
              id="source-path"
              type="text"
              value={path}
              onChange={(event) => setPath(event.target.value)}
              placeholder="/Users/you/Downloads/向鬼祈祷 第9话"
              disabled={busy}
              className="w-full rounded-md border border-slate-300 px-2.5 py-1.5 font-mono-tabular text-xs text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600/20 focus:border-blue-600 disabled:bg-slate-50"
            />
            <p className="text-[11px] leading-4 text-slate-500">
              目录里的图片按文件名自然序排（<span className="font-mono-tabular">2.jpg</span>{' '}
              在 <span className="font-mono-tabular">10.jpg</span> 之前），落盘统一重命名为
              001、002……；来源与版权由你自己负责。
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <input
              ref={fileInputRef}
              type="file"
              accept=".zip,application/zip"
              className="hidden"
              onChange={(event) => {
                setZipFile(event.target.files?.[0] ?? null);
                setPath('');
              }}
            />
            <button
              type="button"
              disabled={busy}
              onClick={() => fileInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 cursor-pointer"
            >
              <FileArchive className="w-3.5 h-3.5" />
              选择 ZIP 文件
            </button>
            {zipFile && (
              <span className="inline-flex items-center gap-1.5 text-[11px] text-slate-600">
                {zipFile.name}（{formatBytes(zipFile.size)}）
                <button
                  type="button"
                  onClick={() => setZipFile(null)}
                  className="text-slate-400 hover:text-slate-700 cursor-pointer"
                  aria-label="取消已选 ZIP"
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            )}
          </div>

          {needOverwrite && (
            <label className="flex items-start gap-2 rounded-lg bg-slate-50 px-3 py-2 leading-4 text-slate-700">
              <input
                type="checkbox"
                checked={overwrite}
                onChange={(event) => setOverwrite(event.target.checked)}
                disabled={busy}
                className="mt-0.5 w-3.5 h-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-600 cursor-pointer"
              />
              <span>
                覆盖现有素材
                <span className="block text-[11px] text-slate-500">
                  不勾选时后端会拒绝导入；勾选后旧图与 S2 下游产物会被清掉。
                </span>
              </span>
            </label>
          )}

          {error && (
            <div className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 leading-4 text-rose-800">
              <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              <span className="break-words">{error}</span>
            </div>
          )}

          {imported && (
            <div className="flex items-start gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 leading-4 text-emerald-800">
              <CheckCircle2 className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              <span>
                已导入 {imported.image_count} 张（{formatBytes(imported.total_bytes)}），
                Stage 1 标记为完成。这一话现在可以选中并运行 S2 了。
              </span>
            </div>
          )}

          {shown && !imported && (
            <div className="space-y-1.5 rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-medium text-slate-800">
                <span className="inline-flex items-center gap-1">
                  <FolderOpen className="w-3.5 h-3.5 text-slate-500" />
                  预检到 {shown.image_count} 张
                </span>
                <span className="text-slate-500">{formatBytes(shown.total_bytes)}</span>
                {shown.sample_width > 0 && (
                  <span className="text-slate-500 font-mono-tabular">
                    首图 {shown.sample_width}×{shown.sample_height}
                  </span>
                )}
                {shown.formats.length > 0 && (
                  <span className="text-slate-500">{shown.formats.join(' / ')}</span>
                )}
              </div>
              {shown.sample_names.length > 0 && (
                <div className="break-all text-[11px] leading-4 text-slate-500">
                  前几张：{shown.sample_names.join('、')}
                </div>
              )}
              {shown.warnings.map((warning) => (
                <div key={warning} className="text-[11px] leading-4 text-amber-700">
                  {warning}
                </div>
              ))}
              {shown.failures.length > 0 && (
                <div className="text-[11px] leading-4 text-rose-700">
                  {shown.failures.length} 张不可用：
                  {shown.failures
                    .slice(0, 3)
                    .map((item) => `${item.name}（${item.error}）`)
                    .join('；')}
                </div>
              )}
              <p className="text-[11px] leading-4 text-slate-500">
                预检没有改动任何文件。确认无误再点「确认导入」。
              </p>
            </div>
          )}
        </div>

        <div className="shrink-0 flex items-center justify-between gap-2 border-t border-slate-100 px-4 py-3">
          <div>
            {hasSource && (
              <button
                type="button"
                disabled={busy}
                onClick={handleDelete}
                className="inline-flex items-center gap-1 text-xs font-medium text-rose-600 hover:text-rose-700 disabled:opacity-50 cursor-pointer"
              >
                <Trash2 className="w-3.5 h-3.5" />
                删除已导入素材
              </button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={!canRun}
              onClick={handlePreview}
              className="inline-flex items-center gap-1 rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            >
              {busy && !imported ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
              预检
            </button>
            <button
              type="button"
              disabled={!canRun || (!shown && !imported)}
              onClick={handleImport}
              className="inline-flex items-center gap-1 rounded-md bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            >
              {busy && shown ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
              {needOverwrite && overwrite ? '覆盖导入' : '确认导入'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
