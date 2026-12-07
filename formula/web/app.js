/* ============================================================================
 * Formula Studio 前端主控脚本（零外部依赖 ES6）
 * ========================================================================== */

/** 旧版内网浏览器（Chrome/Edge < 98）structuredClone 兜底（支持循环引用与内置对象）。 */
if (typeof globalThis.structuredClone !== "function") {
  globalThis.structuredClone = function structuredCloneFallback(value, seen = new WeakMap()) {
    if (value === null || typeof value !== "object") return value;
    if (seen.has(value)) return seen.get(value);
    if (value instanceof Date) return new Date(value.getTime());
    if (value instanceof RegExp) return new RegExp(value.source, value.flags);
    if (ArrayBuffer.isView(value)) {
      return new value.constructor(
        value.buffer.slice(value.byteOffset, value.byteOffset + value.byteLength)
      );
    }
    if (value instanceof ArrayBuffer) return value.slice(0);
    if (Array.isArray(value)) {
      const arr = [];
      seen.set(value, arr);
      for (let i = 0; i < value.length; i += 1) {
        arr[i] = structuredCloneFallback(value[i], seen);
      }
      return arr;
    }
    if (value instanceof Map) {
      const map = new Map();
      seen.set(value, map);
      value.forEach((v, k) => {
        map.set(structuredCloneFallback(k, seen), structuredCloneFallback(v, seen));
      });
      return map;
    }
    if (value instanceof Set) {
      const set = new Set();
      seen.set(value, set);
      value.forEach((v) => {
        set.add(structuredCloneFallback(v, seen));
      });
      return set;
    }
    const out = {};
    seen.set(value, out);
    for (const [k, v] of Object.entries(value)) {
      out[k] = structuredCloneFallback(v, seen);
    }
    return out;
  };
}

/** 生成兼容非 HTTPS 局域网 HTTP 环境的标准 RFC4122 v4 UUID。 */
function safeRandomUUID() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/** 兼容非 HTTPS 局域网 HTTP 与原生模态 <dialog open>（Top Layer）的统一剪贴板写入。 */
async function safeCopyText(value) {
  const text = String(value ?? "");
  if (
    typeof navigator !== "undefined" &&
    navigator.clipboard &&
    typeof navigator.clipboard.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      /* 非安全上下文或权限受限时回退至同步选区复制 */
    }
  }
  const openDialogs = document.querySelectorAll("dialog[open]");
  const host = openDialogs.length ? openDialogs[openDialogs.length - 1] : document.body;
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.top = "0";
  ta.style.left = "-9999px";
  ta.style.opacity = "0";
  ta.style.pointerEvents = "none";
  host.appendChild(ta);
  try {
    ta.focus({ preventScroll: true });
  } catch {
    ta.focus();
  }
  ta.select();
  try {
    ta.setSelectionRange(0, text.length);
  } catch {}
  let copied = false;
  const onCopy = (event) => {
    if (event.clipboardData) {
      event.clipboardData.setData("text/plain", text);
      event.preventDefault();
      copied = true;
    }
  };
  document.addEventListener("copy", onCopy);
  try {
    copied = document.execCommand("copy") || copied;
  } catch {
    /* 忽略同步复制异常 */
  }
  document.removeEventListener("copy", onCopy);
  ta.remove();
  return copied;
}

function resolveViewFromPath(pathname) {
  if (pathname === "/monitor") return "monitor";
  if (pathname === "/definitions") return "definitions";
  return "dashboard";
}

const state = {
  view: resolveViewFromPath(window.location.pathname),
  meta: {
    workspace_root: "",
    formula_db: "",
    target_apps: ["scada", "pas", "agc", "fes", "model", "simulator", "public"],
    builtin_functions: [],
    scheduler: { running: false, cycle_count: 0 },
  },
  types: [],
  formulas: [],
  monitorData: { summary: {}, formulas: [], scheduler: {} },
  dashboardData: null,
  dashSseSource: null,
  lastDashRevision: -1,

  // 定义页状态
  selectedTypeId: null, // null = 全部公式
  expandedTypes: new Set(),
  selectedFormulaId: null,
  checkedFormulaIds: new Set(),
  draft: null,
  isDirty: false,
  previewMap: {}, // slot_index -> {before, after, ok, error}
  editorErrorLine: null,
  varRenameOrigin: {}, // slot_index -> 改名前的原始变量名
  defSort: { key: "compute_order", dir: "asc" },

  // 监视页状态
  monSelectedId: null,
  monHistory: [],
  monSubtab: "operands",
  monLogs: [],
  monSort: { key: "code", dir: "asc" },
  pollMode: "sse", // "sse" | "1000" | "2000" | "5000" | "10000" | "0"
  pollMs: 2000,
  pollTimer: null,
  sseSource: null,
  lastMonRevision: -1,
  prevMonRunEpochs: {}, // formula_id -> last_epoch_ms（用于检测新回写触发变位微闪动）
  trendVar: "",
  trendAgg: "first", // first | avg | max | min | sum
  chartHoverIdx: -1,

  // 向量对照 / 依赖拓扑状态
  vectorModalSnap: null,
  depsData: null,

  // 工作区多级 SQLite 元数据缓存（支撑变量绑定全选择题级联下拉）
  dbCache: {
    databases: [], // [{path, name, dir, size_bytes}]
    tablesByDb: {}, // db_path -> [{name, chn_name, row_count}]
    tableDataByKey: {}, // "db_path::table_name" -> {columns, rows, total, pk_columns}
    loadingKeys: new Set(),
  },

  // 单元格/向量拾取弹窗状态
  picker: {
    open: false,
    slotIndex: 1,
    tree: null,
    expandedDirs: new Set([""]),
    selectedDb: "",
    tables: [],
    selectedTable: "",
    selectedCol: "",
    mode: "empty", // empty | all | rows
    selectedPks: [], // [{idx: 20}, ...]
    rowsData: null,
    page: 1,
  },

  // 分类弹窗状态
  typeModal: {
    mode: "create", // create | edit
    typeId: null,
  },

  // 高危确认弹窗回调
  confirmCb: null,

  // 角色权限、版本对比、性能排行与事件触发状态
  auth: {
    authenticated: false,
    username: "engineer",
    role: "engineer",
    display_name: "系统工程师",
    can_edit: true,
    auth_mode: "optional",
    locked: false,
  },
  versions: {
    formulaId: null,
    items: [],
    selectedVersionId: null,
    diff: null,
  },
  perf: {
    thresholdMs: 50,
    sortBy: "p95_ms",
    data: null,
  },
  events: {
    tab: "recent", // recent | watched | bus
    data: null,
  },
  templates: {
    items: [],
    categories: [],
    selectedId: null,
  },
  audit: {
    data: null,
  },
  bus: {
    status: null,
  },
  ai: {
    config: null,
    sessions: [],
    turns: [],
    currentSessionId: null,
    currentRunId: null,
    currentTurnId: null,
    activeTurnObj: null,
    selectedTurnId: null,
    currentResult: null,
    activeTab: "log",
    streaming: false,
    abortCtrl: null,
    draftRegistry: {},
    queue: [],
    queueCollapsed: false,
    sidebarOpen: true,
    sidebarMode: "docked",
    sidebarWidth: 248,
    maximized: false,
    winRect: null,
  },
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

/* ---------------- 工具函数 ---------------- */

async function apiFetch(url, options = {}) {
  const opts = {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  };
  const resp = await fetch(url, opts);
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!resp.ok) {
    const msg = (data && (data.detail || data.message)) || `HTTP ${resp.status}`;
    if (resp.status === 403 && url !== "/api/auth/me") {
      refreshAuthSession().catch(() => {});
    }
    throw new Error(msg);
  }
  return data;
}

function toast(message, kind = "info") {
  const stack = $("#toastStack");
  const el = document.createElement("div");
  el.className = `toast is-${kind}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.remove();
  }, 3600);
}

function escHtml(v) {
  return String(v ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtNum(v, digits = 3) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  if (Math.abs(n) >= 1e6 || (Math.abs(n) > 0 && Math.abs(n) < 1e-4)) {
    return n.toExponential(3);
  }
  return n.toFixed(digits);
}

function normalizeEpochMs(value) {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return null;
  if (num >= 1e17) return Math.floor(num / 1e6);
  if (num >= 1e14) return Math.floor(num / 1e3);
  if (num < 1e11) return Math.trunc(num * 1000);
  return Math.trunc(num);
}

function fmtTimeFullMs(value) {
  if (value === null || value === undefined || value === "") return "—";
  const isNumLike = typeof value === "number" || /^\d+$/.test(String(value).trim());
  const ms = isNumLike ? normalizeEpochMs(value) : null;
  const d = isNumLike ? (ms ? new Date(ms) : new Date(NaN)) : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${String(d.getMilliseconds()).padStart(3, "0")}`;
}

function fmtTimeShort(iso) {
  if (iso === null || iso === undefined || iso === "") return "—";
  if (typeof iso === "number" || /^\d+$/.test(String(iso).trim())) {
    const ms = normalizeEpochMs(iso);
    if (!ms) return "—";
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "—";
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${String(d.getMilliseconds()).padStart(3, "0")}`;
  }
  const m = String(iso).match(/T(\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?)/);
  return m ? m[1] : String(iso).slice(0, 23);
}

function normalizeRowSelector(pk) {
  if (!pk || typeof pk !== "object") return { mode: "empty" };
  if (pk.mode === "empty") return { mode: "empty" };
  if (pk.mode === "all") return { mode: "all" };
  if (pk.mode === "rows") {
    const pks = Array.isArray(pk.pks) ? pk.pks.filter((x) => x && Object.keys(x).length > 0) : [];
    return pks.length ? { mode: "rows", pks } : { mode: "empty" };
  }
  return Object.keys(pk).length ? { mode: "rows", pks: [pk] } : { mode: "empty" };
}

function formatPkShort(pk) {
  const norm = normalizeRowSelector(pk);
  if (norm.mode === "empty") return "[]";
  if (norm.mode === "all") return "[*]";
  const pks = norm.pks || [];
  const one = (obj) => Object.entries(obj).map(([k, v]) => `${k}=${v}`).join(",");
  if (pks.length === 1) return one(pks[0]);
  return `[${pks.length}] ${pks.slice(0, 2).map(one).join("; ")}${pks.length > 2 ? "..." : ""}`;
}

function fmtVec(vec, digits = 3) {
  if (!Array.isArray(vec)) {
    return vec === null || vec === undefined ? "—" : `[${fmtNum(vec, digits)}]`;
  }
  if (vec.length === 0) return "[]";
  if (vec.length === 1) return `[${fmtNum(vec[0], digits)}]`;
  const head = vec.slice(0, 2).map((v) => fmtNum(v, 2)).join(", ");
  return `[${vec.length}] ${head}${vec.length > 2 ? ", …" : ""}`;
}

function fmtVecFull(vec) {
  if (!Array.isArray(vec)) return vec === null || vec === undefined ? "—" : `[${vec}]`;
  return `[${vec.map((v) => (v === null || v === undefined ? "None" : fmtNum(v, 4))).join(", ")}]`;
}

function statusBadgeHtml(status) {
  const map = {
    ok: ["badge-ok", I18N.t("status.ok")],
    error: ["badge-danger", I18N.t("status.error")],
    idle: ["badge-muted", I18N.t("status.idle")],
    disabled: ["badge-muted", I18N.t("status.disabled")],
  };
  const [cls, label] = map[status] || ["badge-muted", status || "—"];
  return `<span class="badge ${cls}">${escHtml(label)}</span>`;
}

const PYTHON_KEYWORDS = new Set([
  "False", "None", "True", "and", "as", "assert", "async", "await", "break",
  "class", "continue", "def", "del", "elif", "else", "except", "finally",
  "for", "from", "global", "if", "import", "in", "is", "lambda", "nonlocal",
  "not", "or", "pass", "raise", "return", "try", "while", "with", "yield",
]);

function isValidPythonVarName(name) {
  const s = String(name || "").trim();
  if (!s || PYTHON_KEYWORDS.has(s)) return false;
  return /^[\p{L}_][\p{L}\p{N}_]*$/u.test(s);
}

function roleLabel(role) {
  if (role === "write") return I18N.t("role.write");
  if (role === "readwrite") return I18N.t("role.readwrite");
  return I18N.t("role.read");
}

function roleBadgeClass(role) {
  if (role === "write") return "badge-accent";
  if (role === "readwrite") return "badge-ok";
  return "badge-muted";
}

function openConfirm(message, onConfirm) {
  state.confirmCb = onConfirm;
  $("#confirmMessage").textContent = message;
  $("#confirmModal").classList.remove("hidden");
  // 默认聚焦取消按钮，防止误触高危操作
  $("#btnConfirmCancel").focus();
}

function closeConfirm() {
  state.confirmCb = null;
  $("#confirmModal").classList.add("hidden");
}

/* ---------------- 主题与语言（完整同步 SCADA 14 套官方主题） ---------------- */

const THEME_CATALOG = [
  { id: "celestial-aurora", key: "theme.celestialAurora", dark: true, swatch: "linear-gradient(135deg,#0B1024 30%,#7DD3FC 65%,#C4B5FD 100%)" },
  { id: "precision-dark", key: "theme.precisionDark", dark: true, swatch: "linear-gradient(135deg,#0D1117 45%,#38BDF8 100%)" },
  { id: "ocean-slate", key: "theme.oceanSlate", dark: true, swatch: "linear-gradient(135deg,#0B192C 45%,#38BDF8 100%)" },
  { id: "nord-dark", key: "theme.nordDark", dark: true, swatch: "linear-gradient(135deg,#2E3440 45%,#88C0D0 100%)" },
  { id: "industrial-amber", key: "theme.industrialAmber", dark: true, swatch: "linear-gradient(135deg,#181512 45%,#F59E0B 100%)" },
  { id: "glassmorphism", key: "theme.glassmorphism", dark: true, swatch: "linear-gradient(135deg,#0F172A 40%,#60A5FA 100%)" },
  { id: "sci-fi-cyan", key: "theme.sciFiCyan", dark: true, swatch: "linear-gradient(135deg,#040812 40%,#00E5FF 100%)" },
  { id: "sci-fi-purple", key: "theme.sciFiPurple", dark: true, swatch: "linear-gradient(135deg,#090614 40%,#C084FC 100%)" },
  { id: "sci-fi-matrix", key: "theme.sciFiMatrix", dark: true, swatch: "linear-gradient(135deg,#040D08 40%,#00E676 100%)" },
  { id: "ethereal-mist", key: "theme.etherealMist", dark: false, swatch: "linear-gradient(135deg,#F1F5FF 35%,#4F7CFF 75%,#9B7BFF 100%)" },
  { id: "minimalist-light", key: "theme.minimalistLight", dark: false, swatch: "linear-gradient(135deg,#F4F6F8 45%,#2563EB 100%)" },
  { id: "arctic-frost", key: "theme.arcticFrost", dark: false, swatch: "linear-gradient(135deg,#F0F6FB 45%,#0284C7 100%)" },
  { id: "warm-paper", key: "theme.warmPaper", dark: false, swatch: "linear-gradient(135deg,#F6F2E9 45%,#15803D 100%)" },
  { id: "slate-daylight", key: "theme.slateDaylight", dark: false, swatch: "linear-gradient(135deg,#EDF1F5 45%,#1D4ED8 100%)" },
  { id: "bento-grid", key: "theme.bentoGrid", dark: false, swatch: "linear-gradient(135deg,#F5F5F7 45%,#0071E3 100%)" },
  { id: "editorial", key: "theme.editorial", dark: false, swatch: "linear-gradient(135deg,#FAF9F6 45%,#9F1239 100%)" },
];

const SCADA_THEMES = THEME_CATALOG.map((t) => t.id);
const SCADA_DARK_THEMES = new Set(THEME_CATALOG.filter((t) => t.dark).map((t) => t.id));

const prefsUiState = {
  currentTheme: "celestial-aurora",
  expandedGroups: new Set(["dark"]),
  activePopId: "",
  activeAnchor: null,
};

function updatePrefsButtonTitle() {
  const btn = $("#btnPrefs");
  if (!btn) return;
  const meta = THEME_CATALOG.find((t) => t.id === prefsUiState.currentTheme);
  const themeName = meta ? I18N.t(meta.key) : prefsUiState.currentTheme;
  const langMap = { "zh-CN": "中文", "en-US": "EN", "ru-RU": "RU" };
  btn.title = `${I18N.t("prefs.title")} · ${themeName} · ${langMap[I18N.lang] || I18N.lang}`;
}

function isFullscreenActive() {
  return Boolean(document.fullscreenElement || document.webkitFullscreenElement);
}

function updateFullscreenButtonUi() {
  const btn = $("#btnFullscreen");
  const icon = $("#fullscreenIcon");
  if (!btn || !icon) return;
  const active = isFullscreenActive();
  btn.classList.toggle("is-active", active);
  btn.setAttribute("aria-pressed", active ? "true" : "false");
  btn.title = I18N.t(active ? "action.exitFullscreen" : "action.fullscreen");
  icon.innerHTML = active
    ? `<path d="M8 3v3a2 2 0 0 1-2 2H3m18 0h-3a2 2 0 0 1-2-2V3m0 18v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3"/>`
    : `<path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/>`;
}

async function toggleFullscreen() {
  try {
    if (!isFullscreenActive()) {
      const root = document.documentElement;
      if (root.requestFullscreen) {
        await root.requestFullscreen();
      } else if (root.webkitRequestFullscreen) {
        await root.webkitRequestFullscreen();
      }
    } else if (document.exitFullscreen) {
      await document.exitFullscreen();
    } else if (document.webkitExitFullscreen) {
      await document.webkitExitFullscreen();
    }
  } catch (err) {
    toast(err?.message || "Fullscreen unavailable", "warn");
  } finally {
    updateFullscreenButtonUi();
    redrawActiveCanvas();
  }
}

function renderPrefsPopover() {
  const list = $("#prefsThemeList");
  if (!list) return;
  $$("#prefsPopover [data-set-lang]").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.setLang === I18N.lang);
  });

  const renderGroup = (grpId, titleKey, items) => {
    const open = prefsUiState.expandedGroups.has(grpId);
    let html = `
      <button type="button" class="prefs-group-head" data-prefs-group="${grpId}">
        <span class="pop-caret">${open ? "▾" : "▸"}</span>
        <span class="pop-label">${escHtml(I18N.t(titleKey))}</span>
        <span class="pop-meta">${items.length}</span>
      </button>`;
    if (open) {
      html += items
        .map((t) => {
          const active = t.id === prefsUiState.currentTheme;
          return `
            <button type="button" class="prefs-theme-item ${active ? "is-active" : ""}" data-set-theme="${escHtml(t.id)}">
              <span class="theme-swatch" style="background:${t.swatch}"></span>
              <span class="prefs-theme-name">${escHtml(I18N.t(t.key))}</span>
            </button>`;
        })
        .join("");
    }
    return html;
  };

  const darkItems = THEME_CATALOG.filter((t) => t.dark);
  const lightItems = THEME_CATALOG.filter((t) => !t.dark);
  list.innerHTML =
    renderGroup("dark", "prefs.darkGroup", darkItems) +
    renderGroup("light", "prefs.lightGroup", lightItems);
}

function closeMergedPopovers() {
  ["#prefsPopover", "#manualPopover", "#defFilterPopover", "#monFilterPopover"].forEach((sel) => {
    const el = $(sel);
    if (el) el.classList.add("hidden");
  });
  ["#btnPrefs", "#btnManual", "#btnDefFilter", "#btnMonFilter"].forEach((sel) => {
    const b = $(sel);
    if (b) b.setAttribute("aria-expanded", "false");
  });
  prefsUiState.activePopId = "";
  prefsUiState.activeAnchor = null;
}

function positionMergedPopover(popEl, anchorEl) {
  if (!popEl || !anchorEl) return;
  const r = anchorEl.getBoundingClientRect();
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const popW = popEl.offsetWidth || 248;
  const popH = Math.min(popEl.offsetHeight || 260, Math.round(vh * 0.6));
  // 右对齐或左对齐，确保不越出屏幕
  let left = r.left + popW <= vw - 10 ? r.left : Math.max(10, r.right - popW);
  if (left < 10) left = 10;
  let top = r.bottom + 6;
  if (top + popH > vh - 10 && r.top > popH + 16) {
    top = r.top - popH - 6;
  }
  popEl.style.left = `${Math.round(left)}px`;
  popEl.style.top = `${Math.round(Math.max(10, top))}px`;
}

function toggleMergedPopover(popId, anchorEl) {
  const pop = $(popId);
  if (!pop || !anchorEl) return;
  const wasOpen = !pop.classList.contains("hidden");
  closeCellPopover();
  closeMergedPopovers();
  if (wasOpen) return;

  if (popId === "#prefsPopover") {
    const isDark = SCADA_DARK_THEMES.has(prefsUiState.currentTheme);
    prefsUiState.expandedGroups = new Set([isDark ? "dark" : "light"]);
    renderPrefsPopover();
  }
  pop.classList.remove("hidden");
  anchorEl.setAttribute("aria-expanded", "true");
  prefsUiState.activePopId = popId;
  prefsUiState.activeAnchor = anchorEl;
  positionMergedPopover(pop, anchorEl);
}

function updateFilterBadges() {
  // 公式定义页筛选计数
  const defApp = $("#defAppFilter") ? $("#defAppFilter").value : "";
  const defEn = $("#defEnableFilter") ? $("#defEnableFilter").value : "all";
  const defCnt = (defApp ? 1 : 0) + (defEn && defEn !== "all" ? 1 : 0);
  const defBtn = $("#btnDefFilter");
  const defBadge = $("#defFilterBadge");
  if (defBtn && defBadge) {
    defBtn.classList.toggle("has-filters", defCnt > 0);
    defBadge.textContent = String(defCnt);
    defBadge.classList.toggle("hidden", defCnt === 0);
  }

  // 实时监视页筛选计数
  const monType = $("#monTypeFilter") ? $("#monTypeFilter").value : "";
  const monApp = $("#monAppFilter") ? $("#monAppFilter").value : "";
  const monSt = $("#monStatusFilter") ? $("#monStatusFilter").value : "all";
  const monCnt = (monType ? 1 : 0) + (monApp ? 1 : 0) + (monSt && monSt !== "all" ? 1 : 0);
  const monBtn = $("#btnMonFilter");
  const monBadge = $("#monFilterBadge");
  if (monBtn && monBadge) {
    monBtn.classList.toggle("has-filters", monCnt > 0);
    monBadge.textContent = String(monCnt);
    monBadge.classList.toggle("hidden", monCnt === 0);
  }
}

function applyLanguage(lang) {
  hideInstantTooltip();
  I18N.setLang(lang);
  applySidebarModeUi();
  updatePrefsButtonTitle();
  updateFullscreenButtonUi();
  renderPrefsPopover();
  renderAppFilters();
  renderTypeFilters();
  renderTypeTree();
  renderFormulaList();
  renderEditor();
  renderMonitorTable();
  if (state.dashboardData) renderDashboard(state.dashboardData);
  updateSchedulerUi(state.monitorData.scheduler || state.meta.scheduler);
  updateFilterBadges();
  applyAuthState(state.auth);
  drawTrendChart();
  if (!$("#aiModal")?.classList.contains("hidden")) {
    renderAiHistorySidebar(true);
    renderAiCommandQueue();
    if (state.ai.currentResult) renderAiResultPane(state.ai.currentResult, true);
  }
  requestAnimationFrame(() => syncSideNavIndicator(true));
}

function applyTheme(themeName) {
  const chosen = SCADA_THEMES.includes(themeName) ? themeName : "celestial-aurora";
  const scheme = SCADA_DARK_THEMES.has(chosen) ? "dark" : "light";
  prefsUiState.currentTheme = chosen;
  document.documentElement.setAttribute("data-theme", chosen);
  document.documentElement.setAttribute("data-color-scheme", scheme);
  localStorage.setItem("formula_theme_v2", chosen);
  localStorage.setItem("scada_ui_theme", chosen);
  localStorage.setItem("formula_theme", chosen);
  updatePrefsButtonTitle();
  if (!$("#prefsPopover")?.classList.contains("hidden")) {
    renderPrefsPopover();
  }
  syncAiResultIframeTheme();
  drawTrendChart();
  if (state.view === "dashboard") {
    requestAnimationFrame(drawHeroFlowLines);
  }
  if (!$("#depsModal").classList.contains("hidden") && state.depsData) {
    renderDepsSvg(state.depsData);
  }
}

function switchView(viewName, pushHistory = true) {
  if (viewName === "monitor") state.view = "monitor";
  else if (viewName === "definitions") state.view = "definitions";
  else state.view = "dashboard";

  document.body.classList.toggle("view-dashboard", state.view === "dashboard");

  $$(".mode-tab").forEach((btn) => {
    const active = btn.dataset.view === state.view;
    btn.classList.toggle("is-active", active);
    if (active) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });
  syncSideNavIndicator(false);
  $("#viewDashboard").classList.toggle("is-active", state.view === "dashboard");
  $("#viewDefinitions").classList.toggle("is-active", state.view === "definitions");
  $("#viewMonitor").classList.toggle("is-active", state.view === "monitor");

  if (pushHistory) {
    const targetUrl =
      state.view === "monitor"
        ? "/monitor"
        : state.view === "definitions"
          ? "/definitions"
          : "/";
    if (window.location.pathname !== targetUrl) {
      window.history.pushState({}, "", targetUrl);
    }
  }

  if (state.view === "monitor") {
    stopDashboardLive();
    refreshMonitor().then(() => {
      requestAnimationFrame(drawTrendChart);
    });
    startMonitorPolling();
  } else if (state.view === "dashboard") {
    stopMonitorPolling();
    refreshDashboard();
    startDashboardLive();
  } else {
    stopMonitorPolling();
    stopDashboardLive();
  }
}

/* ---------------- SCADA 风格大屏幕主画面渲染与动态 SVG 流线 ---------------- */

function startLiveClock() {
  const el = $("#liveClock");
  if (!el) return;
  const tick = () => {
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    el.textContent = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  };
  tick();
  setInterval(tick, 1000);
}

async function refreshDashboard() {
  try {
    const data = await apiFetch("/api/dashboard");
    state.dashboardData = data;
    if (data.revision !== undefined) state.lastDashRevision = data.revision;
    if (data.scheduler) {
      state.meta.scheduler = data.scheduler;
      state.monitorData.scheduler = data.scheduler;
    }
    updateKpiStrip(data.summary, data.scheduler);
    renderDashboard(data);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderDashboard(data) {
  if (!data) return;
  const s = data.summary || {};
  const sched = data.scheduler || state.meta.scheduler || {};

  // 1. 顶部 5 联 KPI 卡
  $("#dashKpiActive").textContent = String(s.enabled ?? 0);
  $("#dashKpiTotalUnit").textContent = `/ ${s.total ?? 0}`;
  const healthPct = Number(s.health_pct ?? 100);
  const healthText = Number.isInteger(healthPct) ? String(healthPct) : healthPct.toFixed(1);
  $("#dashKpiHealth").textContent = healthText;
  $("#dashKpiWritten").textContent = String(s.written ?? 0);
  $("#dashKpiAvgMs").textContent = fmtNum(s.avg_duration_ms ?? 0, 2);
  $("#dashKpiCycles").textContent = String(sched.cycle_count ?? 0);
  const slowCnt = Number(s.slow_formulas ?? 0);
  const slowBadge = $("#perfSlowBadge");
  if (slowBadge) {
    slowBadge.textContent = String(slowCnt);
    slowBadge.classList.toggle("hidden", slowCnt <= 0);
  }

  // 2. 舞台右上角环境微标
  $("#dashEnvDbs").textContent = String(s.db_total ?? 0);
  $("#dashEnvEdges").textContent = String(s.dep_edges ?? 0);
  const alerts = Number(s.dep_alerts ?? 0);
  $("#dashEnvAlerts").textContent = String(alerts);
  $("#dashEnvAlertBtn").classList.toggle("has-alert", alerts > 0);
  const slowCntEnv = Number(s.slow_formulas ?? 0);
  const slowEnvEl = $("#dashEnvSlow");
  if (slowEnvEl) slowEnvEl.textContent = String(slowCntEnv);
  $("#dashEnvSlowBtn")?.classList.toggle("has-alert", slowCntEnv > 0);
  const watchedPts = Number((sched.event_watch && sched.event_watch.watched_points) ?? 0);
  const watchEnvEl = $("#dashEnvWatch");
  if (watchEnvEl) watchEnvEl.textContent = String(watchedPts);

  // 3. 中央八角计算引擎 HUD
  $("#dashHudPct").textContent = healthText;
  $("#dashHudSub").textContent = `OK ${s.ok ?? 0} / ${s.enabled ?? 0} · ${fmtNum(s.avg_duration_ms ?? 0, 2)} ms`;
  const arc = $("#dashHudArc");
  if (arc) {
    const circumference = 257.61;
    const clamped = Math.max(0, Math.min(100, healthPct));
    arc.setAttribute("stroke-dashoffset", String((circumference * (1 - clamped / 100)).toFixed(2)));
  }

  // 4. 左侧 SQLite 输入数据源节点
  const srcList = $("#dashSourceNodes");
  const sources = data.source_dbs || [];
  if (!sources.length) {
    srcList.innerHTML = `<div class="feed-empty">—</div>`;
  } else {
    srcList.innerHTML = sources
      .map((db) => {
        const cls = db.active ? "is-active" : "is-idle";
        const readVarsText = I18N.t("dash.readVars", { n: db.read_vars ?? 0 });
        return `
          <button type="button" class="energy-node ${cls}" data-dash-source="${escHtml(db.name)}" data-flow-state="${db.active ? "active" : "idle"}" title="${escHtml(db.db_path)}">
            <span class="node-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14c0 1.66 4.03 3 9 3s9-1.34 9-3V5"/><path d="M3 12c0 1.66 4.03 3 9 3s9-1.34 9-3"/></svg>
            </span>
            <span class="node-main">
              <span class="node-name">${escHtml(db.name)}</span>
              <span class="node-sub">${escHtml(readVarsText)}</span>
            </span>
            <span class="node-metric">
              <strong class="node-val">${db.formula_count ?? 0}</strong>
              <span class="node-unit">${escHtml(I18N.t("kpi.total"))}</span>
            </span>
          </button>`;
      })
      .join("");
  }

  // 5. 右侧目标应用回写输出节点
  const tgtList = $("#dashTargetNodes");
  const apps = data.target_apps || [];
  if (!apps.length) {
    tgtList.innerHTML = `<div class="feed-empty">—</div>`;
  } else {
    tgtList.innerHTML = apps
      .map((a) => {
        const hasErr = (a.error || 0) > 0;
        const isActive = (a.ok || 0) > 0 || (a.written || 0) > 0;
        const cls = hasErr ? "is-error" : isActive ? "is-active" : "is-idle";
        const flowState = hasErr ? "error" : isActive ? "active" : "idle";
        const writtenText = I18N.t("dash.appWritten", { w: a.written ?? 0 });
        return `
          <button type="button" class="energy-node ${cls}" data-dash-app="${escHtml(a.app)}" data-flow-state="${flowState}">
            <span class="node-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>
            </span>
            <span class="node-main">
              <span class="node-name">${escHtml(String(a.app || "").toUpperCase())}</span>
              <span class="node-sub">${escHtml(writtenText)}</span>
            </span>
            <span class="node-metric">
              <strong class="node-val">${a.ok ?? 0}/${a.enabled ?? 0}</strong>
              <span class="node-unit">OK</span>
            </span>
          </button>`;
      })
      .join("");
  }

  // 6. 底部左侧：公式分类统计卡
  const catWrap = $("#dashCategoryItems");
  const cats = data.categories || [];
  if (!cats.length) {
    catWrap.innerHTML = `<div class="feed-empty">—</div>`;
  } else {
    catWrap.innerHTML = cats
      .map(
        (c) => `
        <button type="button" class="mini-kpi-card" data-dash-cat="${c.type_id}">
          <span class="mini-kpi-name">${escHtml(c.name)}</span>
          <span class="mini-kpi-nums">
            <strong>${c.enabled}/${c.total}</strong>
            <span>OK ${c.ok}</span>
          </span>
        </button>`
      )
      .join("");
  }

  // 7. 底部右侧：最新计算与回写实时流水
  const feedWrap = $("#dashLiveFeed");
  const logs = data.recent_logs || [];
  if (!logs.length) {
    feedWrap.innerHTML = `<div class="feed-empty">—</div>`;
  } else {
    feedWrap.innerHTML = logs
      .map((l) => {
        const badge =
          l.status === "error"
            ? `<span class="badge badge-danger">ERR</span>`
            : l.write_back
              ? `<span class="badge badge-ok">WRITE</span>`
              : `<span class="badge badge-muted">NOOP</span>`;
        const valText =
          l.status === "error"
            ? l.error_message || "error"
            : l.output_value !== null && l.output_value !== undefined
              ? fmtNum(l.output_value, 4)
              : "—";
        const fCode = l.code || l.formula_code || `#${l.formula_id}`;
        const fName = l.name || l.formula_name || fCode;
        return `
          <div class="feed-item" data-dash-log-fid="${l.formula_id}">
            <span class="feed-time">${escHtml(fmtTimeShort(l.run_at))}</span>
            <span class="feed-code" title="${escHtml(fName)}">${escHtml(fCode)}</span>
            <span class="feed-val" title="${escHtml(valText)}">${escHtml(valText)}</span>
            <span>${badge}</span>
            <span class="feed-ms">${l.duration_ms != null ? `${fmtNum(l.duration_ms, 2)}ms` : "—"}</span>
          </div>`;
      })
      .join("");
  }

  // 等 DOM 布局完成后计算真实坐标绘制动态 SVG 贝塞尔流线
  requestAnimationFrame(() => requestAnimationFrame(drawHeroFlowLines));
}

function drawHeroFlowLines() {
  if (state.view !== "dashboard") return;
  const stage = $("#heroStage");
  const svg = $("#heroFlowSvg");
  const tracksG = $("#heroFlowTracks");
  const pathsG = $("#heroFlowPaths");
  const hud = $("#heroCenterHud");
  if (!stage || !svg || !tracksG || !pathsG || !hud) return;

  const sRect = stage.getBoundingClientRect();
  if (sRect.width < 120 || sRect.height < 100) return;

  svg.setAttribute("viewBox", `0 0 ${sRect.width} ${sRect.height}`);
  const hRect = hud.getBoundingClientRect();
  const hudLeftX = hRect.left - sRect.left + 8;
  const hudRightX = hRect.right - sRect.left - 8;
  const hudMidY = hRect.top - sRect.top + hRect.height / 2;

  const leftNodes = Array.from(document.querySelectorAll("#dashSourceNodes .energy-node"));
  const rightNodes = Array.from(document.querySelectorAll("#dashTargetNodes .energy-node"));

  const trackParts = [];
  const pathParts = [];

  const appendCurve = (x1, y1, x2, y2, kind, flowState) => {
    const dx = Math.max(36, Math.abs(x2 - x1) * 0.48);
    const d = `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${(x1 + dx).toFixed(1)} ${y1.toFixed(1)}, ${(x2 - dx).toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`;
    const idleCls = flowState === "idle" ? " idle" : "";
    const outCls = kind === "output" ? " output" : "";
    const errCls = flowState === "error" ? " error" : "";
    trackParts.push(`<path class="flow-track${outCls}${idleCls}" d="${d}" />`);
    pathParts.push(`<path class="flow-path${outCls}${errCls}${idleCls}" d="${d}" />`);
  };

  leftNodes.forEach((node, idx) => {
    const r = node.getBoundingClientRect();
    const x1 = r.right - sRect.left;
    const y1 = r.top - sRect.top + r.height / 2;
    const spread = leftNodes.length > 1 ? (idx - (leftNodes.length - 1) / 2) * 16 : 0;
    appendCurve(x1, y1, hudLeftX, hudMidY + spread, "input", node.dataset.flowState || "idle");
  });

  rightNodes.forEach((node, idx) => {
    const r = node.getBoundingClientRect();
    const x2 = r.left - sRect.left;
    const y2 = r.top - sRect.top + r.height / 2;
    const spread = rightNodes.length > 1 ? (idx - (rightNodes.length - 1) / 2) * 16 : 0;
    appendCurve(hudRightX, hudMidY + spread, x2, y2, "output", node.dataset.flowState || "idle");
  });

  tracksG.innerHTML = trackParts.join("");
  pathsG.innerHTML = pathParts.join("");
}

function startDashboardLive() {
  stopDashboardLive();
  if (typeof EventSource === "undefined") return;
  const es = new EventSource("/api/monitor/stream");
  es.addEventListener("update", (ev) => {
    if (document.hidden || state.view !== "dashboard") return;
    try {
      const msg = JSON.parse(ev.data || "{}");
      if (msg.scheduler) {
        state.meta.scheduler = msg.scheduler;
        state.monitorData.scheduler = msg.scheduler;
        updateSchedulerUi(msg.scheduler);
        $("#dashKpiCycles").textContent = String(msg.scheduler.cycle_count ?? 0);
      }
      if (msg.revision !== undefined && msg.revision !== state.lastDashRevision) {
        state.lastDashRevision = msg.revision;
        refreshDashboard();
      }
    } catch {
      refreshDashboard();
    }
  });
  state.dashSseSource = es;
}

function stopDashboardLive() {
  if (state.dashSseSource) {
    state.dashSseSource.close();
    state.dashSseSource = null;
  }
}

/* ---------------- 数据加载与 KPI 更新 ---------------- */

async function ensureWorkspaceDatabases(force = false) {
  if (!force && state.dbCache.databases.length > 0) return state.dbCache.databases;
  const res = await apiFetch("/api/workspace/databases?include_hidden=false");
  state.dbCache.databases = res.items || [];
  return state.dbCache.databases;
}

async function ensureDbTables(dbPath) {
  if (!dbPath) return [];
  if (state.dbCache.tablesByDb[dbPath]) return state.dbCache.tablesByDb[dbPath];
  const k = `tbl:${dbPath}`;
  if (state.dbCache.loadingKeys.has(k)) return [];
  state.dbCache.loadingKeys.add(k);
  try {
    const res = await apiFetch(`/api/workspace/tables?db_path=${encodeURIComponent(dbPath)}`);
    state.dbCache.tablesByDb[dbPath] = res.items || [];
    return state.dbCache.tablesByDb[dbPath];
  } catch {
    state.dbCache.tablesByDb[dbPath] = [];
    return [];
  } finally {
    state.dbCache.loadingKeys.delete(k);
  }
}

async function ensureTableDetail(dbPath, tableName) {
  if (!dbPath || !tableName) return null;
  const key = `${dbPath}::${tableName}`;
  if (state.dbCache.tableDataByKey[key]) return state.dbCache.tableDataByKey[key];
  const lk = `rows:${key}`;
  if (state.dbCache.loadingKeys.has(lk)) return null;
  state.dbCache.loadingKeys.add(lk);
  try {
    const res = await apiFetch(
      `/api/workspace/table-rows?db_path=${encodeURIComponent(dbPath)}&table_name=${encodeURIComponent(tableName)}&page=1&page_size=200`
    );
    state.dbCache.tableDataByKey[key] = res;
    return res;
  } catch {
    return null;
  } finally {
    state.dbCache.loadingKeys.delete(lk);
  }
}

async function preloadDraftBindings(draft) {
  if (!draft || !draft.operands) return;
  await ensureWorkspaceDatabases();
  const tasks = [];
  for (const op of draft.operands) {
    if (op.db_path) {
      tasks.push(ensureDbTables(op.db_path));
      if (op.table_name) {
        tasks.push(ensureTableDetail(op.db_path, op.table_name));
      }
    }
  }
  if (tasks.length) {
    await Promise.all(tasks);
    if (state.draft && state.draft.id === draft.id) {
      renderOperandsTable();
    }
  }
}

async function loadMeta() {
  const [meta] = await Promise.all([
    apiFetch("/api/meta"),
    ensureWorkspaceDatabases().catch(() => []),
  ]);
  state.meta = meta;
  const badge = $("#dbPathBadge");
  badge.textContent = state.meta.formula_db;
  badge.title = `${state.meta.formula_db}\nWorkspace: ${state.meta.workspace_root}`;
  if (meta.slow_threshold_ms !== undefined && meta.slow_threshold_ms !== null) {
    state.perf.thresholdMs = Number(meta.slow_threshold_ms) || 50;
    const thrInp = $("#perfThresholdInput");
    if (thrInp) thrInp.value = String(state.perf.thresholdMs);
  }
  renderAppFilters();
  updateSchedulerUi(state.meta.scheduler);
  if (meta.auth) applyAuthState(meta.auth);
}

function updateSchedulerUi(sched) {
  if (!sched) return;
  const running = Boolean(sched.running);
  const schedDot = $("#schedDotTop");
  if (schedDot) schedDot.classList.toggle("is-running", running);
  const schedLbl = $("#schedLabelTop");
  const schedTitle = I18N.t(running ? "sched.running" : "sched.stopped");
  if (schedLbl) schedLbl.textContent = schedTitle;
  const schedBtn = $("#btnToggleSchedTop");
  if (schedBtn) {
    schedBtn.classList.toggle("is-running", running);
    schedBtn.title = schedTitle;
    schedBtn.setAttribute("aria-label", schedTitle);
  }
  $("#kpiCycles").textContent = String(sched.cycle_count ?? 0);

  const ew = sched.event_watch || {};
  const ewDot = $("#eventWatchDot");
  if (ewDot) ewDot.classList.toggle("hidden", !ew.active);
  const modalDot = $("#eventWatchModalDot");
  const modalLbl = $("#eventWatchModalLabel");
  const ewTitle = I18N.t(ew.enabled ? "events.watchOn" : "events.watchOff");
  if (modalDot) modalDot.classList.toggle("is-running", Boolean(ew.enabled));
  if (modalLbl) modalLbl.textContent = ewTitle;
  const ewBtn = $("#btnToggleEventWatch");
  if (ewBtn) {
    ewBtn.classList.toggle("is-running", Boolean(ew.enabled));
    ewBtn.title = ewTitle;
    ewBtn.setAttribute("aria-label", ewTitle);
  }
  const tag = $("#eventsWatchTag");
  if (tag) {
    tag.textContent = `${ew.watched_formulas ?? 0}F · ${ew.watched_points ?? 0}P · #${ew.trigger_count ?? 0}`;
  }
}

function updateKpiStrip(summary, sched) {
  if (summary) {
    $("#kpiTotal").textContent = String(summary.total ?? 0);
    $("#kpiEnabled").textContent = String(summary.enabled ?? 0);
    $("#kpiOk").textContent = String(summary.ok ?? 0);
    const errEl = $("#kpiError");
    errEl.textContent = String(summary.error ?? 0);
    errEl.classList.toggle("text-danger", (summary.error ?? 0) > 0);
    $("#kpiIdle").textContent = String(summary.idle ?? 0);
    $("#kpiAvgMs").textContent = fmtNum(summary.avg_duration_ms ?? 0, 2);
    $("#kpiLastRun").textContent = fmtTimeShort(summary.last_run_at);

    const slowCnt = Number(summary.slow_formulas ?? 0);
    const slowBadge = $("#perfSlowBadge");
    if (slowBadge) {
      slowBadge.textContent = String(slowCnt);
      slowBadge.classList.toggle("hidden", slowCnt <= 0);
    }
    if (summary.slow_threshold_ms !== undefined && summary.slow_threshold_ms !== null) {
      state.perf.thresholdMs = Number(summary.slow_threshold_ms) || 50;
    }
  }
  if (sched) updateSchedulerUi(sched);
}

async function refreshDefinitionsData(keepSelection = true) {
  const [typesRes, monRes] = await Promise.all([
    apiFetch("/api/types"),
    apiFetch("/api/monitor"),
  ]);
  state.types = typesRes.items || [];
  state.formulas = monRes.formulas || [];
  state.monitorData = monRes;
  updateKpiStrip(monRes.summary, monRes.scheduler);
  renderTypeFilters();
  renderTypeTree();
  renderFormulaList();

  if (keepSelection && state.selectedFormulaId) {
    const found = state.formulas.find((f) => f.id === state.selectedFormulaId);
    if (found && !state.isDirty) {
      loadFormulaIntoEditor(found, false);
    } else if (!found) {
      selectFirstVisibleFormula();
    }
  } else {
    selectFirstVisibleFormula();
  }
  applyReadonlyGuards();
}

function selectFirstVisibleFormula() {
  const visible = getFilteredDefinitions();
  if (visible.length > 0) {
    selectFormula(visible[0].id, true);
  } else {
    state.selectedFormulaId = null;
    state.draft = null;
    state.isDirty = false;
    renderEditor();
  }
}

function renderAppFilters() {
  const apps = state.meta.target_apps || [];
  const fill = (selId) => {
    const sel = $(selId);
    const cur = sel.value;
    sel.innerHTML = `<option value="">${escHtml(I18N.t("filter.allApps"))}</option>` +
      apps.map((a) => `<option value="${escHtml(a)}">${escHtml(a)}</option>`).join("");
    if (cur) sel.value = cur;
  };
  fill("#defAppFilter");
  fill("#monAppFilter");
}

function renderTypeFilters() {
  const sel = $("#monTypeFilter");
  const cur = sel.value;
  sel.innerHTML = `<option value="">${escHtml(I18N.t("filter.allTypes"))}</option>` +
    state.types.map((t) => `<option value="${t.type_id}">${escHtml(t.name)}</option>`).join("");
  if (cur) sel.value = cur;
}

/* ---------------- 左侧分类与公式树（手风琴平滑过渡 + 图标轨短标 + 拖拽排序句柄） ---------------- */

const DRAG_GRIP_SVG = `<svg viewBox="0 0 10 14" fill="currentColor" aria-hidden="true"><circle cx="3" cy="3" r="1.1"/><circle cx="7" cy="3" r="1.1"/><circle cx="3" cy="7" r="1.1"/><circle cx="7" cy="7" r="1.1"/><circle cx="3" cy="11" r="1.1"/><circle cx="7" cy="11" r="1.1"/></svg>`;
const ACC_CARET_SVG = `<svg class="acc-caret" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 2.5 8 6 4 9.5"/></svg>`;
const ALL_TYPE_ICON_SVG = `<svg class="ui-nav-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>`;

function getCategoryGlyph(name) {
  const txt = String(name || "").trim();
  if (!txt) return "#";
  return Array.from(txt)[0].toUpperCase();
}

function renderTypeTree() {
  const container = $("#typeTreeContainer");
  if (!container) return;
  const kw = ($("#treeSearchInput").value || "").trim().toLowerCase();

  // 确保当前选中公式所属分类首次加载默认展开
  if (state.selectedFormulaId) {
    const activeF = state.formulas.find((f) => f.id === state.selectedFormulaId);
    if (activeF && activeF.formula_type != null && !state._autoExpandedInit) {
      state.expandedTypes.add(activeF.formula_type);
      state._autoExpandedInit = true;
    }
  }

  let html = `
    <div class="tree-node tree-node-all ${state.selectedTypeId === null ? "is-selected" : ""}" data-type-all="1" data-flyout-kind="all" tabindex="0">
      <span class="tree-rail-icon" aria-hidden="true">${ALL_TYPE_ICON_SVG}</span>
      <span class="tree-label">${escHtml(I18N.t("tree.all"))}</span>
      <span class="tree-count">${state.formulas.length}</span>
    </div>
  `;

  for (const t of state.types) {
    const children = state.formulas.filter((f) => f.formula_type === t.type_id);
    const matchingChildren = kw
      ? children.filter(
          (f) =>
            f.name.toLowerCase().includes(kw) ||
            f.code.toLowerCase().includes(kw)
        )
      : children;
    const typeMatches = !kw || t.name.toLowerCase().includes(kw) || matchingChildren.length > 0;
    if (!typeMatches) continue;

    const expanded = kw ? true : state.expandedTypes.has(t.type_id);
    const isSel = state.selectedTypeId === t.type_id;
    const childrenHtml = matchingChildren
      .map((f) => {
        const fSel = state.selectedFormulaId === f.id;
        return `
          <div class="tree-node tree-node-child ${fSel ? "is-selected" : ""}" data-tree-fid="${f.id}">
            <span class="tree-label" title="${escHtml(f.code)} · ${escHtml(f.name)}">${escHtml(f.name)}</span>
            <span class="mono-muted">${escHtml(f.code)}</span>
          </div>
        `;
      })
      .join("");

    html += `
      <div class="acc-group sortable-item ${expanded ? "is-open" : ""}" data-acc-type="${t.type_id}">
        <div class="tree-node tree-node-type ${isSel ? "is-selected" : ""}" data-type-id="${t.type_id}" data-flyout-kind="type" role="button" tabindex="0" aria-expanded="${expanded ? "true" : "false"}">
          <span class="tree-drag-handle" data-drag-type="${t.type_id}" title="${escHtml(I18N.t("sidebar.dragTypeHint"))}" aria-hidden="true">${DRAG_GRIP_SVG}</span>
          <span class="tree-toggle" data-toggle-type="${t.type_id}" aria-hidden="true">${ACC_CARET_SVG}</span>
          <span class="tree-rail-icon" aria-hidden="true">${escHtml(getCategoryGlyph(t.name))}</span>
          <span class="tree-label" title="${escHtml(t.name)}">${escHtml(t.name)}</span>
          <span class="tree-ops">
            <button type="button" class="tree-op-btn" data-edit-type="${t.type_id}" title="${escHtml(I18N.t("tree.editType"))}">✎</button>
            <button type="button" class="tree-op-btn is-danger" data-clear-type="${t.type_id}" title="${escHtml(I18N.t("tree.clearType"))}">⊘</button>
            <button type="button" class="tree-op-btn is-danger" data-del-type="${t.type_id}" title="${escHtml(I18N.t("tree.delType"))}">✕</button>
          </span>
          <span class="tree-count">${children.length}</span>
        </div>
        <div class="acc-children">
          <div class="acc-inner">${childrenHtml}</div>
        </div>
      </div>
    `;
  }
  container.innerHTML = html;
}

function setAccordionGroupOpen(tid, open) {
  if (open) state.expandedTypes.add(tid);
  else state.expandedTypes.delete(tid);
  const group = $(`#typeTreeContainer .acc-group[data-acc-type="${tid}"]`);
  if (group) {
    group.classList.toggle("is-open", open);
    const head = group.querySelector(".tree-node-type");
    if (head) head.setAttribute("aria-expanded", open ? "true" : "false");
    return true;
  }
  return false;
}

/* ---------------- 公式定义高密度主表 ---------------- */

function getFilteredDefinitions() {
  const app = $("#defAppFilter").value;
  const en = $("#defEnableFilter").value;
  const kw = ($("#defSearchInput").value || "").trim().toLowerCase();

  const list = state.formulas.filter((f) => {
    if (state.selectedTypeId !== null && f.formula_type !== state.selectedTypeId) return false;
    if (app && f.target_app !== app) return false;
    if (en === "enabled" && !f.enabled) return false;
    if (en === "disabled" && f.enabled) return false;
    if (kw) {
      const hay = `${f.code} ${f.name} ${f.formula_string} ${f.target_app}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  const { key, dir } = state.defSort;
  const mul = dir === "desc" ? -1 : 1;
  list.sort((a, b) => {
    let va, vb;
    if (key === "status") {
      va = a.runtime ? a.runtime.status : "";
      vb = b.runtime ? b.runtime.status : "";
    } else {
      va = a[key];
      vb = b[key];
    }
    if (typeof va === "number" && typeof vb === "number") return (va - vb) * mul;
    return String(va ?? "").localeCompare(String(vb ?? "")) * mul;
  });
  return list;
}

function updateSortIndicators(tableSel, attrName, sortState) {
  $$(tableSel + " th.sortable").forEach((th) => {
    const k = th.getAttribute(attrName);
    th.classList.toggle("sort-asc", k === sortState.key && sortState.dir === "asc");
    th.classList.toggle("sort-desc", k === sortState.key && sortState.dir === "desc");
  });
}

function pruneCheckedFormulasToVisible(visibleRows = getFilteredDefinitions()) {
  const visibleIds = new Set(visibleRows.map((f) => f.id));
  for (const id of [...state.checkedFormulaIds]) {
    if (!visibleIds.has(id)) state.checkedFormulaIds.delete(id);
  }
}

function syncFormulaCheckAllState(visibleRows = getFilteredDefinitions()) {
  const chkAll = $("#chkSelectAllDef");
  if (!chkAll) return;
  if (!visibleRows.length) {
    chkAll.checked = false;
    chkAll.indeterminate = false;
    return;
  }
  let checkedCount = 0;
  for (const f of visibleRows) {
    if (state.checkedFormulaIds.has(f.id)) checkedCount += 1;
  }
  chkAll.checked = checkedCount === visibleRows.length;
  chkAll.indeterminate = checkedCount > 0 && checkedCount < visibleRows.length;
}

function renderFormulaList() {
  const tbody = $("#formulaListBody");
  updateSortIndicators("#formulaListTable", "data-sort-def", state.defSort);
  const rows = getFilteredDefinitions();
  pruneCheckedFormulasToVisible(rows);
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="13" class="empty-cell">—</td></tr>`;
    syncFormulaCheckAllState(rows);
    applyReadonlyGuards();
    return;
  }

  const appOpts = (cur) => {
    const list = [...new Set([...(state.meta.target_apps || []), cur].filter(Boolean))];
    return list
      .map((a) => `<option value="${escHtml(a)}" ${a === cur ? "selected" : ""}>${escHtml(a)}</option>`)
      .join("");
  };
  const typeOpts = (cur) =>
    state.types
      .map((t) => `<option value="${t.type_id}" ${t.type_id === cur ? "selected" : ""}>${escHtml(t.name)}</option>`)
      .join("");

  tbody.innerHTML = rows
    .map((f) => {
      const isSel = f.id === state.selectedFormulaId;
      const isChk = state.checkedFormulaIds.has(f.id);
      const st = f.runtime ? f.runtime.status : f.enabled ? "idle" : "disabled";
      return `
        <tr data-fid="${f.id}" class="${isSel ? "is-selected" : ""}">
          <td class="col-check"><input type="checkbox" class="row-chk" data-chk-fid="${f.id}" ${isChk ? "checked" : ""} /></td>
          <td class="col-id mono">${f.id}</td>
          <td class="col-code cell-edit"><input type="text" class="mono" data-inline="code" data-fid="${f.id}" value="${escHtml(f.code)}" /></td>
          <td class="col-name cell-edit"><input type="text" data-inline="name" data-fid="${f.id}" value="${escHtml(f.name)}" /></td>
          <td class="col-app cell-edit"><select data-inline="target_app" data-fid="${f.id}">${appOpts(f.target_app)}</select></td>
          <td class="col-type cell-edit"><select data-inline="formula_type" data-fid="${f.id}">${typeOpts(f.formula_type)}</select></td>
          <td class="col-upd cell-edit">
            <select data-inline="update_type" data-fid="${f.id}">
              <option value="1" ${f.update_type === 1 ? "selected" : ""}>${escHtml(I18N.t("upd.periodic"))}</option>
              <option value="0" ${f.update_type === 0 ? "selected" : ""}>${escHtml(I18N.t("upd.manual"))}</option>
              <option value="2" ${f.update_type === 2 ? "selected" : ""}>${escHtml(I18N.t("upd.trigger"))}</option>
            </select>
          </td>
          <td class="col-period cell-edit"><input type="number" class="num ${f.update_type !== 1 ? "is-dim" : ""}" min="1" data-inline="update_time" data-fid="${f.id}" value="${f.update_time}" /></td>
          <td class="col-order cell-edit"><input type="number" class="num" data-inline="compute_order" data-fid="${f.id}" value="${f.compute_order}" /></td>
          <td class="col-expr mono" title="${escHtml(f.formula_string)}">${escHtml(f.formula_string)}</td>
          <td class="col-ops num">${f.val_num}</td>
          <td class="col-en"><input type="checkbox" data-inline="enabled" data-fid="${f.id}" ${f.enabled ? "checked" : ""} /></td>
          <td class="col-st">${statusBadgeHtml(st)}</td>
        </tr>
      `;
    })
    .join("");
  syncFormulaCheckAllState(rows);
  applyReadonlyGuards();
}

/* ---------------- 下区公式编辑器与操作数绑定 ---------------- */

function selectFormula(formulaId, force = false) {
  if (!force && state.selectedFormulaId === formulaId) return;
  const f = state.formulas.find((item) => item.id === formulaId);
  if (!f) return;
  if (!force && state.isDirty && state.selectedFormulaId && state.selectedFormulaId !== formulaId) {
    openConfirm(I18N.t("confirm.unsavedSwitch"), () => {
      state.isDirty = false;
      selectFormula(formulaId, true);
    });
    return;
  }
  state.selectedFormulaId = f.id;
  loadFormulaIntoEditor(f, true);
  renderTypeTree();
  renderFormulaList();
}

function loadFormulaIntoEditor(f, resetPreview = true) {
  state.draft = JSON.parse(JSON.stringify(f));
  state.isDirty = false;
  state.editorErrorLine = null;
  state.varRenameOrigin = {};
  for (const op of state.draft.operands || []) {
    state.varRenameOrigin[op.slot_index] = (op.var_name || "").trim();
  }
  if (resetPreview) state.previewMap = {};
  renderEditor();
  preloadDraftBindings(state.draft);
}

/* ---------------- 零依赖 Python 语法高亮与行号槽引擎 ---------------- */

const PY_BUILTIN_FUNCS = new Set([
  "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float",
  "int", "len", "list", "map", "max", "min", "pow", "range", "round",
  "set", "sorted", "str", "sum", "tuple", "zip",
]);

function highlightPythonLine(line, boundVars) {
  let out = "";
  let i = 0;
  const n = line.length;
  while (i < n) {
    const ch = line[i];
    // 注释
    if (ch === "#") {
      out += `<span class="tok-com">${escHtml(line.slice(i))}</span>`;
      break;
    }
    // 字符串
    if (ch === '"' || ch === "'") {
      const q = ch;
      let j = i + 1;
      while (j < n) {
        if (line[j] === "\\" && j + 1 < n) {
          j += 2;
          continue;
        }
        if (line[j] === q) {
          j += 1;
          break;
        }
        j += 1;
      }
      out += `<span class="tok-str">${escHtml(line.slice(i, j))}</span>`;
      i = j;
      continue;
    }
    // 数字
    if ((ch >= "0" && ch <= "9") || (ch === "." && i + 1 < n && line[i + 1] >= "0" && line[i + 1] <= "9")) {
      let j = i;
      while (j < n && /[0-9a-fA-FxXoObBeE._+-]/.test(line[j])) {
        if ((line[j] === "+" || line[j] === "-") && j > i && line[j - 1].toLowerCase() !== "e") break;
        j += 1;
      }
      out += `<span class="tok-num">${escHtml(line.slice(i, j))}</span>`;
      i = j;
      continue;
    }
    // 标识符 / 关键字 / 绑定变量 / 内置函数
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1;
      while (j < n && /[A-Za-z0-9_]/.test(line[j])) j += 1;
      const word = line.slice(i, j);
      const isAttr = i > 0 && line[i - 1] === ".";
      if (!isAttr && PYTHON_KEYWORDS.has(word)) {
        out += `<span class="tok-kw">${escHtml(word)}</span>`;
      } else if (!isAttr && boundVars.has(word)) {
        out += `<span class="tok-var">${escHtml(word)}</span>`;
      } else if (PY_BUILTIN_FUNCS.has(word) && line[j] === "(") {
        out += `<span class="tok-fn">${escHtml(word)}</span>`;
      } else {
        out += escHtml(word);
      }
      i = j;
      continue;
    }
    out += escHtml(ch);
    i += 1;
  }
  return out || " ";
}

function syncCodeEditorView() {
  const ta = $("#formulaExprInput");
  const hi = $("#codeHighlight");
  const gutter = $("#codeGutter");
  if (!ta || !hi || !gutter) return;
  const code = ta.value || "";
  const lines = code.split("\n");
  const boundVars = new Set(
    ((state.draft && state.draft.operands) || [])
      .map((o) => (o.var_name || "").trim())
      .filter(Boolean)
  );
  const errLn = state.editorErrorLine;

  gutter.innerHTML = lines
    .map((_, idx) => {
      const ln = idx + 1;
      return `<span class="code-gutter-ln ${errLn === ln ? "is-err" : ""}">${ln}</span>`;
    })
    .join("");

  hi.innerHTML =
    lines
      .map((line, idx) => {
        const ln = idx + 1;
        const html = highlightPythonLine(line, boundVars);
        return errLn === ln ? `<span class="code-line-err">${html}</span>` : html;
      })
      .join("\n") + "\n";

  hi.scrollTop = ta.scrollTop;
  hi.scrollLeft = ta.scrollLeft;
  gutter.scrollTop = ta.scrollTop;
  updateCodeCursorPos();
}

function updateCodeCursorPos() {
  const ta = $("#formulaExprInput");
  const el = $("#codeCursorPos");
  if (!ta || !el) return;
  const pos = ta.selectionStart ?? 0;
  const before = (ta.value || "").slice(0, pos);
  const parts = before.split("\n");
  el.textContent = `${parts.length}:${parts[parts.length - 1].length + 1}`;
}

function jumpToCodeLine(lineno) {
  const ta = $("#formulaExprInput");
  if (!ta || !lineno || lineno < 1) return;
  const lines = (ta.value || "").split("\n");
  const idx = Math.min(lines.length - 1, lineno - 1);
  let start = 0;
  for (let i = 0; i < idx; i++) start += lines[i].length + 1;
  const end = start + (lines[idx] || "").length;
  ta.focus();
  ta.setSelectionRange(start, end);
  ta.scrollTop = Math.max(0, idx * 19.2 - 38);
  syncCodeEditorView();
}

function extractLineNoFromError(text) {
  const m = String(text || "").match(/第\s*(\d+)\s*行|line\s*(\d+)/i);
  return m ? Number(m[1] || m[2]) : null;
}

function markDirty(flag = true) {
  state.isDirty = flag;
  $("#editorDirtyTag").classList.toggle("hidden", !flag);
}

function renderVarChips() {
  if (!state.draft) {
    $("#varChips").innerHTML = "";
    return;
  }
  const ops = state.draft.operands || [];
  $("#varChips").innerHTML = ops
    .filter((op) => (op.var_name || "").trim())
    .map((op) => {
      const cls =
        op.role === "write"
          ? "chip chip-out"
          : op.role === "readwrite"
          ? "chip chip-rw"
          : "chip";
      const tip = op.db_path
        ? `${op.var_name} (${roleLabel(op.role)}) · ${op.db_path} :: ${op.table_name}.${op.column_name} (${formatPkShort(op.pk)})`
        : `${op.var_name} (${roleLabel(op.role)})`;
      return `<button type="button" class="${cls}" data-insert="${escHtml(op.var_name)}" title="${escHtml(tip)}">${escHtml(op.var_name)}</button>`;
    })
    .join("");
}

function renderEditor() {
  const d = state.draft;
  const exprEl = $("#formulaExprInput");
  const checkBox = $("#checkOutputBox");
  const checkBadge = $("#editorCheckBadge");
  markDirty(state.isDirty);

  if (!d) {
    $("#editorTitle").textContent = I18N.t("editor.title");
    exprEl.value = "";
    exprEl.disabled = true;
    checkBox.className = "check-output";
    checkBox.textContent = "—";
    checkBadge.classList.add("hidden");
    $("#varChips").innerHTML = "";
    $("#operandsBody").innerHTML = `<tr><td colspan="9" class="empty-cell">—</td></tr>`;
    syncCodeEditorView();
    return;
  }

  exprEl.disabled = false;
  $("#editorTitle").textContent = `${d.name} (${d.code})`;
  if (exprEl.value !== (d.formula_string || "")) {
    exprEl.value = d.formula_string || "";
  }
  $("#chkSyncQualTime").checked = Boolean(d.sync_qual_time);
  renderVarChips();
  renderOperandsTable();
  syncCodeEditorView();
  applyReadonlyGuards();
}

/* ---------------- 通用限高可分级折叠浮层选择器（Cell Popover） ---------------- */

const popoverState = {
  open: false,
  kind: "", // "db" | "table" | "row" | "column" | "pickerCol"
  slot: null,
  anchorEl: null,
  expandedDirs: new Set(),
  expandedGroups: new Set(["numeric"]),
  dbTree: null,
};

/** 将扁平数据库列表构造成真正的多级目录树 */
function buildDbHierarchyTree(databases) {
  const root = { type: "dir", name: "", path: "", children: [], db_count: 0 };
  const dirIndex = new Map([["", root]]);

  for (const item of databases || []) {
    const rawPath = String(item.path || "").replaceAll("\\", "/");
    const parts = rawPath.split("/").filter(Boolean);
    if (!parts.length) continue;
    let curPath = "";
    let parent = root;
    for (let i = 0; i < parts.length - 1; i++) {
      const seg = parts[i];
      curPath = curPath ? `${curPath}/${seg}` : seg;
      let node = dirIndex.get(curPath);
      if (!node) {
        node = { type: "dir", name: seg, path: curPath, children: [], db_count: 0 };
        dirIndex.set(curPath, node);
        parent.children.push(node);
      }
      parent = node;
    }
    parent.children.push({
      type: "db",
      name: item.name || parts[parts.length - 1],
      path: rawPath,
      size_bytes: item.size_bytes || 0,
    });
  }

  function finalize(node) {
    if (node.type === "db") return 1;
    let count = 0;
    for (const c of node.children) count += finalize(c);
    node.db_count = count;
    node.children.sort((a, b) => {
      if (a.type !== b.type) return a.type === "dir" ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
    return count;
  }
  finalize(root);
  return root;
}

/** 收集目录树全部目录路径（用于一键全部展开） */
function collectAllDirPaths(node, out = new Set()) {
  if (!node) return out;
  if (node.type === "dir" && node.path) out.add(node.path);
  for (const c of node.children || []) {
    if (c.type === "dir") collectAllDirPaths(c, out);
  }
  return out;
}

/** 计算默认展开目录：仅展开单分支直通链到首个多分支层（叶子目录默认折叠），并展开已选库所在分支 */
function collectInitialExpandedDirs(root, selectedDb = "") {
  const expanded = new Set();
  if (!root || !root.children) return expanded;

  let cur = root;
  while (cur && cur.children && cur.children.length === 1 && cur.children[0].type === "dir") {
    const only = cur.children[0];
    expanded.add(only.path);
    cur = only;
  }

  if (selectedDb) {
    const parts = String(selectedDb).replaceAll("\\", "/").split("/").filter(Boolean);
    let acc = "";
    for (let i = 0; i < parts.length - 1; i++) {
      acc = acc ? `${acc}/${parts[i]}` : parts[i];
      expanded.add(acc);
    }
  }
  return expanded;
}

function formatDbShortLabel(dbPath) {
  if (!dbPath) return "";
  const parts = String(dbPath).replaceAll("\\", "/").split("/").filter(Boolean);
  if (parts.length <= 2) return parts.join("/");
  return `${parts[parts.length - 2]}/${parts[parts.length - 1]}`;
}

function formatTableCellLabel(dbPath, tableName) {
  if (!tableName) return "";
  const tables = dbPath ? state.dbCache.tablesByDb[dbPath] || [] : [];
  const matched = tables.find((t) => t.name === tableName);
  if (!matched) return tableName;
  const chn = matched.chn_name && matched.chn_name !== matched.name ? ` · ${matched.chn_name}` : "";
  return `${matched.name}${chn}`;
}

function formatRowCellLabel(dbPath, tableName, pk) {
  const norm = normalizeRowSelector(pk);
  if (norm.mode === "empty") return I18N.t("select.chooseRow");
  if (norm.mode === "all") {
    const detail = dbPath && tableName ? state.dbCache.tableDataByKey[`${dbPath}::${tableName}`] : null;
    return `${I18N.t("select.allRows")}${detail ? ` (${detail.total})` : ""}`;
  }
  if (norm.mode === "rows" && norm.pks.length > 1) {
    return `${I18N.t("select.selectedRows", { n: norm.pks.length })} ${formatPkShort(norm)}`;
  }
  if (norm.mode === "rows" && norm.pks.length === 1) {
    const singleJson = JSON.stringify(norm.pks[0]);
    const detail = dbPath && tableName ? state.dbCache.tableDataByKey[`${dbPath}::${tableName}`] : null;
    const matched = detail && (detail.rows || []).find((r) => JSON.stringify(r.pk) === singleJson);
    const pkTxt = Object.entries(norm.pks[0]).map(([k, v]) => `${k}=${v}`).join(", ");
    return matched && matched.row_label && matched.row_label !== pkTxt
      ? `${matched.row_label} [${pkTxt}]`
      : pkTxt;
  }
  return I18N.t("select.chooseRow");
}

function formatColCellLabel(dbPath, tableName, colName) {
  if (!colName) return "";
  const detail = dbPath && tableName ? state.dbCache.tableDataByKey[`${dbPath}::${tableName}`] : null;
  const matched = detail && (detail.columns || []).find((c) => c.name === colName);
  if (!matched) return colName;
  const chn = matched.chn_name && matched.chn_name !== matched.name ? ` · ${matched.chn_name}` : "";
  return `${matched.name}${chn}`;
}

function closeCellPopover() {
  if (!popoverState.open) return;
  if (popoverState.anchorEl) {
    popoverState.anchorEl.classList.remove("is-open");
  }
  popoverState.open = false;
  popoverState.kind = "";
  popoverState.slot = null;
  popoverState.anchorEl = null;
  const pop = $("#cellPopover");
  if (pop) pop.classList.add("hidden");
}

function positionCellPopover() {
  const pop = $("#cellPopover");
  const anchor = popoverState.anchorEl;
  if (!pop || !anchor || !popoverState.open) return;

  const aRect = anchor.getBoundingClientRect();
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const popW = Math.min(Math.max(aRect.width, popoverState.kind === "db" ? 316 : 276), Math.min(380, vw - 16));
  pop.style.width = `${popW}px`;

  const spaceBelow = vh - aRect.bottom - 14;
  const spaceAbove = aRect.top - 14;
  const maxH = Math.min(340, Math.round(vh * 0.48));
  const preferAbove = spaceBelow < 270 && spaceAbove > spaceBelow;
  const availH = Math.max(150, Math.min(maxH, preferAbove ? spaceAbove : spaceBelow));
  pop.style.maxHeight = `${availH}px`;

  let left = aRect.left;
  if (left + popW > vw - 10) left = Math.max(10, vw - popW - 10);
  if (left < 10) left = 10;
  pop.style.left = `${Math.round(left)}px`;

  // 测量实际高度，确保上下都严密留在视口安全距内
  const actualH = Math.min(availH, pop.offsetHeight || pop.scrollHeight || availH);
  let top = preferAbove ? aRect.top - actualH - 4 : aRect.bottom + 4;
  if (top < 10) top = 10;
  if (top + actualH > vh - 10) top = Math.max(10, vh - actualH - 10);
  pop.style.top = `${Math.round(top)}px`;
}

async function openCellPopover(kind, anchorEl, slot = null) {
  if (popoverState.open && popoverState.anchorEl === anchorEl && popoverState.kind === kind) {
    closeCellPopover();
    return;
  }
  closeCellPopover();

  popoverState.open = true;
  popoverState.kind = kind;
  popoverState.slot = slot;
  popoverState.anchorEl = anchorEl;
  anchorEl.classList.add("is-open");

  const pop = $("#cellPopover");
  const search = $("#popSearchInput");
  search.value = "";

  if (kind === "db") {
    await ensureWorkspaceDatabases();
    popoverState.dbTree = buildDbHierarchyTree(state.dbCache.databases || []);
    const op = state.draft && (state.draft.operands || []).find((o) => o.slot_index === slot);
    popoverState.expandedDirs = collectInitialExpandedDirs(popoverState.dbTree, (op && op.db_path) || "");
  } else if (kind === "column" || kind === "pickerCol") {
    let selectedCol = "";
    let cols = [];
    if (kind === "pickerCol") {
      selectedCol = state.picker.selectedCol || "";
      cols = (state.picker.rowsData && state.picker.rowsData.columns) || [];
    } else {
      const op = state.draft && (state.draft.operands || []).find((o) => o.slot_index === slot);
      selectedCol = (op && op.column_name) || "";
      const detail = op && op.db_path && op.table_name
        ? state.dbCache.tableDataByKey[`${op.db_path}::${op.table_name}`]
        : null;
      cols = (detail && detail.columns) || [];
    }
    popoverState.expandedGroups = new Set(["numeric"]);
    // 若无数值字段，或当前已选字段在“其他字段”组，自动展开该组
    const hasNum = cols.some((c) => c.is_numeric);
    const inOther = selectedCol && cols.some((c) => !c.is_numeric && c.name === selectedCol);
    if (!hasNum || inOther) popoverState.expandedGroups.add("other");
  }

  pop.classList.remove("hidden");
  renderCellPopover();
  positionCellPopover();
  search.focus();
}

function renderCellPopover() {
  if (!popoverState.open) return;
  const kind = popoverState.kind;
  const slot = popoverState.slot;
  const body = $("#popBody");
  const foot = $("#popFoot");
  const headOps = $("#popHeadOps");
  const kw = ($("#popSearchInput").value || "").trim().toLowerCase();

  const hasTreeOps = kind === "db" || kind === "column" || kind === "pickerCol";
  headOps.classList.toggle("hidden", !hasTreeOps);
  foot.classList.add("hidden");
  foot.innerHTML = "";

  const op =
    kind !== "pickerCol" && state.draft
      ? (state.draft.operands || []).find((o) => o.slot_index === slot)
      : null;

  if (kind === "db") {
    const root = popoverState.dbTree;
    const selectedDb = (op && op.db_path) || "";
    function filterTree(node) {
      if (node.type === "db") {
        return !kw || node.path.toLowerCase().includes(kw) || node.name.toLowerCase().includes(kw)
          ? node
          : null;
      }
      const kept = (node.children || []).map(filterTree).filter(Boolean);
      if (!kw || kept.length > 0 || node.name.toLowerCase().includes(kw)) {
        return { ...node, children: kept };
      }
      return null;
    }
    const filtered = root ? filterTree(root) : null;
    if (!filtered || !filtered.children || !filtered.children.length) {
      body.innerHTML = `<div class="pop-empty">—</div>`;
    } else {
      const lines = [];
      const walk = (node, depth) => {
        const pad = 6 + depth * 13;
        const depthAttr = Math.min(depth, 4);
        if (node.type === "dir") {
          const expanded = kw ? true : popoverState.expandedDirs.has(node.path);
          lines.push(`
            <div class="pop-dir-row" data-depth="${depthAttr}" style="padding-left:${pad}px" data-pop-dir="${escHtml(node.path)}" title="${escHtml(node.path)}">
              <span class="pop-caret">${expanded ? "▾" : "▸"}</span>
              <span class="pop-label">${escHtml(node.name)}</span>
              <span class="pop-meta">${node.db_count}</span>
            </div>`);
          if (expanded) {
            (node.children || []).forEach((c) => walk(c, depth + 1));
          }
        } else {
          const sel = node.path === selectedDb;
          lines.push(`
            <div class="pop-item-row ${sel ? "is-selected" : ""}" data-depth="${depthAttr}" style="padding-left:${pad + 6}px" data-pop-val="${escHtml(node.path)}" title="${escHtml(node.path)}">
              <span class="pop-label">${escHtml(node.name)}</span>
            </div>`);
        }
      };
      filtered.children.forEach((c) => walk(c, 0));
      body.innerHTML = lines.join("");
    }
    foot.classList.remove("hidden");
    foot.innerHTML = `
      <button type="button" class="mini-btn" data-pop-val="">${escHtml(I18N.t("select.clear"))}</button>
      <button type="button" class="mini-btn" data-pop-open-picker="1">${escHtml(I18N.t("select.openPicker"))}</button>`;
    positionCellPopover();
    return;
  }

  if (kind === "table") {
    const tables = op && op.db_path ? state.dbCache.tablesByDb[op.db_path] || [] : [];
    const selectedTbl = (op && op.table_name) || "";
    const list = tables.filter(
      (t) =>
        !kw ||
        t.name.toLowerCase().includes(kw) ||
        (t.chn_name || "").toLowerCase().includes(kw)
    );
    if (!list.length) {
      body.innerHTML = `<div class="pop-empty">—</div>`;
    } else {
      body.innerHTML = list
        .map((t) => {
          const label = t.chn_name && t.chn_name !== t.name ? `${t.name} · ${t.chn_name}` : t.name;
          const sel = t.name === selectedTbl;
          return `
            <div class="pop-item-row ${sel ? "is-selected" : ""}" data-pop-val="${escHtml(t.name)}" title="${escHtml(label)}">
              <span class="pop-label">${escHtml(label)}</span>
              <span class="pop-meta">${t.row_count >= 0 ? t.row_count : "?"}</span>
            </div>`;
        })
        .join("");
    }
    foot.classList.remove("hidden");
    foot.innerHTML = `<button type="button" class="mini-btn" data-pop-val="">${escHtml(I18N.t("select.clear"))}</button>`;
    positionCellPopover();
    return;
  }

  if (kind === "row") {
    const key = op && op.db_path && op.table_name ? `${op.db_path}::${op.table_name}` : "";
    const detail = key ? state.dbCache.tableDataByKey[key] : null;
    const rows = detail ? detail.rows || [] : [];
    const norm = normalizeRowSelector(op ? op.pk : null);
    const singlePkJson = norm.mode === "rows" && norm.pks.length === 1 ? JSON.stringify(norm.pks[0]) : "";
    const totalTxt = detail ? ` (${detail.total})` : "";

    const parts = [];
    if (!kw) {
      parts.push(`
        <div class="pop-item-row is-quick ${norm.mode === "empty" ? "is-selected" : ""}" data-pop-val="__EMPTY__">
          <span class="pop-label">${escHtml(I18N.t("select.chooseRow"))}</span>
        </div>
        <div class="pop-item-row is-quick ${norm.mode === "all" ? "is-selected" : ""}" data-pop-val="__ALL__">
          <span class="pop-label">${escHtml(I18N.t("select.allRows"))}${escHtml(totalTxt)}</span>
        </div>
        <div class="pop-divider"></div>`);
    }

    const filteredRows = rows.filter((r) => {
      if (!kw) return true;
      const pkTxt = Object.entries(r.pk).map(([k, v]) => `${k}=${v}`).join(", ");
      return pkTxt.toLowerCase().includes(kw) || (r.row_label || "").toLowerCase().includes(kw);
    });

    if (!filteredRows.length && kw) {
      parts.push(`<div class="pop-empty">—</div>`);
    } else {
      for (const r of filteredRows) {
        const rJson = JSON.stringify(r.pk);
        const pkTxt = Object.entries(r.pk).map(([k, v]) => `${k}=${v}`).join(", ");
        const label = r.row_label && r.row_label !== pkTxt ? `${r.row_label} [${pkTxt}]` : pkTxt;
        const sel = Boolean(singlePkJson && rJson === singlePkJson);
        parts.push(`
          <div class="pop-item-row ${sel ? "is-selected" : ""}" data-pop-val="${escHtml(rJson)}" title="${escHtml(label)}">
            <span class="pop-label">${escHtml(label)}</span>
          </div>`);
      }
    }
    body.innerHTML = parts.join("");
    foot.classList.remove("hidden");
    foot.innerHTML = `
      <span class="mono-muted">${detail ? `${filteredRows.length} / ${detail.total}` : ""}</span>
      <button type="button" class="mini-btn" data-pop-val="__MULTI__">${escHtml(I18N.t("select.moreRows"))}</button>`;
    positionCellPopover();
    return;
  }

  if (kind === "column" || kind === "pickerCol") {
    let cols = [];
    let selectedCol = "";
    if (kind === "pickerCol") {
      cols = (state.picker.rowsData && state.picker.rowsData.columns) || [];
      selectedCol = state.picker.selectedCol || "";
    } else {
      const detail = op && op.db_path && op.table_name
        ? state.dbCache.tableDataByKey[`${op.db_path}::${op.table_name}`]
        : null;
      cols = (detail && detail.columns) || [];
      selectedCol = (op && op.column_name) || "";
    }

    const matchCol = (c) =>
      !kw ||
      c.name.toLowerCase().includes(kw) ||
      (c.chn_name || "").toLowerCase().includes(kw) ||
      (c.sqlite_type || "").toLowerCase().includes(kw);

    const numCols = cols.filter((c) => c.is_numeric && matchCol(c));
    const otherCols = cols.filter((c) => !c.is_numeric && matchCol(c));
    const fmtCol = (c) => {
      const chn = c.chn_name && c.chn_name !== c.name ? ` · ${c.chn_name}` : "";
      return `${c.name}${chn}`;
    };

    const parts = [];
    const renderGroup = (grpKey, titleKey, list) => {
      if (!list.length) return;
      const expanded = kw ? true : popoverState.expandedGroups.has(grpKey);
      parts.push(`
        <div class="pop-group-row" data-pop-group="${grpKey}">
          <span class="pop-caret">${expanded ? "▾" : "▸"}</span>
          <span class="pop-label">${escHtml(I18N.t(titleKey))}</span>
          <span class="pop-meta">${list.length}</span>
        </div>`);
      if (expanded) {
        for (const c of list) {
          const sel = c.name === selectedCol;
          parts.push(`
            <div class="pop-item-row ${sel ? "is-selected" : ""}" style="padding-left:20px" data-pop-val="${escHtml(c.name)}" title="${escHtml(fmtCol(c))}">
              <span class="pop-label">${escHtml(fmtCol(c))}</span>
              <span class="pop-meta">${escHtml(c.sqlite_type || "")}</span>
            </div>`);
        }
      }
    };

    renderGroup("numeric", "select.numericGroup", numCols);
    renderGroup("other", "select.otherGroup", otherCols);
    body.innerHTML = parts.length ? parts.join("") : `<div class="pop-empty">—</div>`;

    if (kind === "column") {
      foot.classList.remove("hidden");
      foot.innerHTML = `<button type="button" class="mini-btn" data-pop-val="">${escHtml(I18N.t("select.clear"))}</button>`;
    }
    positionCellPopover();
  }
}

async function applyOperandDbChange(slot, dbPath) {
  if (!state.draft) return;
  const op = (state.draft.operands || []).find((o) => o.slot_index === slot);
  if (!op) return;
  op.db_path = dbPath || "";
  op.table_name = "";
  op.pk = {};
  op.column_name = "";
  op.display_name = "";
  markDirty(true);
  renderOperandsTable();
  if (op.db_path) {
    const tables = await ensureDbTables(op.db_path);
    if (tables.length === 1) {
      op.table_name = tables[0].name;
      await ensureTableDetail(op.db_path, op.table_name);
    }
    renderOperandsTable();
  }
}

async function applyOperandTableChange(slot, tableName) {
  if (!state.draft) return;
  const op = (state.draft.operands || []).find((o) => o.slot_index === slot);
  if (!op) return;
  op.table_name = tableName || "";
  op.pk = {};
  op.column_name = "";
  op.display_name = "";
  markDirty(true);
  renderOperandsTable();
  if (op.db_path && op.table_name) {
    await ensureTableDetail(op.db_path, op.table_name);
    renderOperandsTable();
  }
}

function applyOperandRowChange(slot, val) {
  if (!state.draft) return;
  const op = (state.draft.operands || []).find((o) => o.slot_index === slot);
  if (!op) return;
  if (val === "__MULTI__") {
    openPickerModal(slot);
    return;
  }
  if (val === "__EMPTY__" || !val) {
    op.pk = { mode: "empty" };
    op.display_name = op.table_name && op.column_name ? `${op.table_name}.${op.column_name}[]` : "";
  } else if (val === "__ALL__") {
    op.pk = { mode: "all" };
    op.display_name = op.table_name && op.column_name ? `${op.table_name}.${op.column_name}[*]` : "";
  } else {
    const singlePk = JSON.parse(val);
    op.pk = { mode: "rows", pks: [singlePk] };
    const detail = state.dbCache.tableDataByKey[`${op.db_path}::${op.table_name}`];
    const matched = detail && (detail.rows || []).find((r) => JSON.stringify(r.pk) === val);
    op.display_name = matched && op.column_name ? `${matched.row_label}.${op.column_name}` : "";
  }
  markDirty(true);
  renderOperandsTable();
  renderVarChips();
}

function applyOperandColChange(slot, colName) {
  if (!state.draft) return;
  const op = (state.draft.operands || []).find((o) => o.slot_index === slot);
  if (!op) return;
  op.column_name = colName || "";
  const detail = state.dbCache.tableDataByKey[`${op.db_path}::${op.table_name}`];
  const selPkStr = JSON.stringify(op.pk || {});
  const matched = detail && (detail.rows || []).find((r) => JSON.stringify(r.pk) === selPkStr);
  op.display_name = matched && op.column_name ? `${matched.row_label}.${op.column_name}` : "";
  markDirty(true);
  renderOperandsTable();
  renderVarChips();
}

function validateAllVarCellsInDom() {
  if (!state.draft) return true;
  const counts = {};
  for (const op of state.draft.operands || []) {
    const k = (op.var_name || "").trim();
    if (k) counts[k] = (counts[k] || 0) + 1;
  }
  let allValid = true;
  for (const op of state.draft.operands || []) {
    const k = (op.var_name || "").trim();
    const bad = !isValidPythonVarName(k);
    const dup = !bad && counts[k] > 1;
    if (bad || dup) allValid = false;
    const inp = $(`#operandsBody input[data-op-field="var_name"][data-slot="${op.slot_index}"]`);
    if (inp) {
      const td = inp.closest("td");
      td.classList.toggle("is-invalid", bad || dup);
      td.title = bad ? I18N.t("editor.varInvalid") : dup ? I18N.t("editor.varDuplicate") : "";
    }
  }
  return allValid;
}

function renderOperandsTable() {
  const tbody = $("#operandsBody");
  const d = state.draft;
  if (!d || !d.operands || !d.operands.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="empty-cell">—</td></tr>`;
    return;
  }
  const rtSnaps = Object.fromEntries(
    ((d.runtime && d.runtime.operand_snapshot) || []).map((s) => [s.slot_index, s])
  );
  const nameCounts = {};
  for (const op of d.operands) {
    const k = (op.var_name || "").trim();
    if (k) nameCounts[k] = (nameCounts[k] || 0) + 1;
  }

  tbody.innerHTML = d.operands
    .map((op) => {
      const slot = op.slot_index;
      const vname = (op.var_name || "").trim();
      const role = op.role || "read";
      const isWritable = role === "write" || role === "readwrite";
      const badName = !isValidPythonVarName(vname);
      const dupName = !badName && nameCounts[vname] > 1;
      const varErrTip = badName
        ? I18N.t("editor.varInvalid")
        : dupName
        ? I18N.t("editor.varDuplicate")
        : "";
      const pv = state.previewMap[slot] || rtSnaps[slot];
      let liveHtml = "—";
      let liveTip = "";
      if (pv) {
        const vb = Array.isArray(pv.values_before) ? pv.values_before : pv.value_before;
        const va = Array.isArray(pv.values_after) ? pv.values_after : pv.value_after;
        if (!pv.ok && pv.error) {
          liveHtml = `<span class="text-danger" title="${escHtml(pv.error)}">ERR</span>`;
          liveTip = pv.error;
        } else if (isWritable && va !== null && va !== undefined) {
          liveHtml = `<span class="vec-trigger" data-inspect-def-slot="${slot}"><strong>${escHtml(fmtVec(va, 3))}</strong></span>`;
          liveTip = `${fmtVecFull(vb)} → ${fmtVecFull(va)}`;
        } else {
          liveHtml = `<span class="vec-trigger" data-inspect-def-slot="${slot}">${escHtml(fmtVec(vb, 3))}</span>`;
          liveTip = fmtVecFull(vb);
        }
      }
      const origName = state.varRenameOrigin[slot] || "";
      const canSyncRename =
        Boolean(origName && vname && origName !== vname && !badName && !dupName) &&
        new RegExp(`\\b${origName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`).test(d.formula_string || "");

      return `
        <tr data-slot="${slot}">
          <td class="col-var cell-edit ${badName || dupName ? "is-invalid" : ""}" title="${escHtml(varErrTip)}">
            <input type="text" class="mono" data-op-field="var_name" data-slot="${slot}" value="${escHtml(op.var_name || "")}" />
          </td>
          <td class="col-role cell-edit">
            <select data-op-field="role" data-slot="${slot}">
              <option value="read" ${role === "read" ? "selected" : ""}>${escHtml(I18N.t("role.read"))}</option>
              <option value="write" ${role === "write" ? "selected" : ""}>${escHtml(I18N.t("role.write"))}</option>
              <option value="readwrite" ${role === "readwrite" ? "selected" : ""}>${escHtml(I18N.t("role.readwrite"))}</option>
            </select>
          </td>
          <td class="col-db cell-edit" title="${escHtml(op.db_path || "")}">
            <button type="button" class="cell-select-btn" data-pop-kind="db" data-slot="${slot}">
              <span class="cell-select-text ${op.db_path ? "" : "is-placeholder"}">${escHtml(op.db_path ? formatDbShortLabel(op.db_path) : I18N.t("select.chooseDb"))}</span>
              <span class="caret" aria-hidden="true">▾</span>
            </button>
          </td>
          <td class="col-tbl cell-edit" title="${escHtml(op.table_name || "")}">
            <button type="button" class="cell-select-btn" data-pop-kind="table" data-slot="${slot}" ${!op.db_path ? "disabled" : ""}>
              <span class="cell-select-text ${op.table_name ? "" : "is-placeholder"}">${escHtml(op.table_name ? formatTableCellLabel(op.db_path, op.table_name) : I18N.t("select.chooseTable"))}</span>
              <span class="caret" aria-hidden="true">▾</span>
            </button>
          </td>
          <td class="col-pk cell-edit" title="${escHtml(formatPkShort(op.pk))}">
            <button type="button" class="cell-select-btn" data-pop-kind="row" data-slot="${slot}" ${!op.db_path || !op.table_name ? "disabled" : ""}>
              <span class="cell-select-text">${escHtml(formatRowCellLabel(op.db_path, op.table_name, op.pk))}</span>
              <span class="caret" aria-hidden="true">▾</span>
            </button>
          </td>
          <td class="col-col cell-edit" title="${escHtml(op.column_name || "")}">
            <button type="button" class="cell-select-btn" data-pop-kind="column" data-slot="${slot}" ${!op.db_path || !op.table_name ? "disabled" : ""}>
              <span class="cell-select-text ${op.column_name ? "" : "is-placeholder"}">${escHtml(op.column_name ? formatColCellLabel(op.db_path, op.table_name, op.column_name) : I18N.t("select.chooseCol"))}</span>
              <span class="caret" aria-hidden="true">▾</span>
            </button>
          </td>
          <td class="col-def cell-edit"><input type="number" step="any" class="num" data-op-field="default_value" data-slot="${slot}" value="${op.default_value ?? ""}" /></td>
          <td class="col-val num" title="${escHtml(liveTip)}">${liveHtml}</td>
          <td class="col-act">
            <div class="row-inline-actions">
              ${canSyncRename ? `<button type="button" class="mini-btn sync-rename-btn" data-sync-rename="${slot}" title="${escHtml(I18N.t("action.syncRename"))}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/></svg></button>` : ""}
              <button type="button" class="mini-btn" data-pick-slot="${slot}" title="${escHtml(I18N.t("action.pick"))}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="2.5"/><line x1="12" y1="2" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="22"/><line x1="2" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="22" y2="12"/></svg></button>
              ${d.operands.length > 1 ? `<button type="button" class="mini-btn is-danger" data-del-slot="${slot}" title="${escHtml(I18N.t("action.delete"))}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>` : ""}
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

function insertIntoExpr(text) {
  const el = $("#formulaExprInput");
  if (!state.draft || el.disabled) return;
  const start = el.selectionStart ?? el.value.length;
  const end = el.selectionEnd ?? el.value.length;
  const before = el.value.slice(0, start);
  const after = el.value.slice(end);
  el.value = before + text + after;
  const nextPos = start + text.length;
  el.setSelectionRange(nextPos, nextPos);
  el.focus();
  state.draft.formula_string = el.value;
  markDirty(true);
  syncCodeEditorView();
}

/* ---------------- 保存、校核、试算与公式 CRUD ---------------- */

async function saveDraft() {
  if (!state.draft) return;
  if (!validateAllVarCellsInDom()) {
    toast(I18N.t("editor.varInvalid"), "error");
    return;
  }
  try {
    const payload = {
      code: state.draft.code,
      name: state.draft.name,
      target_app: state.draft.target_app,
      formula_type: Number(state.draft.formula_type),
      update_type: Number(state.draft.update_type),
      update_time: Math.max(1, Number(state.draft.update_time || 5)),
      trigger_time: Math.max(0, Number(state.draft.trigger_time || 0)),
      compute_order: Number(state.draft.compute_order || 100),
      formula_string: state.draft.formula_string,
      val_num: state.draft.operands.length,
      enabled: Boolean(state.draft.enabled),
      sync_qual_time: Boolean(state.draft.sync_qual_time),
      description: state.draft.description || "",
      operands: state.draft.operands,
    };
    const saved = await apiFetch(`/api/formulas/${state.draft.id}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    state.draft = saved;
    state.editorErrorLine = null;
    state.varRenameOrigin = {};
    for (const op of saved.operands || []) {
      state.varRenameOrigin[op.slot_index] = (op.var_name || "").trim();
    }
    markDirty(false);
    toast(I18N.t("toast.saved", { code: saved.code }), "ok");
    await refreshDefinitionsData(true);
    refreshDepsBadge();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function checkDraft() {
  if (!state.draft) return;
  const checkBox = $("#checkOutputBox");
  const badge = $("#editorCheckBadge");
  try {
    const res = await apiFetch("/api/formulas/validate", {
      method: "POST",
      body: JSON.stringify({ formula: state.draft, check_databases: true }),
    });
    badge.classList.remove("hidden", "badge-ok", "badge-danger");
    if (res.valid) {
      state.editorErrorLine = null;
      badge.classList.add("badge-ok");
      badge.textContent = I18N.t("editor.checkPass");
      checkBox.className = "check-output is-ok";
      const warnLines = (res.warnings || []).map((w) => `[WARN] ${w}`);
      checkBox.textContent = [I18N.t("editor.checkPass"), ...warnLines].join("\n");
    } else {
      state.editorErrorLine = extractLineNoFromError(res.errors.join("\n"));
      badge.classList.add("badge-danger");
      badge.textContent = I18N.t("editor.checkFail", { n: res.errors.length });
      checkBox.className = "check-output is-err";
      checkBox.textContent = res.errors.join("\n");
    }
    syncCodeEditorView();
  } catch (err) {
    checkBox.className = "check-output is-err";
    checkBox.textContent = err.message;
  }
}

async function previewDraft() {
  if (!state.draft) return;
  const checkBox = $("#checkOutputBox");
  try {
    const res = await apiFetch("/api/formulas/preview", {
      method: "POST",
      body: JSON.stringify({ formula: state.draft }),
    });
    state.previewMap = Object.fromEntries((res.operands || []).map((s) => [s.slot_index, s]));
    renderOperandsTable();
    if (res.ok) {
      state.editorErrorLine = null;
      checkBox.className = "check-output is-ok";
      const outSummary = Object.entries(res.outputs || {})
        .map(([k, v]) => `${k} = ${fmtVec(v, 4)}`)
        .join(", ");
      checkBox.textContent = `${outSummary || fmtNum(res.output_value, 4)} (${res.duration_ms} ms)`;
    } else {
      state.editorErrorLine = res.error_lineno || extractLineNoFromError(res.error);
      checkBox.className = "check-output is-err";
      checkBox.textContent = res.error;
    }
    syncCodeEditorView();
  } catch (err) {
    checkBox.className = "check-output is-err";
    checkBox.textContent = err.message;
  }
}

async function calcSelectedAndWrite() {
  if (!state.draft) return;
  if (state.isDirty) {
    await saveDraft();
    if (state.isDirty) return;
  }
  try {
    const res = await apiFetch(`/api/formulas/${state.draft.id}/calc`, {
      method: "POST",
      body: JSON.stringify({ write_back: true }),
    });
    state.previewMap = Object.fromEntries((res.operands || []).map((s) => [s.slot_index, s]));
    const checkBox = $("#checkOutputBox");
    if (res.ok) {
      state.editorErrorLine = null;
      checkBox.className = "check-output is-ok";
      const outSummary = Object.entries(res.outputs || {})
        .map(([k, v]) => `${k} = ${fmtVec(v, 4)}`)
        .join(", ");
      const writeTag = res.written ? "WRITE" : "NOOP";
      checkBox.textContent = `[${writeTag}] ${outSummary || fmtNum(res.output_value, 4)} (${res.duration_ms} ms)`;
      toast(
        I18N.t(res.written ? "toast.calcOk" : "toast.calcNoChange", {
          code: res.code,
          val: outSummary || fmtNum(res.output_value, 4),
        }),
        "ok"
      );
    } else {
      state.editorErrorLine = res.error_lineno || extractLineNoFromError(res.error);
      checkBox.className = "check-output is-err";
      checkBox.textContent = res.error;
      toast(res.error, "error");
    }
    syncCodeEditorView();
    await refreshDefinitionsData(true);
    renderOperandsTable();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function createNewFormula() {
  const defaultType = state.selectedTypeId ?? (state.types[0] ? state.types[0].type_id : 1);
  const defaultApp = $("#defAppFilter").value || "scada";
  try {
    const created = await apiFetch("/api/formulas", {
      method: "POST",
      body: JSON.stringify({
        name: I18N.t("action.newFormula"),
        target_app: defaultApp,
        formula_type: defaultType,
        formula_string: "y = x1",
        val_num: 2,
        enabled: true,
        operands: [
          { slot_index: 1, var_name: "y", role: "write" },
          { slot_index: 2, var_name: "x1", role: "read" },
        ],
      }),
    });
    state.expandedTypes.add(created.formula_type);
    toast(I18N.t("toast.created", { code: created.code }), "ok");
    await refreshDefinitionsData(false);
    selectFormula(created.id, true);
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- 多级目录 SQLite 向量拾取弹窗（支持空/单/多行/全表） ---------------- */

function updatePickerPreview() {
  const p = state.picker;
  const btn = $("#btnConfirmPicker");
  const prev = $("#pickerSelectionPreview");
  const ready = Boolean(p.selectedDb && p.selectedTable && p.selectedCol);
  btn.disabled = !ready;

  $("#btnPickerAllRows").classList.toggle("btn-primary", p.mode === "all");
  $("#btnPickerEmptyRows").classList.toggle("btn-primary", p.mode === "empty");

  if (!p.selectedDb) {
    prev.textContent = "—";
    return;
  }
  const colPart = p.selectedCol ? `.${p.selectedCol}` : "";
  let rowPart = "[]";
  if (p.mode === "all") {
    const tot = p.rowsData ? p.rowsData.total : "*";
    rowPart = `[* · ${tot}]`;
  } else if (p.mode === "rows" && p.selectedPks.length > 0) {
    rowPart = formatPkShort({ mode: "rows", pks: p.selectedPks });
  }
  prev.textContent = `${p.selectedDb} :: ${p.selectedTable || "?"}${colPart} ${rowPart}`;
}

async function openPickerModal(slotIndex) {
  state.picker.open = true;
  state.picker.slotIndex = slotIndex;
  const curOp = (state.draft && state.draft.operands || []).find((o) => o.slot_index === slotIndex);
  const norm = normalizeRowSelector(curOp ? curOp.pk : null);
  state.picker.mode = norm.mode;
  state.picker.selectedPks = norm.mode === "rows" ? JSON.parse(JSON.stringify(norm.pks)) : [];
  state.picker.selectedCol = (curOp && curOp.column_name) || "";
  state.picker.selectedDb = (curOp && curOp.db_path) || "";
  state.picker.selectedTable = (curOp && curOp.table_name) || "";

  const vlabel = curOp ? `${curOp.var_name || `#${slotIndex}`} · ${roleLabel(curOp.role)}` : `#${slotIndex}`;
  $("#pickerTargetSlot").textContent = vlabel;
  $("#pickerModal").classList.remove("hidden");
  updatePickerPreview();

  await loadPickerTree();
  if (curOp && curOp.db_path) {
    const parts = curOp.db_path.split("/");
    let acc = "";
    for (let i = 0; i < parts.length - 1; i++) {
      acc = acc ? `${acc}/${parts[i]}` : parts[i];
      state.picker.expandedDirs.add(acc);
    }
    renderPickerDbTree();
    await selectPickerDb(curOp.db_path, curOp.table_name || "", curOp.column_name || "", true);
  }
}

function closePickerModal() {
  state.picker.open = false;
  $("#pickerModal").classList.add("hidden");
}

async function loadPickerTree() {
  const hidden = $("#chkPickerHidden").checked;
  const res = await apiFetch(`/api/workspace/tree?include_hidden=${hidden}`);
  state.picker.tree = res.tree;
  // 默认只沿单子目录直通链展开至首个多分支层（叶子目录默认折叠），并展开已选库路径
  state.picker.expandedDirs = collectInitialExpandedDirs(res.tree, state.picker.selectedDb || "");
  renderPickerDbTree();
}

function renderPickerDbTree() {
  const container = $("#pickerDbTree");
  const root = state.picker.tree;
  if (!root) {
    container.innerHTML = `<div class="empty-cell">—</div>`;
    return;
  }
  const kw = ($("#pickerDbSearch").value || "").trim().toLowerCase();

  function filterNode(node) {
    if (node.type === "db") {
      return !kw || node.path.toLowerCase().includes(kw) || node.name.toLowerCase().includes(kw)
        ? node
        : null;
    }
    const kept = (node.children || []).map(filterNode).filter(Boolean);
    if (!kw || kept.length > 0 || node.name.toLowerCase().includes(kw)) {
      return { ...node, children: kept };
    }
    return null;
  }

  const filtered = filterNode(root);
  if (!filtered || !filtered.children || !filtered.children.length) {
    container.innerHTML = `<div class="empty-cell">—</div>`;
    return;
  }

  const lines = [];
  function walk(node, depth) {
    const pad = 6 + depth * 13;
    const depthAttr = Math.min(depth, 4);
    if (node.type === "dir") {
      const expanded = kw ? true : state.picker.expandedDirs.has(node.path);
      lines.push(`
        <div class="fs-dir-row" data-depth="${depthAttr}" style="padding-left:${pad}px" data-fs-dir="${escHtml(node.path)}">
          <span class="fs-caret">${expanded ? "▾" : "▸"}</span>
          <span class="fs-name" title="${escHtml(node.path)}">${escHtml(node.name)}</span>
          <span class="fs-meta">${node.db_count}</span>
        </div>
      `);
      if (expanded) {
        (node.children || []).forEach((c) => walk(c, depth + 1));
      }
    } else {
      const sel = state.picker.selectedDb === node.path;
      const kb = node.size_bytes >= 1048576
        ? `${(node.size_bytes / 1048576).toFixed(1)}M`
        : `${Math.max(1, Math.round(node.size_bytes / 1024))}K`;
      lines.push(`
        <div class="fs-db-row ${sel ? "is-selected" : ""}" data-depth="${depthAttr}" style="padding-left:${pad}px" data-fs-db="${escHtml(node.path)}" title="${escHtml(node.path)}">
          <span class="fs-name">${escHtml(node.name)}</span>
          <span class="fs-meta">${kb}</span>
        </div>
      `);
    }
  }
  filtered.children.forEach((c) => walk(c, 0));
  container.innerHTML = lines.join("");
}

async function selectPickerDb(dbPath, preselectTable = "", preselectCol = "", keepSelection = false) {
  state.picker.selectedDb = dbPath;
  state.picker.selectedTable = "";
  state.picker.rowsData = null;
  if (!keepSelection) {
    state.picker.mode = "empty";
    state.picker.selectedPks = [];
    state.picker.selectedCol = "";
  }
  renderPickerDbTree();
  updatePickerPreview();

  try {
    const res = await apiFetch(`/api/workspace/tables?db_path=${encodeURIComponent(dbPath)}`);
    state.picker.tables = res.items || [];
    state.dbCache.tablesByDb[dbPath] = state.picker.tables;
    renderPickerTables();
    if (preselectTable && state.picker.tables.some((t) => t.name === preselectTable)) {
      await selectPickerTable(preselectTable, 1, preselectCol, keepSelection);
    } else if (state.picker.tables.length > 0) {
      await selectPickerTable(state.picker.tables[0].name, 1, "", false);
    } else {
      state.picker.selectedCol = "";
      renderPickerColSelect();
      $("#pickerDataHead").innerHTML = "";
      $("#pickerDataBody").innerHTML = `<tr><td class="empty-cell">—</td></tr>`;
    }
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderPickerTables() {
  const kw = ($("#pickerTableSearch").value || "").trim().toLowerCase();
  const list = state.picker.tables.filter(
    (t) =>
      !kw ||
      t.name.toLowerCase().includes(kw) ||
      (t.chn_name || "").toLowerCase().includes(kw)
  );
  const box = $("#pickerTableList");
  if (!list.length) {
    box.innerHTML = `<div class="empty-cell">—</div>`;
    return;
  }
  box.innerHTML = list
    .map((t) => {
      const sel = state.picker.selectedTable === t.name;
      const label = t.chn_name && t.chn_name !== t.name ? `${t.name} (${t.chn_name})` : t.name;
      return `
        <div class="tbl-row ${sel ? "is-selected" : ""}" data-pick-table="${escHtml(t.name)}" title="${escHtml(label)}">
          <span class="fs-name">${escHtml(label)}</span>
          <span class="fs-meta">${t.row_count >= 0 ? t.row_count : "?"}</span>
        </div>
      `;
    })
    .join("");
}

async function selectPickerTable(tableName, page = 1, preselectCol = "", keepSelection = false) {
  const switchingTable = state.picker.selectedTable && state.picker.selectedTable !== tableName;
  state.picker.selectedTable = tableName;
  state.picker.page = page;
  if (switchingTable && !keepSelection) {
    state.picker.mode = "empty";
    state.picker.selectedPks = [];
    state.picker.selectedCol = "";
  }
  renderPickerTables();

  const search = ($("#pickerRowSearch").value || "").trim();
  try {
    const url =
      `/api/workspace/table-rows?db_path=${encodeURIComponent(state.picker.selectedDb)}` +
      `&table_name=${encodeURIComponent(tableName)}` +
      `&search=${encodeURIComponent(search)}&page=${page}&page_size=40`;
    state.picker.rowsData = await apiFetch(url);
    const cols = state.picker.rowsData.columns || [];
    if (preselectCol && cols.some((c) => c.name === preselectCol)) {
      state.picker.selectedCol = preselectCol;
    } else if (!state.picker.selectedCol || !cols.some((c) => c.name === state.picker.selectedCol)) {
      const firstNum = cols.find((c) => c.is_numeric && !c.is_pk) || cols.find((c) => c.is_numeric) || cols[0];
      state.picker.selectedCol = firstNum ? firstNum.name : "";
    }
    renderPickerColSelect();
    renderPickerGrid();
    updatePickerPreview();
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderPickerColSelect() {
  const btn = $("#pickerColBtn");
  const label = $("#pickerColBtnLabel");
  if (!btn || !label) return;
  const data = state.picker.rowsData;
  const cols = (data && data.columns) || [];
  btn.disabled = cols.length === 0;
  if (!cols.length || !state.picker.selectedCol) {
    label.textContent = I18N.t("select.chooseCol");
    return;
  }
  const matched = cols.find((c) => c.name === state.picker.selectedCol);
  const suffix = matched && matched.sqlite_type ? ` (${matched.sqlite_type})` : "";
  label.textContent = `${state.picker.selectedCol}${suffix}`;
}

function renderPickerGrid() {
  const data = state.picker.rowsData;
  const thead = $("#pickerDataHead");
  const tbody = $("#pickerDataBody");
  if (!data) {
    thead.innerHTML = "";
    tbody.innerHTML = `<tr><td class="empty-cell">—</td></tr>`;
    return;
  }
  $("#pickerPageInfo").textContent = `${data.page} / ${data.total_pages} (${data.total})`;
  $("#btnPickerPrev").disabled = data.page <= 1;
  $("#btnPickerNext").disabled = data.page >= data.total_pages;

  const cols = data.columns || [];
  const pickedSet = new Set(state.picker.selectedPks.map((p) => JSON.stringify(p)));
  const pageAllChecked =
    state.picker.mode === "all" ||
    (data.rows.length > 0 && data.rows.every((r) => pickedSet.has(JSON.stringify(r.pk))));

  thead.innerHTML =
    `<tr><th class="col-check"><input type="checkbox" id="chkPickerPageAll" ${pageAllChecked ? "checked" : ""} /></th>` +
    cols
      .map((c) => {
        const title = c.chn_name && c.chn_name !== c.name ? `${c.name} · ${c.chn_name}` : c.name;
        const cls = [c.is_numeric ? "num" : "", c.name === state.picker.selectedCol ? "text-ok" : ""]
          .filter(Boolean)
          .join(" ");
        return `<th class="${cls}" title="${escHtml(title)} [${escHtml(c.sqlite_type)}]">${escHtml(c.name)}</th>`;
      })
      .join("") +
    "</tr>";

  if (!data.rows || !data.rows.length) {
    tbody.innerHTML = `<tr><td colspan="${cols.length + 1}" class="empty-cell">—</td></tr>`;
    return;
  }

  tbody.innerHTML = data.rows
    .map((row, rIdx) => {
      const pkJson = JSON.stringify(row.pk);
      const rowSelected = state.picker.mode === "all" || pickedSet.has(pkJson);
      return (
        `<tr class="${rowSelected ? "is-selected" : ""}">` +
        `<td class="col-check"><input type="checkbox" data-pick-row-idx="${rIdx}" ${rowSelected ? "checked" : ""} /></td>` +
        cols
          .map((c) => {
            const val = row.values[c.name];
            const isPickedCell = rowSelected && c.name === state.picker.selectedCol;
            const cls = [
              c.is_numeric ? "num" : "",
              "pickable-cell",
              isPickedCell ? "is-picked" : "",
            ]
              .filter(Boolean)
              .join(" ");
            const text = val === null || val === undefined ? "NULL" : String(val);
            return `<td class="${cls}" data-row-idx="${rIdx}" data-col-name="${escHtml(c.name)}" title="${escHtml(text)}">${escHtml(text)}</td>`;
          })
          .join("") +
        "</tr>"
      );
    })
    .join("");
}

function confirmPickerSelection() {
  const p = state.picker;
  if (!state.draft || !p.selectedDb || !p.selectedTable || !p.selectedCol) return;
  const op = state.draft.operands.find((o) => o.slot_index === p.slotIndex);
  if (op) {
    op.db_path = p.selectedDb;
    op.table_name = p.selectedTable;
    op.column_name = p.selectedCol;
    if (p.mode === "all") {
      op.pk = { mode: "all" };
      op.display_name = `${p.selectedTable}.${p.selectedCol}[*]`;
    } else if (p.mode === "rows" && p.selectedPks.length > 0) {
      op.pk = { mode: "rows", pks: JSON.parse(JSON.stringify(p.selectedPks)) };
      op.display_name = `${p.selectedTable}.${p.selectedCol}[${p.selectedPks.length}]`;
    } else {
      op.pk = { mode: "empty" };
      op.display_name = `${p.selectedTable}.${p.selectedCol}[]`;
    }
    markDirty(true);
    renderEditor();
    preloadDraftBindings(state.draft);
  }
  closePickerModal();
}

/* ---------------- 实时监视视图与 Canvas 2D 趋势图 ---------------- */

async function refreshMonitor() {
  const typeVal = $("#monTypeFilter").value;
  const appVal = $("#monAppFilter").value;
  const statusVal = $("#monStatusFilter").value;
  const kw = ($("#monSearchInput").value || "").trim();

  const qs = new URLSearchParams();
  if (typeVal) qs.set("formula_type", typeVal);
  if (appVal) qs.set("target_app", appVal);
  if (statusVal && statusVal !== "all") qs.set("status", statusVal);
  if (kw) qs.set("search", kw);

  const data = await apiFetch(`/api/monitor?${qs.toString()}`);
  state.monitorData = data;
  updateKpiStrip(data.summary, data.scheduler);

  const list = data.formulas || [];
  // 默认选中首条异常公式，无异常则选中首条公式（防止右侧检视器首屏空白）
  if (!state.monSelectedId || !list.some((f) => f.id === state.monSelectedId)) {
    const firstErr = list.find((f) => f.runtime && f.runtime.status === "error");
    state.monSelectedId = firstErr ? firstErr.id : list[0] ? list[0].id : null;
  }

  renderMonitorTable();
  await refreshMonitorDetail();
}

function renderMonitorTable() {
  const tbody = $("#monitorBody");
  updateSortIndicators("#monitorTable", "data-sort-mon", state.monSort);
  const rawList = [...(state.monitorData.formulas || [])];
  if (!rawList.length) {
    tbody.innerHTML = `<tr><td colspan="11" class="empty-cell">—</td></tr>`;
    return;
  }

  const { key, dir } = state.monSort;
  const mul = dir === "desc" ? -1 : 1;
  rawList.sort((a, b) => {
    const rta = a.runtime || {};
    const rtb = b.runtime || {};
    let va, vb;
    if (key === "status") {
      va = rta.status || "idle";
      vb = rtb.status || "idle";
    } else if (key === "duration_ms") {
      va = rta.duration_ms ?? -1;
      vb = rtb.duration_ms ?? -1;
    } else if (key === "last_run_at") {
      va = rta.last_epoch_ms ?? 0;
      vb = rtb.last_epoch_ms ?? 0;
    } else {
      va = a[key];
      vb = b[key];
    }
    if (typeof va === "number" && typeof vb === "number") return (va - vb) * mul;
    return String(va ?? "").localeCompare(String(vb ?? "")) * mul;
  });

  tbody.innerHTML = rawList
    .map((f) => {
      const rt = f.runtime || {};
      const sel = f.id === state.monSelectedId;
      const snaps = rt.operand_snapshot || [];
      const primaryOutSnap = snaps.find((s) => s.role === "write" || s.role === "readwrite");
      const vecCount = primaryOutSnap ? Number(primaryOutSnap.count || (primaryOutSnap.values_after || []).length || 0) : 0;

      // 多行向量摘要：不再只看 [0]，准确反映全向量变更行数
      let deltaCls = "";
      let deltaTxt = "—";
      if (vecCount > 1 && primaryOutSnap) {
        const upd = Number(primaryOutSnap.updated_rows || 0);
        if (upd > 0) {
          deltaCls = "text-ok";
          deltaTxt = `${upd}/${vecCount} Δ`;
        } else {
          deltaTxt = `0/${vecCount}`;
        }
      } else {
        const hasDelta =
          rt.prev_output !== null &&
          rt.prev_output !== undefined &&
          rt.output_value !== null &&
          rt.output_value !== undefined;
        const delta = hasDelta ? Number(rt.output_value) - Number(rt.prev_output) : null;
        deltaCls = delta === null ? "" : delta > 0 ? "text-ok" : delta < 0 ? "text-warn" : "";
        deltaTxt = delta === null ? "—" : `${delta > 0 ? "+" : ""}${fmtNum(delta, 3)}`;
      }

      // 检测是否较上次刷新出现新的 WRITE 回写 -> 触发 SCADA 柔光变位微闪动
      const prevEpoch = state.prevMonRunEpochs[f.id];
      const curEpoch = rt.last_epoch_ms || 0;
      const shouldFlash = Boolean(prevEpoch && curEpoch > prevEpoch && rt.write_back);
      if (curEpoch) state.prevMonRunEpochs[f.id] = curEpoch;
      const flashCls = shouldFlash ? "flash-write" : "";

      const isSlow = Boolean(rt.is_slow);
      const msTitle =
        rt.p95_ms !== null && rt.p95_ms !== undefined
          ? `P95: ${fmtNum(rt.p95_ms, 2)} ms · Max: ${fmtNum(rt.max_ms, 2)} ms`
          : "";
      const roAttr = state.auth && !state.auth.can_edit ? "disabled" : "";

      return `
        <tr data-mon-fid="${f.id}" class="${sel ? "is-selected" : ""}">
          <td class="col-st">${statusBadgeHtml(rt.status || "idle")}</td>
          <td class="col-code mono" title="${escHtml(f.code)}">${escHtml(f.code)}</td>
          <td class="col-name" title="${escHtml(f.name)}">${escHtml(f.name)}</td>
          <td class="col-app">${escHtml(f.target_app)}</td>
          <td class="col-period num">${f.update_type === 1 ? f.update_time : f.update_type === 2 ? `<span class="badge badge-ok">${escHtml(I18N.t("upd.trigger"))}</span>` : "—"}</td>
          <td class="col-num num">${fmtNum(rt.prev_output, 3)}</td>
          <td class="col-num num ${flashCls}"><strong>${fmtNum(rt.output_value, 3)}</strong></td>
          <td class="col-num num ${deltaCls} ${flashCls}">${deltaTxt}</td>
          <td class="col-ms num ${isSlow ? "text-slow" : ""}" title="${escHtml(msTitle)}">${rt.duration_ms !== null && rt.duration_ms !== undefined ? fmtNum(rt.duration_ms, 2) : "—"}</td>
          <td class="col-time num">${fmtTimeShort(rt.last_run_at)}</td>
          <td class="col-act">
            <div class="row-inline-actions">
              <button type="button" class="mini-btn" data-mon-calc="${f.id}" ${roAttr} title="${escHtml(I18N.t("action.calcWrite"))}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polygon points="6 4 20 12 6 20 6 4"/></svg></button>
              <button type="button" class="mini-btn" data-mon-edit="${f.id}" title="${escHtml(I18N.t("action.edit"))}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg></button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

function populateTrendVarSelect(f) {
  const sel = $("#trendVarSelect");
  if (!sel) return;
  const ops = (f && f.operands) || [];
  const writable = ops.filter((o) => o.role === "write" || o.role === "readwrite");
  const allVars = writable.length ? writable : ops;
  if (!allVars.length) {
    sel.innerHTML = "";
    state.trendVar = "";
    return;
  }
  if (!state.trendVar || !allVars.some((o) => o.var_name === state.trendVar)) {
    state.trendVar = allVars[0].var_name;
  }
  sel.innerHTML = allVars
    .map(
      (o) =>
        `<option value="${escHtml(o.var_name)}" ${o.var_name === state.trendVar ? "selected" : ""}>${escHtml(o.var_name)}</option>`
    )
    .join("");
}

async function refreshMonitorDetail() {
  const f = (state.monitorData.formulas || []).find((item) => item.id === state.monSelectedId);
  const titleEl = $("#monDetailTitle");
  const codeEl = $("#monDetailCode");
  const stEl = $("#monDetailStatus");
  const exprEl = $("#monDetailExpr");
  const errEl = $("#monDetailErr");

  if (!f) {
    titleEl.textContent = "—";
    codeEl.textContent = "";
    stEl.classList.add("hidden");
    exprEl.textContent = "—";
    errEl.textContent = "";
    state.monHistory = [];
    $("#monOperandsBody").innerHTML = `<tr><td colspan="6" class="empty-cell">—</td></tr>`;
    $("#monLogsBody").innerHTML = `<tr><td colspan="5" class="empty-cell">—</td></tr>`;
    drawTrendChart();
    return;
  }

  const rt = f.runtime || {};
  titleEl.textContent = f.name;
  codeEl.textContent = f.code;
  stEl.className = `badge ${
    rt.status === "ok"
      ? "badge-ok"
      : rt.status === "error"
      ? "badge-danger"
      : "badge-muted"
  }`;
  stEl.textContent = I18N.t(`status.${rt.status || "idle"}`);
  exprEl.textContent = f.formula_string;
  exprEl.title = f.formula_string;
  errEl.textContent = rt.error_message || "";
  errEl.title = rt.error_message || "";

  const histRes = await apiFetch(`/api/formulas/${f.id}/history?limit=120`);
  state.monHistory = histRes.items || [];
  populateTrendVarSelect(f);
  renderMonitorOperands(f);
  renderMonitorLogs();
  drawTrendChart();
}

function renderMonitorOperands(f) {
  const tbody = $("#monOperandsBody");
  const snaps = (f.runtime && f.runtime.operand_snapshot) || [];
  const items = snaps.length
    ? snaps
    : (f.operands || []).map((op) => ({
        slot_index: op.slot_index,
        var_name: op.var_name,
        role: op.role,
        db_path: op.db_path,
        table_name: op.table_name,
        pk: op.pk,
        column_name: op.column_name,
        display_name: op.display_name,
        value_before: null,
        value_after: null,
        ok: true,
        error: "",
      }));

  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">—</td></tr>`;
    return;
  }
  $("#monSubMeta").textContent =
    state.monSubtab === "operands"
      ? `${items.length} vars`
      : `${state.monHistory.length} runs`;

  tbody.innerHTML = items
    .map((s) => {
      const vname = s.var_name || s.placeholder || `#${s.slot_index}`;
      const role = s.role || "read";
      const loc = s.db_path
        ? `${s.db_path} :: ${s.table_name}.${s.column_name} (${formatPkShort(s.pk)})`
        : "—";
      const isWritable = role === "write" || role === "readwrite";
      let badge;
      if (!s.ok) {
        badge = `<span class="badge badge-danger" title="${escHtml(s.error)}">ERR</span>`;
      } else if (s.written) {
        const tip = `+${s.updated_rows || 0} / =${s.unchanged_rows || 0}`;
        badge = `<span class="badge badge-ok" title="${escHtml(tip)}">WRITE</span>`;
      } else if (isWritable && s.changed === false) {
        badge = `<span class="badge badge-muted">SAME</span>`;
      } else {
        badge = `<span class="badge badge-ok">OK</span>`;
      }
      const vb = Array.isArray(s.values_before) ? s.values_before : s.value_before;
      const va = Array.isArray(s.values_after) ? s.values_after : s.value_after;
      return `
        <tr>
          <td class="col-var mono"><strong>${escHtml(vname)}</strong></td>
          <td class="col-role"><span class="badge ${roleBadgeClass(role)}">${escHtml(roleLabel(role))}</span></td>
          <td class="mono" title="${escHtml(loc)}">${escHtml(loc)}</td>
          <td class="col-num num" title="${escHtml(fmtVecFull(vb))}"><span class="vec-trigger" data-inspect-mon-slot="${s.slot_index}">${escHtml(fmtVec(vb, 3))}</span></td>
          <td class="col-num num" title="${escHtml(fmtVecFull(va))}"><span class="vec-trigger" data-inspect-mon-slot="${s.slot_index}"><strong>${escHtml(fmtVec(va, 3))}</strong></span></td>
          <td class="col-st">${badge}</td>
        </tr>
      `;
    })
    .join("");
}

function renderMonitorLogs() {
  const tbody = $("#monLogsBody");
  const logs = [...state.monHistory].reverse();
  if (!logs.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">—</td></tr>`;
    return;
  }
  tbody.innerHTML = logs
    .map((h) => {
      const msg = h.error_message || (h.write_back ? "WRITE" : "NOOP");
      return `
        <tr>
          <td class="col-time num">${fmtTimeShort(h.run_at)}</td>
          <td class="col-st">${statusBadgeHtml(h.status)}</td>
          <td class="col-num num">${fmtNum(h.output_value, 3)}</td>
          <td class="col-ms num">${fmtNum(h.duration_ms, 2)}</td>
          <td class="${h.status === "error" ? "text-danger" : "mono-muted"}" title="${escHtml(msg)}">${escHtml(msg)}</td>
        </tr>
      `;
    })
    .join("");
}

/* ---------------- Canvas 2D 趋势曲线（全量主题变量接入，零白晕描边） ---------------- */

function chartThemePalette() {
  const cs = getComputedStyle(document.documentElement);
  const g = (v) => cs.getPropertyValue(v).trim();
  return {
    bg: g("--bg-solid") || g("--bg-surface"),
    grid: g("--chart-grid"),
    axis: g("--chart-axis"),
    line: g("--chart-line"),
    fill: g("--chart-fill"),
    ok: g("--ok"),
    danger: g("--danger"),
    pillBg: g("--chart-pill-bg"),
    pillBorder: g("--chart-pill-border"),
    pillText: g("--chart-pill-text"),
  };
}

function extractTrendSeries() {
  const vname = state.trendVar;
  const agg = state.trendAgg || "first";
  const points = [];
  for (const h of state.monHistory) {
    if (h.status !== "ok") {
      points.push({
        run_at: h.run_at,
        val: null,
        write_back: false,
        isErr: true,
        error: h.error_message || "ERR",
      });
      continue;
    }
    let val = null;
    const snaps = h.operand_snapshot || [];
    const matched = vname ? snaps.find((s) => s.var_name === vname) : null;
    if (matched) {
      const vec = (Array.isArray(matched.values_after) && matched.values_after.length
        ? matched.values_after
        : Array.isArray(matched.values_before)
        ? matched.values_before
        : []
      ).filter((x) => typeof x === "number" && Number.isFinite(x));
      if (vec.length) {
        if (agg === "avg") val = vec.reduce((a, b) => a + b, 0) / vec.length;
        else if (agg === "max") val = Math.max(...vec);
        else if (agg === "min") val = Math.min(...vec);
        else if (agg === "sum") val = vec.reduce((a, b) => a + b, 0);
        else val = vec[0];
      } else if (matched.value_after !== null && matched.value_after !== undefined) {
        val = Number(matched.value_after);
      }
    }
    if (val === null && h.output_value !== null && h.output_value !== undefined) {
      val = Number(h.output_value);
    }
    points.push({
      run_at: h.run_at,
      val,
      write_back: Boolean(h.write_back),
      isErr: false,
      error: "",
    });
  }
  return points;
}

function drawRoundedRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function drawTrendChart() {
  const canvas = $("#trendCanvas");
  if (!canvas) return;
  const wrap = canvas.parentElement;
  const rect = wrap.getBoundingClientRect();
  if (rect.width < 20 || rect.height < 20) return;

  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * dpr);
  canvas.height = Math.round(rect.height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);

  const W = rect.width;
  const H = rect.height;
  const pal = chartThemePalette();

  ctx.fillStyle = pal.bg;
  ctx.fillRect(0, 0, W, H);

  const allPts = extractTrendSeries();
  const validPoints = allPts.filter((p) => !p.isErr && p.val !== null);
  const writeCount = validPoints.filter((p) => p.write_back).length;
  $("#chartMeta").textContent = validPoints.length
    ? `${I18N.t("chart.points", { n: validPoints.length })} · W:${writeCount} · ${fmtNum(validPoints[validPoints.length - 1].val, 3)}`
    : "—";

  if (!validPoints.length) {
    ctx.fillStyle = pal.axis;
    ctx.font = '12px "Inter", "Segoe UI", sans-serif';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(I18N.t("chart.noData"), W / 2, H / 2);
    return;
  }

  const pad = { top: 14, right: 16, bottom: 24, left: 56 };
  const plotW = Math.max(20, W - pad.left - pad.right);
  const plotH = Math.max(20, H - pad.top - pad.bottom);

  const ys = validPoints.map((p) => Number(p.val));
  let yMin = Math.min(...ys);
  let yMax = Math.max(...ys);
  if (yMin === yMax) {
    const delta = Math.abs(yMin) * 0.1 || 1;
    yMin -= delta;
    yMax += delta;
  } else {
    const span = yMax - yMin;
    yMin -= span * 0.08;
    yMax += span * 0.08;
  }

  const xOf = (i) =>
    allPts.length === 1
      ? pad.left + plotW / 2
      : pad.left + (i / (allPts.length - 1)) * plotW;
  const yOf = (val) => pad.top + ((yMax - val) / (yMax - yMin)) * plotH;

  // 水平虚线网格 + Y 轴等宽刻度
  ctx.strokeStyle = pal.grid;
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 3]);
  ctx.fillStyle = pal.axis;
  ctx.font = '11px "JetBrains Mono", Consolas, monospace';
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";

  const yTicks = 4;
  for (let t = 0; t <= yTicks; t++) {
    const frac = t / yTicks;
    const val = yMax - frac * (yMax - yMin);
    const py = Math.round(pad.top + frac * plotH) + 0.5;
    ctx.beginPath();
    ctx.moveTo(pad.left, py);
    ctx.lineTo(W - pad.right, py);
    ctx.stroke();
    ctx.fillText(fmtNum(val, 2), pad.left - 6, py);
  }
  ctx.setLineDash([]);

  // X 轴时间刻度（首/中/末）
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  const xTickIdxs =
    allPts.length === 1
      ? [0]
      : allPts.length === 2
      ? [0, 1]
      : [0, Math.floor((allPts.length - 1) / 2), allPts.length - 1];
  for (const idx of xTickIdxs) {
    const px = xOf(idx);
    ctx.fillText(fmtTimeShort(allPts[idx].run_at), px, H - pad.bottom + 6);
  }

  // 标出 ERR 异常时刻绯红细竖线
  ctx.strokeStyle = pal.danger;
  ctx.lineWidth = 1.2;
  allPts.forEach((p, i) => {
    if (!p.isErr) return;
    const px = xOf(i);
    ctx.beginPath();
    ctx.moveTo(px, pad.top);
    ctx.lineTo(px, pad.top + plotH);
    ctx.stroke();
  });

  // 克制面积填充 (0% -> 12%) + 主折线（遇异常自动断开）
  const indexedValid = allPts
    .map((p, i) => ({ ...p, idx: i }))
    .filter((p) => !p.isErr && p.val !== null);

  if (indexedValid.length > 1) {
    const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
    grad.addColorStop(0, pal.fill);
    grad.addColorStop(1, "rgba(0,0,0,0)");
    ctx.beginPath();
    indexedValid.forEach((p, k) => {
      const px = xOf(p.idx);
      const py = yOf(Number(p.val));
      if (k === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    });
    ctx.lineTo(xOf(indexedValid[indexedValid.length - 1].idx), pad.top + plotH);
    ctx.lineTo(xOf(indexedValid[0].idx), pad.top + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
  }

  ctx.strokeStyle = pal.line;
  ctx.lineWidth = 1.8;
  ctx.beginPath();
  let penDown = false;
  allPts.forEach((p, i) => {
    if (p.isErr || p.val === null) {
      penDown = false;
      return;
    }
    const px = xOf(i);
    const py = yOf(Number(p.val));
    if (!penDown) {
      ctx.moveTo(px, py);
      penDown = true;
    } else {
      ctx.lineTo(px, py);
    }
  });
  ctx.stroke();

  // 数据点：触发 WRITE 回写的点以翠绿实心圆强调，其余点数少时显示小点
  indexedValid.forEach((p) => {
    if (p.write_back) {
      ctx.fillStyle = pal.ok;
      ctx.beginPath();
      ctx.arc(xOf(p.idx), yOf(Number(p.val)), 3.3, 0, Math.PI * 2);
      ctx.fill();
    } else if (indexedValid.length <= 45) {
      ctx.fillStyle = pal.line;
      ctx.beginPath();
      ctx.arc(xOf(p.idx), yOf(Number(p.val)), 2.2, 0, Math.PI * 2);
      ctx.fill();
    }
  });

  // 十字准星与主题半透明圆角胶囊浮标
  if (state.chartHoverIdx >= 0 && state.chartHoverIdx < allPts.length) {
    const p = allPts[state.chartHoverIdx];
    const px = xOf(state.chartHoverIdx);
    const py = p.isErr || p.val === null ? pad.top + plotH / 2 : yOf(Number(p.val));

    ctx.strokeStyle = pal.axis;
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(px, pad.top);
    ctx.lineTo(px, pad.top + plotH);
    ctx.stroke();
    ctx.setLineDash([]);

    ctx.fillStyle = p.isErr ? pal.danger : p.write_back ? pal.ok : pal.line;
    ctx.beginPath();
    ctx.arc(px, py, 4.2, 0, Math.PI * 2);
    ctx.fill();

    const tag = p.isErr ? "ERR" : p.write_back ? "WRITE" : "NOOP";
    const timeTxt = fmtTimeShort(p.run_at);
    const tagTxt = `[${tag}]`;
    ctx.font = '11.5px "JetBrains Mono", Consolas, monospace';
    const maxBoxW = Math.max(120, Math.floor(W - 12));
    const innerPad = 14;
    // 超宽时仅对异常文本做像素级省略，确保时间、数值与状态标签完整显示
    const fitText = (text, maxW) => {
      const s = String(text ?? "");
      if (maxW <= 0) return "";
      if (ctx.measureText(s).width <= maxW) return s;
      const ell = "…";
      const ellW = ctx.measureText(ell).width;
      if (ellW >= maxW) return "";
      let lo = 0;
      let hi = s.length;
      while (lo < hi) {
        const mid = Math.ceil((lo + hi) / 2);
        if (ctx.measureText(s.slice(0, mid)).width + ellW <= maxW) lo = mid;
        else hi = mid - 1;
      }
      return lo > 0 ? s.slice(0, lo) + ell : ell;
    };

    let valTxt = p.isErr ? String(p.error || "ERR") : fmtNum(p.val, 4);
    let label = `${timeTxt}  ${valTxt} ${tagTxt}`;
    const maxTextW = Math.max(40, maxBoxW - innerPad);
    if (p.isErr && ctx.measureText(label).width > maxTextW) {
      const fixedW = ctx.measureText(`${timeTxt}   ${tagTxt}`).width;
      const availErrW = Math.max(20, maxTextW - fixedW);
      valTxt = fitText(valTxt, availErrW);
      label = `${timeTxt}  ${valTxt} ${tagTxt}`;
    }
    const tw = Math.min(maxBoxW, Math.ceil(ctx.measureText(label).width + innerPad));
    const th = 22;
    let bx = px + 8;
    if (bx + tw > W - 4) bx = px - tw - 8;
    bx = Math.max(4, Math.min(Math.max(4, W - tw - 4), bx));
    let by = py - th - 6;
    if (by < pad.top) by = py + 8;
    by = Math.max(4, Math.min(Math.max(4, H - th - 4), by));

    drawRoundedRect(ctx, bx, by, tw, th, 4);
    ctx.fillStyle = pal.pillBg;
    ctx.fill();
    ctx.strokeStyle = pal.pillBorder;
    ctx.lineWidth = 1;
    ctx.stroke();

    ctx.fillStyle = pal.pillText;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(label, bx + 7, by + th / 2);
  }
}

/* ---------------- 轮询与 SSE 实时增量推送控制 ---------------- */

function startMonitorPolling() {
  stopMonitorPolling();
  const mode = state.pollMode || "sse";
  if (mode === "0") return;

  if (mode === "sse" && typeof EventSource !== "undefined") {
    const es = new EventSource("/api/monitor/stream");
    es.addEventListener("update", (ev) => {
      if (document.hidden || state.view !== "monitor") return;
      try {
        const msg = JSON.parse(ev.data || "{}");
        if (msg.scheduler) {
          state.monitorData.scheduler = msg.scheduler;
          updateKpiStrip(state.monitorData.summary || {}, msg.scheduler);
        }
        if (msg.revision !== undefined && msg.revision !== state.lastMonRevision) {
          state.lastMonRevision = msg.revision;
          refreshMonitor().catch(() => {});
        }
      } catch {
        refreshMonitor().catch(() => {});
      }
    });
    es.onerror = () => {
      // 网络波动自动保持浏览器内置重连，不刷屏报错
    };
    state.sseSource = es;
    return;
  }

  const ms = Number(mode);
  if (!Number.isFinite(ms) || ms <= 0) return;
  state.pollMs = ms;
  state.pollTimer = setInterval(() => {
    if (!document.hidden && state.view === "monitor") {
      refreshMonitor().catch(() => {});
    }
  }, ms);
}

function stopMonitorPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (state.sseSource) {
    state.sseSource.close();
    state.sseSource = null;
  }
}

/* ---------------- 高效变量工具：提取变量 / 复用行 / 同步改名 ---------------- */

async function extractVarsFromCode() {
  if (!state.draft) return;
  try {
    const bound = (state.draft.operands || []).map((o) => (o.var_name || "").trim()).filter(Boolean);
    const res = await apiFetch("/api/code/extract-vars", {
      method: "POST",
      body: JSON.stringify({ source: state.draft.formula_string || "", bound_vars: bound }),
    });
    const items = res.items || [];
    if (!items.length) {
      toast(I18N.t("toast.noUnboundVars"), "info");
      return;
    }
    for (const it of items) {
      const nextSlot = (state.draft.operands || []).length + 1;
      state.draft.operands.push({
        slot_index: nextSlot,
        var_name: it.var_name,
        role: it.role || "read",
        db_path: "",
        table_name: "",
        pk: {},
        column_name: "",
        display_name: "",
        default_value: null,
      });
      state.varRenameOrigin[nextSlot] = it.var_name;
    }
    state.draft.val_num = state.draft.operands.length;
    markDirty(true);
    renderEditor();
    toast(I18N.t("toast.extractedVars", { n: items.length }), "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

function clonePreviousOperandRow() {
  if (!state.draft) return;
  const ops = state.draft.operands || [];
  const src = [...ops].reverse().find((o) => o.db_path || o.table_name) || ops[ops.length - 1];
  const existing = new Set(ops.map((o) => (o.var_name || "").trim()));
  let idx = ops.length;
  let candidate = `x${idx}`;
  while (existing.has(candidate)) {
    idx += 1;
    candidate = `x${idx}`;
  }
  const nextSlot = ops.length + 1;
  ops.push({
    slot_index: nextSlot,
    var_name: candidate,
    role: "read",
    db_path: src ? src.db_path || "" : "",
    table_name: src ? src.table_name || "" : "",
    pk: src ? JSON.parse(JSON.stringify(src.pk || {})) : {},
    column_name: "",
    display_name: "",
    default_value: null,
  });
  state.varRenameOrigin[nextSlot] = candidate;
  state.draft.val_num = ops.length;
  markDirty(true);
  renderEditor();
  toast(I18N.t("toast.clonedRow", { name: candidate }), "ok");
}

async function syncRenameVarInCode(slot) {
  if (!state.draft) return;
  const op = (state.draft.operands || []).find((o) => o.slot_index === slot);
  const oldName = state.varRenameOrigin[slot] || "";
  const newName = op ? (op.var_name || "").trim() : "";
  if (!oldName || !newName || oldName === newName) return;
  try {
    const res = await apiFetch("/api/code/rename-var", {
      method: "POST",
      body: JSON.stringify({
        source: state.draft.formula_string || "",
        old_name: oldName,
        new_name: newName,
      }),
    });
    state.draft.formula_string = res.source;
    $("#formulaExprInput").value = res.source;
    state.varRenameOrigin[slot] = newName;
    markDirty(true);
    renderEditor();
    toast(
      I18N.t("toast.renamedInCode", { n: res.replaced, old: oldName, new: newName }),
      "ok"
    );
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- 向量逐行对照弹窗 ---------------- */

function openVectorModal(snap) {
  if (!snap) return;
  state.vectorModalSnap = snap;
  $("#vectorModalTitle").textContent = `${I18N.t("vector.title")} · ${snap.var_name || ""}`;
  $("#vectorModalMeta").textContent = `${roleLabel(snap.role)} · ${snap.table_name ? `${snap.table_name}.${snap.column_name}` : ""}`;
  $("#vectorSearchInput").value = "";
  $("#chkVectorOnlyChanged").checked = false;
  $("#vectorModal").classList.remove("hidden");
  renderVectorModalRows();
}

function renderVectorModalRows() {
  const s = state.vectorModalSnap;
  const tbody = $("#vectorModalBody");
  if (!s) return;
  const vb = Array.isArray(s.values_before) ? s.values_before : s.value_before != null ? [s.value_before] : [];
  const va = Array.isArray(s.values_after) ? s.values_after : s.value_after != null ? [s.value_after] : [];
  const labels = Array.isArray(s.row_labels) ? s.row_labels : [];
  const len = Math.max(vb.length, va.length);
  const kw = ($("#vectorSearchInput").value || "").trim().toLowerCase();
  const onlyChanged = $("#chkVectorOnlyChanged").checked;

  let changedCnt = 0;
  const rows = [];
  for (let i = 0; i < len; i++) {
    const b = i < vb.length ? vb[i] : null;
    const a = i < va.length ? va[i] : null;
    const lbl = labels[i] || `#${i + 1}`;
    const hasDiff =
      b === null || b === undefined
        ? a !== null && a !== undefined
        : a !== null && a !== undefined && Math.abs(Number(a) - Number(b)) > 1e-12;
    if (hasDiff) changedCnt += 1;
    if (onlyChanged && !hasDiff) continue;
    if (kw && !lbl.toLowerCase().includes(kw) && !String(i + 1).includes(kw)) continue;
    const delta =
      b !== null && b !== undefined && a !== null && a !== undefined
        ? Number(a) - Number(b)
        : null;
    rows.push({ idx: i + 1, lbl, b, a, delta, hasDiff });
  }

  $("#vectorStatsText").textContent = `${rows.length} / ${len} (Δ ${changedCnt})`;
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">—</td></tr>`;
    return;
  }
  const isWritable = s.role === "write" || s.role === "readwrite";
  tbody.innerHTML = rows
    .map((r) => {
      const dCls = r.delta === null ? "" : r.delta > 0 ? "text-ok" : r.delta < 0 ? "text-warn" : "";
      const dTxt = r.delta === null ? "—" : `${r.delta > 0 ? "+" : ""}${fmtNum(r.delta, 4)}`;
      const badge = r.hasDiff
        ? `<span class="badge ${isWritable ? "badge-ok" : "badge-muted"}">${isWritable ? "WRITE" : "DIFF"}</span>`
        : `<span class="badge badge-muted">SAME</span>`;
      return `
        <tr>
          <td class="col-id mono">${r.idx}</td>
          <td class="mono" title="${escHtml(r.lbl)}">${escHtml(r.lbl)}</td>
          <td class="col-num num">${r.b === null || r.b === undefined ? "NULL" : fmtNum(r.b, 4)}</td>
          <td class="col-num num"><strong>${r.a === null || r.a === undefined ? "NULL" : fmtNum(r.a, 4)}</strong></td>
          <td class="col-num num ${dCls}">${dTxt}</td>
          <td class="col-st">${badge}</td>
        </tr>
      `;
    })
    .join("");
}

/* ---------------- What-If 模拟试算弹窗 ---------------- */

function openWhatIfModal() {
  if (!state.draft) return;
  $("#whatIfFormulaCode").textContent = `${state.draft.name} (${state.draft.code})`;
  const ops = state.draft.operands || [];
  const rtSnaps = Object.fromEntries(
    ((state.draft.runtime && state.draft.runtime.operand_snapshot) || []).map((s) => [s.slot_index, s])
  );
  $("#whatIfBody").innerHTML = ops
    .map((op) => {
      const pv = state.previewMap[op.slot_index] || rtSnaps[op.slot_index];
      const curVec = pv && Array.isArray(pv.values_before) ? pv.values_before : [];
      const placeholder = curVec.length ? curVec.slice(0, 6).join(", ") : "e.g. 10, 20";
      const isRead = op.role === "read" || op.role === "readwrite";
      return `
        <tr data-wi-var="${escHtml(op.var_name)}">
          <td class="col-var mono"><strong>${escHtml(op.var_name)}</strong></td>
          <td class="col-role"><span class="badge ${roleBadgeClass(op.role)}">${escHtml(roleLabel(op.role))}</span></td>
          <td class="cell-edit">
            ${
              isRead
                ? `<input type="text" class="mono" data-wi-input="${escHtml(op.var_name)}" placeholder="${escHtml(placeholder)}" />`
                : `<span class="mono-muted" style="padding:0 6px">—</span>`
            }
          </td>
          <td class="col-num num mono" data-wi-out="${escHtml(op.var_name)}">—</td>
        </tr>
      `;
    })
    .join("");
  $("#whatIfOutput").className = "check-output";
  $("#whatIfOutput").textContent = "—";
  $("#whatIfModal").classList.remove("hidden");
}

function parseOverrideVector(raw) {
  const txt = String(raw || "").trim();
  if (!txt) return null;
  if (txt.startsWith("[")) {
    const arr = JSON.parse(txt);
    if (!Array.isArray(arr)) throw new Error(`无效数组: ${txt}`);
    return arr.map((v) => Number(v));
  }
  const parts = txt.split(/[,，\s]+/).filter(Boolean);
  const nums = parts.map((p) => {
    const n = Number(p);
    if (!Number.isFinite(n)) throw new Error(`非数值输入: ${p}`);
    return n;
  });
  return nums;
}

async function runWhatIfPreview() {
  if (!state.draft) return;
  const outBox = $("#whatIfOutput");
  try {
    const overrides = {};
    $$("#whatIfBody input[data-wi-input]").forEach((inp) => {
      const vec = parseOverrideVector(inp.value);
      if (vec !== null) overrides[inp.dataset.wiInput] = vec;
    });
    const res = await apiFetch("/api/formulas/preview", {
      method: "POST",
      body: JSON.stringify({ formula: state.draft, overrides }),
    });
    for (const s of res.operands || []) {
      const cell = $(`#whatIfBody [data-wi-out="${CSS.escape(s.var_name)}"]`);
      if (cell) {
        const va = Array.isArray(s.values_after) ? s.values_after : s.value_after;
        cell.textContent = fmtVec(va, 4);
      }
    }
    if (res.ok) {
      outBox.className = "check-output is-ok";
      const summary = Object.entries(res.outputs || {})
        .map(([k, v]) => `${k} = ${fmtVec(v, 4)}`)
        .join(", ");
      outBox.textContent = `${summary || fmtNum(res.output_value, 4)} (${res.duration_ms} ms)`;
    } else {
      outBox.className = "check-output is-err";
      outBox.textContent = res.error;
    }
  } catch (err) {
    outBox.className = "check-output is-err";
    outBox.textContent = err.message;
  }
}

/* ---------------- 公式读写依赖拓扑与冲突诊断弹窗 ---------------- */

async function refreshDepsBadge() {
  try {
    const data = await apiFetch("/api/dependencies?only_enabled=true");
    state.depsData = data;
    const badge = $("#depsAlertBadge");
    if (badge) {
      const n = Number(data.alert_count || 0);
      badge.textContent = String(n);
      badge.classList.toggle("hidden", n <= 0);
    }
  } catch {
    // 静默忽略
  }
}

async function openDepsModal() {
  $("#depsModal").classList.remove("hidden");
  await loadAndRenderDeps();
}

async function loadAndRenderDeps() {
  const onlyEnabled = $("#chkDepsEnabledOnly").checked;
  try {
    const data = await apiFetch(`/api/dependencies?only_enabled=${onlyEnabled}`);
    state.depsData = data;
    $("#depsSummaryTag").textContent = `${data.nodes.length} nodes · ${data.edges.length} edges`;
    $("#depsAlertCount").textContent = String(data.alert_count || 0);
    renderDepsDiagnostics(data);
    renderDepsSvg(data);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderDepsDiagnostics(data) {
  const box = $("#depsDiagList");
  const items = [];
  for (const c of data.write_conflicts || []) {
    items.push(`
      <div class="diag-item is-danger" data-jump-fid="${c.formula_a_id}">
        <div class="diag-item-title">
          <span>${escHtml(I18N.t("deps.writeConflict"))}</span>
          <span class="badge badge-danger">${escHtml(c.target)}</span>
        </div>
        <div class="diag-item-sub">${escHtml(c.formula_a)} ⚔ ${escHtml(c.formula_b)} (${escHtml(c.db_path)})</div>
      </div>
    `);
  }
  for (const e of data.order_inverted || []) {
    items.push(`
      <div class="diag-item" data-jump-fid="${e.from_id}">
        <div class="diag-item-title">
          <span>${escHtml(I18N.t("deps.orderInverted"))}</span>
          <span class="badge badge-warn">${e.from_order} > ${e.to_order}</span>
        </div>
        <div class="diag-item-sub">${escHtml(e.from_code)} → ${escHtml(e.to_code)} [${escHtml(e.target)}]</div>
      </div>
    `);
  }
  for (const cyc of data.cycles || []) {
    items.push(`
      <div class="diag-item is-danger">
        <div class="diag-item-title">
          <span>${escHtml(I18N.t("deps.cycle"))}</span>
          <span class="badge badge-danger">LOOP</span>
        </div>
        <div class="diag-item-sub">${escHtml(cyc.join(" → "))} → ${escHtml(cyc[0])}</div>
      </div>
    `);
  }
  if (!items.length) {
    box.innerHTML = `<div class="empty-cell">${escHtml(I18N.t("deps.noAlerts"))}</div>`;
    return;
  }
  box.innerHTML = items.join("");
}

function renderDepsSvg(data) {
  const wrap = $("#depsGraphWrap");
  const nodes = data.nodes || [];
  const edges = data.edges || [];
  if (!nodes.length) {
    wrap.innerHTML = `<div class="empty-cell">${escHtml(I18N.t("deps.empty"))}</div>`;
    return;
  }

  // 计算拓扑层级（最长前驱路径，遇环路保护）
  const inDeg = new Map(nodes.map((n) => [n.id, 0]));
  const adj = new Map(nodes.map((n) => [n.id, []]));
  for (const e of edges) {
    if (adj.has(e.from_id) && inDeg.has(e.to_id)) {
      adj.get(e.from_id).push(e.to_id);
      inDeg.set(e.to_id, inDeg.get(e.to_id) + 1);
    }
  }
  const layer = new Map(nodes.map((n) => [n.id, 0]));
  const q = nodes.filter((n) => inDeg.get(n.id) === 0).map((n) => n.id);
  const visited = new Set();
  while (q.length) {
    const u = q.shift();
    if (visited.has(u)) continue;
    visited.add(u);
    const lu = layer.get(u) || 0;
    for (const v of adj.get(u) || []) {
      layer.set(v, Math.max(layer.get(v) || 0, lu + 1));
      inDeg.set(v, inDeg.get(v) - 1);
      if (inDeg.get(v) <= 0) q.push(v);
    }
  }

  const cols = new Map();
  for (const n of nodes) {
    const l = layer.get(n.id) || 0;
    if (!cols.has(l)) cols.set(l, []);
    cols.get(l).push(n);
  }

  const nodeW = 168;
  const nodeH = 48;
  const gapX = 88;
  const gapY = 24;
  const pad = 24;
  const pos = new Map();
  let maxX = 480;
  let maxY = 260;

  const sortedLayers = [...cols.keys()].sort((a, b) => a - b);
  sortedLayers.forEach((l, cIdx) => {
    const colNodes = cols.get(l).sort((a, b) => a.compute_order - b.compute_order);
    colNodes.forEach((n, rIdx) => {
      const x = pad + cIdx * (nodeW + gapX);
      const y = pad + rIdx * (nodeH + gapY);
      pos.set(n.id, { x, y });
      maxX = Math.max(maxX, x + nodeW + pad);
      maxY = Math.max(maxY, y + nodeH + pad);
    });
  });

  const cs = getComputedStyle(document.documentElement);
  const accent = cs.getPropertyValue("--accent").trim() || "#1D4ED8";
  const danger = cs.getPropertyValue("--danger").trim() || "#DC2626";
  const ok = cs.getPropertyValue("--ok").trim() || "#047857";
  const border = cs.getPropertyValue("--border-color").trim() || "#CBD5E1";
  const surface = cs.getPropertyValue("--bg-solid").trim() || cs.getPropertyValue("--bg-surface").trim() || "#FAFBFD";
  const textP = cs.getPropertyValue("--text-primary").trim() || "#111827";
  const textS = cs.getPropertyValue("--text-secondary").trim() || "#475569";

  const edgeSvg = edges
    .map((e) => {
      const a = pos.get(e.from_id);
      const b = pos.get(e.to_id);
      if (!a || !b) return "";
      const x1 = a.x + nodeW;
      const y1 = a.y + nodeH / 2;
      const x2 = b.x;
      const y2 = b.y + nodeH / 2;
      const dx = Math.max(36, Math.abs(x2 - x1) * 0.45);
      const stroke = e.order_inverted ? danger : accent;
      const dash = e.order_inverted ? 'stroke-dasharray="5 3"' : "";
      const mx = (x1 + x2) / 2;
      const my = (y1 + y2) / 2 - 5;
      return `
        <path d="M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}"
              fill="none" stroke="${stroke}" stroke-width="1.6" ${dash} marker-end="url(#depArrow)" />
        <text x="${mx}" y="${my}" text-anchor="middle" font-size="11" fill="${textS}" font-family="JetBrains Mono, Consolas, monospace">${escHtml(e.target)}</text>
      `;
    })
    .join("");

  const nodeSvg = nodes
    .map((n) => {
      const p = pos.get(n.id);
      const stColor = n.status === "error" ? danger : n.status === "ok" ? ok : border;
      return `
        <g class="deps-node" data-jump-fid="${n.id}" transform="translate(${p.x},${p.y})">
          <rect width="${nodeW}" height="${nodeH}" rx="6" fill="${surface}" stroke="${stColor}" stroke-width="1.5" />
          <text x="10" y="19" font-size="12" font-weight="600" fill="${textP}" font-family="JetBrains Mono, Consolas, monospace">${escHtml(n.code.slice(0, 18))}</text>
          <text x="10" y="36" font-size="11" fill="${textS}">${escHtml(n.name.slice(0, 14))} · #${n.compute_order}</text>
        </g>
      `;
    })
    .join("");

  wrap.innerHTML = `
    <svg width="${maxX}" height="${maxY}" viewBox="0 0 ${maxX} ${maxY}">
      <defs>
        <marker id="depArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="${accent}" />
        </marker>
      </defs>
      ${edgeSvg}
      ${nodeSvg}
    </svg>
  `;
}

/* ---------------- 事件绑定 ---------------- */

function bindEvents() {
  // 顶栏视图切换、主题与语言
  $$(".mode-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  window.addEventListener("popstate", () => {
    switchView(resolveViewFromPath(window.location.pathname), false);
  });

  // 顶栏全屏切换 + 合并「主题与语言」浮层 + 公式定义/实时监视合并筛选浮层
  $("#btnFullscreen").addEventListener("click", () => toggleFullscreen());
  document.addEventListener("fullscreenchange", () => {
    updateFullscreenButtonUi();
    redrawActiveCanvas();
  });
  document.addEventListener("webkitfullscreenchange", () => {
    updateFullscreenButtonUi();
    redrawActiveCanvas();
  });

  $("#btnManual").addEventListener("click", (e) => {
    toggleMergedPopover("#manualPopover", e.currentTarget);
  });

  $("#manualPopover").addEventListener("click", (e) => {
    if (e.target.closest("a.manual-pop-item")) {
      closeMergedPopovers();
    }
  });

  $("#btnPrefs").addEventListener("click", (e) => {
    toggleMergedPopover("#prefsPopover", e.currentTarget);
  });

  $("#prefsPopover").addEventListener("click", (e) => {
    const langBtn = e.target.closest("[data-set-lang]");
    if (langBtn) {
      applyLanguage(langBtn.dataset.setLang);
      return;
    }
    const grpBtn = e.target.closest("[data-prefs-group]");
    if (grpBtn) {
      const g = grpBtn.dataset.prefsGroup;
      if (prefsUiState.expandedGroups.has(g)) prefsUiState.expandedGroups.delete(g);
      else prefsUiState.expandedGroups.add(g);
      renderPrefsPopover();
      positionMergedPopover($("#prefsPopover"), $("#btnPrefs"));
      return;
    }
    const themeBtn = e.target.closest("[data-set-theme]");
    if (themeBtn) {
      applyTheme(themeBtn.dataset.setTheme);
    }
  });

  $("#btnDefFilter").addEventListener("click", (e) => {
    toggleMergedPopover("#defFilterPopover", e.currentTarget);
  });
  $("#btnResetDefFilter").addEventListener("click", () => {
    $("#defAppFilter").value = "";
    $("#defEnableFilter").value = "all";
    state.checkedFormulaIds.clear();
    updateFilterBadges();
    renderFormulaList();
  });

  $("#btnMonFilter").addEventListener("click", (e) => {
    toggleMergedPopover("#monFilterPopover", e.currentTarget);
  });
  $("#btnResetMonFilter").addEventListener("click", () => {
    $("#monTypeFilter").value = "";
    $("#monAppFilter").value = "";
    $("#monStatusFilter").value = "all";
    updateFilterBadges();
    refreshMonitor();
  });

  document.addEventListener("pointerdown", (e) => {
    if (!prefsUiState.activePopId) return;
    const pop = $(prefsUiState.activePopId);
    if (pop && pop.contains(e.target)) return;
    if (prefsUiState.activeAnchor && prefsUiState.activeAnchor.contains(e.target)) return;
    closeMergedPopovers();
  });

  // 顶栏调度启停 & 全量计算
  $("#btnToggleSchedTop").addEventListener("click", async () => {
    const running = Boolean((state.monitorData.scheduler || state.meta.scheduler || {}).running);
    try {
      const st = await apiFetch(running ? "/api/scheduler/stop" : "/api/scheduler/start", {
        method: "POST",
      });
      state.meta.scheduler = st;
      state.monitorData.scheduler = st;
      updateSchedulerUi(st);
      toast(I18N.t(st.running ? "toast.schedStarted" : "toast.schedStopped"), "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btnOpenDeps").addEventListener("click", () => openDepsModal());

  const runCalcAll = async () => {
    try {
      const res = await apiFetch("/api/calc/all", {
        method: "POST",
        body: JSON.stringify({ only_enabled: true, write_back: true }),
      });
      toast(
        I18N.t("toast.calcAllDone", {
          ok: res.succeeded,
          err: res.failed,
          ms: res.duration_ms,
        }),
        res.failed > 0 ? "warn" : "ok"
      );
      if (state.view === "monitor") await refreshMonitor();
      else if (state.view === "dashboard") await refreshDashboard();
      else await refreshDefinitionsData(true);
    } catch (err) {
      toast(err.message, "error");
    }
  };

  $("#btnCalcAllTop").addEventListener("click", runCalcAll);

  // 大屏幕主画面按钮与节点点击下钻交互
  $("#btnDashCalcAll").addEventListener("click", runCalcAll);
  $("#btnDashMonitor").addEventListener("click", () => switchView("monitor"));
  $("#btnDashDefine").addEventListener("click", () => switchView("definitions"));
  $("#btnDashMoreLogs").addEventListener("click", () => switchView("monitor"));
  $("#dashEnvAlertBtn").addEventListener("click", () => openDepsModal());

  $("#dashSourceNodes").addEventListener("click", async (e) => {
    const node = e.target.closest("[data-dash-source]");
    if (!node) return;
    switchView("definitions");
    await refreshDefinitionsData(false);
    // 尝试自动定位第一个引用该 SQLite 库的公式
    const dbName = node.dataset.dashSource || "";
    const matched = (state.formulas || []).find((f) =>
      (f.operands || []).some((op) => (op.db_path || "").endsWith(dbName))
    );
    if (matched) selectFormula(matched.id, true);
  });

  $("#dashTargetNodes").addEventListener("click", async (e) => {
    const node = e.target.closest("[data-dash-app]");
    if (!node) return;
    const app = node.dataset.dashApp || "";
    $("#monAppFilter").value = app;
    updateFilterBadges();
    switchView("monitor");
  });

  $("#dashCategoryItems").addEventListener("click", (e) => {
    const card = e.target.closest("[data-dash-cat]");
    if (!card) return;
    const tid = Number(card.dataset.dashCat);
    state.selectedTypeId = tid;
    state.expandedTypes.add(tid);
    state.checkedFormulaIds.clear();
    switchView("definitions");
    renderTypeTree();
    renderFormulaList();
  });

  $("#dashLiveFeed").addEventListener("click", async (e) => {
    const row = e.target.closest("[data-dash-log-fid]");
    if (!row) return;
    state.monSelectedId = Number(row.dataset.dashLogFid);
    switchView("monitor");
  });

  // 左侧树交互（平滑手风琴展开/收起）
  $("#treeSearchInput").addEventListener("input", () => renderTypeTree());
  $("#btnToggleAllTypes").addEventListener("click", () => {
    const allIds = (state.types || []).map((t) => t.type_id);
    const shouldExpand = !(state.expandedTypes.size >= allIds.length && allIds.length > 0);
    let updatedInPlace = true;
    allIds.forEach((id) => {
      if (!setAccordionGroupOpen(id, shouldExpand)) updatedInPlace = false;
    });
    if (!updatedInPlace) renderTypeTree();
  });
  $("#btnRefreshAll").addEventListener("click", () => refreshDefinitionsData(true));
  $("#btnNewType").addEventListener("click", () => {
    state.typeModal = { mode: "create", typeId: null };
    $("#typeModalTitle").textContent = I18N.t("tree.newType");
    $("#typeNameInput").value = "";
    $("#typeOrderInput").value = String((state.types.length + 1) * 10);
    $("#typeRemarkInput").value = "";
    $("#typeModal").classList.remove("hidden");
    $("#typeNameInput").focus();
  });

  $("#typeTreeContainer").addEventListener("click", (e) => {
    const editBtn = e.target.closest("[data-edit-type]");
    if (editBtn) {
      e.stopPropagation();
      const tid = Number(editBtn.dataset.editType);
      const t = state.types.find((x) => x.type_id === tid);
      if (!t) return;
      state.typeModal = { mode: "edit", typeId: tid };
      $("#typeModalTitle").textContent = I18N.t("tree.editType");
      $("#typeNameInput").value = t.name;
      $("#typeOrderInput").value = String(t.sort_order);
      $("#typeRemarkInput").value = t.remark || "";
      $("#typeModal").classList.remove("hidden");
      $("#typeNameInput").focus();
      return;
    }
    const delBtn = e.target.closest("[data-del-type]");
    if (delBtn) {
      e.stopPropagation();
      const tid = Number(delBtn.dataset.delType);
      const t = state.types.find((x) => x.type_id === tid);
      openConfirm(I18N.t("confirm.deleteType", { name: t ? t.name : tid }), async () => {
        try {
          await apiFetch(`/api/types/${tid}`, { method: "DELETE" });
          if (state.selectedTypeId === tid) state.selectedTypeId = null;
          toast(I18N.t("toast.deleted"), "ok");
          await refreshDefinitionsData(true);
        } catch (err) {
          toast(err.message, "error");
        }
      });
      return;
    }
    const clearBtn = e.target.closest("[data-clear-type]");
    if (clearBtn) {
      e.stopPropagation();
      const tid = Number(clearBtn.dataset.clearType);
      const t = state.types.find((x) => x.type_id === tid);
      openConfirm(I18N.t("confirm.clearType", { name: t ? t.name : tid }), async () => {
        try {
          await apiFetch(`/api/types/${tid}/clear`, { method: "POST" });
          toast(I18N.t("toast.deleted"), "ok");
          await refreshDefinitionsData(false);
        } catch (err) {
          toast(err.message, "error");
        }
      });
      return;
    }
    if (e.target.closest("[data-drag-type]")) {
      e.stopPropagation();
      return;
    }
    const toggleBtn = e.target.closest("[data-toggle-type]");
    if (toggleBtn) {
      e.stopPropagation();
      const tid = Number(toggleBtn.dataset.toggleType);
      const nextOpen = !state.expandedTypes.has(tid);
      if (!setAccordionGroupOpen(tid, nextOpen)) renderTypeTree();
      return;
    }
    const childEl = e.target.closest("[data-tree-fid]");
    if (childEl) {
      if (state.view !== "definitions") switchView("definitions");
      selectFormula(Number(childEl.dataset.treeFid), true);
      closeHoverSidebar(true);
      hideSidebarFlyout(true);
      return;
    }
    const allEl = e.target.closest("[data-type-all]");
    if (allEl) {
      state.selectedTypeId = null;
      state.checkedFormulaIds.clear();
      if (state.view !== "definitions") switchView("definitions");
      renderTypeTree();
      renderFormulaList();
      closeHoverSidebar(true);
      hideSidebarFlyout(true);
      return;
    }
    const typeEl = e.target.closest("[data-type-id]");
    if (typeEl) {
      const tid = Number(typeEl.dataset.typeId);
      if (isSidebarRailActive()) {
        openSidebarCategoryFlyout(typeEl, tid);
        return;
      }
      const prevSelected = state.selectedTypeId === tid;
      state.selectedTypeId = tid;
      if (!prevSelected) state.checkedFormulaIds.clear();
      if (prevSelected) {
        const nextOpen = !state.expandedTypes.has(tid);
        if (!setAccordionGroupOpen(tid, nextOpen)) renderTypeTree();
      } else {
        setAccordionGroupOpen(tid, true);
        $$("#typeTreeContainer .tree-node").forEach((n) => {
          n.classList.toggle("is-selected", Number(n.dataset.typeId) === tid);
        });
      }
      if (state.view !== "definitions") switchView("definitions");
      renderFormulaList();
      closeHoverSidebar(true);
    }
  });

  // 分类弹窗
  const closeTypeModal = () => $("#typeModal").classList.add("hidden");
  $("#btnCloseTypeModal").addEventListener("click", closeTypeModal);
  $("#btnCancelTypeModal").addEventListener("click", closeTypeModal);
  $("#btnSaveTypeModal").addEventListener("click", async () => {
    const payload = {
      name: $("#typeNameInput").value.trim(),
      sort_order: Number($("#typeOrderInput").value || 10),
      remark: $("#typeRemarkInput").value.trim(),
    };
    try {
      if (state.typeModal.mode === "create") {
        await apiFetch("/api/types", { method: "POST", body: JSON.stringify(payload) });
      } else {
        await apiFetch(`/api/types/${state.typeModal.typeId}`, {
          method: "PUT",
          body: JSON.stringify(payload),
        });
      }
      closeTypeModal();
      await refreshDefinitionsData(true);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // 公式定义表格筛选与工具栏
  $("#defAppFilter").addEventListener("change", () => {
    pruneCheckedFormulasToVisible();
    updateFilterBadges();
    renderFormulaList();
  });
  $("#defEnableFilter").addEventListener("change", () => {
    pruneCheckedFormulasToVisible();
    updateFilterBadges();
    renderFormulaList();
  });
  $("#defSearchInput").addEventListener("input", () => {
    pruneCheckedFormulasToVisible();
    renderFormulaList();
  });
  $("#btnAddFormula").addEventListener("click", () => createNewFormula());

  $("#btnCopyFormula").addEventListener("click", async () => {
    if (!state.selectedFormulaId) return toast(I18N.t("toast.noSelection"), "warn");
    try {
      const copied = await apiFetch(`/api/formulas/${state.selectedFormulaId}/copy`, {
        method: "POST",
      });
      toast(I18N.t("toast.copied", { code: copied.code }), "ok");
      await refreshDefinitionsData(false);
      selectFormula(copied.id, true);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  const doBatchEnable = async (enabled) => {
    pruneCheckedFormulasToVisible();
    const ids = [...state.checkedFormulaIds];
    if (!ids.length && state.selectedFormulaId) ids.push(state.selectedFormulaId);
    if (!ids.length) return toast(I18N.t("toast.noSelection"), "warn");
    try {
      await apiFetch("/api/formulas/batch-enable", {
        method: "POST",
        body: JSON.stringify({ ids, enabled }),
      });
      state.checkedFormulaIds.clear();
      syncFormulaCheckAllState();
      await refreshDefinitionsData(true);
    } catch (err) {
      toast(err.message, "error");
    }
  };
  $("#btnBatchEnable").addEventListener("click", () => doBatchEnable(true));
  $("#btnBatchDisable").addEventListener("click", () => doBatchEnable(false));

  $("#btnDeleteFormula").addEventListener("click", () => {
    pruneCheckedFormulasToVisible();
    const ids = [...state.checkedFormulaIds];
    if (!ids.length && state.selectedFormulaId) ids.push(state.selectedFormulaId);
    if (!ids.length) return toast(I18N.t("toast.noSelection"), "warn");
    const msg =
      ids.length === 1
        ? I18N.t("confirm.deleteFormula", {
            name: (state.formulas.find((f) => f.id === ids[0]) || {}).name || `#${ids[0]}`,
          })
        : I18N.t("confirm.deleteFormulas", { n: ids.length });
    openConfirm(msg, async () => {
      try {
        for (const id of ids) {
          await apiFetch(`/api/formulas/${id}`, { method: "DELETE" });
          state.checkedFormulaIds.delete(id);
        }
        syncFormulaCheckAllState();
        toast(I18N.t("toast.deleted"), "ok");
        await refreshDefinitionsData(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  // 导出与导入
  $("#btnExportJson").addEventListener("click", async () => {
    try {
      const bundle = await apiFetch("/api/export");
      const text = JSON.stringify(bundle, null, 2);
      const filename = `formula_export_${new Date().toISOString().slice(0, 10)}.json`;
      if (typeof window.scadaExportFile === "function") {
        const res = await window.scadaExportFile({
          title: "导出公式配置 JSON",
          filename,
          content: text,
          mime: "application/json;charset=utf-8",
        });
        if (res?.mode === "server") toast(`已保存到 ${res.relativePath}`, "ok");
        return;
      }
      const blob = new Blob([text], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = filename;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btnImportJson").addEventListener("click", () => $("#importFileInput").click());
  $("#importFileInput").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try {
      const bundle = JSON.parse(await file.text());
      const res = await apiFetch("/api/import", {
        method: "POST",
        body: JSON.stringify({ bundle, overwrite: false }),
      });
      toast(I18N.t("toast.imported", res), "ok");
      await refreshDefinitionsData(true);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // 主表行选中、多选框及单元格无缝内嵌编辑
  $("#chkSelectAllDef").addEventListener("change", (e) => {
    const visible = getFilteredDefinitions();
    if (e.target.checked) visible.forEach((f) => state.checkedFormulaIds.add(f.id));
    else visible.forEach((f) => state.checkedFormulaIds.delete(f.id));
    renderFormulaList();
  });

  $("#formulaListBody").addEventListener("click", (e) => {
    const chk = e.target.closest("[data-chk-fid]");
    if (chk) {
      const fid = Number(chk.dataset.chkFid);
      if (chk.checked) state.checkedFormulaIds.add(fid);
      else state.checkedFormulaIds.delete(fid);
      syncFormulaCheckAllState();
      return;
    }
    const tr = e.target.closest("tr[data-fid]");
    if (tr) {
      selectFormula(Number(tr.dataset.fid));
    }
  });

  $("#formulaListBody").addEventListener("change", async (e) => {
    const inp = e.target.closest("[data-inline]");
    if (!inp) return;
    const fid = Number(inp.dataset.fid);
    const field = inp.dataset.inline;
    let val = inp.type === "checkbox" ? inp.checked : inp.value;
    if (["formula_type", "update_type", "update_time", "compute_order"].includes(field)) {
      val = Number(val);
    }
    try {
      const updated = await apiFetch(`/api/formulas/${fid}`, {
        method: "PUT",
        body: JSON.stringify({ [field]: val }),
      });
      if (state.draft && state.draft.id === fid) {
        state.draft[field] = updated[field];
        $("#editorTitle").textContent = `${state.draft.name} (${state.draft.code})`;
      }
      await refreshDefinitionsData(true);
    } catch (err) {
      toast(err.message, "error");
      await refreshDefinitionsData(true);
    }
  });

  // 定义主表列头排序
  $$("#formulaListTable th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const k = th.dataset.sortDef;
      if (state.defSort.key === k) {
        state.defSort.dir = state.defSort.dir === "asc" ? "desc" : "asc";
      } else {
        state.defSort = { key: k, dir: "asc" };
      }
      renderFormulaList();
    });
  });

  // 监视主表列头排序
  $$("#monitorTable th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const k = th.dataset.sortMon;
      if (state.monSort.key === k) {
        state.monSort.dir = state.monSort.dir === "asc" ? "desc" : "asc";
      } else {
        state.monSort = { key: k, dir: "asc" };
      }
      renderMonitorTable();
    });
  });

  // 下区表达式编辑器交互（行号槽 + 实时语法高亮 + Tab/Shift+Tab 缩进 + 光标位置 + 出错行跳转）
  const exprInput = $("#formulaExprInput");
  exprInput.addEventListener("input", (e) => {
    if (!state.draft) return;
    state.draft.formula_string = e.target.value;
    state.editorErrorLine = null;
    markDirty(true);
    syncCodeEditorView();
  });

  exprInput.addEventListener("scroll", () => {
    const hi = $("#codeHighlight");
    const gutter = $("#codeGutter");
    if (hi) {
      hi.scrollTop = exprInput.scrollTop;
      hi.scrollLeft = exprInput.scrollLeft;
    }
    if (gutter) gutter.scrollTop = exprInput.scrollTop;
  });

  exprInput.addEventListener("keyup", updateCodeCursorPos);
  exprInput.addEventListener("click", updateCodeCursorPos);

  exprInput.addEventListener("keydown", (e) => {
    if (e.key === "Tab") {
      e.preventDefault();
      if (e.shiftKey) {
        const start = exprInput.selectionStart ?? 0;
        const val = exprInput.value;
        const lineStart = val.lastIndexOf("\n", start - 1) + 1;
        const lineText = val.slice(lineStart);
        const rm = lineText.startsWith("  ") ? 2 : lineText.startsWith("\t") || lineText.startsWith(" ") ? 1 : 0;
        if (rm > 0) {
          exprInput.value = val.slice(0, lineStart) + val.slice(lineStart + rm);
          const nextPos = Math.max(lineStart, start - rm);
          exprInput.setSelectionRange(nextPos, nextPos);
          if (state.draft) state.draft.formula_string = exprInput.value;
          markDirty(true);
          syncCodeEditorView();
        }
      } else {
        insertIntoExpr("  ");
      }
    }
  });

  $("#checkOutputBox").addEventListener("click", () => {
    if (state.editorErrorLine) jumpToCodeLine(state.editorErrorLine);
  });

  $("#btnExtractVars").addEventListener("click", () => extractVarsFromCode());
  $("#btnCloneOperand").addEventListener("click", () => clonePreviousOperandRow());
  $("#btnWhatIfPreview").addEventListener("click", () => openWhatIfModal());

  $("#chkSyncQualTime").addEventListener("change", (e) => {
    if (!state.draft) return;
    state.draft.sync_qual_time = e.target.checked;
    markDirty(true);
  });

  $("#editorPanel").addEventListener("click", (e) => {
    const chip = e.target.closest("[data-insert]");
    if (chip) insertIntoExpr(chip.dataset.insert);
  });

  $("#btnAddOperand").addEventListener("click", () => {
    if (!state.draft) return;
    const nextSlot = state.draft.operands.length + 1;
    if (nextSlot > 100) return;
    const existingNames = new Set(state.draft.operands.map((o) => (o.var_name || "").trim()));
    let idx = 1;
    let candidate = `x${idx}`;
    while (existingNames.has(candidate)) {
      idx += 1;
      candidate = `x${idx}`;
    }
    state.draft.operands.push({
      slot_index: nextSlot,
      var_name: candidate,
      role: "read",
      db_path: "",
      table_name: "",
      pk: {},
      column_name: "",
      display_name: "",
      default_value: null,
    });
    state.draft.val_num = state.draft.operands.length;
    markDirty(true);
    renderEditor();
  });

  $("#operandsBody").addEventListener("click", (e) => {
    const popBtn = e.target.closest("[data-pop-kind]");
    if (popBtn && !popBtn.disabled) {
      openCellPopover(popBtn.dataset.popKind, popBtn, Number(popBtn.dataset.slot));
      return;
    }
    const inspectBtn = e.target.closest("[data-inspect-def-slot]");
    if (inspectBtn && state.draft) {
      const slot = Number(inspectBtn.dataset.inspectDefSlot);
      const rtSnaps = Object.fromEntries(
        ((state.draft.runtime && state.draft.runtime.operand_snapshot) || []).map((s) => [s.slot_index, s])
      );
      const snap = state.previewMap[slot] || rtSnaps[slot];
      if (snap) openVectorModal(snap);
      return;
    }
    const syncRenameBtn = e.target.closest("[data-sync-rename]");
    if (syncRenameBtn) {
      syncRenameVarInCode(Number(syncRenameBtn.dataset.syncRename));
      return;
    }
    const pickBtn = e.target.closest("[data-pick-slot]");
    if (pickBtn) {
      openPickerModal(Number(pickBtn.dataset.pickSlot));
      return;
    }
    const delBtn = e.target.closest("[data-del-slot]");
    if (delBtn && state.draft && state.draft.operands.length > 1) {
      const slot = Number(delBtn.dataset.delSlot);
      state.draft.operands = state.draft.operands
        .filter((o) => o.slot_index !== slot)
        .map((o, idx) => ({ ...o, slot_index: idx + 1 }));
      state.draft.val_num = state.draft.operands.length;
      markDirty(true);
      renderEditor();
    }
  });

  // 变量名与缺省值实时输入（保持光标焦点并实时校验 Python 命名规范与唯一性）
  $("#operandsBody").addEventListener("input", (e) => {
    const inp = e.target.closest("input[data-op-field]");
    if (!inp || !state.draft) return;
    const slot = Number(inp.dataset.slot);
    const field = inp.dataset.opField;
    const op = state.draft.operands.find((o) => o.slot_index === slot);
    if (!op) return;
    if (field === "var_name") {
      op.var_name = inp.value.trim();
      validateAllVarCellsInDom();
      renderVarChips();
      syncCodeEditorView();
    } else if (field === "default_value") {
      op.default_value = inp.value === "" ? null : Number(inp.value);
    }
    markDirty(true);
  });

  // 变量名失焦时刷新同步改名微按钮状态
  $("#operandsBody").addEventListener(
    "blur",
    (e) => {
      const inp = e.target.closest('input[data-op-field="var_name"]');
      if (inp && state.draft) renderOperandsTable();
    },
    true
  );

  // 角色下拉变更事件（库/表/行/字段由限高分级折叠浮层处理）
  $("#operandsBody").addEventListener("change", (e) => {
    const sel = e.target.closest("select[data-op-field]");
    if (!sel || !state.draft) return;
    const slot = Number(sel.dataset.slot);
    const field = sel.dataset.opField;
    const op = state.draft.operands.find((o) => o.slot_index === slot);
    if (!op) return;

    if (field === "role") {
      op.role = sel.value;
      markDirty(true);
      renderVarChips();
      renderOperandsTable();
    }
  });

  // 通用限高分级折叠浮层选择器（#cellPopover）事件
  $("#popSearchInput").addEventListener("input", () => renderCellPopover());

  $("#btnPopExpandAll").addEventListener("click", () => {
    if (popoverState.kind === "db" && popoverState.dbTree) {
      popoverState.expandedDirs = collectAllDirPaths(popoverState.dbTree);
    } else if (popoverState.kind === "column" || popoverState.kind === "pickerCol") {
      popoverState.expandedGroups = new Set(["numeric", "other"]);
    }
    renderCellPopover();
  });

  $("#btnPopCollapseAll").addEventListener("click", () => {
    if (popoverState.kind === "db") {
      popoverState.expandedDirs.clear();
    } else if (popoverState.kind === "column" || popoverState.kind === "pickerCol") {
      popoverState.expandedGroups.clear();
    }
    renderCellPopover();
  });

  $("#cellPopover").addEventListener("click", async (e) => {
    const dirEl = e.target.closest("[data-pop-dir]");
    if (dirEl) {
      const p = dirEl.dataset.popDir;
      if (popoverState.expandedDirs.has(p)) popoverState.expandedDirs.delete(p);
      else popoverState.expandedDirs.add(p);
      renderCellPopover();
      return;
    }
    const grpEl = e.target.closest("[data-pop-group]");
    if (grpEl) {
      const g = grpEl.dataset.popGroup;
      if (popoverState.expandedGroups.has(g)) popoverState.expandedGroups.delete(g);
      else popoverState.expandedGroups.add(g);
      renderCellPopover();
      return;
    }
    const openPickBtn = e.target.closest("[data-pop-open-picker]");
    if (openPickBtn) {
      const targetSlot = popoverState.slot;
      closeCellPopover();
      if (targetSlot) openPickerModal(targetSlot);
      return;
    }
    const valEl = e.target.closest("[data-pop-val]");
    if (valEl) {
      const val = valEl.dataset.popVal;
      const kind = popoverState.kind;
      const slot = popoverState.slot;
      closeCellPopover();
      if (kind === "db") {
        await applyOperandDbChange(slot, val);
      } else if (kind === "table") {
        await applyOperandTableChange(slot, val);
      } else if (kind === "row") {
        applyOperandRowChange(slot, val);
      } else if (kind === "column") {
        applyOperandColChange(slot, val);
      } else if (kind === "pickerCol") {
        state.picker.selectedCol = val;
        renderPickerColSelect();
        renderPickerGrid();
        updatePickerPreview();
      }
    }
  });

  document.addEventListener("pointerdown", (e) => {
    if (!popoverState.open) return;
    const pop = $("#cellPopover");
    if (pop && pop.contains(e.target)) return;
    if (popoverState.anchorEl && popoverState.anchorEl.contains(e.target)) return;
    closeCellPopover();
  });

  $("#btnCheckFormula").addEventListener("click", () => checkDraft());
  $("#btnPreviewFormula").addEventListener("click", () => previewDraft());
  $("#btnCalcSelected").addEventListener("click", () => calcSelectedAndWrite());
  $("#btnSaveFormula").addEventListener("click", () => saveDraft());

  // 多级目录 SQLite 拾取器弹窗事件
  $("#btnClosePicker").addEventListener("click", closePickerModal);
  $("#btnCancelPicker").addEventListener("click", closePickerModal);
  $("#btnConfirmPicker").addEventListener("click", confirmPickerSelection);
  $("#chkPickerHidden").addEventListener("change", () => loadPickerTree());
  $("#pickerDbSearch").addEventListener("input", () => renderPickerDbTree());
  $("#btnPickerExpandAll").addEventListener("click", () => {
    if (state.picker.tree) {
      state.picker.expandedDirs = collectAllDirPaths(state.picker.tree);
      renderPickerDbTree();
    }
  });
  $("#btnPickerCollapseAll").addEventListener("click", () => {
    state.picker.expandedDirs.clear();
    renderPickerDbTree();
  });
  $("#pickerTableSearch").addEventListener("input", () => renderPickerTables());

  let rowSearchTimer = null;
  $("#pickerRowSearch").addEventListener("input", () => {
    clearTimeout(rowSearchTimer);
    rowSearchTimer = setTimeout(() => {
      if (state.picker.selectedTable) selectPickerTable(state.picker.selectedTable, 1);
    }, 220);
  });

  $("#btnPickerPrev").addEventListener("click", () => {
    if (state.picker.page > 1) selectPickerTable(state.picker.selectedTable, state.picker.page - 1);
  });
  $("#btnPickerNext").addEventListener("click", () => {
    if (state.picker.rowsData && state.picker.page < state.picker.rowsData.total_pages) {
      selectPickerTable(state.picker.selectedTable, state.picker.page + 1);
    }
  });

  $("#pickerDbTree").addEventListener("click", (e) => {
    const dirEl = e.target.closest("[data-fs-dir]");
    if (dirEl) {
      const p = dirEl.dataset.fsDir;
      if (state.picker.expandedDirs.has(p)) state.picker.expandedDirs.delete(p);
      else state.picker.expandedDirs.add(p);
      renderPickerDbTree();
      return;
    }
    const dbEl = e.target.closest("[data-fs-db]");
    if (dbEl) {
      selectPickerDb(dbEl.dataset.fsDb);
    }
  });

  $("#pickerTableList").addEventListener("click", (e) => {
    const tEl = e.target.closest("[data-pick-table]");
    if (tEl) selectPickerTable(tEl.dataset.pickTable, 1);
  });

  $("#pickerColBtn").addEventListener("click", (e) => {
    openCellPopover("pickerCol", e.currentTarget);
  });

  $("#btnPickerAllRows").addEventListener("click", () => {
    state.picker.mode = "all";
    state.picker.selectedPks = [];
    renderPickerGrid();
    updatePickerPreview();
  });

  $("#btnPickerEmptyRows").addEventListener("click", () => {
    state.picker.mode = "empty";
    state.picker.selectedPks = [];
    renderPickerGrid();
    updatePickerPreview();
  });

  const togglePickerRow = (rIdx) => {
    const data = state.picker.rowsData;
    if (!data || !data.rows[rIdx]) return;
    const pk = data.rows[rIdx].pk;
    const pkStr = JSON.stringify(pk);
    if (state.picker.mode === "all") {
      // 从全表切回本页其余行
      state.picker.selectedPks = data.rows
        .filter((_, idx) => idx !== rIdx)
        .map((r) => r.pk);
      state.picker.mode = state.picker.selectedPks.length ? "rows" : "empty";
    } else {
      const idx = state.picker.selectedPks.findIndex((p) => JSON.stringify(p) === pkStr);
      if (idx >= 0) state.picker.selectedPks.splice(idx, 1);
      else state.picker.selectedPks.push(pk);
      state.picker.mode = state.picker.selectedPks.length ? "rows" : "empty";
    }
    renderPickerGrid();
    updatePickerPreview();
  };

  $("#pickerDataHead").addEventListener("change", (e) => {
    if (e.target.id !== "chkPickerPageAll") return;
    const data = state.picker.rowsData;
    if (!data) return;
    if (e.target.checked) {
      const existing = new Set(state.picker.selectedPks.map((p) => JSON.stringify(p)));
      for (const r of data.rows) {
        const s = JSON.stringify(r.pk);
        if (!existing.has(s)) {
          state.picker.selectedPks.push(r.pk);
          existing.add(s);
        }
      }
      state.picker.mode = state.picker.selectedPks.length ? "rows" : "empty";
    } else {
      const pageSet = new Set(data.rows.map((r) => JSON.stringify(r.pk)));
      state.picker.selectedPks = state.picker.selectedPks.filter(
        (p) => !pageSet.has(JSON.stringify(p))
      );
      state.picker.mode = state.picker.selectedPks.length ? "rows" : "empty";
    }
    renderPickerGrid();
    updatePickerPreview();
  });

  $("#pickerDataBody").addEventListener("click", (e) => {
    const chk = e.target.closest("[data-pick-row-idx]");
    if (chk) {
      togglePickerRow(Number(chk.dataset.pickRowIdx));
      return;
    }
    const td = e.target.closest("td.pickable-cell");
    if (td) {
      state.picker.selectedCol = td.dataset.colName;
      renderPickerColSelect();
      togglePickerRow(Number(td.dataset.rowIdx));
    }
  });

  $("#pickerDataBody").addEventListener("dblclick", (e) => {
    const td = e.target.closest("td.pickable-cell");
    if (td) {
      const data = state.picker.rowsData;
      const rIdx = Number(td.dataset.rowIdx);
      if (data && data.rows[rIdx]) {
        state.picker.selectedCol = td.dataset.colName;
        state.picker.mode = "rows";
        state.picker.selectedPks = [data.rows[rIdx].pk];
        confirmPickerSelection();
      }
    }
  });

  // 实时监视视图事件
  $("#monTypeFilter").addEventListener("change", () => {
    updateFilterBadges();
    refreshMonitor();
  });
  $("#monAppFilter").addEventListener("change", () => {
    updateFilterBadges();
    refreshMonitor();
  });
  $("#monStatusFilter").addEventListener("change", () => {
    updateFilterBadges();
    refreshMonitor();
  });
  $("#monSearchInput").addEventListener("input", () => refreshMonitor());
  $("#btnMonRefresh").addEventListener("click", () => refreshMonitor());
  $("#pollIntervalSelect").addEventListener("change", (e) => {
    state.pollMode = e.target.value;
    if (state.view === "monitor") startMonitorPolling();
  });

  // 趋势图变量与聚合方式切换
  $("#trendVarSelect").addEventListener("change", (e) => {
    state.trendVar = e.target.value;
    state.chartHoverIdx = -1;
    drawTrendChart();
  });
  $("#trendAggSelect").addEventListener("change", (e) => {
    state.trendAgg = e.target.value;
    state.chartHoverIdx = -1;
    drawTrendChart();
  });

  // 监视快照点击数值弹出向量逐行对照弹窗
  $("#monOperandsBody").addEventListener("click", (e) => {
    const trig = e.target.closest("[data-inspect-mon-slot]");
    if (!trig) return;
    const slot = Number(trig.dataset.inspectMonSlot);
    const cur = (state.monitorData.formulas || []).find((x) => x.id === state.monSelectedId);
    const snaps = (cur && cur.runtime && cur.runtime.operand_snapshot) || [];
    const snap = snaps.find((s) => s.slot_index === slot);
    if (snap) openVectorModal(snap);
  });

  // 向量对照弹窗事件
  const closeVectorModal = () => $("#vectorModal").classList.add("hidden");
  $("#btnCloseVectorModal").addEventListener("click", closeVectorModal);
  $("#btnOkVectorModal").addEventListener("click", closeVectorModal);
  $("#vectorSearchInput").addEventListener("input", renderVectorModalRows);
  $("#chkVectorOnlyChanged").addEventListener("change", renderVectorModalRows);

  // What-If 模拟试算弹窗事件
  const closeWhatIfModal = () => $("#whatIfModal").classList.add("hidden");
  $("#btnCloseWhatIf").addEventListener("click", closeWhatIfModal);
  $("#btnCancelWhatIf").addEventListener("click", closeWhatIfModal);
  $("#btnResetWhatIf").addEventListener("click", () => {
    $$("#whatIfBody input[data-wi-input]").forEach((inp) => (inp.value = ""));
    $$("#whatIfBody [data-wi-out]").forEach((td) => (td.textContent = "—"));
    $("#whatIfOutput").className = "check-output";
    $("#whatIfOutput").textContent = "—";
  });
  $("#btnRunWhatIf").addEventListener("click", () => runWhatIfPreview());

  // 依赖拓扑弹窗事件
  const closeDepsModal = () => $("#depsModal").classList.add("hidden");
  $("#btnCloseDeps").addEventListener("click", closeDepsModal);
  $("#btnRefreshDeps").addEventListener("click", () => loadAndRenderDeps());
  $("#chkDepsEnabledOnly").addEventListener("change", () => loadAndRenderDeps());
  $("#depsModal").addEventListener("click", async (e) => {
    const jump = e.target.closest("[data-jump-fid]");
    if (!jump) return;
    const fid = Number(jump.dataset.jumpFid);
    closeDepsModal();
    switchView("definitions");
    await refreshDefinitionsData(false);
    selectFormula(fid, true);
  });

  // 页签切回前台自动刷新监视或大屏
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    if (state.view === "monitor") {
      refreshMonitor().catch(() => {});
    } else if (state.view === "dashboard") {
      refreshDashboard().catch(() => {});
    }
  });

  $("#btnClearHistory").addEventListener("click", () => {
    openConfirm(I18N.t("confirm.clearHistory"), async () => {
      try {
        const res = await apiFetch("/api/history", { method: "DELETE" });
        toast(I18N.t("toast.clearedHistory", { n: res.cleared }), "ok");
        await refreshMonitor();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  $("#monitorBody").addEventListener("click", async (e) => {
    const calcBtn = e.target.closest("[data-mon-calc]");
    if (calcBtn) {
      e.stopPropagation();
      const fid = Number(calcBtn.dataset.monCalc);
      try {
        const res = await apiFetch(`/api/formulas/${fid}/calc`, {
          method: "POST",
          body: JSON.stringify({ write_back: true }),
        });
        toast(
          res.ok ? I18N.t("toast.calcOk", { code: res.code, val: fmtNum(res.output_value, 4) }) : res.error,
          res.ok ? "ok" : "error"
        );
        state.monSelectedId = fid;
        await refreshMonitor();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }
    const editBtn = e.target.closest("[data-mon-edit]");
    if (editBtn) {
      e.stopPropagation();
      const fid = Number(editBtn.dataset.monEdit);
      switchView("definitions");
      await refreshDefinitionsData(false);
      selectFormula(fid, true);
      return;
    }
    const tr = e.target.closest("tr[data-mon-fid]");
    if (tr) {
      state.monSelectedId = Number(tr.dataset.monFid);
      renderMonitorTable();
      await refreshMonitorDetail();
    }
  });

  $("#btnMonPreview").addEventListener("click", async () => {
    if (!state.monSelectedId) return;
    try {
      const res = await apiFetch("/api/formulas/preview", {
        method: "POST",
        body: JSON.stringify({ formula_id: state.monSelectedId }),
      });
      toast(
        res.ok ? `${res.code}: ${fmtNum(res.output_value, 4)} (preview)` : res.error,
        res.ok ? "ok" : "error"
      );
      const cur = (state.monitorData.formulas || []).find((x) => x.id === state.monSelectedId);
      if (cur) {
        cur.runtime = { ...(cur.runtime || {}), operand_snapshot: res.operands || [] };
        renderMonitorOperands(cur);
      }
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btnMonCalc").addEventListener("click", async () => {
    if (!state.monSelectedId) return;
    try {
      const res = await apiFetch(`/api/formulas/${state.monSelectedId}/calc`, {
        method: "POST",
        body: JSON.stringify({ write_back: true }),
      });
      toast(
        res.ok ? I18N.t("toast.calcOk", { code: res.code, val: fmtNum(res.output_value, 4) }) : res.error,
        res.ok ? "ok" : "error"
      );
      await refreshMonitor();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btnMonLocateDef").addEventListener("click", async () => {
    if (!state.monSelectedId) return;
    const fid = state.monSelectedId;
    switchView("definitions");
    await refreshDefinitionsData(false);
    selectFormula(fid, true);
  });

  $$(".subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.monSubtab = btn.dataset.subtab;
      $$(".subtab").forEach((b) => b.classList.toggle("is-active", b === btn));
      $("#monOperandsWrap").classList.toggle("hidden", state.monSubtab !== "operands");
      $("#monLogsWrap").classList.toggle("hidden", state.monSubtab !== "logs");
      const cur = (state.monitorData.formulas || []).find((x) => x.id === state.monSelectedId);
      if (cur) renderMonitorOperands(cur);
    });
  });

  // 趋势图鼠标十字准星与窗口缩放重绘
  const canvas = $("#trendCanvas");
  canvas.addEventListener("mousemove", (e) => {
    const pts = extractTrendSeries();
    if (!pts.length) return;
    const rect = canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const plotW = Math.max(20, rect.width - 72);
    const frac = Math.min(1, Math.max(0, (x - 56) / plotW));
    state.chartHoverIdx =
      pts.length === 1 ? 0 : Math.round(frac * (pts.length - 1));
    drawTrendChart();
  });
  canvas.addEventListener("mouseleave", () => {
    state.chartHoverIdx = -1;
    drawTrendChart();
  });
  window.addEventListener("resize", () => {
    if (popoverState.open) positionCellPopover();
    if (prefsUiState.activePopId && prefsUiState.activeAnchor) {
      positionMergedPopover($(prefsUiState.activePopId), prefsUiState.activeAnchor);
    }
    if (state.view === "monitor") drawTrendChart();
    if (state.view === "dashboard") requestAnimationFrame(drawHeroFlowLines);
  });

  // 非高危模态弹窗支持点击遮罩空白处快捷关闭（高危确认弹窗保持显式点击按钮）
  [
    ["#pickerModal", closePickerModal],
    ["#typeModal", () => $("#typeModal").classList.add("hidden")],
    ["#vectorModal", () => $("#vectorModal").classList.add("hidden")],
    ["#whatIfModal", () => $("#whatIfModal").classList.add("hidden")],
    ["#depsModal", () => $("#depsModal").classList.add("hidden")],
  ].forEach(([sel, closer]) => {
    const el = $(sel);
    if (!el) return;
    el.addEventListener("pointerdown", (e) => {
      if (e.target === el) {
        closeCellPopover();
        closer();
      }
    });
  });

  // 高危确认弹窗
  $("#btnConfirmCancel").addEventListener("click", closeConfirm);
  $("#btnConfirmOk").addEventListener("click", async () => {
    const cb = state.confirmCb;
    closeConfirm();
    if (cb) await cb();
  });

  // 全局工程快捷键：Ctrl+S 保存 / Ctrl+Enter 试算 / Ctrl+Shift+V 校核 / Esc 关闭浮层或弹窗
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && state.view === "definitions") {
      e.preventDefault();
      saveDraft();
    } else if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && state.view === "definitions") {
      e.preventDefault();
      previewDraft();
    } else if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "v" && state.view === "definitions") {
      e.preventDefault();
      checkDraft();
    } else if (e.key === "Escape") {
      if (popoverState.open) {
        closeCellPopover();
        return;
      }
      if (prefsUiState.activePopId) {
        closeMergedPopovers();
        return;
      }
      if (state.picker.open) closePickerModal();
      closeConfirm();
      closeHoverSidebar(true);
      $("#typeModal").classList.add("hidden");
      $("#vectorModal").classList.add("hidden");
      $("#whatIfModal").classList.add("hidden");
      $("#depsModal").classList.add("hidden");
    }
  });
}

/* ---------------- 左侧栏高质感 6 项交互控制器 ---------------- */

const SIDEBAR_MODE_KEY = "formula_sidebar_mode";
const SIDEBAR_DOCKED_HIDDEN_KEY = "formula_sidebar_docked_hidden";
const SIDEBAR_RAIL_KEY = "formula_sidebar_rail";
const SIDEBAR_WIDTH_KEY = "formula_sidebar_width";
const SIDEBAR_MIN_W = 168;
const SIDEBAR_MAX_W = 360;

let sidebarMode = "overlay"; // "overlay"（悬浮，默认） | "docked"（内嵌）
let sidebarDockedHidden = false;
let sidebarRail = false; // 内嵌模式下的紧凑图标轨（56px）
let sidebarCloseTimer = null;
let pointerInSidebar = false;
let sidebarSuppressHoverUntil = 0;
let sidebarResizing = false;
let flyoutCloseTimer = null;
let flyoutAnchorEl = null;

function isSidebarRailActive() {
  return sidebarMode === "docked" && sidebarRail && !sidebarDockedHidden;
}

function getDefaultSidebarWidth() {
  return I18N.lang === "zh-CN" ? 224 : 236;
}

function applySidebarWidth(widthPx, persist = false) {
  const clamped = Math.max(SIDEBAR_MIN_W, Math.min(SIDEBAR_MAX_W, Math.round(widthPx)));
  document.documentElement.style.setProperty("--sidebar-w", `${clamped}px`);
  if (persist) {
    try {
      localStorage.setItem(SIDEBAR_WIDTH_KEY, String(clamped));
    } catch {
      // 忽略存储限制
    }
  }
  return clamped;
}

function resetSidebarWidth() {
  document.documentElement.style.removeProperty("--sidebar-w");
  try {
    localStorage.removeItem(SIDEBAR_WIDTH_KEY);
  } catch {
    // 忽略存储限制
  }
  syncSideNavIndicator(true);
  window.dispatchEvent(new Event("resize"));
  redrawActiveCanvas();
}

/** ① 滑动指示器：GPU 合成平滑追随当前激活导航项 */
function syncSideNavIndicator(instant = false) {
  const navEl = $("#sideNav");
  const indicatorEl = $("#sideNavIndicator");
  if (!navEl || !indicatorEl) return;
  const activeEl = navEl.querySelector(".mode-tab.is-active");
  if (!activeEl) {
    indicatorEl.style.opacity = "0";
    return;
  }
  const navRect = navEl.getBoundingClientRect();
  const itemRect = activeEl.getBoundingClientRect();
  if (itemRect.height <= 0) return;

  const y = itemRect.top - navRect.top + navEl.scrollTop;
  if (instant) indicatorEl.style.transition = "none";
  indicatorEl.style.transform = `translate3d(0, ${Math.round(y)}px, 0)`;
  indicatorEl.style.height = `${Math.round(itemRect.height)}px`;
  indicatorEl.classList.add("is-ready");
  if (instant) {
    indicatorEl.getBoundingClientRect();
    indicatorEl.style.transition = "";
  }
}

function redrawActiveCanvas() {
  requestAnimationFrame(() =>
    requestAnimationFrame(() => {
      if (state.view === "dashboard") drawHeroFlowLines();
      if (state.view === "monitor") drawTrendChart();
    })
  );
}

function applySidebarModeUi() {
  const shell = $("#workbenchShell");
  const modeBtn = $("#btnSidebarMode");
  const modeLabel = $("#sidebarModeLabel");
  const modeIcon = $("#sidebarModeIcon");
  const railBtn = $("#btnSidebarRail");
  if (!shell) return;

  const isDocked = sidebarMode === "docked";
  const isRail = isDocked && sidebarRail && !sidebarDockedHidden;
  shell.classList.toggle("sidebar-docked", isDocked);
  shell.classList.toggle("sidebar-hidden", isDocked && sidebarDockedHidden);
  shell.classList.toggle("sidebar-rail", isRail);
  if (isDocked) {
    shell.classList.remove("sidebar-open");
  }
  if (!isRail) {
    hideSidebarFlyout(true);
  }
  const modeText = I18N.t(isDocked ? "sidebar.docked" : "sidebar.overlay");
  if (modeBtn) {
    modeBtn.classList.toggle("is-docked", isDocked);
    const modeTitle = `${I18N.t("sidebar.modeSwitch")} · ${modeText}`;
    modeBtn.title = modeTitle;
    modeBtn.setAttribute("aria-label", modeTitle);
  }
  if (modeLabel) {
    modeLabel.textContent = modeText;
  }
  if (modeIcon) {
    modeIcon.innerHTML = isDocked
      ? `<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="9" y1="4" x2="9" y2="20"/>`
      : `<rect x="3" y="4" width="10" height="16" rx="2"/><path d="M16 7h4a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1h-4"/>`;
  }
  if (railBtn) {
    railBtn.setAttribute("aria-pressed", isRail ? "true" : "false");
    railBtn.title = I18N.t(isRail ? "sidebar.railExpand" : "sidebar.railToggle");
  }
  requestAnimationFrame(() => syncSideNavIndicator(true));
}

function setSidebarMode(nextMode) {
  sidebarMode = nextMode === "docked" ? "docked" : "overlay";
  try {
    localStorage.setItem(SIDEBAR_MODE_KEY, sidebarMode);
  } catch {
    // 忽略存储限制
  }
  if (sidebarMode === "docked") {
    sidebarDockedHidden = false;
    try {
      localStorage.setItem(SIDEBAR_DOCKED_HIDDEN_KEY, "0");
    } catch {
      // 忽略存储限制
    }
    if (sidebarCloseTimer) {
      clearTimeout(sidebarCloseTimer);
      sidebarCloseTimer = null;
    }
  } else {
    sidebarRail = false;
    try {
      localStorage.setItem(SIDEBAR_RAIL_KEY, "0");
    } catch {
      // 忽略存储限制
    }
    pointerInSidebar = true;
    openHoverSidebar();
  }
  applySidebarModeUi();
  window.dispatchEvent(new Event("resize"));
  redrawActiveCanvas();
}

/** ② 折叠式侧边栏图标轨切换（56px <-> 展开宽） */
function setSidebarRail(nextRail) {
  sidebarRail = Boolean(nextRail);
  if (sidebarRail) {
    sidebarMode = "docked";
    sidebarDockedHidden = false;
    try {
      localStorage.setItem(SIDEBAR_MODE_KEY, "docked");
      localStorage.setItem(SIDEBAR_DOCKED_HIDDEN_KEY, "0");
    } catch {
      // 忽略存储限制
    }
  }
  try {
    localStorage.setItem(SIDEBAR_RAIL_KEY, sidebarRail ? "1" : "0");
  } catch {
    // 忽略存储限制
  }
  applySidebarModeUi();
  setTimeout(() => {
    syncSideNavIndicator(true);
    window.dispatchEvent(new Event("resize"));
    redrawActiveCanvas();
  }, 210);
}

function setDockedSidebarHidden(hidden) {
  sidebarDockedHidden = Boolean(hidden);
  try {
    localStorage.setItem(SIDEBAR_DOCKED_HIDDEN_KEY, sidebarDockedHidden ? "1" : "0");
  } catch {
    // 忽略存储限制
  }
  applySidebarModeUi();
  window.dispatchEvent(new Event("resize"));
  redrawActiveCanvas();
}

function openHoverSidebar() {
  if (sidebarMode !== "overlay") return;
  if (Date.now() < sidebarSuppressHoverUntil) return;
  if (sidebarCloseTimer) {
    clearTimeout(sidebarCloseTimer);
    sidebarCloseTimer = null;
  }
  const shell = $("#workbenchShell");
  if (shell) {
    shell.classList.add("sidebar-open");
    requestAnimationFrame(() => syncSideNavIndicator(true));
  }
}

function closeHoverSidebar(immediate = false) {
  if (sidebarMode !== "overlay") return;
  if (sidebarResizing) return;
  if (sidebarCloseTimer) {
    clearTimeout(sidebarCloseTimer);
    sidebarCloseTimer = null;
  }
  const doClose = () => {
    const shell = $("#workbenchShell");
    if (!shell || sidebarResizing) return;
    const searchInput = $("#treeSearchInput");
    if (!immediate && searchInput && document.activeElement === searchInput) {
      return;
    }
    shell.classList.remove("sidebar-open");
  };
  if (immediate) {
    doClose();
  } else {
    sidebarCloseTimer = setTimeout(doClose, 200);
  }
}

function hideSidebarNow() {
  pointerInSidebar = false;
  hideSidebarFlyout(true);
  if (sidebarMode === "docked") {
    setDockedSidebarHidden(true);
  } else {
    sidebarSuppressHoverUntil = Date.now() + 360;
    closeHoverSidebar(true);
  }
}

/** ④ 根级防裁切浮出菜单（Flyout Popover）定位与延迟关闭容错 */
function cancelFlyoutClose() {
  if (flyoutCloseTimer) {
    clearTimeout(flyoutCloseTimer);
    flyoutCloseTimer = null;
  }
}

function hideSidebarFlyout(immediate = false) {
  cancelFlyoutClose();
  const flyout = $("#sidebarFlyout");
  if (!flyout) return;
  const doHide = () => {
    flyout.classList.add("hidden");
    flyout.classList.remove("is-tooltip");
    flyout.setAttribute("aria-hidden", "true");
    flyoutAnchorEl = null;
  };
  if (immediate) doHide();
  else flyoutCloseTimer = setTimeout(doHide, 150);
}

function positionSidebarFlyout(triggerEl, flyoutEl) {
  const r = triggerEl.getBoundingClientRect();
  const sidebar = $("#workbenchSidebar");
  const anchorRight = sidebar ? Math.max(r.right, sidebar.getBoundingClientRect().right) : r.right;
  flyoutEl.classList.remove("hidden");
  flyoutEl.setAttribute("aria-hidden", "false");
  const fw = flyoutEl.offsetWidth || 220;
  const fh = flyoutEl.offsetHeight || 40;
  const top = Math.min(window.innerHeight - fh - 8, Math.max(8, r.top));
  const left = Math.min(window.innerWidth - fw - 8, anchorRight + 6);
  flyoutEl.style.top = `${Math.round(top)}px`;
  flyoutEl.style.left = `${Math.round(left)}px`;
}

function openSidebarTooltipFlyout(triggerEl, labelText) {
  const flyout = $("#sidebarFlyout");
  if (!flyout || !triggerEl) return;
  cancelFlyoutClose();
  flyoutAnchorEl = triggerEl;
  flyout.classList.add("is-tooltip");
  flyout.innerHTML = escHtml(labelText);
  positionSidebarFlyout(triggerEl, flyout);
}

function openSidebarCategoryFlyout(triggerEl, typeId) {
  const flyout = $("#sidebarFlyout");
  if (!flyout || !triggerEl) return;
  const t = state.types.find((item) => item.type_id === typeId);
  if (!t) return;
  cancelFlyoutClose();
  flyoutAnchorEl = triggerEl;
  flyout.classList.remove("is-tooltip");

  const children = state.formulas.filter((f) => f.formula_type === typeId);
  const itemsHtml = children.length
    ? children
        .map((f) => {
          const sel = state.selectedFormulaId === f.id;
          return `
            <button type="button" class="flyout-item ${sel ? "is-selected" : ""}" data-flyout-fid="${f.id}">
              <span class="flyout-item-name" title="${escHtml(f.name)}">${escHtml(f.name)}</span>
              <span class="flyout-item-code">${escHtml(f.code)}</span>
            </button>
          `;
        })
        .join("")
    : `<div class="flyout-empty">${escHtml(I18N.t("sidebar.emptyCategory"))}</div>`;

  flyout.innerHTML = `
    <div class="flyout-head">
      <span class="flyout-title">${escHtml(t.name)} (${children.length})</span>
      <button type="button" class="flyout-action" data-flyout-type="${t.type_id}">${escHtml(I18N.t("sidebar.viewCategory"))}</button>
    </div>
    <div class="flyout-list">${itemsHtml}</div>
  `;
  positionSidebarFlyout(triggerEl, flyout);
}

function initSidebarFlyout() {
  const sidebar = $("#workbenchSidebar");
  const flyout = $("#sidebarFlyout");
  if (!sidebar || !flyout) return;

  // 图标轨模式悬停主导航项与底栏说明书链接显示轻量名称浮签
  $$("#sideNav .mode-tab, #sideManualLink").forEach((btn) => {
    btn.addEventListener("mouseenter", () => {
      if (!isSidebarRailActive()) return;
      const lbl = btn.querySelector(".nav-label");
      if (lbl) openSidebarTooltipFlyout(btn, lbl.textContent.trim());
    });
    btn.addEventListener("mouseleave", () => {
      if (isSidebarRailActive()) hideSidebarFlyout(false);
    });
  });

  // 图标轨模式悬停分类图标按钮弹出完整公式子菜单
  const tree = $("#typeTreeContainer");
  if (tree) {
    tree.addEventListener("mouseover", (e) => {
      if (!isSidebarRailActive()) return;
      const node = e.target.closest(".tree-node[data-flyout-kind]");
      if (!node || node === flyoutAnchorEl) return;
      if (node.dataset.flyoutKind === "all") {
        openSidebarTooltipFlyout(node, `${I18N.t("tree.all")} (${state.formulas.length})`);
      } else if (node.dataset.flyoutKind === "type") {
        openSidebarCategoryFlyout(node, Number(node.dataset.typeId));
      }
    });
    tree.addEventListener("mouseleave", () => {
      if (isSidebarRailActive()) hideSidebarFlyout(false);
    });
  }

  // 鼠标移入浮层取消关闭计时，移出后 150ms 容错关闭
  flyout.addEventListener("mouseenter", () => cancelFlyoutClose());
  flyout.addEventListener("mouseleave", () => hideSidebarFlyout(false));

  // 浮层内部点击直达公式编辑或按分类筛选
  flyout.addEventListener("click", (e) => {
    const fBtn = e.target.closest("[data-flyout-fid]");
    if (fBtn) {
      const fid = Number(fBtn.dataset.flyoutFid);
      if (state.view !== "definitions") switchView("definitions");
      selectFormula(fid, true);
      hideSidebarFlyout(true);
      return;
    }
    const tBtn = e.target.closest("[data-flyout-type]");
    if (tBtn) {
      const tid = Number(tBtn.dataset.flyoutType);
      state.selectedTypeId = tid;
      state.expandedTypes.add(tid);
      state.checkedFormulaIds.clear();
      if (state.view !== "definitions") switchView("definitions");
      renderTypeTree();
      renderFormulaList();
      hideSidebarFlyout(true);
    }
  });

  document.addEventListener("pointerdown", (e) => {
    if (flyout.classList.contains("hidden")) return;
    if (flyout.contains(e.target) || sidebar.contains(e.target)) return;
    hideSidebarFlyout(true);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !flyout.classList.contains("hidden")) {
      hideSidebarFlyout(true);
    }
  });
}

/** ⑤ 拖拽调整侧边栏宽度（Pointer Events + 双击恢复默认宽度） */
function initSidebarResizer() {
  const resizer = $("#sidebarResizer");
  const sidebar = $("#workbenchSidebar");
  if (!resizer || !sidebar) return;

  try {
    const savedW = Number(localStorage.getItem(SIDEBAR_WIDTH_KEY));
    if (Number.isFinite(savedW) && savedW >= SIDEBAR_MIN_W && savedW <= SIDEBAR_MAX_W) {
      applySidebarWidth(savedW, false);
    }
  } catch {
    // 忽略存储限制
  }

  let startX = 0;
  let startW = 0;

  resizer.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || isSidebarRailActive()) return;
    e.preventDefault();
    sidebarResizing = true;
    startX = e.clientX;
    startW = sidebar.getBoundingClientRect().width || getDefaultSidebarWidth();
    resizer.classList.add("is-dragging");
    document.body.classList.add("is-resizing-col");
    try {
      resizer.setPointerCapture(e.pointerId);
    } catch {
      // 忽略不支持捕获的设备
    }
  });

  resizer.addEventListener("pointermove", (e) => {
    if (!sidebarResizing) return;
    const nextW = startW + (e.clientX - startX);
    applySidebarWidth(nextW, false);
  });

  const finishResize = (e) => {
    if (!sidebarResizing) return;
    sidebarResizing = false;
    resizer.classList.remove("is-dragging");
    document.body.classList.remove("is-resizing-col");
    if (e && e.pointerId != null) {
      try {
        resizer.releasePointerCapture(e.pointerId);
      } catch {
        // 忽略释放异常
      }
    }
    const finalW = sidebar.getBoundingClientRect().width || getDefaultSidebarWidth();
    applySidebarWidth(finalW, true);
    syncSideNavIndicator(true);
    window.dispatchEvent(new Event("resize"));
    redrawActiveCanvas();
  };

  resizer.addEventListener("pointerup", finishResize);
  resizer.addEventListener("pointercancel", finishResize);
  resizer.addEventListener("dblclick", (e) => {
    e.preventDefault();
    resetSidebarWidth();
  });
}

/** ⑥ 公式分类拖拽排序 + Alt+↑/↓ 键盘微调并调用后端 PUT /api/types/{type_id} 持久化 */
async function commitTypeReorder(newOrderIds) {
  const byId = new Map(state.types.map((t) => [t.type_id, t]));
  const reordered = newOrderIds.map((id) => byId.get(id)).filter(Boolean);
  if (reordered.length !== state.types.length) return;

  const updates = [];
  reordered.forEach((t, idx) => {
    const nextSort = (idx + 1) * 10;
    if (t.sort_order !== nextSort) {
      t.sort_order = nextSort;
      updates.push({ type_id: t.type_id, sort_order: nextSort });
    }
  });
  state.types = reordered;
  renderTypeTree();
  renderTypeFilters();

  if (!updates.length) return;
  try {
    await Promise.all(
      updates.map((u) =>
        apiFetch(`/api/types/${u.type_id}`, {
          method: "PUT",
          body: JSON.stringify({ sort_order: u.sort_order }),
        })
      )
    );
    toast(I18N.t("toast.typeReordered"), "ok");
  } catch (err) {
    toast(err.message, "error");
    await refreshDefinitionsData(true);
  }
}

function initTypeTreeReorder() {
  const tree = $("#typeTreeContainer");
  if (!tree) return;

  let dragTypeId = null;
  let dropTargetId = null;
  let dropPosition = "before";

  const clearDropMarkers = () => {
    tree.querySelectorAll(".acc-group.drop-before, .acc-group.drop-after").forEach((el) => {
      el.classList.remove("drop-before", "drop-after");
    });
    dropTargetId = null;
  };

  // 仅按下显式 6 点拖拽句柄时临时开启 draggable，彻底杜绝与单击/行内按钮冲突
  tree.addEventListener("pointerdown", (e) => {
    const handle = e.target.closest("[data-drag-type]");
    if (!handle) return;
    const group = handle.closest(".acc-group");
    if (group) group.setAttribute("draggable", "true");
  });

  document.addEventListener("pointerup", () => {
    if (dragTypeId !== null) return;
    tree.querySelectorAll('.acc-group[draggable="true"]').forEach((g) => g.removeAttribute("draggable"));
  });

  tree.addEventListener("dragstart", (e) => {
    const group = e.target.closest(".acc-group[data-acc-type]");
    if (!group || group.getAttribute("draggable") !== "true") {
      e.preventDefault();
      return;
    }
    dragTypeId = Number(group.dataset.accType);
    group.classList.add("is-dragging");
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", String(dragTypeId));
    }
  });

  tree.addEventListener("dragover", (e) => {
    if (dragTypeId === null) return;
    const targetGroup = e.target.closest(".acc-group[data-acc-type]");
    if (!targetGroup) return;
    const tid = Number(targetGroup.dataset.accType);
    if (tid === dragTypeId) {
      clearDropMarkers();
      return;
    }
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    const head = targetGroup.querySelector(".tree-node-type") || targetGroup;
    const rect = head.getBoundingClientRect();
    const pos = e.clientY < rect.top + rect.height / 2 ? "before" : "after";
    if (dropTargetId !== tid || dropPosition !== pos) {
      clearDropMarkers();
      dropTargetId = tid;
      dropPosition = pos;
      targetGroup.classList.add(pos === "before" ? "drop-before" : "drop-after");
    }
  });

  tree.addEventListener("drop", (e) => {
    if (dragTypeId === null || dropTargetId === null) return;
    e.preventDefault();
    const ids = state.types.map((t) => t.type_id).filter((id) => id !== dragTypeId);
    let idx = ids.indexOf(dropTargetId);
    if (idx < 0) return;
    if (dropPosition === "after") idx += 1;
    ids.splice(idx, 0, dragTypeId);
    clearDropMarkers();
    dragTypeId = null;
    commitTypeReorder(ids);
  });

  tree.addEventListener("dragend", () => {
    tree.querySelectorAll(".acc-group").forEach((g) => {
      g.classList.remove("is-dragging");
      g.removeAttribute("draggable");
    });
    clearDropMarkers();
    dragTypeId = null;
  });

  // 键盘无障碍支持：选中分类按 Alt + ↑ / ↓ 微调排序
  tree.addEventListener("keydown", (e) => {
    if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
    const node = e.target.closest(".tree-node-type[data-type-id]");
    if (!node) return;
    e.preventDefault();
    const tid = Number(node.dataset.typeId);
    const ids = state.types.map((t) => t.type_id);
    const curIdx = ids.indexOf(tid);
    const nextIdx = e.key === "ArrowUp" ? curIdx - 1 : curIdx + 1;
    if (curIdx < 0 || nextIdx < 0 || nextIdx >= ids.length) return;
    [ids[curIdx], ids[nextIdx]] = [ids[nextIdx], ids[curIdx]];
    commitTypeReorder(ids).then(() => {
      const moved = $(`#typeTreeContainer .tree-node-type[data-type-id="${tid}"]`);
      if (moved) moved.focus();
    });
  });
}

function initHoverSidebar() {
  const shell = $("#workbenchShell");
  const trigger = $("#sidebarEdgeTrigger");
  const sidebar = $("#workbenchSidebar");
  const navEl = $("#sideNav");
  const searchInput = $("#treeSearchInput");
  const modeBtn = $("#btnSidebarMode");
  const railBtn = $("#btnSidebarRail");
  const hideBtn = $("#btnSidebarHide");
  if (!shell || !trigger || !sidebar) return;

  // 恢复上次保存的模式、图标轨与显隐状态（默认：悬浮模式 + 隐藏满屏）
  try {
    const savedMode = localStorage.getItem(SIDEBAR_MODE_KEY);
    if (savedMode === "docked" || savedMode === "overlay") {
      sidebarMode = savedMode;
    }
    sidebarDockedHidden = localStorage.getItem(SIDEBAR_DOCKED_HIDDEN_KEY) === "1";
    sidebarRail = localStorage.getItem(SIDEBAR_RAIL_KEY) === "1";
  } catch {
    sidebarMode = "overlay";
    sidebarDockedHidden = false;
    sidebarRail = false;
  }
  applySidebarModeUi();
  initSidebarResizer();
  initSidebarFlyout();
  initTypeTreeReorder();

  if (typeof ResizeObserver !== "undefined" && navEl) {
    const navRo = new ResizeObserver(() => syncSideNavIndicator(true));
    navRo.observe(navEl);
  }
  requestAnimationFrame(() => syncSideNavIndicator(true));

  if (modeBtn) {
    modeBtn.addEventListener("click", () => {
      setSidebarMode(sidebarMode === "docked" ? "overlay" : "docked");
    });
  }

  if (railBtn) {
    railBtn.addEventListener("click", () => {
      setSidebarRail(!isSidebarRailActive());
    });
  }

  if (hideBtn) {
    hideBtn.addEventListener("click", () => {
      hideSidebarNow();
    });
  }

  trigger.addEventListener("mouseenter", () => {
    if (sidebarMode === "overlay") {
      pointerInSidebar = true;
      openHoverSidebar();
    }
  });

  trigger.addEventListener("click", () => {
    if (sidebarMode === "docked") {
      setDockedSidebarHidden(false);
    } else {
      sidebarSuppressHoverUntil = 0;
      pointerInSidebar = true;
      openHoverSidebar();
    }
  });

  sidebar.addEventListener("mouseenter", () => {
    if (sidebarMode !== "overlay") return;
    pointerInSidebar = true;
    openHoverSidebar();
  });

  sidebar.addEventListener("mouseleave", (e) => {
    if (sidebarMode !== "overlay" || sidebarResizing) return;
    pointerInSidebar = false;
    if (e.clientX <= 14 && e.clientY >= 56) return;
    closeHoverSidebar(false);
  });

  // 悬浮模式兜底监听窗口左边界滑入与离开，确保快速划动鼠标也灵敏响应
  document.addEventListener("mousemove", (e) => {
    if (sidebarMode !== "overlay" || sidebarResizing) return;
    const isOpen = shell.classList.contains("sidebar-open");
    if (!isOpen) {
      if (e.clientX <= 14 && e.clientY >= 56) {
        pointerInSidebar = true;
        openHoverSidebar();
      }
      return;
    }
    const rect = sidebar.getBoundingClientRect();
    const inside = e.clientX >= 0 && e.clientX <= rect.right + 6 && e.clientY >= 52;
    if (inside) {
      pointerInSidebar = true;
      openHoverSidebar();
    } else if (pointerInSidebar || !sidebarCloseTimer) {
      pointerInSidebar = false;
      closeHoverSidebar(false);
    }
  });

  document.addEventListener("mouseleave", () => {
    if (sidebarMode !== "overlay" || sidebarResizing) return;
    pointerInSidebar = false;
    closeHoverSidebar(false);
  });

  if (searchInput) {
    searchInput.addEventListener("blur", () => {
      if (sidebarMode === "overlay" && !pointerInSidebar) closeHoverSidebar(false);
    });
  }

  // 悬浮模式下点击主视图切换按钮后立刻收起左栏；内嵌模式保持原样
  $$(".mode-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (sidebarMode === "overlay") {
        pointerInSidebar = false;
        closeHoverSidebar(true);
      }
    });
  });

  // 悬浮模式下点击主工作区任意非侧栏区域立即收起
  document.addEventListener("pointerdown", (e) => {
    if (sidebarMode !== "overlay" || sidebarResizing) return;
    if (!shell.classList.contains("sidebar-open")) return;
    if (sidebar.contains(e.target) || trigger.contains(e.target)) return;
    pointerInSidebar = false;
    closeHoverSidebar(true);
  });
}

/* ---------------- 可拖拽 + 一键隐藏/显示分割条控制器 ---------------- */

const LAYOUT_STORAGE_KEY = "formula_layout_v1";

const SPLITTER_SPECS = {
  // 公式定义：上公式列表 <-> 下公式编辑器（折叠下方编辑器）
  defMain: {
    container: "#defMain",
    bar: "#splitDefMain",
    axis: "y",
    cssVar: "--def-list-h",
    collapseSide: "next",
    unit: "%",
    defaultVal: 46,
    min: 16,
    max: 84,
    snapHidePx: 72,
    arrowOpen: "▾",
    arrowClosed: "▴",
  },
  // 公式编辑：左表达式区 <-> 右操作数绑定表（折叠左侧表达式区）
  defEditor: {
    container: "#editorSplit",
    bar: "#splitDefEditor",
    axis: "x",
    cssVar: "--def-expr-w",
    collapseSide: "prev",
    unit: "px",
    defaultVal: 340,
    min: 200,
    maxRatio: 0.65,
    snapHidePx: 80,
    arrowOpen: "‹",
    arrowClosed: "›",
  },
  // 实时监视：左监视主表 <-> 右实时检视器（折叠右侧检视器）
  monMain: {
    container: "#monitorGrid",
    bar: "#splitMonMain",
    axis: "x",
    cssVar: "--mon-list-w",
    collapseSide: "next",
    unit: "%",
    defaultVal: 57,
    min: 25,
    max: 82,
    snapHidePx: 96,
    arrowOpen: "›",
    arrowClosed: "‹",
  },
  // 实时检视器：上趋势图 <-> 下操作数/日志（折叠上方趋势图）
  monDetail: {
    container: "#monDetailBody",
    bar: "#splitMonDetail",
    axis: "y",
    cssVar: "--mon-chart-h",
    collapseSide: "prev",
    unit: "%",
    defaultVal: 48,
    min: 18,
    max: 82,
    snapHidePx: 68,
    arrowOpen: "▴",
    arrowClosed: "▾",
  },
};

function loadLayoutState() {
  try {
    const raw = localStorage.getItem(LAYOUT_STORAGE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function saveLayoutState(layout) {
  try {
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(layout));
  } catch {
    // 忽略隐私模式存储限制
  }
}

function initSplitters() {
  const saved = loadLayoutState();

  const applySpec = (key) => {
    const spec = SPLITTER_SPECS[key];
    const container = $(spec.container);
    const bar = $(spec.bar);
    if (!container || !bar) return;
    const entry = saved[key] || { value: spec.defaultVal, collapsed: false };
    const val = Number.isFinite(entry.value) ? entry.value : spec.defaultVal;
    const collapsed = Boolean(entry.collapsed);

    container.style.setProperty(spec.cssVar, `${val}${spec.unit}`);
    container.classList.toggle("is-collapsed", collapsed);
    bar.classList.toggle("is-collapsed-bar", collapsed);

    const toggleBtn = bar.querySelector("[data-splitter-toggle]");
    if (toggleBtn) {
      toggleBtn.textContent = collapsed ? spec.arrowClosed : spec.arrowOpen;
    }
    if (key === "monMain" || key === "monDetail") {
      requestAnimationFrame(drawTrendChart);
    }
  };

  const toggleCollapse = (key) => {
    const spec = SPLITTER_SPECS[key];
    const entry = saved[key] || { value: spec.defaultVal, collapsed: false };
    entry.collapsed = !entry.collapsed;
    if (!entry.collapsed && (!Number.isFinite(entry.value) || entry.value <= 0)) {
      entry.value = spec.defaultVal;
    }
    saved[key] = entry;
    saveLayoutState(saved);
    applySpec(key);
  };

  for (const key of Object.keys(SPLITTER_SPECS)) {
    const spec = SPLITTER_SPECS[key];
    const container = $(spec.container);
    const bar = $(spec.bar);
    if (!container || !bar) continue;

    applySpec(key);

    const toggleBtn = bar.querySelector("[data-splitter-toggle]");
    if (toggleBtn) {
      toggleBtn.addEventListener("pointerdown", (e) => e.stopPropagation());
      toggleBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        toggleCollapse(key);
      });
    }

    bar.addEventListener("dblclick", (e) => {
      if (e.target.closest("[data-splitter-toggle]")) return;
      toggleCollapse(key);
    });

    bar.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || e.target.closest("[data-splitter-toggle]")) return;
      e.preventDefault();

      const rect = container.getBoundingClientRect();
      const total = spec.axis === "x" ? rect.width : rect.height;
      if (total <= 20) return;

      bar.classList.add("is-dragging");
      document.body.classList.add(spec.axis === "x" ? "is-resizing-col" : "is-resizing-row");
      bar.setPointerCapture?.(e.pointerId);

      const entry = saved[key] || { value: spec.defaultVal, collapsed: false };
      let lastOpenValue = Number.isFinite(entry.value) ? entry.value : spec.defaultVal;

      const onMove = (ev) => {
        const pos = spec.axis === "x" ? ev.clientX - rect.left : ev.clientY - rect.top;
        const distFromCollapseEdge = spec.collapseSide === "prev" ? pos : total - pos;

        if (distFromCollapseEdge <= spec.snapHidePx) {
          saved[key] = { value: lastOpenValue, collapsed: true };
          applySpec(key);
          return;
        }

        let nextVal;
        if (spec.unit === "px") {
          const maxPx = Math.max(spec.min, Math.round(total * (spec.maxRatio || 0.6)));
          nextVal = Math.round(Math.min(maxPx, Math.max(spec.min, pos)));
        } else {
          const pct = (pos / total) * 100;
          nextVal = Number(Math.min(spec.max, Math.max(spec.min, pct)).toFixed(2));
        }
        lastOpenValue = nextVal;
        saved[key] = { value: nextVal, collapsed: false };
        applySpec(key);
      };

      const onUp = () => {
        bar.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-col", "is-resizing-row");
        saveLayoutState(saved);
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (state.view === "monitor") requestAnimationFrame(drawTrendChart);
        if (state.view === "dashboard") requestAnimationFrame(drawHeroFlowLines);
      };

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    });
  }
}

/* ---------------- 1. 角色权限与只读值班锁 ---------------- */

function canEdit() {
  return Boolean(state.auth && state.auth.can_edit);
}

function applyReadonlyGuards() {
  const ro = !canEdit();
  document.body.classList.toggle("is-readonly", ro);

  const writeBtnIds = [
    "#btnToggleSchedTop",
    "#btnCalcAllTop",
    "#btnNewType",
    "#btnAddFormula",
    "#btnCopyFormula",
    "#btnBatchEnable",
    "#btnBatchDisable",
    "#btnDeleteFormula",
    "#btnImport",
    "#btnSaveFormula",
    "#btnCalcSelected",
    "#btnExtractVars",
    "#btnCloneOperand",
    "#btnAddOperand",
    "#btnClearHistory",
    "#btnMonCalc",
    "#btnHeroCalcAll",
    "#btnSavePerfThreshold",
    "#btnToggleEventWatch",
    "#btnSaveAsTemplate",
    "#btnApplyNewTemplate",
    "#btnFillDraftTemplate",
    "#btnDeleteTemplate",
    "#btnSaveBusConfig",
    "#btnToggleBusRun",
    "#btnAiSaveConfig",
    "#btnAiTestConn",
  ];
  writeBtnIds.forEach((sel) => {
    const el = $(sel);
    if (el) el.disabled = ro;
  });

  // 公式定义主表与变量绑定表中的内嵌编辑控件随只读态锁定
  $$("#formulaListBody input, #formulaListBody select, #operandsBody input, #operandsBody select, #operandsBody button, #typeTreeContainer .tree-op-btn").forEach(
    (el) => {
      if (el.classList.contains("vec-trigger")) return;
      el.disabled = ro;
    }
  );
  const exprInp = $("#formulaExprInput");
  if (exprInp) exprInp.readOnly = ro;
  const syncChk = $("#chkSyncQualTime");
  if (syncChk) syncChk.disabled = ro;
  const rbBtn = $("#btnRollbackVersion");
  if (rbBtn && ro) rbBtn.disabled = true;

  // 触发事件弹窗中只读态自动取消写回勾选并锁住（允许只读模拟）
  const evWb = $("#chkEventWriteBack");
  if (evWb) {
    if (ro) evWb.checked = false;
    evWb.disabled = ro;
  }
  const busWb = $("#chkBusWriteBack");
  if (busWb) {
    if (ro) busWb.checked = false;
    busWb.disabled = ro;
  }
}

function applyAuthState(session) {
  if (session && typeof session === "object") {
    state.auth = { ...state.auth, ...session };
  }
  const editable = canEdit();
  const btn = $("#btnAuthRole");
  const lbl = $("#authRoleLabel");
  const ico = $("#authRoleIcon");
  const roleText = I18N.t(editable ? "auth.roleEngineer" : "auth.roleViewer");
  if (btn) {
    btn.classList.toggle("is-viewer", !editable);
    const roleTitle = `${I18N.t("auth.title")} · ${roleText}`;
    btn.title = roleTitle;
    btn.setAttribute("aria-label", roleTitle);
  }
  if (lbl) lbl.textContent = roleText;
  if (ico) {
    ico.innerHTML = editable
      ? '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 9.9-1"/>'
      : '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>';
  }

  // 同步认证弹窗内部状态
  const badge = $("#authModalRoleBadge");
  if (badge) {
    badge.textContent = I18N.t(editable ? "auth.roleEngineer" : "auth.roleViewer");
    badge.className = `badge ${editable ? "badge-ok" : "badge-warn"}`;
  }
  const userEl = $("#authCurrentUser");
  if (userEl) {
    userEl.textContent = `${state.auth.display_name || state.auth.username} (${state.auth.username})`;
  }
  $("#authEngineerPane")?.classList.toggle("hidden", !editable);
  $("#authLoginForm")?.classList.toggle("hidden", editable);

  applyReadonlyGuards();
}

async function refreshAuthSession() {
  const me = await apiFetch("/api/auth/me");
  applyAuthState(me);
  return me;
}

function openAuthModal() {
  applyAuthState(state.auth);
  $("#authModal")?.classList.remove("hidden");
  if (!canEdit()) {
    const pwd = $("#authPasswordInput");
    if (pwd) {
      pwd.value = "";
      setTimeout(() => pwd.focus(), 40);
    }
  }
}

function closeAuthModal() {
  $("#authModal")?.classList.add("hidden");
}

async function lockToViewerMode() {
  try {
    const res = await apiFetch("/api/auth/lock-viewer", { method: "POST" });
    applyAuthState(res);
    renderMonitorTable();
    closeAuthModal();
    toast(I18N.t("auth.lockedToast"), "info");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function submitAuthLogin(e) {
  if (e) e.preventDefault();
  const username = $("#authUsernameSelect")?.value || "engineer";
  const password = $("#authPasswordInput")?.value || "";
  try {
    const res = await apiFetch("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    applyAuthState(res);
    renderMonitorTable();
    closeAuthModal();
    toast(
      I18N.t("auth.unlockedToast", {
        name: res.display_name || res.username,
        role: I18N.t(res.can_edit ? "auth.roleEngineer" : "auth.roleViewer"),
      }),
      "ok"
    );
  } catch (err) {
    toast(err.message, "error");
  }
}

async function submitChangePassword() {
  const old_password = $("#authOldPwd")?.value || "";
  const new_password = $("#authNewPwd")?.value || "";
  try {
    await apiFetch("/api/auth/change-password", {
      method: "POST",
      body: JSON.stringify({
        username: state.auth.username || "engineer",
        old_password,
        new_password,
      }),
    });
    if ($("#authOldPwd")) $("#authOldPwd").value = "";
    if ($("#authNewPwd")) $("#authNewPwd").value = "";
    toast(I18N.t("auth.pwdChanged"), "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- 2. 公式版本历史、代码对比与一键回滚 ---------------- */

function versionActionLabel(action) {
  const map = {
    create: "versions.actionCreate",
    update: "versions.actionUpdate",
    rollback: "versions.actionRollback",
    baseline: "versions.actionBaseline",
  };
  return I18N.t(map[action] || "versions.actionUpdate");
}

async function openVersionsModal(explicitFormulaId = null) {
  const fid = explicitFormulaId || state.selectedFormulaId || (state.draft && state.draft.id);
  if (!fid) {
    toast(I18N.t("versions.selectFormula"), "warn");
    return;
  }
  const f =
    state.formulas.find((x) => x.id === fid) ||
    (state.monitorData.formulas || []).find((x) => x.id === fid) ||
    state.draft;
  state.versions.formulaId = fid;
  $("#versionsFormulaTag").textContent = f ? `${f.code} · ${f.name}` : `#${fid}`;
  $("#versionsModal").classList.remove("hidden");
  await refreshVersionsList();
}

function closeVersionsModal() {
  $("#versionsModal")?.classList.add("hidden");
}

async function refreshVersionsList() {
  const fid = state.versions.formulaId;
  if (!fid) return;
  try {
    const res = await apiFetch(`/api/formulas/${fid}/versions?limit=60`);
    const items = res.items || [];
    state.versions.items = items;
    $("#versionsCountTag").textContent = String(items.length);
    renderVersionsList();
    // 默认选中倒数第二版（若存在）以便一眼看到最近改动，否则选中最新版
    const target = items.length >= 2 ? items[1] : items[0];
    if (target) {
      await selectFormulaVersion(target.version_id);
    } else {
      $("#versionsCodeDiff").innerHTML = `<div class="diff-empty">—</div>`;
    }
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderVersionsList() {
  const box = $("#versionsList");
  const items = state.versions.items || [];
  if (!items.length) {
    box.innerHTML = `<div class="diff-empty">—</div>`;
    return;
  }
  box.innerHTML = items
    .map((v) => {
      const active = v.version_id === state.versions.selectedVersionId;
      const actCls =
        v.action === "rollback"
          ? "badge-warn"
          : v.action === "create"
          ? "badge-ok"
          : "badge-idle";
      return `
        <button type="button" class="version-item ${active ? "is-active" : ""}" data-ver-id="${v.version_id}">
          <div class="version-item-top">
            <span class="version-item-no mono">v${v.version_no}</span>
            <span class="badge ${actCls}">${escHtml(versionActionLabel(v.action))}</span>
          </div>
          <div class="version-item-summary" title="${escHtml(v.summary || "")}">${escHtml(v.summary || "—")}</div>
          <div class="version-item-meta mono">
            <span>${escHtml(v.author || "engineer")}</span>
            <span>${escHtml(fmtTimeShort(v.created_at))}</span>
          </div>
        </button>
      `;
    })
    .join("");
}

async function selectFormulaVersion(versionId) {
  const fid = state.versions.formulaId;
  if (!fid) return;
  state.versions.selectedVersionId = versionId;
  renderVersionsList();
  try {
    const diff = await apiFetch(
      `/api/formulas/${fid}/versions/diff?from_version_id=${versionId}`
    );
    state.versions.diff = diff;
    renderVersionDiff(diff);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderVersionDiff(diff) {
  $("#versionsDiffTitle").textContent = `${diff.from_label} → ${diff.to_label}`;
  $("#versionsDiffStats").textContent = `+${diff.added_lines} / -${diff.removed_lines}`;

  const rbBtn = $("#btnRollbackVersion");
  if (rbBtn) {
    rbBtn.disabled = !canEdit() || !diff.has_changes;
  }

  const metaBox = $("#versionsMetaDiff");
  const chips = [];
  (diff.meta_changes || []).forEach((m) => {
    chips.push(
      `<span class="meta-diff-chip">${escHtml(m.label)}: <code>${escHtml(m.before)}</code> → <code>${escHtml(m.after)}</code></span>`
    );
  });
  (diff.operand_changes || []).forEach((op) => {
    chips.push(
      `<span class="meta-diff-chip">var <code>${escHtml(op.var_name)}</code> (${escHtml(op.change)})</span>`
    );
  });
  metaBox.innerHTML = chips.join("");

  const codeBox = $("#versionsCodeDiff");
  const lines = diff.code_diff || [];
  if (!diff.has_changes) {
    codeBox.innerHTML = `<div class="diff-empty">${escHtml(I18N.t("versions.noDiff"))}</div>`;
    return;
  }
  codeBox.innerHTML = lines
    .map((ln) => {
      const cls = ln.type === "add" ? "is-add" : ln.type === "del" ? "is-del" : "";
      const sign = ln.type === "add" ? "+" : ln.type === "del" ? "-" : " ";
      return `
        <div class="diff-line ${cls}">
          <span class="diff-ln">${ln.old_no ?? ""}</span>
          <span class="diff-ln">${ln.new_no ?? ""}</span>
          <span class="diff-sign">${sign}</span>
          <span>${escHtml(ln.text)}</span>
        </div>
      `;
    })
    .join("");
}

function triggerRollbackSelectedVersion() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const fid = state.versions.formulaId;
  const diff = state.versions.diff;
  if (!fid || !diff || !diff.from_version) return;
  const ver = diff.from_version;
  openConfirm(
    I18N.t("versions.confirmRollback", { code: ver.code, ver: ver.version_no }),
    async () => {
      try {
        const updated = await apiFetch(
          `/api/formulas/${fid}/versions/${ver.version_id}/rollback`,
          { method: "POST" }
        );
        state.isDirty = false;
        await refreshDefinitionsData(true);
        loadFormulaIntoEditor(updated, false);
        await refreshVersionsList();
        toast(
          I18N.t("versions.rolledBack", { code: updated.code, ver: ver.version_no }),
          "ok"
        );
      } catch (err) {
        toast(err.message, "error");
      }
    }
  );
}

/* ---------------- 3. 计算性能排行与慢计算告警 ---------------- */

async function openPerfModal() {
  $("#perfModal")?.classList.remove("hidden");
  await refreshPerfModal();
}

function closePerfModal() {
  $("#perfModal")?.classList.add("hidden");
}

async function refreshPerfModal() {
  const sortBy = $("#perfSortSelect")?.value || state.perf.sortBy || "p95_ms";
  state.perf.sortBy = sortBy;
  try {
    const res = await apiFetch(`/api/performance?sort_by=${encodeURIComponent(sortBy)}&limit=200`);
    state.perf.data = res;
    const sum = res.summary || {};
    state.perf.thresholdMs = Number(sum.threshold_ms || 50);
    const thrInp = $("#perfThresholdInput");
    if (thrInp && document.activeElement !== thrInp) {
      thrInp.value = String(state.perf.thresholdMs);
    }
    $("#perfSummaryTag").textContent = `Slow ${sum.slow_formulas ?? 0}/${sum.total_formulas ?? 0} · P95 ${fmtNum(sum.global_p95_ms ?? 0, 2)}ms · Max ${fmtNum(sum.global_max_ms ?? 0, 2)}ms`;
    const slowBadge = $("#perfSlowBadge");
    if (slowBadge) {
      slowBadge.textContent = String(sum.slow_formulas ?? 0);
      slowBadge.classList.toggle("hidden", Number(sum.slow_formulas ?? 0) <= 0);
    }
    renderPerfTable(res.items || []);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderPerfTable(items) {
  const tbody = $("#perfTableBody");
  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="11" class="empty-cell">—</td></tr>`;
    return;
  }
  tbody.innerHTML = items
    .map((it) => {
      const badge = it.is_slow
        ? `<span class="badge badge-warn">${escHtml(I18N.t("perf.slowBadge"))}</span>`
        : `<span class="badge badge-ok">${escHtml(I18N.t("perf.normalBadge"))}</span>`;
      const slowCls = it.is_slow ? "text-slow" : "";
      return `
        <tr>
          <td class="col-st">${badge}</td>
          <td class="col-code mono">${escHtml(it.code)}</td>
          <td class="col-name">${escHtml(it.name)}</td>
          <td class="col-app">${escHtml(it.target_app)}</td>
          <td class="col-ops num mono">${it.sample_count}</td>
          <td class="col-ms num mono">${fmtNum(it.avg_ms, 2)}</td>
          <td class="col-ms num mono ${slowCls}">${fmtNum(it.p95_ms, 2)}</td>
          <td class="col-ms num mono ${slowCls}">${fmtNum(it.max_ms, 2)}</td>
          <td class="col-ops num mono ${it.slow_count > 0 ? "text-slow" : ""}">${it.slow_count}</td>
          <td class="col-ms num mono">${fmtNum(it.slow_rate, 1)}%</td>
          <td class="col-act">
            <div class="row-inline-actions">
              <button type="button" class="mini-btn" data-perf-edit="${it.formula_id}" title="${escHtml(I18N.t("action.edit"))}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg></button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

async function savePerfThreshold() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const raw = Number($("#perfThresholdInput")?.value);
  if (!Number.isFinite(raw) || raw < 0.5) return;
  try {
    const res = await apiFetch("/api/settings/performance", {
      method: "PUT",
      body: JSON.stringify({ slow_threshold_ms: raw }),
    });
    state.perf.thresholdMs = res.slow_threshold_ms;
    toast(I18N.t("perf.thresholdSaved", { ms: res.slow_threshold_ms }), "ok");
    await refreshPerfModal();
    if (state.view === "monitor") await refreshMonitor();
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- 4. 事件触发驱动与测点变位监听 ---------------- */

async function openEventsModal() {
  $("#eventsModal")?.classList.remove("hidden");
  applyReadonlyGuards();
  await refreshEventsModal();
}

function closeEventsModal() {
  $("#eventsModal")?.classList.add("hidden");
}

function switchEventTab(tab) {
  state.events.tab = tab === "watched" || tab === "bus" ? tab : "recent";
  $$("[data-event-tab]").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.eventTab === state.events.tab);
  });
  $("#eventsRecentWrap")?.classList.toggle("hidden", state.events.tab !== "recent");
  $("#eventsWatchedWrap")?.classList.toggle("hidden", state.events.tab !== "watched");
  $("#eventsBusWrap")?.classList.toggle("hidden", state.events.tab !== "bus");
  const data = state.events.data || {};
  if (state.events.tab === "bus") {
    const b = state.bus.status || data.message_bus || {};
    $("#eventsCountTag").textContent = `${(b.config?.protocol || "mqtt").toUpperCase()} · ${b.received_count ?? 0}`;
  } else {
    const cnt =
      state.events.tab === "watched"
        ? (data.watched_bindings || []).length
        : (data.items || []).length;
    $("#eventsCountTag").textContent = String(cnt);
  }
}

async function refreshEventsModal() {
  try {
    const res = await apiFetch("/api/events/recent?limit=60");
    state.events.data = res;
    const ew = res.event_watch || {};
    updateSchedulerUi({ ...(state.meta.scheduler || {}), event_watch: ew });
    populateEventPresetSelect(res.watched_bindings || []);
    renderEventsRecentTable(res.items || []);
    renderEventsWatchedTable(res.watched_bindings || []);
    if (res.message_bus) {
      renderBusStatus(res.message_bus);
    }
    switchEventTab(state.events.tab);
  } catch (err) {
    toast(err.message, "error");
  }
}

function populateEventPresetSelect(watched) {
  const sel = $("#eventPresetSelect");
  if (!sel) return;
  const prev = sel.value;
  const opts = [];
  const seen = new Set();
  watched.forEach((b) => {
    const val = `pt::${b.db_path}::${b.table_name}::${b.column_name}`;
    if (seen.has(val)) return;
    seen.add(val);
    const shortDb = b.db_path.split("/").pop();
    opts.push(
      `<option value="${escHtml(val)}">[DB] ${escHtml(shortDb)} · ${escHtml(b.table_name)}.${escHtml(b.column_name)} (${escHtml(b.code)})</option>`
    );
  });
  (state.formulas || [])
    .filter((f) => f.enabled)
    .forEach((f) => {
      const val = `code::${f.code}`;
      opts.push(
        `<option value="${escHtml(val)}">[F] ${escHtml(f.code)} · ${escHtml(f.name)}</option>`
      );
    });
  if (!opts.length) {
    sel.innerHTML = `<option value="">${escHtml(I18N.t("events.selectTarget"))}</option>`;
    return;
  }
  sel.innerHTML = opts.join("");
  if (prev && Array.from(sel.options).some((o) => o.value === prev)) {
    sel.value = prev;
  }
}

function renderEventsRecentTable(items) {
  const tbody = $("#eventsRecentBody");
  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">${escHtml(I18N.t("events.emptyRecent"))}</td></tr>`;
    return;
  }
  tbody.innerHTML = items
    .map((ev) => {
      const isBus = String(ev.source || "").startsWith("bus:");
      const srcLabel = isBus
        ? `${I18N.t("events.sourceBus")} (${String(ev.source).slice(4).toUpperCase()})`
        : ev.source === "db_change"
        ? I18N.t("events.sourceDb")
        : I18N.t("events.sourceApi");
      const srcCls = isBus ? "badge-warn" : ev.source === "db_change" ? "badge-ok" : "badge-idle";
      return `
        <tr>
          <td class="col-id mono">#${ev.event_id}</td>
          <td class="col-time mono">${escHtml(fmtTimeShort(ev.triggered_at))}</td>
          <td class="col-app"><span class="badge ${srcCls}">${escHtml(srcLabel)}</span></td>
          <td class="mono">${escHtml((ev.matched_codes || []).join(", ") || "—")}</td>
          <td class="col-ops num mono">${ev.succeeded}/${ev.failed}/${ev.written}</td>
          <td class="col-ms num mono">${fmtNum(ev.duration_ms, 2)}</td>
        </tr>
      `;
    })
    .join("");
}

function formatRowSelectorBrief(pk) {
  const norm = normalizeRowSelector(pk);
  if (norm.mode === "empty") return "[]";
  if (norm.mode === "all") return "[*]";
  if (norm.pks.length === 1) {
    return Object.entries(norm.pks[0])
      .map(([k, v]) => `${k}=${v}`)
      .join(",");
  }
  return `[${norm.pks.length}]`;
}

function renderEventsWatchedTable(bindings) {
  const tbody = $("#eventsWatchedBody");
  if (!bindings.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">${escHtml(I18N.t("events.emptyWatched"))}</td></tr>`;
    return;
  }
  tbody.innerHTML = bindings
    .map((b) => {
      const pkTxt = formatRowSelectorBrief(b.pk);
      return `
        <tr>
          <td class="col-code mono">${escHtml(b.code)}</td>
          <td class="col-var mono">${escHtml(b.var_name)}</td>
          <td class="col-db mono">${escHtml(b.db_path)}</td>
          <td class="col-tbl mono">${escHtml(b.table_name)}</td>
          <td class="col-col mono">${escHtml(b.column_name)}</td>
          <td class="col-pk mono">${escHtml(pkTxt)}</td>
        </tr>
      `;
    })
    .join("");
}

async function fireManualEvent() {
  const val = $("#eventPresetSelect")?.value || "";
  if (!val) return;
  const cascade = Boolean($("#chkEventCascade")?.checked);
  const writeBack = canEdit() && Boolean($("#chkEventWriteBack")?.checked);
  const body = { source: "api_event", cascade, write_back: writeBack };
  if (val.startsWith("pt::")) {
    const [, db_path, table_name, column_name] = val.split("::");
    body.points = [{ db_path, table_name, column_name }];
  } else if (val.startsWith("code::")) {
    body.formula_codes = [val.slice(6)];
  }
  try {
    const res = await apiFetch("/api/events/trigger", {
      method: "POST",
      body: JSON.stringify(body),
    });
    toast(
      I18N.t("events.firedToast", {
        total: res.total,
        ok: res.succeeded,
        w: res.written,
      }),
      res.failed > 0 ? "warn" : "ok"
    );
    await refreshEventsModal();
    if (state.view === "monitor") await refreshMonitor();
    else if (state.view === "dashboard") await refreshDashboard();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function toggleEventWatch() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const curEnabled = Boolean(
    (state.events.data && state.events.data.event_watch && state.events.data.event_watch.enabled) ||
      (state.meta.scheduler && state.meta.scheduler.event_watch && state.meta.scheduler.event_watch.enabled)
  );
  try {
    const url = curEnabled ? "/api/events/watch/stop" : "/api/events/watch/start";
    const sched = await apiFetch(url, { method: "POST" });
    state.meta.scheduler = sched;
    updateSchedulerUi(sched);
    await refreshEventsModal();
    toast(
      I18N.t("events.watchToggled", {
        state: I18N.t(sched.event_watch?.enabled ? "events.watchOn" : "events.watchOff"),
      }),
      "ok"
    );
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- 5. 常用公式模板库 ---------------- */

async function openTemplatesModal() {
  $("#templatesModal")?.classList.remove("hidden");
  applyReadonlyGuards();
  await refreshTemplatesModal();
}

function closeTemplatesModal() {
  $("#templatesModal")?.classList.add("hidden");
}

async function refreshTemplatesModal() {
  const category = $("#tplCategoryFilter")?.value || "";
  const search = ($("#tplSearchInput")?.value || "").trim();
  const qs = new URLSearchParams();
  if (category && category !== "all") qs.set("category", category);
  if (search) qs.set("search", search);
  try {
    const res = await apiFetch(`/api/templates?${qs.toString()}`);
    state.templates.items = res.items || [];
    state.templates.categories = res.categories || [];
    $("#tplCountTag").textContent = String(state.templates.items.length);

    const catSel = $("#tplCategoryFilter");
    if (catSel) {
      const prev = catSel.value || "all";
      const opts = [`<option value="all">${escHtml(I18N.t("tpl.allCategories"))}</option>`];
      state.templates.categories.forEach((c) => {
        opts.push(`<option value="${escHtml(c)}">${escHtml(c)}</option>`);
      });
      catSel.innerHTML = opts.join("");
      catSel.value = Array.from(catSel.options).some((o) => o.value === prev) ? prev : "all";
    }

    renderTemplateList();
    const exists = state.templates.items.some((x) => x.template_id === state.templates.selectedId);
    const first = exists
      ? state.templates.items.find((x) => x.template_id === state.templates.selectedId)
      : state.templates.items[0];
    selectTemplate(first ? first.template_id : null);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderTemplateList() {
  const box = $("#tplList");
  const items = state.templates.items || [];
  if (!items.length) {
    box.innerHTML = `<div class="diff-empty">${escHtml(I18N.t("tpl.empty"))}</div>`;
    return;
  }
  box.innerHTML = items
    .map((t) => {
      const active = t.template_id === state.templates.selectedId;
      const badge = t.is_builtin
        ? `<span class="badge badge-ok">${escHtml(I18N.t("tpl.builtin"))}</span>`
        : `<span class="badge badge-warn">${escHtml(I18N.t("tpl.custom"))}</span>`;
      return `
        <button type="button" class="tpl-item ${active ? "is-active" : ""}" data-tpl-id="${t.template_id}">
          <div class="tpl-item-top">
            <span class="tpl-item-name">${escHtml(t.name)}</span>
            ${badge}
          </div>
          <div class="tpl-item-meta">
            <span>${escHtml(t.category)}</span>
            <span class="mono">${escHtml(t.target_app)} · ${(t.operands || []).length} vars</span>
          </div>
        </button>
      `;
    })
    .join("");
}

function selectTemplate(templateId) {
  state.templates.selectedId = templateId;
  renderTemplateList();
  const tpl = (state.templates.items || []).find((x) => x.template_id === templateId);
  const delBtn = $("#btnDeleteTemplate");
  if (!tpl) {
    $("#tplDetailTitle").textContent = "—";
    $("#tplDetailMeta").textContent = "—";
    $("#tplDetailDesc").textContent = "";
    $("#tplDetailCode").textContent = "—";
    $("#tplVarsBody").innerHTML = `<tr><td colspan="4" class="empty-cell">—</td></tr>`;
    delBtn?.classList.add("hidden");
    return;
  }
  $("#tplDetailTitle").textContent = tpl.name;
  $("#tplDetailMeta").textContent = `${tpl.category} · ${tpl.target_app} · ${tpl.update_type === 2 ? "event" : `${tpl.update_time}s`}`;
  $("#tplDetailDesc").textContent = tpl.description || "";
  $("#tplDetailCode").textContent = tpl.formula_string || "";
  if (delBtn) {
    delBtn.classList.toggle("hidden", Boolean(tpl.is_builtin));
    delBtn.disabled = !canEdit();
  }
  const ops = tpl.operands || [];
  $("#tplVarsBody").innerHTML = ops.length
    ? ops
        .map((op) => {
          const pkMode = op.pk && op.pk.mode === "all" ? "[*] 整列" : "单行/多行";
          const defVal = op.default_value !== null && op.default_value !== undefined ? String(op.default_value) : "—";
          return `
            <tr>
              <td class="col-var mono"><strong>${escHtml(op.var_name)}</strong></td>
              <td class="col-role"><span class="badge ${roleBadgeClass(op.role)}">${escHtml(roleLabel(op.role))}</span></td>
              <td class="col-pk mono">${escHtml(pkMode)}</td>
              <td class="col-def num mono">${escHtml(defVal)}</td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="4" class="empty-cell">—</td></tr>`;
}

function fillCurrentDraftFromTemplate() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const tpl = (state.templates.items || []).find((x) => x.template_id === state.templates.selectedId);
  if (!tpl) return;
  if (!state.draft) {
    applyTemplateAsNewFormula();
    return;
  }
  state.draft.formula_string = tpl.formula_string;
  state.draft.sync_qual_time = Boolean(tpl.sync_qual_time);
  state.draft.operands = (tpl.operands || []).map((op, idx) => ({
    slot_index: idx + 1,
    var_name: op.var_name,
    role: op.role || "read",
    db_path: "",
    table_name: "",
    pk: op.pk ? JSON.parse(JSON.stringify(op.pk)) : {},
    column_name: "",
    display_name: "",
    default_value: op.default_value ?? null,
  }));
  state.draft.val_num = state.draft.operands.length;
  state.varRenameOrigin = {};
  state.draft.operands.forEach((op) => {
    state.varRenameOrigin[op.slot_index] = op.var_name;
  });
  markDirty(true);
  renderEditor();
  closeTemplatesModal();
  toast(I18N.t("tpl.filledDraft", { name: tpl.name }), "ok");
}

async function applyTemplateAsNewFormula() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const tpl = (state.templates.items || []).find((x) => x.template_id === state.templates.selectedId);
  if (!tpl) return;
  try {
    const created = await apiFetch(`/api/templates/${tpl.template_id}/apply`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    closeTemplatesModal();
    if (state.view !== "definitions") switchView("definitions");
    state.isDirty = false;
    await refreshDefinitionsData(false);
    selectFormula(created.id, true);
    toast(I18N.t("tpl.appliedNew", { code: created.code }), "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

function deleteSelectedTemplate() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const tpl = (state.templates.items || []).find((x) => x.template_id === state.templates.selectedId);
  if (!tpl || tpl.is_builtin) return;
  openConfirm(I18N.t("tpl.confirmDelete", { name: tpl.name }), async () => {
    try {
      await apiFetch(`/api/templates/${tpl.template_id}`, { method: "DELETE" });
      state.templates.selectedId = null;
      toast(I18N.t("tpl.deletedToast"), "ok");
      await refreshTemplatesModal();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

function openSaveTemplateModal() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  if (!state.draft) {
    toast(I18N.t("tpl.selectFirst"), "warn");
    return;
  }
  $("#saveTplNameInput").value = state.draft.name || state.draft.code || "";
  $("#saveTplCatInput").value =
    (state.types.find((t) => t.type_id === state.draft.formula_type)?.name) || "自定义模板";
  $("#saveTplDescInput").value = state.draft.description || "";
  $("#saveTemplateModal")?.classList.remove("hidden");
  setTimeout(() => $("#saveTplNameInput")?.focus(), 40);
}

function closeSaveTemplateModal() {
  $("#saveTemplateModal")?.classList.add("hidden");
}

async function confirmSaveCurrentAsTemplate() {
  if (!canEdit() || !state.draft) return;
  const name = ($("#saveTplNameInput")?.value || "").trim();
  if (!name) return;
  try {
    const payload = {
      name,
      category: ($("#saveTplCatInput")?.value || "自定义模板").trim() || "自定义模板",
      target_app: state.draft.target_app || "scada",
      update_type: Number(state.draft.update_type || 1),
      update_time: Number(state.draft.update_time || 5),
      compute_order: Number(state.draft.compute_order || 50),
      sync_qual_time: Boolean(state.draft.sync_qual_time),
      formula_string: state.draft.formula_string || "",
      description: ($("#saveTplDescInput")?.value || "").trim(),
      operands: (state.draft.operands || []).map((op) => ({
        slot_index: op.slot_index,
        var_name: op.var_name,
        role: op.role,
        pk: op.pk || {},
        default_value: op.default_value,
      })),
    };
    const created = await apiFetch("/api/templates", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    closeSaveTemplateModal();
    toast(I18N.t("tpl.savedToast", { name: created.name }), "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- 6. 完整操作审计与报表导出 ---------------- */

async function openAuditModal() {
  $("#auditModal")?.classList.remove("hidden");
  await refreshAuditLogs();
}

function closeAuditModal() {
  $("#auditModal")?.classList.add("hidden");
}

function buildAuditQueryParams() {
  const qs = new URLSearchParams();
  const s = ($("#auditStartInput")?.value || "").trim();
  const e = ($("#auditEndInput")?.value || "").trim();
  const act = $("#auditActionFilter")?.value || "";
  const actor = $("#auditActorFilter")?.value || "";
  const kw = ($("#auditSearchInput")?.value || "").trim();
  if (s) qs.set("start_time", s);
  if (e) qs.set("end_time", e);
  if (act && act !== "all") qs.set("action", act);
  if (actor && actor !== "all") qs.set("actor", actor);
  if (kw) qs.set("search", kw);
  return qs;
}

async function refreshAuditLogs() {
  try {
    const qs = buildAuditQueryParams();
    qs.set("limit", "200");
    const res = await apiFetch(`/api/audit/logs?${qs.toString()}`);
    state.audit.data = res;
    $("#auditTotalTag").textContent = String(res.total ?? (res.items || []).length);

    const actSel = $("#auditActionFilter");
    if (actSel) {
      const prev = actSel.value || "all";
      const opts = [`<option value="all">${escHtml(I18N.t("audit.allActions"))}</option>`];
      (res.actions || []).forEach((a) => opts.push(`<option value="${escHtml(a)}">${escHtml(a)}</option>`));
      actSel.innerHTML = opts.join("");
      actSel.value = Array.from(actSel.options).some((o) => o.value === prev) ? prev : "all";
    }
    const actorSel = $("#auditActorFilter");
    if (actorSel) {
      const prev = actorSel.value || "all";
      const opts = [`<option value="all">${escHtml(I18N.t("audit.allActors"))}</option>`];
      (res.actors || []).forEach((u) => opts.push(`<option value="${escHtml(u)}">${escHtml(u)}</option>`));
      actorSel.innerHTML = opts.join("");
      actorSel.value = Array.from(actorSel.options).some((o) => o.value === prev) ? prev : "all";
    }
    renderAuditTable(res.items || []);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderAuditTable(items) {
  const tbody = $("#auditTableBody");
  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">${escHtml(I18N.t("audit.empty"))}</td></tr>`;
    return;
  }
  tbody.innerHTML = items
    .map((it) => {
      const stCls = it.status === "ok" ? "badge-ok" : "badge-danger";
      const targetTxt = it.target_name || (it.target_id ? `${it.target_type}#${it.target_id}` : it.target_type || "—");
      const detailTxt = it.detail && Object.keys(it.detail).length ? JSON.stringify(it.detail) : "—";
      return `
        <tr>
          <td class="col-time mono">${escHtml(fmtTimeShort(it.created_at))}</td>
          <td class="col-app mono">${escHtml(it.actor)}</td>
          <td class="col-role"><span class="badge ${it.role === "engineer" ? "badge-ok" : "badge-warn"}">${escHtml(it.role)}</span></td>
          <td class="col-code mono">${escHtml(it.action)}</td>
          <td class="col-name" title="${escHtml(targetTxt)}">${escHtml(targetTxt)}</td>
          <td class="col-st"><span class="badge ${stCls}">${escHtml(it.status)}</span></td>
          <td class="col-app mono">${escHtml(it.client_ip || "—")}</td>
          <td class="audit-detail-cell mono" title="${escHtml(detailTxt)}">${escHtml(detailTxt)}</td>
        </tr>
      `;
    })
    .join("");
}

function exportAuditReport(format) {
  const qs = buildAuditQueryParams();
  const fmt = format === "json" ? "json" : "csv";
  qs.set("format", fmt);
  const url = `/api/audit/export?${qs.toString()}`;
  const filename = `formula_audit_${new Date().toISOString().slice(0, 10)}.${fmt}`;
  if (typeof window.scadaExportFile === "function") {
    void window.scadaExportFile({
      title: `导出审计日志 (${fmt.toUpperCase()})`,
      filename,
      url,
      mime: fmt === "json" ? "application/json;charset=utf-8" : "text/csv;charset=utf-8",
    });
    return;
  }
  window.open(url, "_blank");
}

/* ---------------- 7. 消息总线直连 (MQTT / Redis / Kafka) ---------------- */

function switchBusProtocolForm(proto) {
  const p = proto === "redis" || proto === "kafka" ? proto : "mqtt";
  $("#busCfgMqtt")?.classList.toggle("hidden", p !== "mqtt");
  $("#busCfgRedis")?.classList.toggle("hidden", p !== "redis");
  $("#busCfgKafka")?.classList.toggle("hidden", p !== "kafka");

  const drivers = state.bus.status?.drivers || {};
  const drv = drivers[p];
  const drvBadge = $("#busDriverBadge");
  if (drvBadge && drv) {
    drvBadge.textContent = drv.installed
      ? `${p.toUpperCase()} ${I18N.t("bus.driverOk")}`
      : `${p.toUpperCase()} ${I18N.t("bus.driverMissing")} (${drv.install_hint})`;
    drvBadge.className = `badge ${drv.installed ? "badge-ok" : "badge-warn"}`;
  }
}

function renderBusStatus(bus) {
  if (!bus) return;
  state.bus.status = bus;
  const cfg = bus.config || {};
  const proto = cfg.protocol || "mqtt";
  const protoSel = $("#busProtocolSelect");
  if (protoSel && document.activeElement !== protoSel) protoSel.value = proto;
  if ($("#chkBusAutoStart")) $("#chkBusAutoStart").checked = Boolean(cfg.auto_start);
  if ($("#chkBusCascade")) $("#chkBusCascade").checked = Boolean(cfg.cascade ?? true);
  if ($("#chkBusWriteBack")) $("#chkBusWriteBack").checked = canEdit() && Boolean(cfg.write_back ?? true);

  // 填充各协议参数（不打断正在输入的焦点框）
  const setVal = (sel, val) => {
    const el = $(sel);
    if (el && document.activeElement !== el) el.value = val ?? "";
  };
  const m = cfg.mqtt || {};
  setVal("#busMqttHost", m.host || "127.0.0.1");
  setVal("#busMqttPort", m.port ?? 1883);
  setVal("#busMqttTopic", m.topic || "formula/events/#");
  setVal("#busMqttClientId", m.client_id || "formula-studio-sub");
  setVal("#busMqttUser", m.username || "");
  setVal("#busMqttPass", m.password || "");
  setVal("#busMqttQos", String(m.qos ?? 0));

  const r = cfg.redis || {};
  setVal("#busRedisHost", r.host || "127.0.0.1");
  setVal("#busRedisPort", r.port ?? 6379);
  setVal("#busRedisDb", r.db ?? 0);
  setVal("#busRedisChannel", r.channel || "formula:events");
  setVal("#busRedisPass", r.password || "");

  const k = cfg.kafka || {};
  setVal("#busKafkaServers", k.bootstrap_servers || "127.0.0.1:9092");
  setVal("#busKafkaTopic", k.topic || "formula-events");
  setVal("#busKafkaGroup", k.group_id || "formula-studio-group");

  switchBusProtocolForm(protoSel ? protoSel.value : proto);

  const connBadge = $("#busConnBadge");
  if (connBadge) {
    if (bus.connected) {
      connBadge.textContent = I18N.t("bus.connected");
      connBadge.className = "badge badge-ok";
    } else if (bus.running) {
      connBadge.textContent = I18N.t("bus.running");
      connBadge.className = "badge badge-warn";
    } else {
      connBadge.textContent = I18N.t("bus.stopped");
      connBadge.className = "badge badge-muted";
    }
  }
  const toggleBtn = $("#btnToggleBusRun");
  if (toggleBtn) {
    const busTitle = I18N.t(bus.running ? "bus.stop" : "bus.start");
    toggleBtn.title = busTitle;
    toggleBtn.setAttribute("aria-label", busTitle);
    toggleBtn.classList.toggle("btn-danger-ghost", Boolean(bus.running));
    toggleBtn.classList.toggle("btn-primary", !bus.running);
    const runIcon = $("#busRunIcon");
    if (runIcon) {
      runIcon.innerHTML = bus.running
        ? '<rect x="6" y="6" width="12" height="12" rx="1.5" fill="currentColor"/>'
        : '<polygon points="6 4 20 12 6 20 6 4"/>';
    }
  }
  const statsEl = $("#busStatsBar");
  if (statsEl) {
    const parts = [
      `RX ${bus.received_count ?? 0}`,
      `Triggered ${bus.triggered_count ?? 0}`,
      `Err ${bus.error_count ?? 0}`,
      `Last ${bus.last_message_at ? fmtTimeShort(bus.last_message_at) : "—"}`,
    ];
    if (bus.last_error) parts.push(`Error: ${bus.last_error}`);
    statsEl.textContent = parts.join(" · ");
    statsEl.classList.toggle("is-err", Boolean(bus.last_error));
  }
}

function collectBusConfigPayload() {
  return {
    protocol: $("#busProtocolSelect")?.value || "mqtt",
    auto_start: Boolean($("#chkBusAutoStart")?.checked),
    cascade: Boolean($("#chkBusCascade")?.checked),
    write_back: Boolean($("#chkBusWriteBack")?.checked),
    mqtt: {
      host: ($("#busMqttHost")?.value || "127.0.0.1").trim(),
      port: Number($("#busMqttPort")?.value || 1883),
      topic: ($("#busMqttTopic")?.value || "formula/events/#").trim(),
      client_id: ($("#busMqttClientId")?.value || "formula-studio-sub").trim(),
      username: $("#busMqttUser")?.value || "",
      password: $("#busMqttPass")?.value || "",
      qos: Number($("#busMqttQos")?.value || 0),
    },
    redis: {
      host: ($("#busRedisHost")?.value || "127.0.0.1").trim(),
      port: Number($("#busRedisPort")?.value || 6379),
      db: Number($("#busRedisDb")?.value || 0),
      channel: ($("#busRedisChannel")?.value || "formula:events").trim(),
      password: $("#busRedisPass")?.value || "",
    },
    kafka: {
      bootstrap_servers: ($("#busKafkaServers")?.value || "127.0.0.1:9092").trim(),
      topic: ($("#busKafkaTopic")?.value || "formula-events").trim(),
      group_id: ($("#busKafkaGroup")?.value || "formula-studio-group").trim(),
    },
  };
}

async function saveBusConfig() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  try {
    const res = await apiFetch("/api/events/bus/config", {
      method: "PUT",
      body: JSON.stringify(collectBusConfigPayload()),
    });
    renderBusStatus(res);
    toast(I18N.t("bus.configSaved"), "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function toggleBusRun() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const running = Boolean(state.bus.status?.running);
  try {
    if (!running) {
      await apiFetch("/api/events/bus/config", {
        method: "PUT",
        body: JSON.stringify(collectBusConfigPayload()),
      });
      const proto = $("#busProtocolSelect")?.value || "mqtt";
      const res = await apiFetch("/api/events/bus/start", {
        method: "POST",
        body: JSON.stringify({ protocol: proto }),
      });
      renderBusStatus(res);
      toast(I18N.t("bus.started", { proto: proto.toUpperCase() }), "ok");
    } else {
      const res = await apiFetch("/api/events/bus/stop", { method: "POST" });
      renderBusStatus(res);
      toast(I18N.t("bus.stoppedToast"), "info");
    }
  } catch (err) {
    toast(err.message, "error");
  }
}

function fillBusSamplePayload() {
  const watched = state.events.data?.watched_bindings || [];
  let sample;
  if (watched.length) {
    const b = watched[0];
    sample = {
      db_path: b.db_path,
      table_name: b.table_name,
      column_name: b.column_name,
      cascade: true,
    };
  } else {
    const first = (state.formulas || []).find((f) => f.enabled) || state.formulas[0];
    sample = first
      ? { formula_codes: [first.code], cascade: true }
      : { db_path: "realtime/scada/analog.db", table_name: "meas_analog", column_name: "value" };
  }
  const ta = $("#busSimPayload");
  if (ta) ta.value = JSON.stringify(sample, null, 2);
}

async function simulateBusMessage() {
  const raw = ($("#busSimPayload")?.value || "").trim();
  if (!raw) {
    fillBusSamplePayload();
  }
  const text = ($("#busSimPayload")?.value || "").trim();
  const proto = $("#busProtocolSelect")?.value || "mqtt";
  const writeBack = canEdit() && Boolean($("#chkBusWriteBack")?.checked);
  try {
    const res = await apiFetch("/api/events/bus/simulate", {
      method: "POST",
      body: JSON.stringify({ payload: text, protocol: proto, write_back: writeBack }),
    });
    if (res.bus) renderBusStatus(res.bus);
    toast(
      I18N.t("bus.simSent", { total: res.total, ok: res.succeeded, w: res.written }),
      res.failed > 0 ? "warn" : "ok"
    );
    await refreshEventsModal();
    if (state.view === "monitor") await refreshMonitor();
    else if (state.view === "dashboard") await refreshDashboard();
  } catch (err) {
    toast(err.message, "error");
  }
}

function bindAdvancedFeatureEvents() {
  // 角色权限与只读值班锁
  $("#btnAuthRole")?.addEventListener("click", openAuthModal);
  $("#btnCloseAuth")?.addEventListener("click", closeAuthModal);
  $("#btnLockViewerMode")?.addEventListener("click", lockToViewerMode);
  $("#authLoginForm")?.addEventListener("submit", submitAuthLogin);
  $("#btnChangePwd")?.addEventListener("click", submitChangePassword);

  // 版本历史与代码对比回滚
  $("#btnFormulaVersions")?.addEventListener("click", () => openVersionsModal());
  $("#btnMonVersions")?.addEventListener("click", () => openVersionsModal(state.monSelectedId));
  $("#btnCloseVersions")?.addEventListener("click", closeVersionsModal);
  $("#versionsList")?.addEventListener("click", (e) => {
    const item = e.target.closest("[data-ver-id]");
    if (item) selectFormulaVersion(Number(item.dataset.verId));
  });
  $("#btnRollbackVersion")?.addEventListener("click", triggerRollbackSelectedVersion);

  // 性能排行与慢告警阈值
  $("#btnOpenPerf")?.addEventListener("click", openPerfModal);
  $("#dashEnvSlowBtn")?.addEventListener("click", openPerfModal);
  $("#kpiAvgMs")?.closest(".kpi-item")?.addEventListener("click", openPerfModal);
  $("#btnClosePerf")?.addEventListener("click", closePerfModal);
  $("#btnRefreshPerf")?.addEventListener("click", refreshPerfModal);
  $("#perfSortSelect")?.addEventListener("change", refreshPerfModal);
  $("#btnSavePerfThreshold")?.addEventListener("click", savePerfThreshold);
  $("#perfTableBody")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-perf-edit]");
    if (!btn) return;
    const fid = Number(btn.dataset.perfEdit);
    closePerfModal();
    if (state.view !== "definitions") switchView("definitions");
    selectFormula(fid, true);
  });

  // 事件触发驱动、测点变位监听与消息总线直连
  $("#btnOpenEvents")?.addEventListener("click", openEventsModal);
  $("#dashEnvWatchBtn")?.addEventListener("click", openEventsModal);
  $("#btnCloseEvents")?.addEventListener("click", closeEventsModal);
  $("#btnRefreshEvents")?.addEventListener("click", refreshEventsModal);
  $("#btnToggleEventWatch")?.addEventListener("click", toggleEventWatch);
  $("#btnFireEventNow")?.addEventListener("click", fireManualEvent);
  $$("[data-event-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchEventTab(btn.dataset.eventTab));
  });
  $("#busProtocolSelect")?.addEventListener("change", (e) => switchBusProtocolForm(e.target.value));
  $("#btnSaveBusConfig")?.addEventListener("click", saveBusConfig);
  $("#btnToggleBusRun")?.addEventListener("click", toggleBusRun);
  $("#btnBusFillSample")?.addEventListener("click", fillBusSamplePayload);
  $("#btnBusSimulate")?.addEventListener("click", simulateBusMessage);

  // 常用公式模板库
  let tplSearchTimer = null;
  $("#btnOpenTemplates")?.addEventListener("click", openTemplatesModal);
  $("#btnCloseTemplates")?.addEventListener("click", closeTemplatesModal);
  $("#tplCategoryFilter")?.addEventListener("change", refreshTemplatesModal);
  $("#tplSearchInput")?.addEventListener("input", () => {
    clearTimeout(tplSearchTimer);
    tplSearchTimer = setTimeout(refreshTemplatesModal, 180);
  });
  $("#tplList")?.addEventListener("click", (e) => {
    const item = e.target.closest("[data-tpl-id]");
    if (item) selectTemplate(Number(item.dataset.tplId));
  });
  $("#btnFillDraftTemplate")?.addEventListener("click", fillCurrentDraftFromTemplate);
  $("#btnApplyNewTemplate")?.addEventListener("click", applyTemplateAsNewFormula);
  $("#btnDeleteTemplate")?.addEventListener("click", deleteSelectedTemplate);
  $("#btnSaveAsTemplate")?.addEventListener("click", openSaveTemplateModal);
  $("#btnCloseSaveTpl")?.addEventListener("click", closeSaveTemplateModal);
  $("#btnCancelSaveTpl")?.addEventListener("click", closeSaveTemplateModal);
  $("#btnConfirmSaveTpl")?.addEventListener("click", confirmSaveCurrentAsTemplate);

  // 操作审计日志与报表导出
  $("#btnOpenAudit")?.addEventListener("click", openAuditModal);
  $("#btnCloseAudit")?.addEventListener("click", closeAuditModal);
  $("#btnRefreshAudit")?.addEventListener("click", refreshAuditLogs);
  $("#btnQueryAudit")?.addEventListener("click", refreshAuditLogs);
  $("#auditActionFilter")?.addEventListener("change", refreshAuditLogs);
  $("#auditActorFilter")?.addEventListener("change", refreshAuditLogs);
  $("#auditSearchInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") refreshAuditLogs();
  });
  $("#btnExportAuditCsv")?.addEventListener("click", () => exportAuditReport("csv"));
  $("#btnExportAuditJson")?.addEventListener("click", () => exportAuditReport("json"));

  // DeepSeek + Agent Harness AI 助手弹窗（窗口可调/历史侧栏/独立结果页/指令排队与实时插入）
  initAiConsoleUi();

  // 快捷键 Ctrl+K 唤起 AI 助手，Alt+1/2/S/←/→ 切页翻阅，ESC 快速关闭弹窗
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if ($("#aiModal")?.classList.contains("hidden")) openAiModal();
      else closeAiModal();
      return;
    }
    if (!$("#aiModal")?.classList.contains("hidden") && e.altKey && !e.ctrlKey && !e.metaKey) {
      if (e.key === "1") { e.preventDefault(); switchAiTab("log"); return; }
      if (e.key === "2") { e.preventDefault(); switchAiTab("result"); return; }
      if (e.key.toLowerCase() === "s") {
        e.preventDefault();
        switchAiTab(state.ai.activeTab === "split" ? "result" : "split");
        return;
      }
      if (e.key === "ArrowLeft") { e.preventDefault(); stepAiResultTurn(-1); return; }
      if (e.key === "ArrowRight") { e.preventDefault(); stepAiResultTurn(1); return; }
    }
    if (e.key !== "Escape") return;
    if (!$("#aiSbContextMenu")?.classList.contains("hidden")) {
      closeAiSbContextMenu();
      return;
    }
    if (!$("#confirmModal")?.classList.contains("hidden")) return;
    if (!$("#aiModal")?.classList.contains("hidden")) closeAiModal();
    else if (!$("#saveTemplateModal")?.classList.contains("hidden")) closeSaveTemplateModal();
    else if (!$("#templatesModal")?.classList.contains("hidden")) closeTemplatesModal();
    else if (!$("#auditModal")?.classList.contains("hidden")) closeAuditModal();
    else if (!$("#versionsModal")?.classList.contains("hidden")) closeVersionsModal();
    else if (!$("#perfModal")?.classList.contains("hidden")) closePerfModal();
    else if (!$("#eventsModal")?.classList.contains("hidden")) closeEventsModal();
    else if (!$("#authModal")?.classList.contains("hidden")) closeAuthModal();
  });
}

/* ---------------- 8. DeepSeek + Agent Harness AI 助手控制台 ---------------- */

const AI_LS_CLIENT_ID = "formula_ai_client_id_v1";
const AI_LS_WIN_RECT = "formula_ai_win_rect_v1";
const AI_LS_SB_OPEN = "formula_ai_sb_open_v1";
const AI_LS_SB_MODE = "formula_ai_sb_mode_v1";
const AI_LS_SB_W = "formula_ai_sb_w_v1";
const AI_LS_SPLIT_W = "formula_ai_split_w_v1";

function getAiClientId() {
  let cid = localStorage.getItem(AI_LS_CLIENT_ID);
  if (!cid || !/^cli_[a-z0-9]{6,20}$/i.test(cid)) {
    const arr = new Uint8Array(5);
    if (window.crypto?.getRandomValues) window.crypto.getRandomValues(arr);
    else arr.forEach((_, i) => (arr[i] = Math.floor(Math.random() * 256)));
    cid = "cli_" + Array.from(arr).map((b) => b.toString(16).padStart(2, "0")).join("");
    localStorage.setItem(AI_LS_CLIENT_ID, cid);
  }
  return cid;
}

function rotateAiClientId() {
  const arr = new Uint8Array(5);
  if (window.crypto?.getRandomValues) window.crypto.getRandomValues(arr);
  else arr.forEach((_, i) => (arr[i] = Math.floor(Math.random() * 256)));
  const next = "cli_" + Array.from(arr).map((b) => b.toString(16).padStart(2, "0")).join("");
  localStorage.setItem(AI_LS_CLIENT_ID, next);
  updateAiClientIdPill();
  state.ai.currentSessionId = null;
  state.ai.selectedTurnId = null;
  state.ai.currentResult = null;
  refreshAiConfigAndSessions();
  toast(I18N.t("ai.newClientId"), "ok");
}

function updateAiClientIdPill() {
  const pill = $("#btnAiClientId");
  if (!pill) return;
  pill.textContent = getAiClientId();
}

async function aiApiFetch(url, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    "X-AI-Client-Id": getAiClientId(),
    ...(options.headers || {}),
  };
  return apiFetch(url, { ...options, headers });
}

function aiRiskMeta(level) {
  if (level === "high_control") return { cls: "badge-danger", label: I18N.t("ai.riskHighControl") };
  if (level === "high_write") return { cls: "badge-danger", label: I18N.t("ai.riskHighWrite") };
  if (level === "write") return { cls: "badge-warn", label: I18N.t("ai.riskWrite") };
  return { cls: "badge-ok", label: I18N.t("ai.riskRead") };
}

function collectAiUiContext() {
  const ctx = { view: state.view };
  if (state.view === "monitor" && state.monSelectedId) {
    ctx.selected_formula_id = state.monSelectedId;
  } else if (state.selectedFormulaId) {
    ctx.selected_formula_id = state.selectedFormulaId;
  }
  if (state.draft && state.draft.formula_string) {
    ctx.draft_code = state.draft.formula_string;
  }
  return ctx;
}

function updateAiContextBadge() {
  const el = $("#aiCtxTag");
  if (!el) return;
  const ctx = collectAiUiContext();
  const f =
    ctx.selected_formula_id &&
    (state.formulas.find((x) => x.id === ctx.selected_formula_id) ||
      (state.monitorData.formulas || []).find((x) => x.id === ctx.selected_formula_id));
  el.textContent = f ? `${ctx.view} · ${f.code}` : `${ctx.view} · ${state.formulas.length}F`;
}

async function aiCopyText(text, btnEl = null) {
  const s = String(text ?? "");
  if (!s) return false;
  const ok = await safeCopyText(s);
  if (ok) {
    if (btnEl && !btnEl.classList.contains("btn-icon-only")) {
      const orig = btnEl.dataset.origLabel || btnEl.textContent;
      btnEl.dataset.origLabel = orig;
      btnEl.textContent = I18N.t("ai.copied");
      clearTimeout(btnEl._cpTimer);
      btnEl._cpTimer = setTimeout(() => {
        btnEl.textContent = orig;
      }, 1300);
    } else {
      toast(I18N.t("ai.copied"), "ok");
    }
  }
  return ok;
}

function aiDownloadBlob(blob, filename) {
  if (typeof window.scadaExportFile === "function") {
    void window.scadaExportFile({ title: "导出 AI 内容", filename, blob, mime: blob?.type || "application/octet-stream" });
    return;
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

/* ---- 8A. 主画面主题同步到结果页 HTML iframe ---- */

function buildAiHostThemePayload() {
  const cs = getComputedStyle(document.documentElement);
  const g = (name, fb = "") => (cs.getPropertyValue(name) || "").trim() || fb;
  const theme = document.documentElement.getAttribute("data-theme") || "celestial-aurora";
  const isLight = (document.documentElement.getAttribute("data-color-scheme") || "dark") === "light";
  const bgCanvas = g("--bg-canvas", isLight ? "#F8FAFC" : "#0B1024");
  const bgSurface = g("--bg-surface", isLight ? "#FFFFFF" : "#131B38");
  const bgSolid = g("--bg-solid", bgSurface);
  const bgSubtle = g("--bg-subtle", isLight ? "#F1F5F9" : "#1C284E");
  const textPrimary = g("--text-primary", isLight ? "#0F172A" : "#F1F6FF");
  const textSecondary = g("--text-secondary", isLight ? "#475569" : "#A6B8DC");
  const textTertiary = g("--text-tertiary", textSecondary);
  const accent = g("--accent", "#7DD3FC");
  const accentSoft = g("--accent-soft", "rgba(125,211,252,0.15)");
  const accentContrast = g("--accent-contrast", isLight ? "#FFFFFF" : "#0B1228");
  const ok = g("--ok", "#6EE7B7");
  const warn = g("--warn", "#FCD34D");
  const danger = g("--danger", "#FDA4AF");
  const border = g("--border", isLight ? "1px solid #E2E8F0" : "1px solid rgba(196,220,255,0.16)");
  const borderColor = g("--border-color", isLight ? "#CBD5E1" : "rgba(196,220,255,0.16)");
  const fontSans = g("--font-sans", '"Inter", "Segoe UI", "PingFang SC", sans-serif');
  const fontMono = g("--font-mono", '"JetBrains Mono", Consolas, monospace');

  const cssText = `
    :root, html, html[data-theme] {
      color-scheme: ${isLight ? "light" : "dark"} !important;
      --font-sans: ${fontSans} !important;
      --font-mono: ${fontMono} !important;
      --bg-canvas: ${bgCanvas} !important;
      --bg-surface: ${bgSurface} !important;
      --bg-solid: ${bgSolid} !important;
      --bg-subtle: ${bgSubtle} !important;
      --bg: ${bgCanvas} !important;
      --surface: ${bgSurface} !important;
      --card: ${bgSurface} !important;
      --text-primary: ${textPrimary} !important;
      --text-secondary: ${textSecondary} !important;
      --text-tertiary: ${textTertiary} !important;
      --text: ${textPrimary} !important;
      --muted: ${textSecondary} !important;
      --accent: ${accent} !important;
      --accent-soft: ${accentSoft} !important;
      --accent-contrast: ${accentContrast} !important;
      --ok: ${ok} !important;
      --warn: ${warn} !important;
      --danger: ${danger} !important;
      --border: ${border} !important;
      --border-color: ${borderColor} !important;
    }
    html, body {
      background: ${bgCanvas} !important;
      color: ${textPrimary} !important;
      font-family: ${fontSans} !important;
    }
  `;
  return { type: "fs-ai-theme-sync", theme, isLight, cssText };
}

function injectThemeIntoAiHtml(rawHtml) {
  const payload = buildAiHostThemePayload();
  const styleTag = `<style id="__fs_ai_theme_style__">${payload.cssText}</style>`;
  const bridge =
    `<script id="__fs_ai_theme_bridge__">(function(){` +
    `function applyHost(d){if(!d||d.type!=="fs-ai-theme-sync")return;` +
    `document.documentElement.setAttribute("data-theme",d.theme);` +
    `var st=document.getElementById("__fs_ai_theme_style__");` +
    `if(!st){st=document.createElement("style");st.id="__fs_ai_theme_style__";(document.head||document.documentElement).appendChild(st);}` +
    `st.textContent=d.cssText;}` +
    `window.addEventListener("message",function(e){applyHost(e.data);});` +
    `})();<` + `/script>`;
  let out = String(rawHtml ?? "");
  if (/<\/head>/i.test(out)) {
    out = out.replace(/<\/head>/i, `${styleTag}\n${bridge}\n</head>`);
  } else {
    out = `${styleTag}\n${bridge}\n${out}`;
  }
  return out;
}

function syncAiResultIframeTheme() {
  const iframe = $("#aiResultViewport iframe.ai-result-iframe");
  if (!iframe || !iframe.contentWindow) return;
  try {
    iframe.contentWindow.postMessage(buildAiHostThemePayload(), "*");
  } catch {}
}

/* ---- 8B. 富文本 Markdown 与内嵌 HTML 提取 ---- */

function extractAiEmbeddedHtml(rawText) {
  const src = String(rawText || "").replace(/\r\n?/g, "\n");
  if (!src.includes("```")) return null;
  const re = /```(?:html|htm)?\s*\n([\s\S]*?)```/gi;
  let match;
  while ((match = re.exec(src)) !== null) {
    const body = (match[1] || "").trim();
    if (/(?:<!doctype\s+html|<html[\s>])/i.test(body) && /<\/html>/i.test(body)) {
      const titleM = body.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
      const title = (titleM && titleM[1] ? titleM[1].trim() : "") || "HTML Report";
      const textWithoutHtml = (src.slice(0, match.index) + "\n" + src.slice(match.index + match[0].length))
        .replace(/\n{3,}/g, "\n\n")
        .trim();
      return { html: body, title, filename: "ai_result.html", textWithoutHtml };
    }
  }
  return null;
}

function renderAiInlineMd(escaped) {
  let s = escaped;
  const codes = [];
  s = s.replace(/`([^`\n]+)`/g, (_, c) => {
    codes.push(`<code>${c}</code>`);
    return `\u0000C${codes.length - 1}\u0000`;
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  return s.replace(/\u0000C(\d+)\u0000/g, (_, idx) => codes[Number(idx)] || "");
}

function renderAiMarkdown(rawText) {
  const src = String(rawText || "").replace(/\r\n?/g, "\n");
  if (!src.trim()) return "";
  const codeBlocks = [];
  const text = src.replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g, (_m, lang, code) => {
    const cleanCode = String(code || "").replace(/\n$/, "");
    const key = `cb_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    state.ai.draftRegistry[key] = { code: cleanCode, operands: null };
    const isPy = !lang || /^(py|python)$/i.test(lang);
    const applyBtn = isPy
      ? `<button type="button" class="btn btn-xs btn-primary" data-ai-apply-code="${key}">${escHtml(I18N.t("ai.applyToEditor"))}</button>`
      : "";
    const copyBtn = `<button type="button" class="btn btn-xs" data-ai-copy-code="${key}">${escHtml(I18N.t("ai.resCopy"))}</button>`;
    codeBlocks.push(
      `<div class="ai-code-block">` +
        `<div class="ai-code-head"><span class="mono">${escHtml(lang || "python")}</span><span class="ai-code-head-ops">${copyBtn}${applyBtn}</span></div>` +
        `<pre><code>${escHtml(cleanCode)}</code></pre>` +
      `</div>`
    );
    return `\n\u0000B${codeBlocks.length - 1}\u0000\n`;
  });

  const lines = text.split("\n");
  const out = [];
  let i = 0;
  const isTableSep = (ln) => /^\s*\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(ln);
  const splitRow = (ln) => ln.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => renderAiInlineMd(escHtml(c.trim())));

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) { i += 1; continue; }
    const blkM = trimmed.match(/^\u0000B(\d+)\u0000$/);
    if (blkM) { out.push(codeBlocks[Number(blkM[1])] || ""); i += 1; continue; }
    const hM = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hM) {
      const lvl = hM[1].length;
      out.push(`<h${lvl}>${renderAiInlineMd(escHtml(hM[2]))}</h${lvl}>`);
      i += 1;
      continue;
    }
    if (trimmed.startsWith(">")) {
      const q = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        q.push(renderAiInlineMd(escHtml(lines[i].trim().replace(/^>\s?/, ""))));
        i += 1;
      }
      out.push(`<blockquote>${q.join("<br/>")}</blockquote>`);
      continue;
    }
    if (trimmed.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const headers = splitRow(lines[i]);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitRow(lines[i]));
        i += 1;
      }
      const ths = headers.map((h) => `<th>${h}</th>`).join("");
      const trs = rows.map((r) => `<tr>${headers.map((_, idx) => `<td>${r[idx] || ""}</td>`).join("")}</tr>`).join("");
      out.push(`<div class="ai-md-table-wrap"><table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`);
      continue;
    }
    if (/^\s*[-*•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(`<li>${renderAiInlineMd(escHtml(lines[i].replace(/^\s*[-*•]\s+/, "")))}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(`<li>${renderAiInlineMd(escHtml(lines[i].replace(/^\s*\d+[.)]\s+/, "")))}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }
    const p = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\u0000B\d+\u0000$/.test(lines[i].trim()) &&
      !/^(#{1,4})\s+/.test(lines[i].trim()) &&
      !lines[i].trim().startsWith(">") &&
      !/^\s*[-*•]\s+/.test(lines[i]) &&
      !/^\s*\d+[.)]\s+/.test(lines[i]) &&
      !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))
    ) {
      p.push(renderAiInlineMd(escHtml(lines[i])));
      i += 1;
    }
    out.push(`<p>${p.join("<br/>")}</p>`);
  }
  return out.join("");
}

function applyAiDraftToEditor(code, operands = null) {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  if (state.view !== "definitions") switchView("definitions");
  if (!state.draft && state.formulas.length) {
    selectFormula(state.formulas[0].id, false);
  }
  if (!state.draft) {
    state.draft = {
      id: null,
      code: "",
      name: "AI 草稿公式",
      target_app: "scada",
      formula_type: state.types[0]?.type_id || 1,
      update_type: 1,
      update_time: 5,
      compute_order: 100,
      enabled: true,
      sync_qual_time: true,
      formula_string: "",
      operands: [],
    };
  }
  state.draft.formula_string = String(code || "");
  if (Array.isArray(operands) && operands.length) {
    state.draft.operands = operands.map((op, i) => ({
      slot_index: i + 1,
      var_name: op.var_name || `v${i + 1}`,
      role: op.role || "read",
      db_path: op.db_path || "",
      table_name: op.table_name || "",
      pk: op.pk || {},
      column_name: op.column_name || "",
      display_name: op.display_name || "",
      default_value: op.default_value ?? null,
    }));
    state.draft.val_num = state.draft.operands.length;
  }
  markDirty(true);
  renderEditor();
  closeAiModal();
  toast(I18N.t("ai.appliedDraftToast"), "ok");
}

/* ---- 8C. 窗口自由移动、8 方向缩放与最大化记忆 ---- */

function clampAiWinRect(rect) {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const minW = Math.min(620, vw - 16);
  const minH = Math.min(440, vh - 16);
  const w = Math.max(minW, Math.min(rect.width, vw - 12));
  const h = Math.max(minH, Math.min(rect.height, vh - 12));
  const l = Math.max(6, Math.min(rect.left, vw - w - 6));
  const t = Math.max(6, Math.min(rect.top, vh - h - 6));
  return { left: Math.round(l), top: Math.round(t), width: Math.round(w), height: Math.round(h) };
}

function getDefaultAiWinRect() {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const width = Math.min(1140, Math.round(vw * 0.92));
  const height = Math.min(780, Math.round(vh * 0.86));
  return {
    left: Math.max(8, Math.round((vw - width) / 2)),
    top: Math.max(8, Math.round((vh - height) / 2)),
    width,
    height,
  };
}

function applyAiWindowRect(rect, save = false) {
  const dlg = $("#aiModalDialog");
  if (!dlg) return;
  const r = clampAiWinRect(rect);
  state.ai.winRect = r;
  if (!state.ai.maximized) {
    dlg.style.left = `${r.left}px`;
    dlg.style.top = `${r.top}px`;
    dlg.style.width = `${r.width}px`;
    dlg.style.height = `${r.height}px`;
  }
  if (save) {
    try { localStorage.setItem(AI_LS_WIN_RECT, JSON.stringify(r)); } catch {}
  }
}

function setAiMaximized(maxed) {
  const dlg = $("#aiModalDialog");
  const btn = $("#btnAiMaxToggle");
  const ico = $("#aiMaxIcon");
  state.ai.maximized = Boolean(maxed);
  if (dlg) dlg.classList.toggle("is-maximized", state.ai.maximized);
  if (!state.ai.maximized && state.ai.winRect) {
    applyAiWindowRect(state.ai.winRect, false);
  }
  if (btn) {
    const tip = I18N.t(state.ai.maximized ? "ai.restore" : "ai.maximize");
    btn.title = tip;
    btn.setAttribute("aria-label", tip);
    btn.classList.toggle("is-active", state.ai.maximized);
  }
  if (ico) {
    ico.innerHTML = state.ai.maximized
      ? '<rect x="6" y="7" width="12" height="12" rx="1.5"/><path d="M9 7V5a1.5 1.5 0 0 1 1.5-1.5H18A1.5 1.5 0 0 1 19.5 5v7.5A1.5 1.5 0 0 1 18 14h-2"/>'
      : '<rect x="4" y="4" width="16" height="16" rx="2"/>';
  }
  requestAnimationFrame(() => syncAiSbIndicator(true));
}

function initAiWindowGeometry() {
  const dlg = $("#aiModalDialog");
  const head = $("#aiModalHead");
  if (!dlg) return;

  try {
    const saved = JSON.parse(localStorage.getItem(AI_LS_WIN_RECT) || "null");
    if (saved && saved.width && saved.height) state.ai.winRect = saved;
  } catch {}
  applyAiWindowRect(state.ai.winRect || getDefaultAiWinRect(), false);

  // 拖拽标题栏移动窗口
  if (head) {
    head.addEventListener("dblclick", (e) => {
      if (e.target.closest("button, select, input")) return;
      setAiMaximized(!state.ai.maximized);
    });
    head.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || state.ai.maximized) return;
      if (e.target.closest("button, select, input")) return;
      e.preventDefault();
      const startX = e.clientX;
      const startY = e.clientY;
      const rect = dlg.getBoundingClientRect();
      const base = { left: rect.left, top: rect.top, width: rect.width, height: rect.height };
      dlg.classList.add("is-dragging");
      document.body.classList.add("is-resizing-col");
      try { head.setPointerCapture(e.pointerId); } catch {}
      const onMove = (ev) => {
        applyAiWindowRect(
          {
            left: base.left + (ev.clientX - startX),
            top: base.top + (ev.clientY - startY),
            width: base.width,
            height: base.height,
          },
          false
        );
      };
      const onUp = () => {
        dlg.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-col");
        try { head.releasePointerCapture(e.pointerId); } catch {}
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (state.ai.winRect) applyAiWindowRect(state.ai.winRect, true);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    });
  }

  // 8 方向自由缩放
  $$(".ai-resize-handle").forEach((handle) => {
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || state.ai.maximized) return;
      e.preventDefault();
      e.stopPropagation();
      const dir = handle.dataset.aiResize || "se";
      const startX = e.clientX;
      const startY = e.clientY;
      const rect = dlg.getBoundingClientRect();
      const base = { left: rect.left, top: rect.top, width: rect.width, height: rect.height };
      const minW = Math.min(620, window.innerWidth - 16);
      const minH = Math.min(440, window.innerHeight - 16);
      dlg.classList.add("is-resizing");
      document.body.classList.add("is-resizing-col");
      try { handle.setPointerCapture(e.pointerId); } catch {}

      const onMove = (ev) => {
        const dx = ev.clientX - startX;
        const dy = ev.clientY - startY;
        let { left, top, width, height } = base;
        if (dir.includes("e")) width = Math.max(minW, base.width + dx);
        if (dir.includes("s")) height = Math.max(minH, base.height + dy);
        if (dir.includes("w")) {
          const nw = Math.max(minW, base.width - dx);
          left = base.left + (base.width - nw);
          width = nw;
        }
        if (dir.includes("n")) {
          const nh = Math.max(minH, base.height - dy);
          top = base.top + (base.height - nh);
          height = nh;
        }
        applyAiWindowRect({ left, top, width, height }, false);
      };
      const onUp = () => {
        dlg.classList.remove("is-resizing");
        document.body.classList.remove("is-resizing-col");
        try { handle.releasePointerCapture(e.pointerId); } catch {}
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (state.ai.winRect) applyAiWindowRect(state.ai.winRect, true);
        requestAnimationFrame(() => syncAiSbIndicator(true));
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    });
  });

  window.addEventListener("resize", () => {
    if (!$("#aiModal")?.classList.contains("hidden") && !state.ai.maximized && state.ai.winRect) {
      applyAiWindowRect(state.ai.winRect, false);
    }
    applyAiSidebarLayout();
  });
}

/* ---- 8D. 左侧历史指令栏（嵌入/悬浮/调宽/筛选/高亮/删除/右键菜单） ---- */

function isAiSbFloatingEffective() {
  const dlg = $("#aiModalDialog");
  const w = dlg ? dlg.clientWidth : window.innerWidth;
  return state.ai.sidebarMode === "floating" || w < 780;
}

function applyAiSidebarLayout() {
  const shell = $("#aiBodyShell");
  const dlg = $("#aiModalDialog");
  if (!shell || !dlg) return;
  dlg.style.setProperty("--ai-sb-w", `${state.ai.sidebarWidth}px`);
  const floating = isAiSbFloatingEffective();
  shell.classList.toggle("ai-sb-hidden", !state.ai.sidebarOpen);
  shell.classList.toggle("ai-sb-floating", floating);

  const btnToggle = $("#btnAiToggleSidebar");
  if (btnToggle) btnToggle.classList.toggle("is-active", state.ai.sidebarOpen);
  const btnMode = $("#btnAiSbMode");
  if (btnMode) {
    const docked = state.ai.sidebarMode === "docked";
    btnMode.classList.toggle("is-active", docked);
    const tip = I18N.t(docked ? "ai.sidebarFloat" : "ai.sidebarDock");
    btnMode.title = tip;
    btnMode.setAttribute("aria-label", tip);
  }
  if (state.ai.sidebarOpen) {
    requestAnimationFrame(() => syncAiSbIndicator(true));
  }
}

function syncAiSbIndicator(instant = false) {
  const listEl = $("#aiSbList");
  const indEl = $("#aiSbIndicator");
  if (!listEl || !indEl) return;
  const active = listEl.querySelector(".ai-sb-item.is-selected");
  if (!active) {
    indEl.style.opacity = "0";
    indEl.classList.remove("is-ready");
    return;
  }
  const lr = listEl.getBoundingClientRect();
  const ir = active.getBoundingClientRect();
  const y = ir.top - lr.top + listEl.scrollTop + 5;
  const h = Math.max(14, ir.height - 10);
  if (instant) indEl.style.transition = "none";
  indEl.style.transform = `translate3d(0, ${Math.round(y)}px, 0)`;
  indEl.style.height = `${Math.round(h)}px`;
  indEl.style.opacity = "1";
  indEl.classList.add("is-ready");
  if (instant) {
    indEl.getBoundingClientRect();
    indEl.style.transition = "";
  }
}

function aiStripBrief(str) {
  return String(str || "")
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/[#>*_`~|\-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function aiHighlightKw(text, kw) {
  const raw = String(text || "");
  if (!kw) return escHtml(raw);
  const escKw = kw.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  try {
    const re = new RegExp(`(${escKw})`, "gi");
    return raw
      .split(re)
      .map((part, idx) => (idx % 2 === 1 ? `<mark class="ai-sb-hl">${escHtml(part)}</mark>` : escHtml(part)))
      .join("");
  } catch {
    return escHtml(raw);
  }
}

function aiMatchTimeFilter(isoStr, mode) {
  if (!mode || mode === "all") return true;
  const ts = Date.parse(isoStr || "");
  if (!Number.isFinite(ts)) return true;
  const now = Date.now();
  if (mode === "today") {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    return ts >= d.getTime();
  }
  if (mode === "24h") return ts >= now - 24 * 3600 * 1000;
  if (mode === "7d") return ts >= now - 7 * 24 * 3600 * 1000;
  if (mode === "30d") return ts >= now - 30 * 24 * 3600 * 1000;
  return true;
}

function getAllAiHistoryTurns() {
  const list = [];
  const seen = new Set();
  // 如果当前有运行中的实时轮次，优先置顶展示
  if (state.ai.activeTurnObj) {
    list.push(state.ai.activeTurnObj);
    seen.add(state.ai.activeTurnObj.turn_id);
  }
  (state.ai.turns || []).forEach((t) => {
    if (!seen.has(t.turn_id)) {
      list.push(t);
      seen.add(t.turn_id);
    }
  });
  return list;
}

function collectFilteredAiTurns() {
  const all = getAllAiHistoryTurns();
  const kw = ($("#aiSbSearch")?.value || "").trim().toLowerCase();
  const timeMode = $("#aiSbTimeFilter")?.value || "all";
  const stMode = $("#aiSbStatusFilter")?.value || "all";
  const filtered = all.filter((t) => {
    if (!aiMatchTimeFilter(t.created_at, timeMode)) return false;
    const st = t.status || "done";
    if (stMode !== "all" && st !== stMode) return false;
    if (!kw) return true;
    const hay = `${t.prompt || ""} ${(t.steers || []).join(" ")} ${t.reply || ""}`.toLowerCase();
    return hay.includes(kw);
  });
  return { items: filtered, total: all.length, kw };
}

function formatAiShortTime(isoStr) {
  if (isoStr === null || isoStr === undefined || isoStr === "") return "—";
  const isNumLike = typeof isoStr === "number" || /^\d+$/.test(String(isoStr).trim());
  const ms = isNumLike ? normalizeEpochMs(isoStr) : null;
  const d = isNumLike ? (ms ? new Date(ms) : new Date(NaN)) : new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr).slice(5, 16);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function renderAiHistorySidebar(instantIndicator = false) {
  const listEl = $("#aiSbList");
  const countEl = $("#aiSbCount");
  if (!listEl) return;

  const { items, total, kw } = collectFilteredAiTurns();
  if (countEl) countEl.textContent = items.length === total ? String(total) : `${items.length}/${total}`;
  const resetBtn = $("#btnAiSbReset");
  if (resetBtn) {
    const hasFilter = Boolean(
      kw ||
      ($("#aiSbTimeFilter")?.value || "all") !== "all" ||
      ($("#aiSbStatusFilter")?.value || "all") !== "all"
    );
    resetBtn.classList.toggle("hidden", !hasFilter);
  }

  let ind = $("#aiSbIndicator");
  listEl.innerHTML = "";
  if (!ind) {
    ind = document.createElement("div");
    ind.id = "aiSbIndicator";
    ind.className = "ai-sb-indicator";
  }
  listEl.appendChild(ind);

  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "ai-sb-empty";
    empty.textContent = I18N.t("ai.sidebarEmpty");
    listEl.appendChild(empty);
    syncAiSbIndicator(true);
    updateAiResultNavButtons();
    return;
  }

  const frag = document.createDocumentFragment();
  items.forEach((turn) => {
    const isWorking = turn.status === "working";
    const isSel = state.ai.selectedTurnId === turn.turn_id;
    const card = document.createElement("div");
    card.className = `ai-sb-item ${isSel ? "is-selected" : ""}`;
    card.dataset.turnId = turn.turn_id;
    card.setAttribute("role", "option");
    card.setAttribute("tabindex", "0");
    card.setAttribute("aria-selected", String(isSel));

    const steers = Array.isArray(turn.steers) ? turn.steers : [];
    const steersHtml = steers.length
      ? `<div class="ai-sb-steers">${steers
          .map((s) => `<div class="ai-sb-steer" title="${escHtml(s)}"><span class="ai-steer-mark">↳</span>${aiHighlightKw(s, kw)}</div>`)
          .join("")}</div>`
      : "";

    const hasHtml = Boolean(extractAiEmbeddedHtml(turn.reply || ""));
    let badgeCls = "badge-muted";
    let badgeTxt = hasHtml ? "HTML" : "MD";
    if (isWorking) {
      badgeCls = "badge-warn";
      badgeTxt = I18N.t("ai.filterStatusWorking");
    } else if (turn.status === "error") {
      badgeCls = "badge-danger";
      badgeTxt = I18N.t("ai.filterStatusError");
    } else if (turn.status === "cancelled") {
      badgeCls = "badge-warn";
      badgeTxt = I18N.t("ai.filterStatusCancelled");
    } else if (hasHtml) {
      badgeCls = "badge-accent";
    } else {
      badgeCls = "badge-ok";
    }

    const delHtml = isWorking
      ? ""
      : `<button type="button" class="ai-sb-item-del" title="${escHtml(I18N.t("ai.sidebarDeleteItem"))}" aria-label="${escHtml(I18N.t("ai.sidebarDeleteItem"))}">` +
          `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>` +
        `</button>`;

    const brief = aiStripBrief(turn.reply || "") || (isWorking ? I18N.t("ai.thinking") : "—");
    const toolsBadge = turn.tool_count ? `<span class="mono-muted">${turn.tool_count}T</span>` : "";

    card.innerHTML =
      `<div class="ai-sb-item-head"><div class="ai-sb-item-q">${aiHighlightKw(turn.prompt || "—", kw)}</div>${delHtml}</div>` +
      steersHtml +
      `<div class="ai-sb-item-ans">${aiHighlightKw(brief, kw)}</div>` +
      `<div class="ai-sb-item-meta"><span>${escHtml(formatAiShortTime(turn.created_at))}</span><span>${toolsBadge} <span class="badge ${badgeCls}">${escHtml(badgeTxt)}</span></span></div>`;

    card.querySelector(".ai-sb-item-del")?.addEventListener("click", (ev) => {
      ev.stopPropagation();
      confirmDeleteAiTurn(turn);
    });
    card.addEventListener("click", () => openAiHistoryTurn(turn));
    card.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        openAiHistoryTurn(turn);
      }
    });
    card.addEventListener("contextmenu", (ev) => openAiSbContextMenu(ev, turn));
    frag.appendChild(card);
  });

  listEl.appendChild(frag);
  updateAiResultNavButtons();
  requestAnimationFrame(() => syncAiSbIndicator(instantIndicator));
}

let _aiCtxTargetTurn = null;

function closeAiSbContextMenu() {
  $("#aiSbContextMenu")?.classList.add("hidden");
  _aiCtxTargetTurn = null;
}

function openAiSbContextMenu(e, turn = null) {
  e.preventDefault();
  e.stopPropagation();
  const menu = $("#aiSbContextMenu");
  if (!menu) return;
  _aiCtxTargetTurn = turn;
  const isWorking = Boolean(turn && turn.status === "working");
  $("#aiCtxReuse")?.classList.toggle("hidden", !(turn && turn.prompt && turn.prompt !== "—"));
  $("#aiCtxDeleteOne")?.classList.toggle("hidden", !(turn && !isWorking));

  const { items, total } = collectFilteredAiTurns();
  const deletable = items.filter((t) => t.status !== "working");
  const showFiltered = deletable.length > 0 && items.length < total;
  const delFBtn = $("#aiCtxDeleteFiltered");
  const delFLbl = $("#aiCtxDeleteFilteredLabel");
  if (delFBtn) delFBtn.classList.toggle("hidden", !showFiltered);
  if (showFiltered && delFLbl) {
    delFLbl.textContent = I18N.t("ai.sidebarDeleteFiltered", { n: deletable.length });
  }

  menu.classList.remove("hidden");
  const mw = menu.offsetWidth || 168;
  const mh = menu.offsetHeight || 110;
  menu.style.left = `${Math.max(8, Math.min(e.clientX, window.innerWidth - mw - 8))}px`;
  menu.style.top = `${Math.max(8, Math.min(e.clientY, window.innerHeight - mh - 8))}px`;
}

function confirmDeleteAiTurn(turn) {
  if (!turn || turn.status === "working") return;
  const brief = String(turn.prompt || "—").slice(0, 42);
  openConfirm(`${I18N.t("ai.confirmDeleteTurn")}\n「${brief}」`, async () => {
    await deleteAiTurnsByIds([turn.turn_id]);
  });
}

async function deleteAiTurnsByIds(turnIds) {
  const ids = (turnIds || []).filter((id) => id && id !== state.ai.currentTurnId);
  if (!ids.length) return;
  try {
    await aiApiFetch("/api/ai/turns/delete", {
      method: "POST",
      body: JSON.stringify({ turn_ids: ids, clear_all: false }),
    });
    const delSet = new Set(ids);
    state.ai.turns = (state.ai.turns || []).filter((t) => !delSet.has(t.turn_id));
    if (delSet.has(state.ai.selectedTurnId)) {
      state.ai.selectedTurnId = null;
      const fallback = state.ai.turns[0] || null;
      if (fallback) {
        state.ai.selectedTurnId = fallback.turn_id;
        showTurnInResultPane(fallback, false);
      } else {
        state.ai.currentResult = null;
        renderAiResultPane(null);
      }
    }
    await refreshAiConfigAndSessions(true);
  } catch (err) {
    toast(err.message, "error");
  }
}

function confirmClearAllAiHistory() {
  openConfirm(I18N.t("ai.confirmClearHistory"), async () => {
    try {
      const keep = state.ai.currentTurnId ? [state.ai.currentTurnId] : [];
      await aiApiFetch("/api/ai/turns/delete", {
        method: "POST",
        body: JSON.stringify({ clear_all: true, keep_turn_ids: keep }),
      });
      state.ai.selectedTurnId = state.ai.currentTurnId || null;
      if (!state.ai.currentTurnId) {
        state.ai.currentResult = null;
        renderAiResultPane(null);
      }
      await refreshAiConfigAndSessions(true);
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

async function openAiHistoryTurn(turn) {
  if (!turn) return;
  state.ai.selectedTurnId = turn.turn_id;
  if (turn.session_id && turn.session_id !== state.ai.currentSessionId && !state.ai.streaming) {
    await loadAiSessionMessages(turn.session_id);
  }
  showTurnInResultPane(turn, state.ai.activeTab !== "split");
  renderAiHistorySidebar(false);
  if (isAiSbFloatingEffective()) {
    state.ai.sidebarOpen = false;
    applyAiSidebarLayout();
  }
}

/* ---- 8E. 单行分页（日志 / 结果 / 分屏）与独立结果页 ---- */

function switchAiTab(tab) {
  const dlg = $("#aiModalDialog");
  const canSplit = (dlg ? dlg.clientWidth : window.innerWidth) >= 820;
  const next = tab === "split" ? (canSplit ? "split" : "result") : (tab === "result" ? "result" : "log");
  state.ai.activeTab = next;
  const isSplit = next === "split";
  const isLog = next === "log";
  const isRes = next === "result";

  $("#aiStageBody")?.classList.toggle("is-split", isSplit);
  $("#aiTabLog")?.classList.toggle("is-active", isLog);
  $("#aiTabResult")?.classList.toggle("is-active", isRes);
  $("#aiTabSplit")?.classList.toggle("is-active", isSplit);
  $("#aiTabLog")?.setAttribute("aria-selected", String(isLog));
  $("#aiTabResult")?.setAttribute("aria-selected", String(isRes));
  $("#aiTabSplit")?.setAttribute("aria-selected", String(isSplit));

  $("#aiPaneLog")?.classList.toggle("is-active", isLog || isSplit);
  $("#aiPaneResult")?.classList.toggle("is-active", isRes || isSplit);

  syncAiResultToolsVisibility();
  if (isLog || isSplit) scrollAiFeedBottom();
}

function syncAiResultToolsVisibility() {
  const tools = $("#aiResultTools");
  if (!tools) return;
  const visible = (state.ai.activeTab === "result" || state.ai.activeTab === "split") && Boolean(state.ai.currentResult);
  tools.classList.toggle("hidden", !visible);
  updateAiResultNavButtons();
}

function updateAiResultNavButtons() {
  const prevBtn = $("#btnAiResPrev");
  const nextBtn = $("#btnAiResNext");
  if (!prevBtn || !nextBtn) return;
  const { items } = collectFilteredAiTurns();
  const idx = items.findIndex((t) => t.turn_id === state.ai.selectedTurnId);
  prevBtn.disabled = items.length <= 1 || idx <= 0;
  nextBtn.disabled = items.length <= 1 || idx < 0 || idx >= items.length - 1;
}

function stepAiResultTurn(delta) {
  const { items } = collectFilteredAiTurns();
  if (!items.length) return;
  let idx = items.findIndex((t) => t.turn_id === state.ai.selectedTurnId);
  if (idx < 0) idx = 0;
  else idx += delta;
  if (idx < 0 || idx >= items.length) return;
  openAiHistoryTurn(items[idx]);
}

function updateAiTabBadges() {
  const logPill = $("#aiBadgeLog");
  if (logPill) {
    if (state.ai.streaming && state.ai.activeTurnObj) {
      const stCnt = (state.ai.activeTurnObj.steers || []).length;
      const stepNo = state.ai.activeTurnObj.step || 1;
      logPill.textContent = stCnt > 0 ? `#${stepNo} · +${stCnt}` : `#${stepNo}`;
      logPill.classList.remove("hidden");
    } else {
      logPill.classList.add("hidden");
    }
  }
  const resPill = $("#aiBadgeResult");
  if (resPill) {
    if (state.ai.currentResult) {
      resPill.textContent = state.ai.currentResult.embeddedHtml ? "HTML" : "MD";
      resPill.classList.remove("hidden");
    } else {
      resPill.classList.add("hidden");
    }
  }
}

function showTurnInResultPane(turn, autoSwitch = false) {
  if (!turn) {
    state.ai.currentResult = null;
    renderAiResultPane(null);
    return;
  }
  const embeddedHtml = extractAiEmbeddedHtml(turn.reply || "");
  state.ai.currentResult = {
    turnId: turn.turn_id,
    title: (embeddedHtml && embeddedHtml.title) || turn.prompt || "AI Result",
    prompt: turn.prompt || "—",
    steers: Array.isArray(turn.steers) ? turn.steers : [],
    text: turn.reply || "",
    reasoning: turn.reasoning || "",
    model: turn.model || "deepseek-chat",
    toolCount: turn.tool_count || (turn.tools ? turn.tools.length : 0),
    createdAt: turn.created_at || "",
    draftProposal: turn.draft_proposal || null,
    embeddedHtml,
    showSource: false,
  };
  renderAiResultPane(state.ai.currentResult);
  updateAiTabBadges();
  if (autoSwitch && state.ai.activeTab !== "split") {
    switchAiTab("result");
  }
}

function renderAiResultPane(res, force = false) {
  const vp = $("#aiResultViewport");
  const tag = $("#aiResultTag");
  const modeBtn = $("#btnAiResMode");
  const openBtn = $("#btnAiResOpenExt");
  if (!vp) return;

  if (!res) {
    vp.innerHTML = `<div class="ai-result-empty">${escHtml(I18N.t("ai.resEmpty"))}</div>`;
    if (tag) tag.textContent = "—";
    modeBtn?.classList.add("hidden");
    openBtn?.classList.add("hidden");
    syncAiResultToolsVisibility();
    updateAiTabBadges();
    return;
  }

  if (tag) {
    tag.textContent = res.title || res.prompt || "—";
    tag.title = res.title || res.prompt || "";
  }
  const hasHtml = Boolean(res.embeddedHtml);
  if (modeBtn) {
    modeBtn.classList.toggle("hidden", !hasHtml);
    const tip = I18N.t(res.showSource ? "ai.resRender" : "ai.resSource");
    modeBtn.title = tip;
    modeBtn.setAttribute("aria-label", tip);
  }
  if (openBtn) openBtn.classList.toggle("hidden", !hasHtml);
  syncAiResultToolsVisibility();
  updateAiTabBadges();

  vp.innerHTML = "";
  if (hasHtml && !res.showSource) {
    const iframe = document.createElement("iframe");
    iframe.className = "ai-result-iframe";
    iframe.setAttribute("sandbox", "allow-scripts allow-modals");
    iframe.addEventListener("load", () => syncAiResultIframeTheme());
    iframe.srcdoc = injectThemeIntoAiHtml(res.embeddedHtml.html);
    vp.appendChild(iframe);
    return;
  }

  const doc = document.createElement("div");
  doc.className = "ai-result-doc";

  const headCard = document.createElement("div");
  headCard.className = "ai-result-header-card";
  const steersHtml = (res.steers || []).length
    ? `<div class="ai-sb-steers">${res.steers.map((s) => `<div class="ai-sb-steer"><span class="ai-steer-mark">↳</span>${escHtml(s)}</div>`).join("")}</div>`
    : "";
  headCard.innerHTML =
    `<div class="ai-result-q">${escHtml(res.prompt)}</div>` +
    steersHtml +
    `<div class="ai-result-meta mono">` +
      `<span>${escHtml(formatAiShortTime(res.createdAt))}</span>` +
      `<span class="badge badge-muted">${escHtml(res.model)}</span>` +
      (res.toolCount ? `<span class="badge badge-accent">${res.toolCount} tools</span>` : "") +
    `</div>`;
  doc.appendChild(headCard);

  if (res.draftProposal && res.draftProposal.formula_string) {
    const key = `dp_res_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    state.ai.draftRegistry[key] = {
      code: res.draftProposal.formula_string,
      operands: res.draftProposal.operands || null,
    };
    const dCard = document.createElement("div");
    dCard.className = "ai-draft-card";
    dCard.innerHTML =
      `<span><strong>${escHtml(res.draftProposal.title || "AI 草稿")}</strong></span>` +
      `<button type="button" class="btn btn-xs btn-primary" data-ai-apply-code="${key}">${escHtml(I18N.t("ai.applyToEditor"))}</button>`;
    doc.appendChild(dCard);
  }

  const bodyCard = document.createElement("div");
  bodyCard.className = "ai-result-card";
  bodyCard.innerHTML = res.text
    ? renderAiMarkdown(res.text)
    : `<span class="mono-muted">—</span>`;
  doc.appendChild(bodyCard);

  vp.appendChild(doc);
}

/* ---- 8F. 指令排队（等候序列托盘）与运行中实时插入（Steer） ---- */

function renderAiCommandQueue() {
  const panel = $("#aiQueuePanel");
  const countEl = $("#aiQueueCount");
  const listEl = $("#aiQueueList");
  if (!panel || !countEl || !listEl) return;

  const items = state.ai.queue || [];
  countEl.textContent = String(items.length);
  panel.classList.toggle("hidden", items.length === 0);
  panel.classList.toggle("is-collapsed", state.ai.queueCollapsed);
  listEl.innerHTML = "";
  if (!items.length) return;

  let dragIdx = -1;
  items.forEach((item, idx) => {
    const row = document.createElement("div");
    row.className = "ai-queue-item";
    if (items.length > 1) {
      row.draggable = true;
      row.addEventListener("dragstart", (e) => {
        dragIdx = idx;
        row.classList.add("is-dragging");
        if (e.dataTransfer) {
          e.dataTransfer.effectAllowed = "move";
          e.dataTransfer.setData("text/plain", String(idx));
        }
      });
      row.addEventListener("dragend", () => {
        dragIdx = -1;
        row.classList.remove("is-dragging");
        listEl.querySelectorAll(".ai-queue-item").forEach((el) => {
          el.classList.remove("drag-over-top", "drag-over-bottom");
        });
      });
      row.addEventListener("dragover", (e) => {
        if (dragIdx === -1 || dragIdx === idx) return;
        e.preventDefault();
        const rect = row.getBoundingClientRect();
        const above = e.clientY - rect.top < rect.height / 2;
        row.classList.toggle("drag-over-top", above);
        row.classList.toggle("drag-over-bottom", !above);
      });
      row.addEventListener("dragleave", () => {
        row.classList.remove("drag-over-top", "drag-over-bottom");
      });
      row.addEventListener("drop", (e) => {
        if (dragIdx === -1 || dragIdx === idx) return;
        e.preventDefault();
        const rect = row.getBoundingClientRect();
        const above = e.clientY - rect.top < rect.height / 2;
        let target = above ? idx : idx + 1;
        if (dragIdx < target) target -= 1;
        moveAiQueuedCommand(dragIdx, target);
      });
    }

    const main = document.createElement("div");
    main.className = "ai-queue-main";
    main.innerHTML =
      `<span class="ai-queue-idx">${idx + 1}</span>` +
      `<span class="badge badge-muted mono">${escHtml(item.model === "deepseek-reasoner" ? "R1" : "V3")}</span>` +
      `<span class="ai-queue-text" title="${escHtml(item.text)}">${escHtml(item.text)}</span>`;

    const acts = document.createElement("div");
    acts.className = "ai-queue-actions";

    if (items.length > 1) {
      const btnUp = document.createElement("button");
      btnUp.type = "button";
      btnUp.className = "ai-queue-btn";
      btnUp.disabled = idx === 0;
      btnUp.title = I18N.t("ai.queueMoveUp");
      btnUp.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="18 15 12 9 6 15"/></svg>';
      btnUp.addEventListener("click", () => moveAiQueuedCommand(idx, idx - 1));

      const btnDown = document.createElement("button");
      btnDown.type = "button";
      btnDown.className = "ai-queue-btn";
      btnDown.disabled = idx === items.length - 1;
      btnDown.title = I18N.t("ai.queueMoveDown");
      btnDown.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>';
      btnDown.addEventListener("click", () => moveAiQueuedCommand(idx, idx + 1));

      acts.appendChild(btnUp);
      acts.appendChild(btnDown);
    }

    // 显式「插入当前」按钮（实时 steer 注入正在执行的任务）
    const btnInject = document.createElement("button");
    btnInject.type = "button";
    btnInject.className = "ai-queue-btn is-inject";
    btnInject.title = I18N.t("ai.queueInject");
    btnInject.innerHTML =
      `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><polyline points="15 10 20 15 15 20"/><path d="M4 4v7a4 4 0 0 0 4 4h12"/></svg>` +
      `<span>${escHtml(I18N.t("ai.queueInjectShort"))}</span>`;
    btnInject.addEventListener("click", () => injectAiQueuedCommand(item.id));
    acts.appendChild(btnInject);

    // 撤回编辑
    const btnEdit = document.createElement("button");
    btnEdit.type = "button";
    btnEdit.className = "ai-queue-btn";
    btnEdit.title = I18N.t("ai.queueEdit");
    btnEdit.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>';
    btnEdit.addEventListener("click", () => recallAiQueuedCommand(item.id));
    acts.appendChild(btnEdit);

    // 删除该排队指令
    const btnDel = document.createElement("button");
    btnDel.type = "button";
    btnDel.className = "ai-queue-btn is-del";
    btnDel.title = I18N.t("ai.queueDelete");
    btnDel.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>';
    btnDel.addEventListener("click", () => removeAiQueuedCommand(item.id));
    acts.appendChild(btnDel);

    row.appendChild(main);
    row.appendChild(acts);
    listEl.appendChild(row);
  });
}

function enqueueAiCommand(text, model) {
  state.ai.queue.push({
    id: `aq_${Date.now()}_${Math.random().toString(16).slice(2, 6)}`,
    text,
    model: model || $("#aiModelSelect")?.value || "deepseek-chat",
    createdAt: Date.now(),
  });
  state.ai.queueCollapsed = false;
  renderAiCommandQueue();
  toast(I18N.t("ai.enqueueTip"), "info");
}

function moveAiQueuedCommand(fromIdx, toIdx) {
  const q = state.ai.queue;
  if (fromIdx < 0 || fromIdx >= q.length || toIdx < 0 || toIdx >= q.length || fromIdx === toIdx) return;
  const [moved] = q.splice(fromIdx, 1);
  q.splice(toIdx, 0, moved);
  renderAiCommandQueue();
}

function removeAiQueuedCommand(queueId) {
  const idx = state.ai.queue.findIndex((x) => x.id === queueId);
  if (idx === -1) return;
  state.ai.queue.splice(idx, 1);
  renderAiCommandQueue();
}

function recallAiQueuedCommand(queueId) {
  const idx = state.ai.queue.findIndex((x) => x.id === queueId);
  if (idx === -1) return;
  const [item] = state.ai.queue.splice(idx, 1);
  renderAiCommandQueue();
  const inp = $("#aiPromptInput");
  if (inp) {
    const cur = inp.value.trim();
    inp.value = cur ? `${item.text}\n${cur}` : item.text;
    autoResizeAiInput();
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }
}

async function injectAiQueuedCommand(queueId) {
  const idx = state.ai.queue.findIndex((x) => x.id === queueId);
  if (idx === -1) return;
  const [item] = state.ai.queue.splice(idx, 1);
  renderAiCommandQueue();

  // 若当前没有运行中任务，直接转为新指令立即发送
  if (!state.ai.streaming || !state.ai.currentRunId) {
    await sendAiPrompt(item.text, { fromQueue: true, model: item.model });
    return;
  }

  const activeTurn = state.ai.activeTurnObj;
  const liveDom = state.ai._liveTurnDom;
  let steerRowEl = null;
  if (activeTurn) {
    if (!Array.isArray(activeTurn.steers)) activeTurn.steers = [];
    activeTurn.steers.push(item.text);
    renderAiHistorySidebar(false);
  }
  if (liveDom && liveDom.steerBox) {
    liveDom.steerBox.classList.remove("hidden");
    steerRowEl = document.createElement("div");
    steerRowEl.className = "ai-steer-row";
    steerRowEl.innerHTML =
      `<span class="ai-steer-text" title="${escHtml(item.text)}"><span class="ai-steer-mark">↳</span>${escHtml(item.text)}</span>` +
      `<span class="badge badge-warn" data-steer-st>${escHtml(I18N.t("ai.steerSending"))}</span>`;
    liveDom.steerBox.appendChild(steerRowEl);
    scrollAiFeedBottom();
  }

  try {
    const res = await aiApiFetch(`/api/ai/runs/${encodeURIComponent(state.ai.currentRunId)}/steer`, {
      method: "POST",
      body: JSON.stringify({ text: item.text }),
    });
    if (res && res.injected) {
      const badge = steerRowEl?.querySelector("[data-steer-st]");
      if (badge) {
        badge.className = "badge badge-ok";
        badge.textContent = I18N.t("ai.steerApplied");
      }
      updateAiTabBadges();
      return;
    }
    // 原任务恰好已先结束：撤销刚挂到旧卡片的条并作为新指令发出
    steerRowEl?.remove();
    if (activeTurn && Array.isArray(activeTurn.steers)) {
      const i = activeTurn.steers.lastIndexOf(item.text);
      if (i >= 0) activeTurn.steers.splice(i, 1);
    }
    if (state.ai.streaming) enqueueAiCommand(item.text, item.model);
    else await sendAiPrompt(item.text, { fromQueue: true, model: item.model });
  } catch (err) {
    toast(err.message, "error");
    steerRowEl?.remove();
  }
}

function flushNextAiQueuedCommand() {
  if (!state.ai.queue.length || state.ai.streaming) return;
  setTimeout(() => {
    if (!state.ai.queue.length || state.ai.streaming) return;
    const next = state.ai.queue.shift();
    renderAiCommandQueue();
    if (next) sendAiPrompt(next.text, { fromQueue: true, model: next.model });
  }, 120);
}

/* ---- 8G. 输入框历史指令键盘上下翻阅（↑/↓） ---- */

const _aiInputHist = { index: -1, draft: "", snapshot: [] };

function resetAiInputHistCursor() {
  _aiInputHist.index = -1;
  _aiInputHist.draft = "";
  _aiInputHist.snapshot = [];
}

function autoResizeAiInput() {
  const el = $("#aiPromptInput");
  if (!el) return;
  el.style.height = "36px";
  el.style.height = `${Math.min(120, Math.max(36, el.scrollHeight))}px`;
}

function getAiSentPromptHistory() {
  const arr = [];
  const all = getAllAiHistoryTurns().slice().reverse();
  all.forEach((t) => {
    const p = String(t.prompt || "").trim();
    if (p && p !== "—" && (arr.length === 0 || arr[arr.length - 1] !== p)) {
      arr.push(p);
    }
  });
  return arr;
}

/* ---- 8H. 对话流、会话管理与 SSE 消费 ---- */

function updateAiScrollBottomBtn() {
  const feed = $("#aiMessages");
  const btn = $("#btnAiScrollBottom");
  if (!feed || !btn) return;
  const dist = feed.scrollHeight - feed.scrollTop - feed.clientHeight;
  btn.classList.toggle("hidden", dist <= 120);
}

function scrollAiFeedBottom(smooth = false) {
  const feed = $("#aiMessages");
  if (!feed) return;
  if (smooth && feed.scrollTo) feed.scrollTo({ top: feed.scrollHeight, behavior: "smooth" });
  else feed.scrollTop = feed.scrollHeight;
  updateAiScrollBottomBtn();
}

async function openAiModal() {
  $("#aiModal")?.classList.remove("hidden");
  updateAiClientIdPill();
  applyAiWindowRect(state.ai.winRect || getDefaultAiWinRect(), false);
  applyAiSidebarLayout();
  applyReadonlyGuards();
  updateAiContextBadge();
  await refreshAiConfigAndSessions();
  setTimeout(() => $("#aiPromptInput")?.focus(), 40);
}

function closeAiModal() {
  closeAiSbContextMenu();
  $("#aiModal")?.classList.add("hidden");
}

function renderAiConfigUi(cfg) {
  if (!cfg) return;
  state.ai.config = cfg;
  const modelSel = $("#aiModelSelect");
  if (modelSel && cfg.model) modelSel.value = cfg.model;
  $("#aiNoKeyBadge")?.classList.toggle("hidden", Boolean(cfg.has_api_key));
  const keyInp = $("#aiApiKeyInput");
  if (keyInp && document.activeElement !== keyInp) {
    keyInp.value = cfg.api_key_masked || "";
  }
  const baseInp = $("#aiBaseUrlInput");
  if (baseInp && document.activeElement !== baseInp) {
    baseInp.value = cfg.base_url || "https://api.deepseek.com";
  }
  const modeSel = $("#aiApprovalModeSelect");
  if (modeSel) modeSel.value = cfg.approval_mode || "write_and_high";
  const stepsInp = $("#aiMaxStepsInput");
  if (stepsInp) stepsInp.value = String(cfg.max_steps || 8);
  const stTag = $("#aiConfigStatusTag");
  if (stTag) {
    const srcTxt = cfg.has_api_key ? `Key (${cfg.api_key_source})` : "No Key";
    stTag.textContent = `${srcTxt} · ${cfg.tools_count || 0} tools`;
  }
}

async function refreshAiConfigAndSessions(preserveResult = false) {
  try {
    const [cfg, sessRes, turnsRes] = await Promise.all([
      aiApiFetch("/api/ai/config"),
      aiApiFetch("/api/ai/sessions?limit=40"),
      aiApiFetch("/api/ai/turns?limit=150"),
    ]);
    renderAiConfigUi(cfg);
    state.ai.sessions = sessRes.items || [];
    state.ai.turns = turnsRes.items || [];
    renderAiSessionSelect();

    if (!state.ai.streaming) {
      if (state.ai.currentSessionId && state.ai.sessions.some((s) => s.session_id === state.ai.currentSessionId)) {
        await loadAiSessionMessages(state.ai.currentSessionId);
      } else if (state.ai.sessions.length) {
        await loadAiSessionMessages(state.ai.sessions[0].session_id);
      } else {
        state.ai.currentSessionId = null;
        renderAiMessagesList([]);
      }
    }

    if (!preserveResult && !state.ai.currentResult && state.ai.turns.length) {
      state.ai.selectedTurnId = state.ai.turns[0].turn_id;
      showTurnInResultPane(state.ai.turns[0], false);
    }
    renderAiHistorySidebar(true);
    renderAiCommandQueue();
    updateAiTabBadges();
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderAiSessionSelect() {
  const sel = $("#aiSessionSelect");
  if (!sel) return;
  const items = state.ai.sessions || [];
  if (!items.length) {
    sel.innerHTML = `<option value="">${escHtml(I18N.t("ai.newSession"))}</option>`;
    return;
  }
  sel.innerHTML = items
    .map(
      (s) =>
        `<option value="${escHtml(s.session_id)}">${escHtml(s.title || s.session_id)} (${s.msg_count || 0})</option>`
    )
    .join("");
  if (state.ai.currentSessionId) sel.value = state.ai.currentSessionId;
}

async function createNewAiSession() {
  state.ai.currentSessionId = null;
  renderAiMessagesList([]);
  const sel = $("#aiSessionSelect");
  if (sel) sel.value = "";
  switchAiTab("log");
  $("#aiPromptInput")?.focus();
}

function deleteCurrentAiSession() {
  const sid = state.ai.currentSessionId;
  if (!sid) return;
  openConfirm(I18N.t("ai.confirmDeleteSession"), async () => {
    try {
      await aiApiFetch(`/api/ai/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
      state.ai.currentSessionId = null;
      await refreshAiConfigAndSessions();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

async function loadAiSessionMessages(sessionId) {
  if (!sessionId) {
    state.ai.currentSessionId = null;
    renderAiMessagesList([]);
    return;
  }
  state.ai.currentSessionId = sessionId;
  const sel = $("#aiSessionSelect");
  if (sel) sel.value = sessionId;
  try {
    const res = await aiApiFetch(`/api/ai/sessions/${encodeURIComponent(sessionId)}/messages`);
    renderAiMessagesList(res.items || []);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderAiMessagesList(items) {
  const box = $("#aiMessages");
  if (!box) return;
  box.innerHTML = "";
  if (!items.length) {
    box.innerHTML = `<div class="diff-empty">DeepSeek + Agent Harness · ${escHtml(I18N.t("ai.inputPlaceholder"))}</div>`;
    return;
  }
  let curAssistantEl = null;
  let curStepsEl = null;
  let curSteerBox = null;
  let lastTurnId = "";

  items.forEach((m) => {
    const meta = m.meta || {};
    const isSteer = Boolean(meta.is_steer);
    if (m.role === "user" && !isSteer) {
      curAssistantEl = null;
      curStepsEl = null;
      curSteerBox = null;
      lastTurnId = m.turn_id || "";
      const div = document.createElement("div");
      div.className = "ai-msg ai-msg-user";
      if (lastTurnId) div.dataset.turnId = lastTurnId;
      div.innerHTML = `<div class="ai-bubble">${escHtml(m.content).replace(/\n/g, "<br/>")}</div>`;
      box.appendChild(div);
    } else if (m.role === "user" && isSteer) {
      if (curAssistantEl) {
        if (!curSteerBox) {
          curSteerBox = document.createElement("div");
          curSteerBox.className = "ai-steer-box";
          curAssistantEl.insertBefore(curSteerBox, curStepsEl ? curStepsEl.nextSibling : curAssistantEl.firstChild);
        }
        const sr = document.createElement("div");
        sr.className = "ai-steer-row";
        sr.innerHTML =
          `<span class="ai-steer-text" title="${escHtml(m.content)}"><span class="ai-steer-mark">↳</span>${escHtml(m.content)}</span>` +
          `<span class="badge badge-ok">${escHtml(I18N.t("ai.steerDone"))}</span>`;
        curSteerBox.appendChild(sr);
      }
    } else if (m.role === "assistant") {
      if (!curAssistantEl) {
        curAssistantEl = document.createElement("div");
        curAssistantEl.className = "ai-msg ai-msg-assistant";
        if (m.turn_id || lastTurnId) curAssistantEl.dataset.turnId = m.turn_id || lastTurnId;
        curStepsEl = document.createElement("div");
        curStepsEl.className = "ai-tool-steps";
        curAssistantEl.appendChild(curStepsEl);
        box.appendChild(curAssistantEl);
      }
      if (m.reasoning) {
        const det = document.createElement("details");
        det.className = "ai-reasoning";
        det.innerHTML = `<summary>${escHtml(I18N.t("ai.reasoningTitle"))}</summary><div class="ai-reasoning-body">${escHtml(m.reasoning)}</div>`;
        curAssistantEl.appendChild(det);
      }
      if (m.content) {
        const b = document.createElement("div");
        b.className = "ai-bubble";
        b.innerHTML = renderAiMarkdown(m.content);
        curAssistantEl.appendChild(b);

        const tid = m.turn_id || lastTurnId;
        const acts = document.createElement("div");
        acts.className = "ai-msg-actions";
        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "ai-msg-act";
        copyBtn.textContent = I18N.t("ai.resCopy");
        copyBtn.addEventListener("click", () => aiCopyText(m.content, copyBtn));
        acts.appendChild(copyBtn);
        if (tid) {
          const viewBtn = document.createElement("button");
          viewBtn.type = "button";
          viewBtn.className = "ai-msg-act";
          viewBtn.textContent = I18N.t("ai.viewResult");
          viewBtn.addEventListener("click", () => {
            const matched = getAllAiHistoryTurns().find((t) => t.turn_id === tid);
            if (matched) openAiHistoryTurn(matched);
          });
          acts.appendChild(viewBtn);
        }
        curAssistantEl.appendChild(acts);
      }
    } else if (m.role === "tool" && curStepsEl) {
      const rm = aiRiskMeta(meta.risk_level || "read");
      const stCls =
        meta.status === "ok"
          ? "badge-ok"
          : meta.status === "denied_readonly" || meta.status === "rejected"
          ? "badge-warn"
          : "badge-danger";
      const det = document.createElement("details");
      det.className = "ai-tool-card";
      det.innerHTML = `
        <summary>
          <span class="badge ${rm.cls}">${escHtml(rm.label)}</span>
          <span class="ai-tool-name mono">${escHtml(m.tool_name || "tool")}</span>
          <span class="badge ${stCls}">${escHtml(meta.status || "ok")}</span>
          <span class="ai-tool-meta mono">${meta.duration_ms ? `${meta.duration_ms}ms` : ""}</span>
        </summary>
        <div class="ai-tool-body">${escHtml(m.content || "")}</div>
      `;
      curStepsEl.appendChild(det);
    }
  });
  scrollAiFeedBottom();
}

async function saveAiConfig() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  try {
    const res = await aiApiFetch("/api/ai/config", {
      method: "PUT",
      body: JSON.stringify({
        api_key: ($("#aiApiKeyInput")?.value || "").trim(),
        base_url: ($("#aiBaseUrlInput")?.value || "https://api.deepseek.com").trim(),
        model: $("#aiModelSelect")?.value || "deepseek-chat",
        approval_mode: $("#aiApprovalModeSelect")?.value || "write_and_high",
        max_steps: Number($("#aiMaxStepsInput")?.value || 8),
      }),
    });
    renderAiConfigUi(res);
    toast(I18N.t("ai.configSaved"), "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function testAiConnection() {
  if (!canEdit()) {
    toast(I18N.t("auth.readonlyDenied"), "warn");
    return;
  }
  const btn = $("#btnAiTestConn");
  if (btn) {
    btn.disabled = true;
    btn.classList.add("is-busy");
    const testingTip = I18N.t("ai.testing");
    btn.title = testingTip;
    btn.setAttribute("aria-label", testingTip);
  }
  try {
    const res = await aiApiFetch("/api/ai/test", {
      method: "POST",
      body: JSON.stringify({
        api_key: ($("#aiApiKeyInput")?.value || "").trim(),
        base_url: ($("#aiBaseUrlInput")?.value || "").trim(),
        model: $("#aiModelSelect")?.value || "deepseek-chat",
      }),
    });
    toast(I18N.t("ai.testOk", { model: res.model, ms: res.latency_ms }), "ok");
  } catch (err) {
    toast(err.message, "error");
  } finally {
    if (btn) {
      btn.disabled = !canEdit();
      btn.classList.remove("is-busy");
      const connTip = I18N.t("ai.testConn");
      btn.title = connTip;
      btn.setAttribute("aria-label", connTip);
    }
  }
}

function setAiStreamingUi(streaming) {
  state.ai.streaming = streaming;
  // 运行中仍保留发送按钮以便继续向等候序列排队，同时显示停止按钮中止当前执行
  $("#btnAiStop")?.classList.toggle("hidden", !streaming);
  updateAiTabBadges();
}

function stopAiStreaming() {
  if (state.ai.abortCtrl) {
    state.ai.abortCtrl.abort();
    state.ai.abortCtrl = null;
  }
  if (state.ai.activeTurnObj) {
    state.ai.activeTurnObj.status = "cancelled";
  }
  setAiStreamingUi(false);
}

function createAssistantTurnContainer(turnId = "") {
  const box = $("#aiMessages");
  const empty = box.querySelector(".diff-empty");
  if (empty) empty.remove();

  const wrap = document.createElement("div");
  wrap.className = "ai-msg ai-msg-assistant";
  if (turnId) wrap.dataset.turnId = turnId;
  const stepsEl = document.createElement("div");
  stepsEl.className = "ai-tool-steps";
  const steerBox = document.createElement("div");
  steerBox.className = "ai-steer-box hidden";
  const reasonEl = document.createElement("details");
  reasonEl.className = "ai-reasoning hidden";
  reasonEl.innerHTML = `<summary>${escHtml(I18N.t("ai.reasoningTitle"))}</summary><div class="ai-reasoning-body"></div>`;
  const bubbleEl = document.createElement("div");
  bubbleEl.className = "ai-bubble";
  bubbleEl.innerHTML = `<span class="mono-muted">${escHtml(I18N.t("ai.thinking"))}</span>`;
  wrap.appendChild(stepsEl);
  wrap.appendChild(steerBox);
  wrap.appendChild(reasonEl);
  wrap.appendChild(bubbleEl);
  box.appendChild(wrap);
  scrollAiFeedBottom();
  return {
    wrap,
    stepsEl,
    steerBox,
    reasonEl,
    reasonBody: reasonEl.querySelector(".ai-reasoning-body"),
    bubbleEl,
    contentAcc: "",
    reasonAcc: "",
    toolCards: {},
    draftProposal: null,
  };
}

async function applyAiRefreshScope(scope) {
  try {
    if (scope === "definitions" || scope === "all") {
      await refreshDefinitionsData(false);
      refreshDepsBadge();
    }
    if (scope === "monitor" || scope === "all") {
      if (state.view === "monitor") await refreshMonitor();
    }
    if (scope === "dashboard" || scope === "all") {
      if (state.view === "dashboard") await refreshDashboard();
    }
  } catch {
    // 静默忽略刷新竞态
  }
}

async function consumeAiSseResponse(response, turn) {
  if (!response.ok) {
    let msg = `HTTP ${response.status}`;
    try {
      const errData = await response.json();
      msg = errData.detail || msg;
    } catch {}
    turn.bubbleEl.innerHTML = `<span class="text-danger">${escHtml(msg)}</span>`;
    if (state.ai.activeTurnObj) state.ai.activeTurnObj.status = "error";
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buf = "";

  const handleEvent = (ev) => {
    if (!ev || !ev.type) return;
    if (ev.type === "session") {
      if (ev.session_id) state.ai.currentSessionId = ev.session_id;
      if (ev.run_id) state.ai.currentRunId = ev.run_id;
      if (ev.turn_id) {
        state.ai.currentTurnId = ev.turn_id;
        turn.wrap.dataset.turnId = ev.turn_id;
        if (state.ai.activeTurnObj) {
          state.ai.activeTurnObj.turn_id = ev.turn_id;
          state.ai.activeTurnObj.session_id = ev.session_id || state.ai.currentSessionId;
          state.ai.selectedTurnId = ev.turn_id;
        }
      }
      renderAiHistorySidebar(false);
    } else if (ev.type === "step") {
      if (state.ai.activeTurnObj) {
        state.ai.activeTurnObj.step = ev.step || 1;
        updateAiTabBadges();
      }
    } else if (ev.type === "steer_applied") {
      turn.steerBox.querySelectorAll("[data-steer-st]").forEach((el) => {
        el.className = "badge badge-ok";
        el.textContent = I18N.t("ai.steerDone");
      });
    } else if (ev.type === "reasoning_delta") {
      turn.reasonEl.classList.remove("hidden");
      turn.reasonAcc += ev.delta || "";
      turn.reasonBody.textContent = turn.reasonAcc;
    } else if (ev.type === "content_delta") {
      turn.contentAcc += ev.delta || "";
      turn.bubbleEl.innerHTML = renderAiMarkdown(turn.contentAcc);
      if (state.ai.activeTurnObj) state.ai.activeTurnObj.reply = turn.contentAcc;
    } else if (ev.type === "tool_start") {
      const rm = aiRiskMeta(ev.risk_level || "read");
      const det = document.createElement("details");
      det.className = "ai-tool-card";
      det.innerHTML = `
        <summary>
          <span class="badge ${rm.cls}">${escHtml(rm.label)}</span>
          <span class="ai-tool-name mono">${escHtml(ev.name)}</span>
          <span class="badge badge-muted" data-tool-st>${escHtml(I18N.t("ai.toolRunning"))}</span>
          <span class="ai-tool-meta mono" data-tool-ms></span>
        </summary>
        <div class="ai-tool-body">${escHtml(JSON.stringify(ev.arguments || {}, null, 2))}</div>
      `;
      turn.stepsEl.appendChild(det);
      turn.toolCards[ev.tool_call_id] = det;
    } else if (ev.type === "tool_result") {
      let det = turn.toolCards[ev.tool_call_id];
      const rm = aiRiskMeta(ev.risk_level || "read");
      if (!det) {
        det = document.createElement("details");
        det.className = "ai-tool-card";
        det.innerHTML = `
          <summary>
            <span class="badge ${rm.cls}">${escHtml(rm.label)}</span>
            <span class="ai-tool-name mono">${escHtml(ev.name)}</span>
            <span class="badge" data-tool-st></span>
            <span class="ai-tool-meta mono" data-tool-ms></span>
          </summary>
          <div class="ai-tool-body"></div>
        `;
        turn.stepsEl.appendChild(det);
        turn.toolCards[ev.tool_call_id] = det;
      }
      const stEl = det.querySelector("[data-tool-st]");
      const msEl = det.querySelector("[data-tool-ms]");
      const bodyEl = det.querySelector(".ai-tool-body");
      const stMap = {
        ok: { cls: "badge-ok", txt: I18N.t("ai.toolOk") },
        error: { cls: "badge-danger", txt: I18N.t("ai.toolError") },
        denied_readonly: { cls: "badge-warn", txt: I18N.t("ai.toolDenied") },
        rejected: { cls: "badge-warn", txt: I18N.t("ai.toolRejected") },
        blocked: { cls: "badge-warn", txt: I18N.t("ai.toolDenied") },
      };
      const stInfo = stMap[ev.status] || stMap.ok;
      if (stEl) {
        stEl.className = `badge ${stInfo.cls}`;
        stEl.textContent = stInfo.txt;
      }
      if (msEl && ev.duration_ms !== undefined) msEl.textContent = `${ev.duration_ms}ms`;
      if (bodyEl) {
        bodyEl.textContent = JSON.stringify(ev.result ?? { summary: ev.summary }, null, 2);
      }
      if (state.ai.activeTurnObj) {
        state.ai.activeTurnObj.tool_count = (state.ai.activeTurnObj.tool_count || 0) + 1;
      }
      if (ev.draft_proposal && ev.draft_proposal.formula_string) {
        turn.draftProposal = ev.draft_proposal;
        if (state.ai.activeTurnObj) state.ai.activeTurnObj.draft_proposal = ev.draft_proposal;
        const key = `dp_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
        state.ai.draftRegistry[key] = {
          code: ev.draft_proposal.formula_string,
          operands: ev.draft_proposal.operands || null,
        };
        const card = document.createElement("div");
        card.className = "ai-draft-card";
        card.innerHTML = `
          <span><strong>${escHtml(ev.draft_proposal.title || "AI 草稿")}</strong></span>
          <button type="button" class="btn btn-xs btn-primary" data-ai-apply-code="${key}">${escHtml(I18N.t("ai.applyToEditor"))}</button>
        `;
        turn.stepsEl.appendChild(card);
      }
    } else if (ev.type === "approval_required" && ev.tool) {
      const t = ev.tool;
      const rm = aiRiskMeta(t.risk_level || "write");
      const isHigh = t.risk_level === "high_write" || t.risk_level === "high_control";
      const card = document.createElement("div");
      card.className = `ai-approval-card ${isHigh ? "is-high" : ""}`;
      card.innerHTML = `
        <div class="ai-approval-head">
          <span>${escHtml(I18N.t("ai.approvalTitle"))} · <code>${escHtml(t.name)}</code> (${escHtml(t.title || "")})</span>
          <span class="badge ${rm.cls}">${escHtml(rm.label)}</span>
        </div>
        <pre class="ai-approval-args mono">${escHtml(JSON.stringify(t.arguments || {}, null, 2))}</pre>
        <div class="ai-approval-actions">
          <button type="button" class="btn btn-xs" data-ai-reject="${escHtml(ev.approval_id)}">${escHtml(I18N.t("ai.reject"))}</button>
          <button type="button" class="btn btn-xs ${isHigh ? "btn-danger" : "btn-primary"}" data-ai-approve="${escHtml(ev.approval_id)}" ${!canEdit() ? "disabled" : ""}>${escHtml(I18N.t("ai.approve"))}</button>
        </div>
      `;
      turn.stepsEl.appendChild(card);
      if (!turn.contentAcc) {
        turn.bubbleEl.innerHTML = `<span class="mono-muted">${escHtml(I18N.t("ai.approvalTitle"))}</span>`;
      }
    } else if (ev.type === "ui_refresh" && ev.scope) {
      applyAiRefreshScope(ev.scope);
    } else if (ev.type === "error") {
      turn.bubbleEl.innerHTML = `<span class="text-danger">${escHtml(ev.message || "Error")}</span>`;
      if (state.ai.activeTurnObj) state.ai.activeTurnObj.status = "error";
    } else if (ev.type === "done") {
      if (state.ai.activeTurnObj) {
        state.ai.activeTurnObj.status = "done";
        state.ai.activeTurnObj.reply = turn.contentAcc;
        state.ai.activeTurnObj.reasoning = turn.reasonAcc;
        showTurnInResultPane(state.ai.activeTurnObj, false);
      }
    }
    scrollAiFeedBottom();
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    const parts = buf.split("\n\n");
    buf = parts.pop() || "";
    for (const block of parts) {
      const dataLines = block
        .split("\n")
        .filter((l) => l.startsWith("data:"))
        .map((l) => l.slice(5).trim());
      if (!dataLines.length) continue;
      try {
        handleEvent(JSON.parse(dataLines.join("\n")));
      } catch {}
    }
  }
}

async function sendAiPrompt(overrideText = null, options = null) {
  const inp = $("#aiPromptInput");
  const fromQueue = Boolean(options && options.fromQueue);
  const text = (overrideText !== null ? overrideText : inp?.value || "").trim();
  if (!text) return;

  const model = (options && options.model) || $("#aiModelSelect")?.value || "deepseek-chat";

  // 若当前已有指令正在执行，自动排入等候序列（不强行并发覆盖），并清空输入框
  if (!fromQueue && state.ai.streaming) {
    enqueueAiCommand(text, model);
    if (overrideText === null && inp) {
      inp.value = "";
      autoResizeAiInput();
      resetAiInputHistCursor();
    }
    return;
  }

  if (overrideText === null && inp) {
    inp.value = "";
    autoResizeAiInput();
    resetAiInputHistCursor();
  }

  if (state.ai.activeTab === "result") switchAiTab("log");

  const tempTurnId = `turn_${Date.now().toString(36)}_${Math.random().toString(16).slice(2, 6)}`;
  state.ai.currentTurnId = tempTurnId;
  state.ai.selectedTurnId = tempTurnId;
  state.ai.activeTurnObj = {
    turn_id: tempTurnId,
    session_id: state.ai.currentSessionId || "",
    model,
    prompt: text,
    steers: [],
    reply: "",
    reasoning: "",
    tool_count: 0,
    draft_proposal: null,
    status: "working",
    step: 1,
    created_at: new Date().toISOString(),
  };
  renderAiHistorySidebar(false);

  const box = $("#aiMessages");
  const empty = box.querySelector(".diff-empty");
  if (empty) empty.remove();
  const userDiv = document.createElement("div");
  userDiv.className = "ai-msg ai-msg-user";
  userDiv.dataset.turnId = tempTurnId;
  userDiv.innerHTML = `<div class="ai-bubble">${escHtml(text).replace(/\n/g, "<br/>")}</div>`;
  box.appendChild(userDiv);

  const turn = createAssistantTurnContainer(tempTurnId);
  state.ai._liveTurnDom = turn;
  const ctrl = new AbortController();
  state.ai.abortCtrl = ctrl;
  setAiStreamingUi(true);

  try {
    const resp = await fetch("/api/ai/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-AI-Client-Id": getAiClientId(),
      },
      signal: ctrl.signal,
      body: JSON.stringify({
        message: text,
        session_id: state.ai.currentSessionId,
        turn_id: tempTurnId,
        model,
        ui_context: collectAiUiContext(),
      }),
    });
    await consumeAiSseResponse(resp, turn);
  } catch (err) {
    if (err.name === "AbortError") {
      if (state.ai.activeTurnObj) state.ai.activeTurnObj.status = "cancelled";
    } else {
      turn.bubbleEl.innerHTML = `<span class="text-danger">${escHtml(err.message)}</span>`;
      if (state.ai.activeTurnObj) state.ai.activeTurnObj.status = "error";
    }
  } finally {
    const finishedTurn = state.ai.activeTurnObj;
    state.ai.abortCtrl = null;
    state.ai.currentRunId = null;
    state.ai.currentTurnId = null;
    state.ai.activeTurnObj = null;
    state.ai._liveTurnDom = null;
    setAiStreamingUi(false);

    try {
      const [sessRes, turnsRes] = await Promise.all([
        aiApiFetch("/api/ai/sessions?limit=40"),
        aiApiFetch("/api/ai/turns?limit=150"),
      ]);
      state.ai.sessions = sessRes.items || [];
      state.ai.turns = turnsRes.items || [];
      renderAiSessionSelect();
      renderAiHistorySidebar(true);
      if (finishedTurn && finishedTurn.status === "done" && finishedTurn.reply) {
        const persisted = state.ai.turns.find((t) => t.turn_id === finishedTurn.turn_id) || finishedTurn;
        state.ai.selectedTurnId = persisted.turn_id;
        showTurnInResultPane(persisted, state.ai.queue.length === 0 && state.ai.activeTab !== "split");
      }
    } catch {}

    flushNextAiQueuedCommand();
  }
}

async function resolveAiApproval(approvalId, approved, cardEl) {
  if (state.ai.streaming) return;
  if (cardEl) {
    cardEl.querySelectorAll("button").forEach((b) => (b.disabled = true));
  }
  const turn = createAssistantTurnContainer(state.ai.selectedTurnId || "");
  state.ai._liveTurnDom = turn;
  const ctrl = new AbortController();
  state.ai.abortCtrl = ctrl;
  setAiStreamingUi(true);
  try {
    const resp = await fetch(`/api/ai/approvals/${encodeURIComponent(approvalId)}/resolve`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-AI-Client-Id": getAiClientId(),
      },
      signal: ctrl.signal,
      body: JSON.stringify({ approved }),
    });
    await consumeAiSseResponse(resp, turn);
  } catch (err) {
    if (err.name !== "AbortError") {
      turn.bubbleEl.innerHTML = `<span class="text-danger">${escHtml(err.message)}</span>`;
    }
  } finally {
    state.ai.abortCtrl = null;
    state.ai.currentRunId = null;
    state.ai._liveTurnDom = null;
    setAiStreamingUi(false);
    await refreshAiConfigAndSessions(true);
    flushNextAiQueuedCommand();
  }
}

function triggerAiQuickTask(kind) {
  const ctx = collectAiUiContext();
  const prompts = {
    health: "请帮我做一次全站公式健康巡检：调用大屏态势、异常公式列表、依赖冲突和慢计算排行，按优先级给出排查和修复建议。",
    current: ctx.selected_formula_id
      ? `请诊断当前选中的公式（ID=${ctx.selected_formula_id}）：检查其代码、变量绑定、执行历史与静态校核结果，如有隐患或可优化点请给出修复草稿。`
      : "请列出当前报错或待运行的公式，并挑选最急需处理的一条做详细诊断。",
    deps: "请分析全站公式读写依赖拓扑和 P95 慢计算排行榜，指出存在写冲突、优先级倒挂、循环依赖或超阈值的公式并给出具体优化方案。",
    create: "请先查看工作区 SQLite 数据库与模板库，帮我设计一条新公式（请先告知有哪些库表和推荐模板，再按我确认后的测点生成草稿并试算）。",
    audit: "请查询近期操作审计日志，总结最近的关键配置变更、版本回滚或异常登录记录。",
  };
  const q = prompts[kind];
  if (!q) return;
  if (!state.ai.config?.has_api_key) {
    const inp = $("#aiPromptInput");
    if (inp) {
      inp.value = q;
      autoResizeAiInput();
    }
    $("#aiSettingsPanel")?.classList.remove("hidden");
    toast(I18N.t("ai.noKeyWarn"), "warn");
    return;
  }
  sendAiPrompt(q);
}

/* ---- 8I. 统一初始化 AI 控制台事件绑定 ---- */

function initAiConsoleUi() {
  // 恢复侧栏与分屏偏好
  const savedSbOpen = localStorage.getItem(AI_LS_SB_OPEN);
  state.ai.sidebarOpen = savedSbOpen === null ? true : savedSbOpen === "1";
  state.ai.sidebarMode = localStorage.getItem(AI_LS_SB_MODE) === "floating" ? "floating" : "docked";
  const savedSbW = parseInt(localStorage.getItem(AI_LS_SB_W) || "", 10);
  if (Number.isFinite(savedSbW) && savedSbW >= 180 && savedSbW <= 380) state.ai.sidebarWidth = savedSbW;
  const savedSplit = parseFloat(localStorage.getItem(AI_LS_SPLIT_W) || "");
  if (Number.isFinite(savedSplit) && savedSplit >= 25 && savedSplit <= 70) {
    $("#aiModalDialog")?.style.setProperty("--ai-split-log-w", `${savedSplit}%`);
  }

  initAiWindowGeometry();
  updateAiClientIdPill();

  // 顶栏按钮
  $("#btnOpenAi")?.addEventListener("click", openAiModal);
  $("#btnCloseAi")?.addEventListener("click", closeAiModal);
  $("#btnAiMaxToggle")?.addEventListener("click", () => setAiMaximized(!state.ai.maximized));
  $("#btnAiClientId")?.addEventListener("click", () => {
    openConfirm(`${I18N.t("ai.clientIdTip")}\n${getAiClientId()}`, rotateAiClientId);
  });
  $("#btnAiToggleSettings")?.addEventListener("click", () => {
    $("#aiSettingsPanel")?.classList.toggle("hidden");
  });
  $("#btnAiSaveConfig")?.addEventListener("click", saveAiConfig);
  $("#btnAiTestConn")?.addEventListener("click", testAiConnection);
  $("#btnAiNewSession")?.addEventListener("click", createNewAiSession);
  $("#btnAiDelSession")?.addEventListener("click", deleteCurrentAiSession);
  $("#aiSessionSelect")?.addEventListener("change", (e) => loadAiSessionMessages(e.target.value));

  // 左侧历史指令栏交互
  $("#btnAiToggleSidebar")?.addEventListener("click", () => {
    state.ai.sidebarOpen = !state.ai.sidebarOpen;
    localStorage.setItem(AI_LS_SB_OPEN, state.ai.sidebarOpen ? "1" : "0");
    applyAiSidebarLayout();
  });
  $("#btnAiSbClose")?.addEventListener("click", () => {
    state.ai.sidebarOpen = false;
    localStorage.setItem(AI_LS_SB_OPEN, "0");
    applyAiSidebarLayout();
  });
  $("#aiSbBackdrop")?.addEventListener("click", () => {
    state.ai.sidebarOpen = false;
    localStorage.setItem(AI_LS_SB_OPEN, "0");
    applyAiSidebarLayout();
  });
  $("#btnAiSbMode")?.addEventListener("click", () => {
    state.ai.sidebarMode = state.ai.sidebarMode === "docked" ? "floating" : "docked";
    localStorage.setItem(AI_LS_SB_MODE, state.ai.sidebarMode);
    applyAiSidebarLayout();
  });
  $("#btnAiSbRefresh")?.addEventListener("click", () => refreshAiConfigAndSessions(true));
  $("#btnAiSbClearAll")?.addEventListener("click", confirmClearAllAiHistory);

  let aiSbSearchTimer = null;
  $("#aiSbSearch")?.addEventListener("input", () => {
    clearTimeout(aiSbSearchTimer);
    aiSbSearchTimer = setTimeout(() => renderAiHistorySidebar(true), 120);
  });
  $("#aiSbTimeFilter")?.addEventListener("change", () => renderAiHistorySidebar(true));
  $("#aiSbStatusFilter")?.addEventListener("change", () => renderAiHistorySidebar(true));
  $("#btnAiSbReset")?.addEventListener("click", () => {
    if ($("#aiSbSearch")) $("#aiSbSearch").value = "";
    if ($("#aiSbTimeFilter")) $("#aiSbTimeFilter").value = "all";
    if ($("#aiSbStatusFilter")) $("#aiSbStatusFilter").value = "all";
    renderAiHistorySidebar(true);
  });

  $("#aiHistSidebar")?.addEventListener("contextmenu", (ev) => openAiSbContextMenu(ev, null));
  $("#aiCtxReuse")?.addEventListener("click", () => {
    const t = _aiCtxTargetTurn;
    closeAiSbContextMenu();
    if (!t || !t.prompt) return;
    const inp = $("#aiPromptInput");
    if (inp) {
      inp.value = t.prompt;
      autoResizeAiInput();
      inp.focus();
      inp.setSelectionRange(inp.value.length, inp.value.length);
    }
  });
  $("#aiCtxDeleteOne")?.addEventListener("click", () => {
    const t = _aiCtxTargetTurn;
    closeAiSbContextMenu();
    if (t) confirmDeleteAiTurn(t);
  });
  $("#aiCtxDeleteFiltered")?.addEventListener("click", () => {
    closeAiSbContextMenu();
    const { items } = collectFilteredAiTurns();
    const delIds = items.filter((t) => t.status !== "working").map((t) => t.turn_id);
    if (!delIds.length) return;
    openConfirm(I18N.t("ai.confirmDeleteFiltered", { n: delIds.length }), () => deleteAiTurnsByIds(delIds));
  });
  $("#aiCtxClearAll")?.addEventListener("click", () => {
    closeAiSbContextMenu();
    confirmClearAllAiHistory();
  });
  document.addEventListener("click", closeAiSbContextMenu);
  $("#aiSbList")?.addEventListener("scroll", () => syncAiSbIndicator(true), { passive: true });

  // 左侧历史栏右缘拖拽调宽
  const sbResizer = $("#aiSbResizer");
  if (sbResizer) {
    sbResizer.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      const startX = e.clientX;
      const startW = state.ai.sidebarWidth;
      sbResizer.classList.add("is-dragging");
      const onMove = (ev) => {
        state.ai.sidebarWidth = Math.max(180, Math.min(380, Math.round(startW + (ev.clientX - startX))));
        $("#aiModalDialog")?.style.setProperty("--ai-sb-w", `${state.ai.sidebarWidth}px`);
      };
      const onUp = () => {
        sbResizer.classList.remove("is-dragging");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        localStorage.setItem(AI_LS_SB_W, String(state.ai.sidebarWidth));
        syncAiSbIndicator(true);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });
    sbResizer.addEventListener("dblclick", () => {
      state.ai.sidebarWidth = 248;
      localStorage.setItem(AI_LS_SB_W, "248");
      $("#aiModalDialog")?.style.setProperty("--ai-sb-w", "248px");
      syncAiSbIndicator(true);
    });
  }

  // 分页切换与分屏拖拽调宽
  $("#aiTabLog")?.addEventListener("click", () => switchAiTab("log"));
  $("#aiTabResult")?.addEventListener("click", () => switchAiTab("result"));
  $("#aiTabSplit")?.addEventListener("click", () => switchAiTab(state.ai.activeTab === "split" ? "result" : "split"));

  const splitResizer = $("#aiSplitResizer");
  if (splitResizer) {
    splitResizer.addEventListener("pointerdown", (e) => {
      if (state.ai.activeTab !== "split") return;
      e.preventDefault();
      const stage = $("#aiStageBody");
      if (!stage) return;
      splitResizer.classList.add("is-dragging");
      const onMove = (ev) => {
        const rect = stage.getBoundingClientRect();
        if (rect.width <= 0) return;
        const pct = Math.max(25, Math.min(70, ((ev.clientX - rect.left) / rect.width) * 100));
        $("#aiModalDialog")?.style.setProperty("--ai-split-log-w", `${pct.toFixed(1)}%`);
        localStorage.setItem(AI_LS_SPLIT_W, pct.toFixed(1));
      };
      const onUp = () => {
        splitResizer.classList.remove("is-dragging");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });
    splitResizer.addEventListener("dblclick", () => {
      $("#aiModalDialog")?.style.setProperty("--ai-split-log-w", "44%");
      localStorage.setItem(AI_LS_SPLIT_W, "44");
    });
  }

  // 独立结果页工具栏
  $("#btnAiResPrev")?.addEventListener("click", () => stepAiResultTurn(-1));
  $("#btnAiResNext")?.addEventListener("click", () => stepAiResultTurn(1));
  $("#btnAiResMode")?.addEventListener("click", () => {
    if (state.ai.currentResult?.embeddedHtml) {
      state.ai.currentResult.showSource = !state.ai.currentResult.showSource;
      renderAiResultPane(state.ai.currentResult, true);
    }
  });
  $("#btnAiResCopy")?.addEventListener("click", () => {
    if (state.ai.currentResult?.text) aiCopyText(state.ai.currentResult.text);
  });
  $("#btnAiResPrint")?.addEventListener("click", () => {
    const iframe = $("#aiResultViewport iframe.ai-result-iframe");
    if (iframe?.contentWindow) {
      try { iframe.contentWindow.focus(); iframe.contentWindow.print(); return; } catch {}
    }
    window.print();
  });
  $("#btnAiResFullscreen")?.addEventListener("click", async () => {
    const vp = $("#aiResultViewport");
    if (!vp) return;
    try {
      if (document.fullscreenElement === vp) await document.exitFullscreen();
      else await vp.requestFullscreen();
    } catch {}
  });
  $("#btnAiResOpenExt")?.addEventListener("click", () => {
    const emb = state.ai.currentResult?.embeddedHtml;
    if (!emb) return;
    const blob = new Blob([injectThemeIntoAiHtml(emb.html)], { type: "text/html; charset=utf-8" });
    const url = URL.createObjectURL(blob);
    window.open(url, "_blank");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  });
  $("#btnAiResDownload")?.addEventListener("click", () => {
    const res = state.ai.currentResult;
    if (!res) return;
    if (res.embeddedHtml) {
      aiDownloadBlob(new Blob([injectThemeIntoAiHtml(res.embeddedHtml.html)], { type: "text/html; charset=utf-8" }), res.embeddedHtml.filename);
    } else {
      aiDownloadBlob(new Blob([res.text || ""], { type: "text/markdown; charset=utf-8" }), "ai_result.md");
    }
  });

  // 等候队列托盘折叠、显式入队、顺序执行、清空、快捷芯片与输入区
  $("#aiQueueHead")?.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;
    state.ai.queueCollapsed = !state.ai.queueCollapsed;
    renderAiCommandQueue();
  });
  $("#btnAiQueueRun")?.addEventListener("click", (e) => {
    e.stopPropagation();
    flushNextAiQueuedCommand();
  });
  $("#btnAiQueueClear")?.addEventListener("click", (e) => {
    e.stopPropagation();
    if (!state.ai.queue.length) return;
    state.ai.queue = [];
    renderAiCommandQueue();
  });
  const enqueueFromInput = () => {
    const inp = $("#aiPromptInput");
    const text = (inp?.value || "").trim();
    if (!text) return;
    enqueueAiCommand(text, $("#aiModelSelect")?.value || "deepseek-chat");
    inp.value = "";
    autoResizeAiInput();
    resetAiInputHistCursor();
    inp.focus();
  };
  $("#btnAiEnqueue")?.addEventListener("click", enqueueFromInput);
  $("#btnAiSend")?.addEventListener("click", () => sendAiPrompt());
  $("#btnAiStop")?.addEventListener("click", stopAiStreaming);

  const promptInp = $("#aiPromptInput");
  if (promptInp) {
    promptInp.addEventListener("input", () => {
      resetAiInputHistCursor();
      autoResizeAiInput();
    });
    promptInp.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        enqueueFromInput();
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendAiPrompt();
        return;
      }
      if ((e.key === "ArrowUp" || e.key === "ArrowDown") && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) {
        const val = promptInp.value;
        const pos = promptInp.selectionStart ?? 0;
        const end = promptInp.selectionEnd ?? pos;
        const inBrowse = _aiInputHist.index !== -1;
        if (e.key === "ArrowUp") {
          const onFirstLine = pos === end && val.slice(0, pos).indexOf("\n") === -1;
          if (!inBrowse && !onFirstLine) return;
          if (!inBrowse) {
            const hist = getAiSentPromptHistory();
            if (!hist.length) return;
            _aiInputHist.snapshot = hist;
            _aiInputHist.draft = val;
            _aiInputHist.index = hist.length - 1;
          } else if (_aiInputHist.index > 0) {
            _aiInputHist.index -= 1;
          } else {
            e.preventDefault();
            return;
          }
          e.preventDefault();
          const next = _aiInputHist.snapshot[_aiInputHist.index] || "";
          promptInp.value = next;
          autoResizeAiInput();
          promptInp.setSelectionRange(next.length, next.length);
        } else if (e.key === "ArrowDown" && inBrowse) {
          e.preventDefault();
          if (_aiInputHist.index < _aiInputHist.snapshot.length - 1) {
            _aiInputHist.index += 1;
            const next = _aiInputHist.snapshot[_aiInputHist.index] || "";
            promptInp.value = next;
            autoResizeAiInput();
            promptInp.setSelectionRange(next.length, next.length);
          } else {
            const d = _aiInputHist.draft;
            resetAiInputHistCursor();
            promptInp.value = d;
            autoResizeAiInput();
            promptInp.setSelectionRange(d.length, d.length);
          }
        }
      }
    });
  }

  $$("[data-ai-quick]").forEach((btn) => {
    btn.addEventListener("click", () => triggerAiQuickTask(btn.dataset.aiQuick));
  });

  // 消息区与结果区事件委托（填入编辑器 / 复制代码块 / 审批批准与拒绝）
  const delegateAiClick = (e) => {
    const applyBtn = e.target.closest("[data-ai-apply-code]");
    if (applyBtn) {
      const entry = state.ai.draftRegistry[applyBtn.dataset.aiApplyCode];
      if (entry) applyAiDraftToEditor(entry.code, entry.operands);
      return;
    }
    const copyBtn = e.target.closest("[data-ai-copy-code]");
    if (copyBtn) {
      const entry = state.ai.draftRegistry[copyBtn.dataset.aiCopyCode];
      if (entry) aiCopyText(entry.code, copyBtn);
      return;
    }
    const approveBtn = e.target.closest("[data-ai-approve]");
    if (approveBtn) {
      resolveAiApproval(approveBtn.dataset.aiApprove, true, approveBtn.closest(".ai-approval-card"));
      return;
    }
    const rejectBtn = e.target.closest("[data-ai-reject]");
    if (rejectBtn) {
      resolveAiApproval(rejectBtn.dataset.aiReject, false, rejectBtn.closest(".ai-approval-card"));
    }
  };
  $("#aiMessages")?.addEventListener("click", delegateAiClick);
  $("#aiResultViewport")?.addEventListener("click", delegateAiClick);
  $("#aiMessages")?.addEventListener("scroll", updateAiScrollBottomBtn, { passive: true });
  $("#btnAiScrollBottom")?.addEventListener("click", () => scrollAiFeedBottom(true));
}

/* ---------------- 全局即时悬停提示气泡（Tooltip） ---------------- */

const _uiTooltipState = {
  timer: null,
  activeEl: null,
};

function restoreNativeTitle(el) {
  if (!el || !el.dataset) return;
  const saved = el.dataset.origTitle;
  delete el.dataset.origTitle;
  // 若悬停期间 JS 已更新了新的 title，则保留最新值，不被旧值覆盖
  if (saved && !el.getAttribute("title")) {
    el.setAttribute("title", saved);
  }
}

function hideInstantTooltip() {
  if (_uiTooltipState.timer) {
    clearTimeout(_uiTooltipState.timer);
    _uiTooltipState.timer = null;
  }
  if (_uiTooltipState.activeEl) {
    restoreNativeTitle(_uiTooltipState.activeEl);
    _uiTooltipState.activeEl = null;
  }
  const tip = $("#uiTooltip");
  if (tip) {
    tip.classList.remove("is-visible", "is-top");
    tip.classList.add("hidden");
    tip.setAttribute("aria-hidden", "true");
  }
}

function positionInstantTooltip(targetEl, tipEl) {
  const rect = targetEl.getBoundingClientRect();
  if (!rect.width && !rect.height) return;
  tipEl.classList.remove("hidden");
  tipEl.style.left = "0px";
  tipEl.style.top = "0px";
  const tipRect = tipEl.getBoundingClientRect();
  const gap = 8;
  const margin = 8;
  const vw = window.innerWidth;
  const vh = window.innerHeight;

  let left = rect.left + rect.width / 2 - tipRect.width / 2;
  left = Math.max(margin, Math.min(left, vw - tipRect.width - margin));

  let top = rect.bottom + gap;
  let placeTop = false;
  if (top + tipRect.height > vh - margin && rect.top - gap - tipRect.height >= margin) {
    top = rect.top - gap - tipRect.height;
    placeTop = true;
  }

  tipEl.classList.toggle("is-top", placeTop);
  tipEl.style.left = `${Math.round(left)}px`;
  tipEl.style.top = `${Math.round(top)}px`;
  tipEl.setAttribute("aria-hidden", "false");
  requestAnimationFrame(() => tipEl.classList.add("is-visible"));
}

function showInstantTooltipFor(el) {
  const tip = $("#uiTooltip");
  if (!tip || !el) return;
  const text = (el.getAttribute("title") || el.dataset?.origTitle || "").trim();
  if (!text) return;

  if (_uiTooltipState.activeEl && _uiTooltipState.activeEl !== el) {
    hideInstantTooltip();
  }
  _uiTooltipState.activeEl = el;
  // 暂存并临时清空原生 title，防止浏览器 600ms 后弹出双重重叠提示框
  if (el.getAttribute("title")) {
    el.dataset.origTitle = el.getAttribute("title");
    el.removeAttribute("title");
  }
  if (_uiTooltipState.timer) clearTimeout(_uiTooltipState.timer);
  _uiTooltipState.timer = setTimeout(() => {
    _uiTooltipState.timer = null;
    if (_uiTooltipState.activeEl !== el || !document.body.contains(el)) return;
    const latest = (el.getAttribute("title") || el.dataset?.origTitle || "").trim();
    if (!latest) return;
    tip.textContent = latest;
    positionInstantTooltip(el, tip);
  }, 110);
}

function initInstantTooltips() {
  const selector = "button[title], button[data-orig-title], a[title], a[data-orig-title], [data-i18n-title]";

  document.addEventListener("mouseover", (e) => {
    const el = e.target?.closest?.(selector);
    if (!el || el === _uiTooltipState.activeEl) return;
    if (!(el.getAttribute("title") || el.dataset?.origTitle)) return;
    showInstantTooltipFor(el);
  });

  document.addEventListener("mouseout", (e) => {
    const active = _uiTooltipState.activeEl;
    if (!active) return;
    const related = e.relatedTarget;
    if (related && active.contains(related)) return;
    if (e.target && active.contains(e.target)) {
      hideInstantTooltip();
    }
  });

  document.addEventListener("focusin", (e) => {
    const el = e.target?.closest?.(selector);
    if (!el || !(el.getAttribute("title") || el.dataset?.origTitle)) return;
    showInstantTooltipFor(el);
  });

  document.addEventListener("focusout", () => hideInstantTooltip());
  document.addEventListener("mousedown", () => hideInstantTooltip(), true);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") hideInstantTooltip();
  });
  window.addEventListener("scroll", () => hideInstantTooltip(), true);
  window.addEventListener("resize", () => hideInstantTooltip());
}

/* ---------------- 初始化入口 ---------------- */

async function bootstrap() {
  const savedTheme =
    localStorage.getItem("formula_theme_v2") ||
    "celestial-aurora";
  applyTheme(savedTheme);
  I18N.apply();
  initInstantTooltips();
  updatePrefsButtonTitle();
  updateFullscreenButtonUi();
  updateFilterBadges();
  startLiveClock();
  initHoverSidebar();
  initSplitters();
  bindEvents();
  bindAdvancedFeatureEvents();

  try {
    await loadMeta();
    await refreshDefinitionsData(false);
    refreshDepsBadge();
    switchView(state.view, false);
  } catch (err) {
    toast(err.message, "error");
  }
}

document.addEventListener("DOMContentLoaded", bootstrap);
