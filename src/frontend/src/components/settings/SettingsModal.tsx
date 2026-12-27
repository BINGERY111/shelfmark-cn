import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';

import { useBodyScrollLock } from '../../hooks/useBodyScrollLock';
import { useDialogFocus } from '../../hooks/useDialogFocus';
import { useEscapeKey } from '../../hooks/useEscapeKey';
import {
  applyOtaUpdate,
  checkOtaUpdates,
  detectSystemProxy,
  getOtaStatus,
  getSettingsTab,
  openDownloadsFolder,
  pickFolder,
  startOtaDownload,
  updateOtaConfig,
  updateSettings,
  type OtaStatus,
} from '../../services/api';
import { withBasePath } from '../../utils/basePath';

const getErrorMessage = (error: unknown, fallback: string): string => {
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  return fallback;
};

interface SettingsModalProps {
  isOpen: boolean;
  authMode: string;
  onClose: () => void;
  onShowToast?: (message: string, type: 'success' | 'error' | 'info') => void;
  onSettingsSaved?: () => void;
  onRefreshAuth?: () => Promise<void>;
}

type ThemeOption = 'auto' | 'light' | 'dark';
type FileOrgOption = 'rename' | 'organize' | 'none';
type ProxyModeOption = 'none' | 'http' | 'socks5';

const applyThemePreference = (theme: ThemeOption): void => {
  try {
    window.localStorage.setItem('preferred-theme', theme);
  } catch {
    // Ignore storage errors
  }
  const effective =
    theme === 'auto'
      ? window.matchMedia('(prefers-color-scheme: dark)').matches
        ? 'dark'
        : 'light'
      : theme;
  document.documentElement.setAttribute('data-theme', effective);
  document.documentElement.style.colorScheme = effective;
};

const getStoredTheme = (): ThemeOption => {
  if (typeof window === 'undefined') return 'auto';
  try {
    const val = window.localStorage.getItem('preferred-theme');
    if (val === 'light' || val === 'dark' || val === 'auto') {
      return val;
    }
  } catch {
    // Ignore storage errors
  }
  return 'auto';
};

export const SettingsModal = ({
  isOpen,
  onClose,
  onShowToast,
  onSettingsSaved,
}: SettingsModalProps) => {
  const [isClosing, setIsClosing] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [isPickingFolder, setIsPickingFolder] = useState(false);
  const [isDetectingProxy, setIsDetectingProxy] = useState(false);

  const [destination, setDestination] = useState('');
  const [theme, setTheme] = useState<ThemeOption>(getStoredTheme);
  const [maxConcurrent, setMaxConcurrent] = useState<number>(3);
  const [fileOrganization, setFileOrganization] = useState<FileOrgOption>('rename');
  const [proxyMode, setProxyMode] = useState<ProxyModeOption>('none');
  const [httpProxy, setHttpProxy] = useState('');
  const [socksProxy, setSocksProxy] = useState('');

  // OTA update state
  const [ota, setOta] = useState<OtaStatus | null>(null);
  const [otaRepo, setOtaRepo] = useState('BINGERY111/shelfmark-cn');
  const [otaAutoCheck, setOtaAutoCheck] = useState(true);
  const [isCheckingOta, setIsCheckingOta] = useState(false);
  const [isApplyingOta, setIsApplyingOta] = useState(false);

  const handleClose = useCallback(() => {
    setIsClosing(true);
    setTimeout(() => {
      onClose();
      setIsClosing(false);
    }, 150);
  }, [onClose]);

  useBodyScrollLock(isOpen);
  useEscapeKey(isOpen, handleClose);
  const dialogFocus = useDialogFocus();

  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    setTheme(getStoredTheme());
    setIsLoading(true);

    void Promise.all([
      getSettingsTab('downloads'),
      getSettingsTab('network'),
      getOtaStatus().catch(() => null),
    ])
      .then(([downloadsTab, networkTab, otaStatus]) => {
        if (cancelled) return;
        const dMap = new Map<string, unknown>(
          downloadsTab.fields.map((f) => [f.key, 'value' in f ? f.value : undefined]),
        );
        const nMap = new Map<string, unknown>(
          networkTab.fields.map((f) => [f.key, 'value' in f ? f.value : undefined]),
        );

        setDestination(String(dMap.get('DESTINATION') ?? ''));
        const conc = Number(dMap.get('MAX_CONCURRENT_DOWNLOADS') ?? 3);
        setMaxConcurrent(Number.isFinite(conc) && conc >= 1 ? Math.min(10, Math.round(conc)) : 3);

        const org = String(dMap.get('FILE_ORGANIZATION') ?? 'rename');
        if (org === 'rename' || org === 'organize' || org === 'none') {
          setFileOrganization(org);
        } else {
          setFileOrganization('rename');
        }

        const pMode = String(nMap.get('PROXY_MODE') ?? 'none');
        if (pMode === 'http' || pMode === 'socks5' || pMode === 'none') {
          setProxyMode(pMode);
        } else {
          setProxyMode('none');
        }

        const savedHttp = String(nMap.get('HTTPS_PROXY') || nMap.get('HTTP_PROXY') || '');
        setHttpProxy(savedHttp);
        setSocksProxy(String(nMap.get('SOCKS5_PROXY') ?? ''));

        if (otaStatus) {
          setOta(otaStatus);
          setOtaRepo(otaStatus.repo || 'BINGERY111/shelfmark-cn');
          setOtaAutoCheck(otaStatus.auto_check !== false);
        }
      })
      .catch((error) => {
        if (!cancelled) {
          onShowToast?.(getErrorMessage(error, '加载设置失败'), 'error');
        }
      })
      .finally(() => {
        if (!cancelled) {
          setIsLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [isOpen, onShowToast]);

  // Poll OTA progress inside settings while downloading or verifying
  useEffect(() => {
    if (!isOpen || !ota) return;
    if (ota.state !== 'downloading' && ota.state !== 'verifying') return;
    const timer = window.setInterval(() => {
      void getOtaStatus()
        .then((next) => setOta(next))
        .catch(() => {});
    }, 700);
    return () => window.clearInterval(timer);
  }, [isOpen, ota?.state]);

  const handleCheckOta = async () => {
    setIsCheckingOta(true);
    try {
      const next = await checkOtaUpdates(otaRepo.trim() || undefined);
      setOta(next);
      if (next.error) {
        onShowToast?.(next.error, 'error');
      } else if (next.update_available) {
        onShowToast?.(`发现新版本 v${next.latest_version}`, 'info');
      } else {
        onShowToast?.(next.message || '当前已是最新版本', 'success');
      }
    } catch (error) {
      onShowToast?.(getErrorMessage(error, '检查更新失败'), 'error');
    } finally {
      setIsCheckingOta(false);
    }
  };

  const handleDownloadOta = async () => {
    try {
      const next = await startOtaDownload();
      setOta(next);
    } catch (error) {
      onShowToast?.(getErrorMessage(error, '启动更新下载失败'), 'error');
    }
  };

  const handleApplyOta = async () => {
    setIsApplyingOta(true);
    try {
      const res = await applyOtaUpdate();
      if (res.mode === 'exe' || res.status === 'restarting') {
        onShowToast?.(res.message || '正在更新并重启，请稍候...', 'info');
        for (let i = 0; i < 45; i++) {
          await new Promise((r) => window.setTimeout(r, 1000));
          try {
            const health = await fetch(withBasePath('/api/health'), { cache: 'no-store' });
            if (health.ok) {
              window.location.reload();
              return;
            }
          } catch {
            // Restarting
          }
        }
      } else {
        onShowToast?.(res.message || '新版程序已保存', 'success');
        const next = await getOtaStatus().catch(() => null);
        if (next) setOta(next);
        setIsApplyingOta(false);
      }
    } catch (error) {
      setIsApplyingOta(false);
      onShowToast?.(getErrorMessage(error, '应用更新失败'), 'error');
    }
  };

  const handleThemeSelect = (nextTheme: ThemeOption) => {
    setTheme(nextTheme);
    applyThemePreference(nextTheme);
  };

  const handlePickFolder = async () => {
    setIsPickingFolder(true);
    try {
      const result = await pickFolder(destination);
      if (result.path) {
        setDestination(result.path);
      }
    } catch (error) {
      onShowToast?.(getErrorMessage(error, '无法打开文件夹选择窗口'), 'error');
    } finally {
      setIsPickingFolder(false);
    }
  };

  const handleOpenFolder = async () => {
    try {
      await openDownloadsFolder();
    } catch (error) {
      onShowToast?.(getErrorMessage(error, '打开下载目录失败'), 'error');
    }
  };

  const handleDetectProxy = async () => {
    setIsDetectingProxy(true);
    try {
      const res = await detectSystemProxy();
      if (res.proxy_url) {
        setProxyMode('http');
        setHttpProxy(res.proxy_url);
        onShowToast?.(`已检测到系统代理：${res.proxy_url}`, 'info');
      } else {
        onShowToast?.('未检测到已开启的系统代理', 'info');
      }
    } catch (error) {
      onShowToast?.(getErrorMessage(error, '检测系统代理失败'), 'error');
    } finally {
      setIsDetectingProxy(false);
    }
  };

  const handleSave = async () => {
    const trimmedDest = destination.trim();
    if (!trimmedDest) {
      onShowToast?.('请填写或选择下载保存路径', 'error');
      return;
    }

    setIsSaving(true);
    try {
      const downloadPayload: Record<string, unknown> = {
        DESTINATION: trimmedDest,
        MAX_CONCURRENT_DOWNLOADS: maxConcurrent,
        FILE_ORGANIZATION: fileOrganization,
      };

      const networkPayload: Record<string, unknown> = {
        PROXY_MODE: proxyMode,
      };
      if (proxyMode === 'http') {
        const cleanProxy = httpProxy.trim();
        networkPayload.HTTP_PROXY = cleanProxy;
        networkPayload.HTTPS_PROXY = cleanProxy;
      } else if (proxyMode === 'socks5') {
        networkPayload.SOCKS5_PROXY = socksProxy.trim();
      }

      const [dlRes, netRes] = await Promise.all([
        updateSettings('downloads', downloadPayload),
        updateSettings('network', networkPayload),
        updateOtaConfig({
          repo: otaRepo.trim() || 'BINGERY111/shelfmark-cn',
          auto_check: otaAutoCheck,
        }).catch(() => null),
      ]);

      if (!dlRes.success || !netRes.success) {
        const msg = dlRes.message || netRes.message || '保存设置失败';
        onShowToast?.(msg, 'error');
        return;
      }

      onSettingsSaved?.();
      onShowToast?.('设置已保存', 'success');
      handleClose();
    } catch (error) {
      onShowToast?.(getErrorMessage(error, '保存设置失败'), 'error');
    } finally {
      setIsSaving(false);
    }
  };

  if (!isOpen && !isClosing) return null;

  const modal = (
    <div className="modal-overlay active sm:p-4">
      <button
        type="button"
        className="absolute inset-0 border-0 bg-transparent p-0"
        onClick={handleClose}
        tabIndex={-1}
        aria-label="关闭设置"
      />
      <div
        {...dialogFocus}
        className={`relative z-10 flex max-h-[90vh] w-full max-w-xl flex-col overflow-hidden rounded-none border-0 border-(--border-muted) bg-(--bg) text-(--text) shadow-2xl sm:rounded-2xl sm:border ${
          isClosing ? 'settings-modal-exit' : 'settings-modal-enter'
        }`}
        role="dialog"
        aria-modal="true"
        aria-labelledby="simple-settings-title"
      >
        {/* Header */}
        <header className="flex items-center justify-between border-b border-(--border-muted) px-6 py-4">
          <h2 id="simple-settings-title" className="text-lg font-semibold">
            基础设置
          </h2>
          <button
            type="button"
            onClick={handleClose}
            className="hover-action rounded-full p-2 text-gray-500 transition-colors hover:text-gray-900 dark:hover:text-gray-100"
            aria-label="关闭设置"
          >
            <svg
              className="h-5 w-5"
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
              strokeWidth={1.75}
            >
              <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </header>

        {/* Body */}
        <div className="min-h-0 flex-1 space-y-6 overflow-y-auto px-6 py-5">
          {isLoading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-sm opacity-70">
              <div className="h-4 w-4 animate-spin rounded-full border-2 border-current border-t-transparent" />
              <span>正在加载设置...</span>
            </div>
          ) : (
            <>
              {/* 1. PDF / 电子书下载路径 */}
              <div className="space-y-2">
                <label htmlFor="settings-download-dir" className="block text-sm font-medium">
                  PDF / 电子书下载保存路径
                </label>
                <div className="flex flex-col gap-2 sm:flex-row">
                  <input
                    id="settings-download-dir"
                    type="text"
                    value={destination}
                    onChange={(e) => setDestination(e.target.value)}
                    placeholder="例如：D:\电子书\PDF"
                    className="min-w-0 flex-1 rounded-lg border border-(--border-muted) bg-(--bg-soft) px-3 py-2 text-sm outline-hidden focus:border-emerald-500 focus:ring-2 focus:ring-emerald-500/20"
                  />
                  <div className="flex shrink-0 gap-2">
                    <button
                      type="button"
                      onClick={() => void handlePickFolder()}
                      disabled={isPickingFolder}
                      className="rounded-lg border border-emerald-500/40 bg-emerald-50 px-3 py-2 text-sm font-medium text-emerald-700 transition-colors hover:bg-emerald-100 disabled:opacity-60 dark:border-emerald-500/30 dark:bg-emerald-950/40 dark:text-emerald-300 dark:hover:bg-emerald-900/50"
                    >
                      {isPickingFolder ? '选择中...' : '选择文件夹'}
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleOpenFolder()}
                      className="hover-surface rounded-lg border border-(--border-muted) px-3 py-2 text-sm font-medium transition-colors"
                      title="在资源管理器中打开当前下载目录"
                    >
                      打开目录
                    </button>
                  </div>
                </div>
                <p className="text-xs opacity-65">
                  所有下载完成的 PDF、EPUB 等电子书都会自动保存到此目录。
                </p>
              </div>

              {/* 2. 界面主题 */}
              <div className="space-y-2">
                <span className="block text-sm font-medium">界面主题</span>
                <div className="grid grid-cols-3 gap-2">
                  {(
                    [
                      { value: 'auto', label: '跟随系统' },
                      { value: 'light', label: '浅色模式' },
                      { value: 'dark', label: '深色模式' },
                    ] as const
                  ).map((item) => {
                    const active = theme === item.value;
                    return (
                      <button
                        key={item.value}
                        type="button"
                        onClick={() => handleThemeSelect(item.value)}
                        className={`rounded-lg border px-3 py-2 text-sm font-medium transition-colors ${
                          active
                            ? 'border-emerald-600 bg-emerald-600 text-white'
                            : 'hover-surface border-(--border-muted)'
                        }`}
                      >
                        {item.label}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* 3. 同时下载任务数 */}
              <div className="space-y-2">
                <label htmlFor="settings-concurrent" className="block text-sm font-medium">
                  同时下载任务数
                </label>
                <div className="grid grid-cols-4 gap-2">
                  {[1, 2, 3, 5].map((count) => {
                    const active = maxConcurrent === count;
                    return (
                      <button
                        key={count}
                        type="button"
                        onClick={() => setMaxConcurrent(count)}
                        className={`rounded-lg border px-3 py-2 text-sm font-medium transition-colors ${
                          active
                            ? 'border-emerald-600 bg-emerald-600 text-white'
                            : 'hover-surface border-(--border-muted)'
                        }`}
                      >
                        {count === 3 ? '3 个（推荐）' : `${count} 个`}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* 4. 文件保存命名 */}
              <div className="space-y-2">
                <label htmlFor="settings-file-org" className="block text-sm font-medium">
                  文件保存命名方式
                </label>
                <select
                  id="settings-file-org"
                  value={fileOrganization}
                  onChange={(e) => setFileOrganization(e.target.value as FileOrgOption)}
                  className="w-full rounded-lg border border-(--border-muted) bg-(--bg-soft) px-3 py-2 text-sm outline-hidden focus:border-emerald-500 focus:ring-2 focus:ring-emerald-500/20"
                >
                  <option value="rename">自动规范命名（作者 - 书名 (年份).pdf）</option>
                  <option value="organize">按作者自动建文件夹归类</option>
                  <option value="none">保持原始文件名</option>
                </select>
              </div>

              {/* 5. 网络代理 */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-medium">网络代理（加速检索与下载）</span>
                  <button
                    type="button"
                    onClick={() => void handleDetectProxy()}
                    disabled={isDetectingProxy}
                    className="text-xs font-medium text-emerald-600 hover:underline disabled:opacity-50 dark:text-emerald-400"
                  >
                    {isDetectingProxy ? '检测中...' : '自动识别系统代理'}
                  </button>
                </div>
                <div className="grid grid-cols-3 gap-2">
                  {(
                    [
                      { value: 'none', label: '直连' },
                      { value: 'http', label: 'HTTP 代理' },
                      { value: 'socks5', label: 'SOCKS5 代理' },
                    ] as const
                  ).map((opt) => {
                    const active = proxyMode === opt.value;
                    return (
                      <button
                        key={opt.value}
                        type="button"
                        onClick={() => setProxyMode(opt.value)}
                        className={`rounded-lg border px-3 py-2 text-sm font-medium transition-colors ${
                          active
                            ? 'border-emerald-600 bg-emerald-600 text-white'
                            : 'hover-surface border-(--border-muted)'
                        }`}
                      >
                        {opt.label}
                      </button>
                    );
                  })}
                </div>

                {proxyMode === 'http' && (
                  <input
                    type="text"
                    value={httpProxy}
                    onChange={(e) => setHttpProxy(e.target.value)}
                    placeholder="例如：http://127.0.0.1:7890"
                    className="w-full rounded-lg border border-(--border-muted) bg-(--bg-soft) px-3 py-2 text-sm outline-hidden focus:border-emerald-500 focus:ring-2 focus:ring-emerald-500/20"
                  />
                )}
                {proxyMode === 'socks5' && (
                  <input
                    type="text"
                    value={socksProxy}
                    onChange={(e) => setSocksProxy(e.target.value)}
                    placeholder="例如：socks5://127.0.0.1:7890"
                    className="w-full rounded-lg border border-(--border-muted) bg-(--bg-soft) px-3 py-2 text-sm outline-hidden focus:border-emerald-500 focus:ring-2 focus:ring-emerald-500/20"
                  />
                )}
              </div>

              {/* 6. 软件版本与 OTA 自动更新 */}
              <div className="space-y-3 rounded-xl border border-(--border-muted) bg-(--bg-soft)/60 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium">软件更新 (GitHub OTA)</span>
                    <span className="rounded-full bg-emerald-500/15 px-2 py-0.5 text-xs font-medium text-emerald-700 dark:text-emerald-300">
                      v{ota?.current_version || '1.0.0'}
                    </span>
                    <span className="rounded-full bg-gray-500/10 px-2 py-0.5 text-[11px] opacity-70">
                      {ota?.can_self_update ? '单文件 EXE 版' : '本地开发版'}
                    </span>
                  </div>
                  <button
                    type="button"
                    onClick={() => void handleCheckOta()}
                    disabled={
                      isCheckingOta ||
                      ota?.state === 'downloading' ||
                      ota?.state === 'verifying'
                    }
                    className="rounded-lg border border-emerald-500/40 bg-emerald-50 px-3 py-1.5 text-xs font-medium text-emerald-700 transition-colors hover:bg-emerald-100 disabled:opacity-60 dark:border-emerald-500/30 dark:bg-emerald-950/40 dark:text-emerald-300 dark:hover:bg-emerald-900/50"
                  >
                    {isCheckingOta ? '检查中...' : '检查更新'}
                  </button>
                </div>

                {ota?.message && (
                  <p
                    className={`text-xs ${
                      ota.state === 'error'
                        ? 'text-red-600 dark:text-red-400'
                        : ota.update_available
                          ? 'font-medium text-emerald-700 dark:text-emerald-300'
                          : 'opacity-70'
                    }`}
                  >
                    {ota.state === 'error' ? ota.error || ota.message : ota.message}
                  </p>
                )}

                {ota && (ota.state === 'downloading' || ota.state === 'verifying') && (
                  <div className="space-y-1">
                    <div className="h-2 w-full overflow-hidden rounded-full bg-gray-200 dark:bg-gray-700">
                      <div
                        className="h-full rounded-full bg-emerald-600 transition-all duration-300"
                        style={{ width: `${Math.max(4, Math.min(100, ota.progress))}%` }}
                      />
                    </div>
                    <div className="flex justify-between text-[11px] opacity-70">
                      <span>
                        {ota.state === 'verifying'
                          ? '正在校验文件与 SHA256...'
                          : `${Math.round(ota.progress)}%`}
                      </span>
                      {ota.speed_bps > 0 && (
                        <span>
                          {ota.speed_bps >= 1024 * 1024
                            ? `${(ota.speed_bps / (1024 * 1024)).toFixed(1)} MB/s`
                            : `${(ota.speed_bps / 1024).toFixed(0)} KB/s`}
                        </span>
                      )}
                    </div>
                  </div>
                )}

                {ota?.update_available && ota.release_notes && (
                  <div className="max-h-28 overflow-y-auto rounded-lg border border-(--border-muted) bg-(--bg) px-3 py-2 text-xs whitespace-pre-line opacity-85">
                    {ota.release_notes}
                  </div>
                )}

                {ota && (ota.state === 'update_available' || ota.state === 'ready_to_restart') && (
                  <div className="flex flex-wrap items-center gap-2">
                    {ota.state === 'update_available' && ota.download_url && (
                      <button
                        type="button"
                        onClick={() => void handleDownloadOta()}
                        className="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-medium text-white transition-colors hover:bg-emerald-700"
                      >
                        立即下载 v{ota.latest_version}
                      </button>
                    )}
                    {ota.state === 'ready_to_restart' && (
                      <button
                        type="button"
                        onClick={() => void handleApplyOta()}
                        disabled={isApplyingOta}
                        className="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-medium text-white transition-colors hover:bg-emerald-700 disabled:opacity-60"
                      >
                        {isApplyingOta
                          ? '正在升级重启...'
                          : ota.can_self_update
                            ? '立即重启完成升级'
                            : '保存新版 EXE'}
                      </button>
                    )}
                    {ota.html_url && (
                      <a
                        href={ota.html_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="hover-surface rounded-lg border border-(--border-muted) px-3 py-1.5 text-xs font-medium"
                      >
                        查看 GitHub 发布页
                      </a>
                    )}
                  </div>
                )}

                <div className="flex flex-col gap-2 pt-1 sm:flex-row sm:items-center sm:justify-between">
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs">
                    <input
                      type="checkbox"
                      checked={otaAutoCheck}
                      onChange={(e) => setOtaAutoCheck(e.target.checked)}
                      className="h-3.5 w-3.5 rounded-sm border-(--border-muted) text-emerald-600 focus:ring-emerald-500/40"
                    />
                    <span>启动时自动检查更新</span>
                  </label>
                  <div className="flex items-center gap-1.5">
                    <span className="text-xs opacity-65">更新源：</span>
                    <input
                      type="text"
                      value={otaRepo}
                      onChange={(e) => setOtaRepo(e.target.value)}
                      placeholder="BINGERY111/shelfmark-cn"
                      className="w-48 rounded-md border border-(--border-muted) bg-(--bg) px-2 py-1 text-xs outline-hidden focus:border-emerald-500"
                    />
                  </div>
                </div>
              </div>
            </>
          )}
        </div>

        {/* Footer */}
        <footer className="flex items-center justify-end gap-3 border-t border-(--border-muted) px-6 py-4">
          <button
            type="button"
            onClick={handleClose}
            className="hover-surface rounded-lg border border-(--border-muted) px-4 py-2 text-sm font-medium transition-colors"
          >
            取消
          </button>
          <button
            type="button"
            onClick={() => void handleSave()}
            disabled={isSaving || isLoading}
            className="rounded-lg bg-emerald-600 px-5 py-2 text-sm font-medium text-white transition-colors hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {isSaving ? '保存中...' : '保存设置'}
          </button>
        </footer>
      </div>
    </div>
  );

  if (typeof document === 'undefined') {
    return modal;
  }

  return createPortal(modal, document.body);
};
