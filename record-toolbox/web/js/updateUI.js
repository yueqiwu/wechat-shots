/**
 * updateUI.js —— 检查更新 / 自动更新弹窗（应用启动时静默检查，设置页可手动检查）。
 *
 * 点击「立即更新」后，弹窗从版本说明切换为进度视图：每 500ms 静默轮询
 * `update.state` 显示下载 / 校验 / 替换 / 重启进度；失败显示红色错误并允许重试。
 */
import { api } from './api.js';
import { h, dialog, toast, progressBar, formatBytes } from './ui.js';

const POLL_INTERVAL_MS = 500;
const POLL_TIMEOUT_MS = 10 * 60 * 1000; // 超过 10 分钟停止轮询

const ACTIVE_PHASES = ['checking', 'downloading', 'verifying', 'extracting', 'restarting'];

const PHASE_TEXT = {
  idle: '正在准备更新…',
  checking: '正在检查版本…',
  verifying: '正在校验文件…',
  extracting: '正在替换文件…',
  restarting: '正在重启，请稍候…',
  up_to_date: '当前已是最新版本',
};

function formatSize(bytes) {
  const size = Number(bytes) || 0;
  if (!size) return '';
  if (size >= 1024 * 1024) return `约 ${(size / 1024 / 1024).toFixed(1)} MB`;
  return `约 ${Math.max(1, Math.round(size / 1024))} KB`;
}

/** 根据 phase/percent 生成进度文案（下载中带百分比与大小）。 */
function progressText(state) {
  const phase = state.phase || 'idle';
  if (phase === 'downloading') {
    const percent = state.percent;
    const downloaded = Number(state.downloaded) || 0;
    const total = Number(state.total) || 0;
    const size = total > 0
      ? ` · ${formatBytes(downloaded)} / ${formatBytes(total)}`
      : (downloaded > 0 ? ` · 已下载 ${formatBytes(downloaded)}` : '');
    if (typeof percent !== 'number' || !Number.isFinite(percent)) return `正在下载…${size}`;
    return `正在下载 ${Math.round(percent)}%${size}`;
  }
  if (phase === 'error') return state.error || state.message || '更新失败，请稍后重试';
  return PHASE_TEXT[phase] || state.message || '正在准备更新…';
}

const isActivePhase = (phase) => ACTIVE_PHASES.includes(phase);

export async function checkForUpdates({ silent = false } = {}) {
  let result;
  try {
    result = await api('update.check');
  } catch (error) {
    if (!silent) toast('检查更新失败，请稍后再试', 'error');
    return null;
  }
  if (!result || !result.ok) {
    if (!silent) toast((result && result.error) || '检查更新失败', 'error');
    return null;
  }
  if (!result.hasUpdate) {
    if (!silent) toast(`当前已是最新版本 v${result.currentVersion}`, 'success');
    return result;
  }
  const latest = result.latest || {};
  const notes = Array.isArray(latest.notes) ? latest.notes : [];
  const size = formatSize(latest.size);

  // ---- 弹窗内容：版本说明 + 进度视图（点击「立即更新」后显示）----
  const progressLabel = h('p', { class: 'update-progress-text' }, '正在准备更新…');
  const progressDetail = h('p', { class: 'update-progress-detail' }, '更新期间请不要关闭程序。');
  const progressBarRef = progressBar({ value: 0 });
  const progressEl = h('div', { class: 'update-progress', style: { display: 'none' } },
    progressLabel,
    progressBarRef.el,
    progressDetail);

  const infoNodes = [
    h('p', { class: 'update-line' },
      `当前版本 v${result.currentVersion}，最新版本 v${latest.version}${size ? `（${size}）` : ''}。`),
    notes.length
      ? h('ul', { class: 'update-notes' }, ...notes.map((text) => h('li', null, String(text))))
      : null,
    h('p', { class: 'update-hint' }, '更新时会自动下载并替换程序，完成后笔录工具箱会自动重新打开。'),
  ].filter(Boolean);

  const body = h('div', { class: 'update-dialog' }, ...infoNodes, progressEl);

  // ---- 进度视图内部状态 ----
  let closed = false;
  let busy = false;        // 下载/安装进行中：禁用「立即更新」
  let finished = false;    // 已到 restarting / error / up_to_date：停止轮询
  let pollTimer = null;
  let pollingInFlight = false;
  let startedAt = 0;
  let updateButton = null;
  let laterButton = null;

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function setButtonState(phase) {
    const restarting = phase === 'restarting';
    if (!updateButton) return;
    updateButton.disabled = busy || restarting;
    const label = updateButton.querySelector('.btn-label');
    if (label) label.textContent = restarting ? '正在重启…' : (busy ? '更新中…' : '立即更新');
  }

  function setProgressUI(state) {
    const phase = state.phase || 'idle';
    const percent = state.percent;
    const isError = phase === 'error';
    const known = typeof percent === 'number' && Number.isFinite(percent);

    progressEl.classList.toggle('is-error', isError);
    progressLabel.textContent = progressText(state);
    progressBarRef.el.classList.toggle('progress-indeterminate', !known);
    if (known) progressBarRef.set(percent / 100);

    if (isError) {
      progressDetail.textContent = '更新未完成，程序仍可正常使用；请关闭弹窗后重试，或稍后再试。';
    } else if (phase === 'restarting') {
      progressDetail.textContent = '更新已就绪，程序即将自动重新打开…';
    } else {
      progressDetail.textContent = '更新期间请不要关闭程序。';
    }
  }

  function showProgressView() {
    for (const node of infoNodes) node.style.display = 'none';
    progressEl.style.display = '';
  }

  function applyState(state) {
    if (!state) return;
    const phase = state.phase || 'idle';
    setProgressUI(state);
    if (phase === 'restarting') {
      // 更新脚本已启动：禁用按钮并停止轮询（约 1.5s 后旧进程退出）。
      busy = true;
      finished = true;
      stopPolling();
      setButtonState(phase);
      return;
    }
    if (phase === 'error') {
      busy = false;
      finished = true;
      stopPolling();
      setButtonState(phase);
      return;
    }
    if (phase === 'up_to_date') {
      busy = false;
      finished = true;
      stopPolling();
      setButtonState(phase);
      return;
    }
    setButtonState(phase);
  }

  async function fetchState() {
    try {
      const response = await api('update.state', {}, { silent: true });
      return response && response.ok !== false ? (response.state || null) : null;
    } catch (error) {
      return null; // 轮询失败静默忽略
    }
  }

  async function pollOnce() {
    if (closed || finished || pollingInFlight) return;
    if (startedAt && Date.now() - startedAt > POLL_TIMEOUT_MS) {
      busy = false;
      finished = true;
      stopPolling();
      showProgressView();
      applyState({ phase: 'error', error: '更新耗时过长，请关闭弹窗后重试', percent: 0 });
      return;
    }
    pollingInFlight = true;
    let response = null;
    try {
      response = await api('update.state', {}, { silent: true });
    } catch (error) {
      return; // 网络错误静默忽略，下一轮继续
    } finally {
      pollingInFlight = false;
    }
    if (closed || finished) return;
    if (response && response.ok !== false) applyState(response.state || null);
  }

  function startPolling(initialState) {
    if (initialState) applyState(initialState);
    if (pollTimer !== null) return;
    startedAt = Date.now();
    pollTimer = setInterval(pollOnce, POLL_INTERVAL_MS);
    pollOnce();
  }

  async function startUpdate() {
    if (busy) return false;
    busy = true;
    finished = false;
    startedAt = Date.now();
    showProgressView();
    setProgressUI({
      phase: 'downloading',
      percent: null,
      downloaded: 0,
      total: Number(latest.size) || 0,
      version: latest.version,
    });
    setButtonState('downloading');

    let applied;
    try {
      applied = await api('update.apply', {}, { silent: true });
    } catch (error) {
      applied = { ok: false, error: (error && error.message) || '更新失败，请稍后重试' };
    }
    if (closed) return false;

    if (applied && applied.ok && applied.upToDate) {
      busy = false;
      toast('当前已经是最新版本', 'success');
      return true; // 关闭弹窗
    }

    if (!applied || !applied.ok) {
      // 后台可能已有更新任务在跑（例如上次弹窗关闭后），此时切到进度视图继续轮询。
      const existing = await fetchState();
      if (!closed && existing && isActivePhase(existing.phase)) {
        startPolling(existing);
        return false;
      }
      busy = false;
      showProgressView();
      applyState({ phase: 'error', error: (applied && applied.error) || '更新失败，请稍后重试', percent: 0 });
      return false;
    }

    startPolling({
      phase: 'downloading',
      percent: Number(applied.total) ? 0 : null,
      downloaded: 0,
      total: Number(applied.total) || Number(latest.size) || 0,
      version: applied.version || latest.version,
    });
    return false;
  }

  dialog({
    title: `发现新版本 v${latest.version}`,
    body,
    actions: [
      { label: '稍后', variant: 'default' },
      { label: '立即更新', variant: 'primary', onClick: startUpdate },
    ],
    onClose: () => {
      closed = true;
      stopPolling();
    },
  });

  // dialog() 不返回按钮引用；刚创建的弹窗是 modal-root 的最后一个子节点，
  // 脚部两个按钮按 actions 顺序排列（0=稍后，1=立即更新）。
  const dialogRoot = document.getElementById('modal-root') || document.body;
  const backdrop = dialogRoot.lastElementChild;
  const footButtons = backdrop ? Array.from(backdrop.querySelectorAll('.dialog-foot .btn')) : [];
  laterButton = footButtons[0] || null;
  updateButton = footButtons[1] || null;
  if (laterButton) laterButton.dataset.role = 'later';
  if (updateButton) updateButton.dataset.role = 'update';

  return result;
}
