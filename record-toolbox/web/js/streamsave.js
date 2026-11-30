/**
 * 逐页流式保存：每页 canvas 编码成 PNG 后立刻 POST 到后端落盘。
 *
 * 为什么不用旧的 export.save（一次性 base64 提交）：
 * 500+ 页、分辨率 1080×2400 时，整份页面的 dataURL 会占 1GB+ 内存，WebView2 直接
 * 报「Out of Memory」崩溃。这里每页只保留一个 canvas，上传完立即释放，内存恒定。
 */
import { api } from './api.js';

export class PageSaver {
  constructor(options = {}) {
    this.meta = options.meta || {};
    this.zip = Boolean(options.zip);
    this.noOpen = Boolean(options.noOpen);
    this.exportId = '';
    this.dir = '';
    this.folderName = '';
    this.pageCount = 0;
  }

  get active() {
    return Boolean(this.exportId);
  }

  async begin() {
    const payload = { meta: this.meta, zip: this.zip };
    if (this.noOpen) payload.noOpen = true;
    const res = await api('export.begin', payload);
    if (!res || !res.exportId) throw new Error((res && res.message) || '保存目录未就绪');
    this.exportId = res.exportId;
    this.dir = res.dir || '';
    this.folderName = res.folderName || '';
    return res;
  }

  async addPage(index, canvas) {
    if (!this.exportId) throw new Error('保存会话已结束，请重新导出');
    if (!canvas || !canvas.width || !canvas.height) return { ok: true, saved: this.pageCount };
    const blob = await canvasToBlob(canvas);
    if (!blob) throw new Error('页面编码失败，请重试');
    const response = await fetch('/api/export_page', {
      method: 'POST',
      headers: {
        'Content-Type': 'image/png',
        'X-Export-Id': this.exportId,
        'X-Page-Index': String(index),
      },
      body: blob,
    });
    if (!response.ok) throw new Error(`保存第 ${index + 1} 页失败（HTTP ${response.status}）`);
    let res = null;
    try {
      res = await response.json();
    } catch {
      res = null;
    }
    if (!res || res.ok !== true) throw new Error((res && res.error) || `保存第 ${index + 1} 页失败`);
    this.pageCount = Number(res.saved) || this.pageCount + 1;
    return res;
  }

  async finish(options = {}) {
    if (!this.exportId) return null;
    const exportId = this.exportId;
    this.exportId = '';
    const payload = { exportId };
    if (options && options.reverse) payload.reverse = true;
    if (options && options.meta) payload.meta = options.meta;
    return api('export.finish', payload);
  }

  async abort(remove = true) {
    if (!this.exportId) return;
    const exportId = this.exportId;
    this.exportId = '';
    try {
      await api('export.abort', { exportId, remove }, { silent: true });
    } catch {
      /* 取消失败不影响主流程 */
    }
  }
}

/** 把页面 canvas 缩成小缩略图（只用于结果页预览，避免预览本身占用大量内存）。 */
export function canvasThumbnail(canvas, width = 200, quality = 0.72) {
  if (!canvas || !canvas.width || !canvas.height) return '';
  const ratio = canvas.height / canvas.width;
  const thumb = document.createElement('canvas');
  thumb.width = Math.max(1, Math.min(width, canvas.width));
  thumb.height = Math.max(1, Math.round(thumb.width * ratio));
  const ctx = thumb.getContext('2d');
  if (!ctx) return '';
  ctx.drawImage(canvas, 0, 0, thumb.width, thumb.height);
  let url = '';
  try {
    url = thumb.toDataURL('image/jpeg', quality);
  } catch {
    url = '';
  }
  thumb.width = 0;
  thumb.height = 0;
  return url;
}

export function releaseCanvas(canvas) {
  if (!canvas) return;
  try {
    canvas.width = 0;
    canvas.height = 0;
  } catch {
    /* 忽略 */
  }
}

function canvasToBlob(canvas) {
  return new Promise((resolve) => {
    if (typeof canvas.toBlob !== 'function') {
      resolve(null);
      return;
    }
    canvas.toBlob((blob) => resolve(blob || null), 'image/png');
  });
}
