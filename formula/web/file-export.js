/* 统一双模式文件导出助手（支持工作区内服务端目录浏览/指定 + 本机下载/系统另存为）。 */
(() => {
  'use strict';

  const STORAGE_DIR_KEY = 'scada_export_last_dir_v1';
  const STORAGE_MODE_KEY = 'scada_export_last_mode_v1';

  let dialogEl = null;
  let activeJob = null;

  function safeStorageGet(key, fallback = '') {
    try {
      const value = localStorage.getItem(key);
      return value == null ? fallback : value;
    } catch (_) {
      return fallback;
    }
  }

  function safeStorageSet(key, value) {
    try {
      localStorage.setItem(key, String(value ?? ''));
    } catch (_) { /* ignore */ }
  }

  function sanitizeFilename(name, fallback = 'export.txt') {
    const raw = String(name || '').trim().replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '_').replace(/^\.+/, '');
    return raw || fallback;
  }

  function normalizeRelDir(raw) {
    return String(raw || '').trim().replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
  }

  async function blobToBase64(blob) {
    const buffer = await blob.arrayBuffer();
    const bytes = new Uint8Array(buffer);
    const chunk = 0x8000;
    let binary = '';
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
  }

  async function resolvePayload(options) {
    const optMime = options.mime || options.mimeType || '';
    if (options.blob instanceof Blob) {
      const mime = optMime || options.blob.type || 'application/octet-stream';
      return { blob: options.blob, mime, isBinary: !/^text\/|json|csv|xml|svg/i.test(mime) };
    }
    if (typeof options.content === 'string') {
      const mime = optMime || 'text/plain;charset=utf-8';
      return {
        blob: new Blob([options.content], { type: mime }),
        text: options.content,
        mime,
        isBinary: false,
      };
    }
    if (options.url) {
      const res = await fetch(options.url, { cache: 'no-store' });
      if (!res.ok) {
        let msg = `导出失败（HTTP ${res.status}）`;
        try {
          const data = await res.json();
          if (data?.error?.message) msg = data.error.message;
          else if (typeof data?.error === 'string') msg = data.error;
        } catch (_) { /* ignore */ }
        throw new Error(msg);
      }
      const blob = await res.blob();
      const mime = optMime || blob.type || res.headers.get('Content-Type') || 'application/octet-stream';
      return { blob, mime, isBinary: !/^text\/|json|csv|xml|svg/i.test(mime) };
    }
    throw new Error('缺少可导出的文件内容');
  }

  function buildPickerTypes(filename, mime, explicitTypes) {
    if (Array.isArray(explicitTypes) && explicitTypes.length) return explicitTypes;
    const match = /\.([a-zA-Z0-9]{1,10})$/.exec(String(filename || ''));
    if (!match) return undefined;
    const ext = '.' + match[1].toLowerCase();
    const baseMime = String(mime || 'application/octet-stream').split(';')[0].trim() || 'application/octet-stream';
    const acceptMime = /^[a-z0-9.+-]+\/[a-z0-9.+-]+$/i.test(baseMime) ? baseMime : 'application/octet-stream';
    return [{ description: `${ext.toUpperCase()} 文件`, accept: { [acceptMime]: [ext] } }];
  }

  async function saveToLocalWithHandle(handle, filename, payload) {
    const writable = await handle.createWritable();
    await writable.write(payload.blob);
    await writable.close();
    return { mode: 'local', cancelled: false, picker: true, filename: handle.name || filename };
  }

  function triggerBrowserDownload(filename, payload) {
    const url = URL.createObjectURL(payload.blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    return { mode: 'local', cancelled: false, picker: false, filename };
  }

  async function apiJson(path, options) {
    const res = await fetch(path, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data?.error?.message || data?.error || `请求失败（HTTP ${res.status}）`);
      err.status = res.status;
      err.code = data?.error?.code || '';
      throw err;
    }
    return data;
  }

  function ensureDialog() {
    if (dialogEl) return dialogEl;
    const dlg = document.createElement('dialog');
    dlg.className = 'scada-export-dialog';
    dlg.id = 'scada-file-export-dialog';
    dlg.setAttribute('aria-labelledby', 'scada-export-title');
    dlg.innerHTML =
      '<form class="scada-export-form" id="scada-export-form" novalidate>' +
        '<div class="scada-export-head">' +
          '<h3 id="scada-export-title">导出文件</h3>' +
          '<button type="button" class="scada-export-close" id="scada-export-close" aria-label="关闭">×</button>' +
        '</div>' +
        '<div class="scada-export-body">' +
          '<p class="scada-export-summary" id="scada-export-summary" hidden></p>' +
          '<div class="scada-export-modes" role="tablist" aria-label="保存方式">' +
            '<button type="button" class="scada-export-mode-btn" data-export-mode="server" role="tab">保存到服务器目录</button>' +
            '<button type="button" class="scada-export-mode-btn" data-export-mode="local" role="tab">下载到本机</button>' +
          '</div>' +
          '<div class="scada-export-dir-panel" id="scada-export-dir-panel">' +
            '<p class="scada-export-root-path" id="scada-export-root-path"></p>' +
            '<div class="scada-export-dir-bar">' +
              '<input type="text" id="scada-export-dir-input" autocomplete="off" spellcheck="false" placeholder="工作区相对目录（留空为根目录）" aria-label="目标目录">' +
              '<button type="button" id="scada-export-dir-root">根目录</button>' +
              '<button type="button" id="scada-export-dir-up">上一级</button>' +
              '<button type="button" id="scada-export-dir-new">新建目录</button>' +
            '</div>' +
            '<div class="scada-export-mkdir-row" id="scada-export-mkdir-row" hidden>' +
              '<input type="text" id="scada-export-mkdir-input" autocomplete="off" spellcheck="false" placeholder="新目录名称" aria-label="新目录名称">' +
              '<button type="button" id="scada-export-mkdir-ok">创建</button>' +
              '<button type="button" id="scada-export-mkdir-cancel">取消</button>' +
            '</div>' +
            '<div class="scada-export-dir-list" id="scada-export-dir-list" role="list" aria-label="子目录列表"></div>' +
          '</div>' +
          '<p class="scada-export-local-hint" id="scada-export-local-hint" hidden></p>' +
          '<label class="scada-export-field"><span>文件名</span>' +
            '<input type="text" id="scada-export-name" autocomplete="off" spellcheck="false" required>' +
          '</label>' +
          '<div class="scada-export-overwrite" id="scada-export-overwrite" hidden>' +
            '<span id="scada-export-overwrite-msg">目标文件已存在，确认覆盖？</span>' +
            '<button type="button" class="scada-export-overwrite-btn" id="scada-export-overwrite-ok">确认覆盖</button>' +
          '</div>' +
          '<p class="scada-export-error" id="scada-export-error" role="alert" hidden></p>' +
        '</div>' +
        '<div class="scada-export-foot">' +
          '<button type="button" id="scada-export-cancel">取消</button>' +
          '<button type="submit" class="is-primary" id="scada-export-submit">保存文件</button>' +
        '</div>' +
      '</form>';
    document.body.appendChild(dlg);

    const $ = (sel) => dlg.querySelector(sel);
    const titleEl = $('#scada-export-title');
    const summaryEl = $('#scada-export-summary');
    const dirPanel = $('#scada-export-dir-panel');
    const localHintEl = $('#scada-export-local-hint');
    const rootPathEl = $('#scada-export-root-path');
    const dirInput = $('#scada-export-dir-input');
    const dirList = $('#scada-export-dir-list');
    const dirRootBtn = $('#scada-export-dir-root');
    const dirUpBtn = $('#scada-export-dir-up');
    const dirNewBtn = $('#scada-export-dir-new');
    const mkdirRow = $('#scada-export-mkdir-row');
    const mkdirInput = $('#scada-export-mkdir-input');
    const mkdirOkBtn = $('#scada-export-mkdir-ok');
    const mkdirCancelBtn = $('#scada-export-mkdir-cancel');
    const nameInput = $('#scada-export-name');
    const overwriteBox = $('#scada-export-overwrite');
    const overwriteMsg = $('#scada-export-overwrite-msg');
    const overwriteOkBtn = $('#scada-export-overwrite-ok');
    const errorEl = $('#scada-export-error');
    const submitBtn = $('#scada-export-submit');
    const modeBtns = [...dlg.querySelectorAll('[data-export-mode]')];

    let currentMode = 'server';
    let currentParent = null;
    let busy = false;

    function setError(msg) {
      errorEl.textContent = msg || '';
      errorEl.hidden = !msg;
    }

    function hideOverwrite() {
      overwriteBox.hidden = true;
    }

    function setBusy(flag) {
      busy = flag;
      submitBtn.disabled = flag;
      overwriteOkBtn.disabled = flag;
      dirRootBtn.disabled = flag;
      dirUpBtn.disabled = flag || currentParent === null;
      dirNewBtn.disabled = flag;
    }

    function setMode(mode) {
      currentMode = mode === 'local' ? 'local' : 'server';
      safeStorageSet(STORAGE_MODE_KEY, currentMode);
      modeBtns.forEach((btn) => {
        const active = btn.dataset.exportMode === currentMode;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      const isServer = currentMode === 'server';
      dirPanel.hidden = !isServer;
      const canPickLocal = typeof window.showSaveFilePicker === 'function';
      if (isServer) {
        localHintEl.hidden = true;
        submitBtn.textContent = '保存到服务器';
      } else {
        localHintEl.hidden = false;
        localHintEl.textContent = canPickLocal
          ? '点击下方按钮将弹出本机系统“另存为”窗口，可自由选择任意磁盘目录保存。'
          : '当前为 HTTP 局域网访问，浏览器禁用脚本直呼系统目录框；请在浏览器「设置 → 下载内容」开启“下载前询问每个文件的保存位置”，点击后即可弹出本机保存路径窗口。';
        submitBtn.textContent = canPickLocal ? '选择路径并保存' : '下载到本机';
      }
      hideOverwrite();
      setError('');
      if (isServer) {
        loadDirs(dirInput.value);
      }
    }

    async function loadDirs(relDir) {
      const normalized = normalizeRelDir(relDir);
      setError('');
      hideOverwrite();
      try {
        const data = await apiJson('/api/export/dirs?dir=' + encodeURIComponent(normalized));
        dirInput.value = data.dir || '';
        currentParent = data.parent;
        rootPathEl.textContent = data.workspace_root ? ('工作区：' + data.workspace_root) : '';
        rootPathEl.title = data.workspace_root || '';
        dirUpBtn.disabled = busy || currentParent === null;
        dirList.replaceChildren();
        const dirs = Array.isArray(data.dirs) ? data.dirs : [];
        if (!dirs.length) {
          const empty = document.createElement('span');
          empty.className = 'scada-export-dir-empty';
          empty.textContent = '无子目录';
          dirList.appendChild(empty);
        } else {
          for (const name of dirs) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'scada-export-dir-item';
            btn.textContent = '📁 ' + name;
            btn.addEventListener('click', () => {
              const next = data.dir ? (data.dir + '/' + name) : name;
              loadDirs(next);
            });
            dirList.appendChild(btn);
          }
        }
      } catch (err) {
        if (normalized && err.status === 404) {
          // 目标子目录尚未创建时允许直接保存（后端自动创建），目录列表展示根目录
          await loadDirs('').catch(() => {});
          dirInput.value = normalized;
          return;
        }
        setError(err.message || '无法读取工作区目录');
      }
    }

    function finish(result) {
      const job = activeJob;
      activeJob = null;
      mkdirRow.hidden = true;
      hideOverwrite();
      setError('');
      if (dlg.open) dlg.close();
      if (job) {
        const finalRes = result || { mode: 'cancelled', cancelled: true };
        if (finalRes.cancelled === undefined) finalRes.cancelled = finalRes.mode === 'cancelled';
        if (finalRes.mode !== 'cancelled' && typeof job.options.onSaved === 'function') {
          try { job.options.onSaved(finalRes); } catch (_) { /* ignore */ }
        }
        job.resolve(finalRes);
      }
    }

    async function performSave(overwrite = false) {
      if (!activeJob || busy) return;
      const job = activeJob;
      const filename = sanitizeFilename(nameInput.value, job.fallbackName);
      nameInput.value = filename;
      setError('');
      if (!overwrite) hideOverwrite();
      setBusy(true);
      try {
        if (currentMode === 'local') {
          let pickedHandle = null;
          if (typeof window.showSaveFilePicker === 'function') {
            try {
              const opts = { suggestedName: filename };
              const pickerTypes = buildPickerTypes(
                filename,
                job.options.mime || job.options.mimeType || job.options.blob?.type,
                job.options.types,
              );
              if (pickerTypes) opts.types = pickerTypes;
              // 必须在任何 await fetch 之前同步唤起系统“另存为”窗口，保留浏览器用户手势激活。
              pickedHandle = await window.showSaveFilePicker(opts);
            } catch (err) {
              if (err && err.name === 'AbortError') {
                setBusy(false);
                return;
              }
              pickedHandle = null;
            }
          }
          const payload = await resolvePayload(job.options);
          const res = pickedHandle
            ? await saveToLocalWithHandle(pickedHandle, filename, payload)
            : triggerBrowserDownload(filename, payload);
          finish(res);
          return;
        }
        const payload = await resolvePayload(job.options);
        const relDir = normalizeRelDir(dirInput.value);
        const body = {
          dir: relDir,
          filename,
          overwrite,
        };
        if (!payload.isBinary && typeof payload.text === 'string') {
          body.encoding = 'utf-8';
          body.content = payload.text;
        } else {
          body.encoding = 'base64';
          body.content = await blobToBase64(payload.blob);
        }
        const saved = await apiJson('/api/export/save', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        safeStorageSet(STORAGE_DIR_KEY, saved.dir || '');
        finish({
          mode: 'server',
          cancelled: false,
          filename: saved.filename,
          dir: saved.dir,
          path: saved.saved_path,
          relativePath: saved.relative_path,
          relative_path: saved.relative_path,
          size: saved.size,
        });
      } catch (err) {
        if (err && err.code === 'file_exists') {
          overwriteMsg.textContent = err.message || '目标文件已存在，确认覆盖？';
          overwriteBox.hidden = false;
        } else {
          setError(err?.message || '导出失败');
        }
      } finally {
        setBusy(false);
      }
    }

    modeBtns.forEach((btn) => btn.addEventListener('click', () => setMode(btn.dataset.exportMode)));
    dirRootBtn.addEventListener('click', () => loadDirs(''));
    dirUpBtn.addEventListener('click', () => { if (currentParent !== null) loadDirs(currentParent); });
    dirInput.addEventListener('change', () => {
      hideOverwrite();
      loadDirs(dirInput.value);
    });
    dirNewBtn.addEventListener('click', () => {
      mkdirRow.hidden = false;
      mkdirInput.value = '';
      mkdirInput.focus();
    });
    mkdirCancelBtn.addEventListener('click', () => { mkdirRow.hidden = true; });
    mkdirOkBtn.addEventListener('click', async () => {
      const name = mkdirInput.value.trim();
      if (!name) return;
      setError('');
      try {
        const res = await apiJson('/api/export/mkdir', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ dir: normalizeRelDir(dirInput.value), name }),
        });
        mkdirRow.hidden = true;
        await loadDirs(res.dir);
      } catch (err) {
        setError(err.message || '创建目录失败');
      }
    });
    mkdirInput.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') { ev.preventDefault(); mkdirOkBtn.click(); }
      else if (ev.key === 'Escape') { ev.preventDefault(); mkdirRow.hidden = true; }
    });
    nameInput.addEventListener('input', hideOverwrite);
    overwriteOkBtn.addEventListener('click', () => performSave(true));
    $('#scada-export-form').addEventListener('submit', (ev) => {
      ev.preventDefault();
      performSave(false);
    });
    $('#scada-export-close').addEventListener('click', () => finish({ mode: 'cancelled' }));
    $('#scada-export-cancel').addEventListener('click', () => finish({ mode: 'cancelled' }));
    dlg.addEventListener('cancel', (ev) => {
      ev.preventDefault();
      finish({ mode: 'cancelled' });
    });

    dlg._openExport = (options, resolve) => {
      const fallbackName = sanitizeFilename(options.filename || 'export.txt');
      activeJob = { options, fallbackName, resolve };
      titleEl.textContent = options.title || '导出文件';
      summaryEl.textContent = options.summary || '';
      summaryEl.hidden = !options.summary;
      nameInput.value = fallbackName;
      dirInput.value = normalizeRelDir(options.defaultDir ?? safeStorageGet(STORAGE_DIR_KEY, ''));
      mkdirRow.hidden = true;
      hideOverwrite();
      setError('');
      const savedMode = safeStorageGet(STORAGE_MODE_KEY, '');
      const initialMode = savedMode || (typeof window.showSaveFilePicker === 'function' ? 'local' : 'server');
      setMode(initialMode);
      if (typeof dlg.showModal === 'function') {
        if (!dlg.open) dlg.showModal();
      } else {
        dlg.setAttribute('open', '');
      }
      nameInput.focus();
      nameInput.select();
    };

    dialogEl = dlg;
    return dlg;
  }

  function scadaExportFile(options = {}) {
    return new Promise((resolve) => {
      const dlg = ensureDialog();
      dlg._openExport(options, resolve);
    });
  }

  // 拦截声明式导出链接（如使用说明 HTML / A4 PDF 下载按钮），统一支持指定目录导出。
  document.addEventListener('click', (event) => {
    const link = event.target?.closest?.('a[data-export-file]');
    if (!link) return;
    event.preventDefault();
    const url = link.getAttribute('href') || link.dataset.exportUrl;
    const filename = link.getAttribute('download') || link.dataset.exportFilename || 'export';
    const title = link.dataset.exportTitle || '导出文件';
    const mime = link.dataset.exportMime || '';
    scadaExportFile({ url, filename, title, mime });
  });

  window.scadaExportFile = scadaExportFile;
})();
