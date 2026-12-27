import { useEffect, useState } from 'react';

import { getBookMagnets, openMagnetInSystemApp, type MagnetLinkItem } from '../services/api';

async function copyTextSafe(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to execCommand copy fallback
  }

  try {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '0';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(textarea);
    return ok;
  } catch {
    return false;
  }
}

interface MagnetLinkBoxProps {
  magnetUrl: string;
  compact?: boolean;
  onShowToast?: (message: string, type: 'success' | 'error' | 'info') => void;
}

/**
 * Standalone magnet:? URI box with one-click Copy and one-click Launch in system default magnet app.
 */
export const MagnetLinkBox = ({ magnetUrl, compact = false, onShowToast }: MagnetLinkBoxProps) => {
  const [copied, setCopied] = useState(false);
  const [opening, setOpening] = useState(false);

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    const ok = await copyTextSafe(magnetUrl);
    if (ok) {
      setCopied(true);
      onShowToast?.('已复制磁力链接', 'success');
      window.setTimeout(() => setCopied(false), 1800);
    } else {
      onShowToast?.('复制失败，请手动选中文本框复制', 'error');
    }
  };

  const handleOpenExternal = async (e: React.MouseEvent) => {
    e.stopPropagation();
    setOpening(true);
    try {
      await openMagnetInSystemApp(magnetUrl);
      onShowToast?.('已唤起系统默认磁力下载软件', 'success');
    } catch (error) {
      // Fallback to browser protocol link if backend ShellExecute fails
      try {
        window.location.href = magnetUrl;
      } catch {
        // Ignore
      }
      const msg = error instanceof Error ? error.message : '未能唤起系统磁力软件';
      onShowToast?.(msg, 'error');
    } finally {
      setOpening(false);
    }
  };

  return (
    <div
      className={`flex min-w-0 items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-50/60 dark:border-amber-400/25 dark:bg-amber-950/20 ${
        compact ? 'mt-1.5 px-2 py-1' : 'px-2.5 py-1.5'
      }`}
      onClick={(e) => e.stopPropagation()}
    >
      <span
        className="shrink-0 text-[11px] font-semibold text-amber-700 dark:text-amber-300"
        title="磁力链接"
      >
        磁力
      </span>
      <input
        type="text"
        readOnly
        value={magnetUrl}
        onFocus={(e) => e.currentTarget.select()}
        onClick={(e) => {
          e.stopPropagation();
          e.currentTarget.select();
        }}
        aria-label="磁力链接"
        className="min-w-0 flex-1 truncate rounded bg-white/80 px-1.5 py-0.5 font-mono text-[11px] text-gray-700 outline-none select-all focus:ring-1 focus:ring-amber-500 dark:bg-black/30 dark:text-gray-200"
      />
      <button
        type="button"
        onClick={(e) => {
          void handleCopy(e);
        }}
        className="shrink-0 rounded bg-white px-2 py-0.5 text-[11px] font-medium text-gray-700 shadow-xs ring-1 ring-gray-300/80 transition-colors hover:bg-gray-100 dark:bg-zinc-800 dark:text-gray-200 dark:ring-zinc-600 dark:hover:bg-zinc-700"
        title="复制磁力链接"
      >
        {copied ? '已复制' : '复制'}
      </button>
      <button
        type="button"
        disabled={opening}
        onClick={(e) => {
          void handleOpenExternal(e);
        }}
        className="shrink-0 rounded bg-amber-600 px-2 py-0.5 text-[11px] font-medium text-white transition-colors hover:bg-amber-700 disabled:opacity-60"
        title="直接调用系统默认磁力软件下载（如迅雷 / qBittorrent / BitComet）"
      >
        {opening ? '唤起中...' : compact ? '打开下载软件' : '打开磁力软件'}
      </button>
    </div>
  );
};

interface BookMagnetsSectionProps {
  title?: string;
  author?: string;
  onShowToast?: (message: string, type: 'success' | 'error' | 'info') => void;
}

/**
 * Standalone magnet links panel shown inside Book DetailsModal.
 * Fetches matching public ebook magnet links automatically so the user can copy
 * or one-click launch them in their local magnet client.
 */
export const BookMagnetsSection = ({ title, author, onShowToast }: BookMagnetsSectionProps) => {
  const [magnets, setMagnets] = useState<MagnetLinkItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    const cleanTitle = (title || '').trim();
    if (!cleanTitle) {
      setMagnets([]);
      setLoaded(true);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setLoaded(false);

    void getBookMagnets(cleanTitle, author)
      .then((res) => {
        if (!cancelled) {
          setMagnets(res.magnets || []);
          setLoaded(true);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setMagnets([]);
          setLoaded(true);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [title, author]);

  return (
    <div className="space-y-2.5 rounded-2xl border border-amber-500/30 bg-amber-50/40 px-4 py-3 text-sm dark:border-amber-400/25 dark:bg-amber-950/15">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-semibold tracking-wide text-amber-800 dark:text-amber-300">
          磁力链接（复制或一键打开本地磁力软件高速下载）
        </p>
        {loading && (
          <span className="inline-flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300">
            <span className="h-3 w-3 animate-spin rounded-full border-2 border-current border-t-transparent" />
            检索磁力中...
          </span>
        )}
      </div>

      {!loading && loaded && magnets.length === 0 && (
        <p className="text-xs text-gray-500 dark:text-gray-400">
          暂未检索到该书公开磁力种子，可直接点击下方「一键下载」或「手动选源」。
        </p>
      )}

      {magnets.length > 0 && (
        <div className="space-y-2.5">
          {magnets.slice(0, 5).map((item) => (
            <div
              key={item.info_hash}
              className="space-y-1.5 rounded-xl border border-(--border-muted) bg-(--bg) p-2.5"
            >
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                {item.format && (
                  <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-700 uppercase dark:bg-emerald-900/40 dark:text-emerald-300">
                    {item.format}
                  </span>
                )}
                {item.size && (
                  <span className="text-gray-600 dark:text-gray-300">{item.size}</span>
                )}
                <span className="text-amber-700 dark:text-amber-300">
                  做种 {item.seeders} / 节点 {item.leechers}
                </span>
                <span className="text-gray-400">· {item.indexer}</span>
              </div>
              <p className="truncate text-xs font-medium text-gray-800 dark:text-gray-100" title={item.title}>
                {item.title}
              </p>
              <MagnetLinkBox magnetUrl={item.magnet_url} onShowToast={onShowToast} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
