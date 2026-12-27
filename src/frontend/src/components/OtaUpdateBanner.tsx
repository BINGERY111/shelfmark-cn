import { useCallback, useEffect, useRef, useState } from 'react';

import {
  applyOtaUpdate,
  getOtaStatus,
  startOtaDownload,
  updateOtaConfig,
  type OtaStatus,
} from '../services/api';
import { withBasePath } from '../utils/basePath';

interface OtaUpdateBannerProps {
  onOpenSettings?: () => void;
  onShowToast?: (message: string, type: 'success' | 'error' | 'info') => void;
}

const formatBytes = (bytes: number): string => {
  if (!bytes || bytes <= 0) return '';
  if (bytes >= 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  if (bytes >= 1024) {
    return `${(bytes / 1024).toFixed(0)} KB`;
  }
  return `${bytes} B`;
};

const formatSpeed = (bps: number): string => {
  if (!bps || bps <= 0) return '';
  if (bps >= 1024 * 1024) {
    return `${(bps / (1024 * 1024)).toFixed(1)} MB/s`;
  }
  if (bps >= 1024) {
    return `${(bps / 1024).toFixed(0)} KB/s`;
  }
  return `${Math.round(bps)} B/s`;
};

export const OtaUpdateBanner = ({ onOpenSettings, onShowToast }: OtaUpdateBannerProps) => {
  const [ota, setOta] = useState<OtaStatus | null>(null);
  const [isRestarting, setIsRestarting] = useState(false);
  const [dismissedSession, setDismissedSession] = useState(false);
  const pollTimerRef = useRef<number | null>(null);

  const fetchStatus = useCallback(async () => {
    try {
      const next = await getOtaStatus();
      setOta(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  // Fetch initial status shortly after startup and once more after backend's 4s auto-check
  useEffect(() => {
    const t1 = window.setTimeout(() => {
      void fetchStatus();
    }, 1500);
    const t2 = window.setTimeout(() => {
      void fetchStatus();
    }, 7500);
    return () => {
      window.clearTimeout(t1);
      window.clearTimeout(t2);
    };
  }, [fetchStatus]);

  // Poll rapidly only while checking/downloading/verifying
  useEffect(() => {
    if (!ota) return;
    const active = ota.state === 'checking' || ota.state === 'downloading' || ota.state === 'verifying';
    if (!active) return;

    pollTimerRef.current = window.setInterval(() => {
      void fetchStatus();
    }, 700);
    return () => {
      if (pollTimerRef.current !== null) {
        window.clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, [ota?.state, fetchStatus]);

  // When EXE is restarting after apply, poll /api/health until the new version boots and reload
  useEffect(() => {
    if (!isRestarting) return;
    let alive = true;
    const waitAndReload = async () => {
      await new Promise((r) => window.setTimeout(r, 2500));
      for (let i = 0; i < 45 && alive; i++) {
        try {
          const res = await fetch(withBasePath('/api/health'), { cache: 'no-store' });
          if (res.ok) {
            window.location.reload();
            return;
          }
        } catch {
          // Server still restarting
        }
        await new Promise((r) => window.setTimeout(r, 800));
      }
    };
    void waitAndReload();
    return () => {
      alive = false;
    };
  }, [isRestarting]);

  const handleDownload = async () => {
    try {
      const next = await startOtaDownload();
      setOta(next);
    } catch (err) {
      onShowToast?.(err instanceof Error ? err.message : '启动更新下载失败', 'error');
    }
  };

  const handleApply = async () => {
    try {
      const res = await applyOtaUpdate();
      if (res.mode === 'exe' || res.status === 'restarting') {
        setIsRestarting(true);
      } else {
        onShowToast?.(res.message || '新版程序已保存，请双击新版运行', 'success');
        await fetchStatus();
      }
    } catch (err) {
      onShowToast?.(err instanceof Error ? err.message : '应用更新失败', 'error');
    }
  };

  const handleIgnoreVersion = async () => {
    if (!ota?.latest_version) {
      setDismissedSession(true);
      return;
    }
    setDismissedSession(true);
    try {
      const res = await updateOtaConfig({ ignored_version: ota.latest_version });
      setOta(res.status);
    } catch {
      // Already hidden for this session
    }
  };

  if (!ota) return null;

  const isInProgress =
    isRestarting ||
    ota.state === 'downloading' ||
    ota.state === 'verifying' ||
    ota.state === 'ready_to_restart' ||
    ota.state === 'applying';

  const shouldShowAvailable =
    ota.update_available &&
    !dismissedSession &&
    ota.latest_version !== ota.ignored_version;

  if (!isInProgress && !shouldShowAvailable) {
    return null;
  }

  const speedText = formatSpeed(ota.speed_bps);
  const sizeText = formatBytes(ota.asset_size || ota.total_bytes);

  return (
    <div
      className="border-b border-emerald-500/25 bg-emerald-50/95 px-4 py-2 text-xs text-emerald-950 backdrop-blur-sm dark:border-emerald-500/30 dark:bg-emerald-950/85 dark:text-emerald-100"
      role="status"
    >
      <div className="mx-auto flex max-w-full flex-wrap items-center justify-between gap-2 sm:px-2 lg:px-4">
        <div className="flex min-w-0 flex-1 items-center gap-2.5">
          <span className="inline-flex h-2 w-2 shrink-0 rounded-full bg-emerald-500" />
          {isRestarting || ota.state === 'applying' ? (
            <span className="font-medium">
              正在更新至 v{ota.latest_version} 并自动重启，请稍候（完成后自动刷新）...
            </span>
          ) : ota.state === 'downloading' || ota.state === 'verifying' ? (
            <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2.5">
              <span className="font-medium whitespace-nowrap">
                {ota.state === 'verifying'
                  ? `正在校验 v${ota.latest_version} 完整性...`
                  : `正在下载 v${ota.latest_version} (${Math.round(ota.progress)}%)`}
              </span>
              {speedText && <span className="opacity-75">{speedText}</span>}
              <div className="h-1.5 w-32 overflow-hidden rounded-full bg-emerald-200 sm:w-44 dark:bg-emerald-900">
                <div
                  className="h-full rounded-full bg-emerald-600 transition-all duration-300 dark:bg-emerald-400"
                  style={{ width: `${Math.max(4, Math.min(100, ota.progress))}%` }}
                />
              </div>
            </div>
          ) : ota.state === 'ready_to_restart' ? (
            <span className="font-medium">
              新版本 v{ota.latest_version} 已下载并校验完成
              {ota.can_self_update ? '，点击右侧按钮立即替换并重启' : '，可保存至本地运行'}
            </span>
          ) : (
            <span className="truncate font-medium">
              发现新版本 v{ota.latest_version}
              <span className="ml-1.5 font-normal opacity-75">
                （当前 v{ota.current_version}
                {sizeText ? ` · ${sizeText}` : ''}）
              </span>
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {ota.state === 'update_available' && (
            <>
              {ota.download_url ? (
                <button
                  type="button"
                  onClick={() => void handleDownload()}
                  className="rounded-md bg-emerald-600 px-3 py-1 font-medium text-white transition-colors hover:bg-emerald-700"
                >
                  立即更新
                </button>
              ) : (
                ota.html_url && (
                  <a
                    href={ota.html_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="rounded-md bg-emerald-600 px-3 py-1 font-medium text-white transition-colors hover:bg-emerald-700"
                  >
                    前往下载
                  </a>
                )
              )}
              {onOpenSettings && (
                <button
                  type="button"
                  onClick={onOpenSettings}
                  className="rounded-md border border-emerald-600/30 px-2.5 py-1 font-medium transition-colors hover:bg-emerald-100 dark:border-emerald-400/30 dark:hover:bg-emerald-900/60"
                >
                  更新说明
                </button>
              )}
              <button
                type="button"
                onClick={() => void handleIgnoreVersion()}
                className="rounded-md px-2 py-1 opacity-70 transition-opacity hover:opacity-100"
              >
                忽略
              </button>
            </>
          )}

          {ota.state === 'ready_to_restart' && !isRestarting && (
            <button
              type="button"
              onClick={() => void handleApply()}
              className="rounded-md bg-emerald-600 px-3 py-1 font-medium text-white transition-colors hover:bg-emerald-700"
            >
              {ota.can_self_update ? '立即重启完成升级' : '保存新版 EXE'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
};
