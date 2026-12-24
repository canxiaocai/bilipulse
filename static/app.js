/**
 * BiliPulse // SIGNAL STUDIO — Frontend Telemetry Controller
 * Integrates architectural DOM (@shell), kinetic CSS (@motion-css),
 * oscilloscope charts & motion (@viz), and synthetic stream (@controller).
 */

import {
  renderTelemetryChart,
  clearChartsInGroup,
  renderLaunchBenchmarkChart,
  clearLaunchBenchmarkChart,
} from "./charts.js?v=20261224d";
import {
  animateNumber,
  runViewTransition,
  staggerEnter,
  positionSlidingIndicator,
  prefersReducedMotion,
} from "./motion.js?v=20261224d";
import {
  readBootSnapshot,
  writeBootSnapshot,
  clearBootSnapshot,
  idbPut,
  idbGetAllRecent,
  idbDelete,
  idbDeleteByPrefix,
  idbClearAll,
  getCachedEtagEntry,
  setCachedEtagEntry,
  clearCachedEtags,
} from "./cache-store.js?v=20261224d";

let demoMod = null;
let demoModPromise = null;

async function ensureDemoModule() {
  if (demoMod) return demoMod;
  if (!demoModPromise) {
    demoModPromise = import("./demo-data.js?v=20261224d").then((mod) => {
      demoMod = mod;
      return mod;
    });
  }
  return demoModPromise;
}

function sanitizeFallbackSvgText(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function buildFallbackCoverSvg(seedText = "暂无封面") {
  const safeLabel = sanitizeFallbackSvgText(String(seedText || "暂无封面").slice(0, 14));
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180">
    <rect width="320" height="180" fill="#0A0E17"/>
    <line x1="0" y1="60" x2="320" y2="60" stroke="#1B2434" stroke-width="1"/>
    <line x1="0" y1="120" x2="320" y2="120" stroke="#1B2434" stroke-width="1"/>
    <line x1="106" y1="0" x2="106" y2="180" stroke="#1B2434" stroke-width="1"/>
    <line x1="214" y1="0" x2="214" y2="180" stroke="#1B2434" stroke-width="1"/>
    <polygon points="132,64 188,64 188,108 180,116 132,116" fill="none" stroke="#00E5FF" stroke-width="1.6"/>
    <polygon points="152,78 172,90 152,102" fill="#FF2A7A"/>
    <text x="160" y="148" text-anchor="middle" fill="#94A3B8" font-family="Consolas,monospace" font-size="12" font-weight="700">${safeLabel}</text>
  </svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

let cachedDefaultAvatarSvg = "";
function buildDemoAvatarSvg(accent = "#FF2A7A", accent2 = "#00E5FF") {
  if (accent === "#FF2A7A" && accent2 === "#00E5FF" && cachedDefaultAvatarSvg) {
    return cachedDefaultAvatarSvg;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
    <rect width="64" height="64" fill="#0B101B"/>
    <polygon points="0,0 64,0 64,4 0,4" fill="${accent}"/>
    <polygon points="10,14 54,14 54,48 46,56 10,56" fill="#111A2B" stroke="${accent2}" stroke-width="2"/>
    <polyline points="16,36 24,36 28,24 35,44 40,32 48,32" fill="none" stroke="${accent}" stroke-width="2.6"/>
    <circle cx="48" cy="32" r="2.6" fill="${accent2}"/>
  </svg>`;
  const uri = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  if (accent === "#FF2A7A" && accent2 === "#00E5FF") {
    cachedDefaultAvatarSvg = uri;
  }
  return uri;
}

const THEME_STORAGE_KEY = "bilipulse_theme";
const ACTIVE_UID_STORAGE_KEY = "bilipulse_active_uid";
const DEMO_PULSE_INTERVAL_MS = 3500;
const REAL_POLL_INTERVAL_MS = 60000;
const FALLBACK_POLL_INTERVAL_MS = 10000;
const LIVE_SYNC_DEBOUNCE_MS = 220;
const ACCOUNTS_REFRESH_DEBOUNCE_MS = 3500;
const FOCUS_SYNC_MIN_GAP_MS = 3000;
const LEADERBOARD_PAGE_SIZE = 50;
const LEADERBOARD_API_MAX = 5000;
const DASHBOARD_CHART_MAX_POINTS = 480;
const DASHBOARD_CACHE_MAX_ENTRIES = 32;
const CACHE_SOFT_TTL_MS = 180000;
const ACCOUNT_PREFETCH_DELAY_MS = 30;
const ACCOUNT_SWITCH_LOADING_DELAY_MS = 120;
const VIDEO_HISTORY_CACHE_MAX_ENTRIES = 64;
const VIDEO_PREFETCH_DELAY_MS = 180;
const VIDEO_MODAL_LOADING_DELAY_MS = 95;
const VIDEO_BENCH_CACHE_FRESH_MS = 60000;
const VIDEO_BENCH_CACHE_STALE_MS = 180000;

const PERSONAL_EARNINGS_UID = "3690980052044072";
const PERSONAL_EARNINGS_DEFAULT_PERIOD = "2026-p1";

const state = {
  hours: 24,
  theme: "dark",
  backendUid: "",
  activeUid: "",
  accounts: [],
  lastConfirmedAccounts: [],
  backendSettings: null,
  demoMode: false,
  demoTransitionToken: 0,
  demoLivePulse: true,
  demoDataset: null,
  dashboard: null,
  videos: [],
  totalVideos: 0,
  allVideosLoaded: false,
  onlineLimit: LEADERBOARD_PAGE_SIZE,
  playsLimit: LEADERBOARD_PAGE_SIZE,
  isManualCrawling: false,
  dashboardReqSeq: 0,
  dashboardAbortController: null,
  snapshotsReqSeq: 0,
  snapshotsAbortController: null,
  snapshotsLoadingTimer: null,
  accountSwitchLoadingTimer: null,
  videosExpandAbortController: null,
  accountPrefetchTimer: null,
  accountPrefetch: null,
  videoHistoryPrefetchTimer: null,
  videoHistoryPrefetch: null,
  videoBenchPrefetch: null,
  videoDetailPrefetch: null,
  compareBoardDirty: true,
  snapshotCache: new Map(),
  dashboardCache: new Map(),
  videoHistoryCache: new Map(),
  globalCacheEpoch: 0,
  uidCacheEpochs: new Map(),
  accountModalMode: "add",
  accountModalUid: "",
  deleteTargetUid: "",
  adminAuth: {
    enabled: false,
    authenticated: true,
    source: "none",
  },
  pendingAdminAction: null,
  isSidebarMobile: false,
  isSidebarOpen: false,
  modalBvid: null,
  modalTitle: "",
  modalHours: 24,
  modalReqSeq: 0,
  modalAbortController: null,
  modalLoadingTimer: null,
  modalPoints: null,
  modalBenchScatterView: "scale",
  modalCurveHorizon: 48,
  modalBenchHours: null,
  modalBenchReqSeq: 0,
  modalBenchAbortController: null,
  modalBenchPayload: null,
  launchBenchmarkCache: new Map(),
  demoTimer: null,
  pollTimer: null,
  pollIntervalMs: 0,
  liveEventSource: null,
  liveEventConnected: false,
  liveEventWasDisconnected: false,
  liveEventRev: 0,
  liveRefreshTimer: null,
  liveRefreshInFlight: false,
  liveRefreshPending: false,
  accountsRefreshTimer: null,
  accountsRefreshInFlight: false,
  accountsRefreshPending: false,
  liveSyncDirty: false,
  lastDashboardSyncMs: 0,
  onlineRowCache: new Map(),
  playsRowCache: new Map(),
  compareFollowersCache: new Map(),
  compareOnlineCache: new Map(),
  activeTab: "tab-overview",
  compareSortMode: "metric",
  accountReorderSeq: 0,
  accountReorderInFlight: 0,
  settingsReqSeq: 0,
  settingsAbortController: null,
  postMutationTimers: [],
  zoneLookupReqSeq: 0,
  zoneLookupAbortController: null,
};

/* ---------- Escaping, URL Safety & Formatters ---------- */

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeUrl(url, { allowDataSvg = false } = {}) {
  const raw = String(url ?? "").trim();
  if (!raw) return "";
  if (raw.startsWith("//")) {
    return `https:${raw}`;
  }
  if (raw.startsWith("https://") || raw.startsWith("http://")) {
    return raw;
  }
  if (allowDataSvg && (raw.startsWith("data:image/svg+xml") || raw.startsWith("/"))) {
    return raw;
  }
  return "";
}

function fmtNumber(val) {
  if (val === null || val === undefined || val === "" || Number.isNaN(Number(val))) {
    return "--";
  }
  return Math.round(Number(val)).toLocaleString("zh-CN");
}

function extractApproxOnlineLabel(raw) {
  const text = String(raw ?? "").trim();
  if (/^\d+(?:\.\d+)?[万亿]?\+$/.test(text)) {
    return text;
  }
  return "";
}

function fmtVideoOnlineCount(count, raw = "") {
  const approx = extractApproxOnlineLabel(raw);
  if (approx && Number(count) > 0) {
    return approx;
  }
  return fmtNumber(count);
}

function fmtCompact(val) {
  const num = Number(val);
  if (val === null || val === undefined || val === "" || Number.isNaN(num)) return "--";
  if (Math.abs(num) >= 100000000) return `${(num / 100000000).toFixed(2)}亿`;
  if (Math.abs(num) >= 10000) return `${(num / 10000).toFixed(1)}万`;
  return Math.round(num).toLocaleString("zh-CN");
}

function fmtDelta(delta, unit = "") {
  if (delta === null || delta === undefined || Number.isNaN(Number(delta))) {
    return `<span class="delta-flat">● 基准建立中</span>`;
  }
  const num = Math.round(Number(delta));
  if (num > 0) {
    return `<span class="delta-up">▲ +${fmtNumber(num)}${escapeHtml(unit)}</span> <span class="muted">较上次</span>`;
  }
  if (num < 0) {
    return `<span class="delta-down">▼ ${fmtNumber(num)}${escapeHtml(unit)}</span> <span class="muted">较上次</span>`;
  }
  return `<span class="delta-flat">● 0${escapeHtml(unit)} 持平</span> <span class="muted">较上次</span>`;
}

function fmtTime(isoStr) {
  if (!isoStr) return "--";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  return d.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function fmtShortTime(isoStr) {
  if (!isoStr) return "--:--";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "--:--";
  return d.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function fmtEpochDate(sec) {
  const n = Number(sec || 0);
  if (!n || Number.isNaN(n)) return "--";
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return "--";
  return d.toLocaleDateString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
}

function fmtPubdate(sec) {
  const n = Number(sec || 0);
  if (!Number.isFinite(n) || n <= 0) return "--";
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return "--";
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${y}-${m}-${day} ${hh}:${mm}`;
}

function fmtDuration(sec) {
  const total = Number(sec || 0);
  if (!total || Number.isNaN(total) || total <= 0) return "--:--";
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = Math.floor(total % 60);
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function resetNumericReadout(el, placeholder = "--") {
  if (!el) return;
  if (el._rafId) {
    cancelAnimationFrame(el._rafId);
    el._rafId = 0;
  }
  if (el._flashTimer) {
    clearTimeout(el._flashTimer);
    el._flashTimer = null;
  }
  el.classList.remove("is-rolling", "pulse-up", "pulse-down");
  delete el.dataset.numValue;
  el.textContent = placeholder;
}

/* ---------- HUD Toast Stack ---------- */

function showToast(message, type = "ok") {
  const stack = document.getElementById("toastStack");
  if (!stack) return;

  const isErr = type === "err" || type === "error";
  const isWarn = type === "warn";
  const toneClass = isErr ? "err error is-err" : isWarn ? "warn is-warn" : "ok is-ok";
  const codeText = isErr ? "错误" : isWarn ? "提示" : "完成";

  const toast = document.createElement("div");
  toast.className = `hud-toast toast ${toneClass}`;
  toast.innerHTML = `<span class="mono" style="opacity:0.78;margin-right:8px">${codeText}</span><span>${escapeHtml(message)}</span>`;

  stack.appendChild(toast);

  const dismiss = () => {
    if (!toast.isConnected) return;
    toast.classList.add("is-leaving", "leaving");
    setTimeout(() => toast.remove(), 260);
  };

  setTimeout(dismiss, 3800);
}

/* ---------- Network Client ---------- */

function buildFetchSignal(userSignal, timeoutMs) {
  const hasTimeout = Number.isFinite(timeoutMs) && timeoutMs > 0;
  if (!hasTimeout) return userSignal;
  if (typeof AbortSignal === "undefined" || typeof AbortSignal.timeout !== "function") {
    return userSignal;
  }
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  if (userSignal && typeof AbortSignal.any === "function") {
    return AbortSignal.any([userSignal, timeoutSignal]);
  }
  return userSignal || timeoutSignal;
}

async function apiFetch(url, options = {}) {
  const { timeoutMs, signal: userSignal, ...fetchOptions } = options;
  const method = String(fetchOptions.method || "GET").toUpperCase();
  const isGet = method === "GET";
  const cachedEtag = isGet ? getCachedEtagEntry(url) : null;
  const reqHeaders = { ...(fetchOptions.headers || {}) };
  if (!isGet && !reqHeaders["Content-Type"] && !reqHeaders["content-type"]) {
    reqHeaders["Content-Type"] = "application/json";
  }
  if (cachedEtag && !reqHeaders["If-None-Match"]) {
    reqHeaders["If-None-Match"] = cachedEtag.etag;
  }

  const signal = buildFetchSignal(userSignal, timeoutMs);
  let resp;
  try {
    resp = await fetch(url, {
      cache: "no-store",
      credentials: "same-origin",
      ...fetchOptions,
      headers: reqHeaders,
      ...(signal ? { signal } : {}),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "TimeoutError") {
      throw new Error(`请求超时 (${timeoutMs}ms)`, { cause: err });
    }
    throw err;
  }

  const revHeader = Number(resp.headers?.get("X-Data-Revision") || 0);
  if (Number.isFinite(revHeader) && revHeader > state.liveEventRev) {
    state.liveEventRev = revHeader;
  }

  if (resp.status === 304 && cachedEtag) {
    return cachedEtag.data;
  }

  const text = await resp.text();
  let data = {};
  let parsedJson = false;
  try {
    data = text ? JSON.parse(text) : {};
    parsedJson = true;
  } catch {
    data = { detail: text };
  }
  if (!resp.ok) {
    if (resp.status === 401 && !String(url).includes("/api/admin/verify")) {
      state.adminAuth = {
        ...state.adminAuth,
        enabled: true,
        authenticated: false,
      };
      syncAdminAuthControls();
    }
    const rawDetail =
      typeof data.detail === "string"
        ? data.detail
        : Array.isArray(data.detail)
          ? data.detail.map((d) => d.msg || JSON.stringify(d)).join("; ")
          : data.message || `HTTP ${resp.status}`;
    const looksLikeHtml =
      !parsedJson &&
      (/^\s*<!doctype\s+html/i.test(rawDetail) ||
        /<html[\s>]/i.test(rawDetail) ||
        /<body[\s>]/i.test(rawDetail));
    let detail = rawDetail;
    if (looksLikeHtml) {
      if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
        detail = `服务正在重启或网关暂时不可用 (HTTP ${resp.status})，请稍后重试`;
      } else {
        detail = `服务器返回异常页面 (HTTP ${resp.status})`;
      }
    } else if (detail.length > 260) {
      detail = `${detail.slice(0, 260)}…`;
    }
    const err = new Error(detail);
    err.status = resp.status;
    throw err;
  }
  if (isGet && parsedJson) {
    const respEtag = resp.headers?.get("ETag");
    if (respEtag) {
      setCachedEtagEntry(url, respEtag, data);
    }
  }
  return data;
}

/* ---------- DOM Reordering & Visually Hidden Status Helper (modern-web-guidance: dynamic-sort) ---------- */

function createVisuallyHiddenStatus(id) {
  let el = document.getElementById(id);
  if (el) return el;
  el = document.createElement("p");
  el.id = id;
  el.setAttribute("role", "status");
  el.setAttribute("aria-live", "polite");
  Object.assign(el.style, {
    position: "absolute",
    width: "1px",
    height: "1px",
    margin: "-1px",
    padding: "0",
    border: "0",
    overflow: "hidden",
    clipPath: "inset(50%)",
    whiteSpace: "nowrap",
  });
  document.body.appendChild(el);
  return el;
}

/**
 * Reorders existing child nodes inside `container` using `Element.prototype.moveBefore`
 * (preserving focus, image decode state, and CSS transitions) with fallback to `append`.
 */
function reorderChildren(container, orderedNodes) {
  if (!container) return;
  const canMoveBefore =
    typeof Element !== "undefined" && Object.hasOwn(Element.prototype, "moveBefore");
  const move = canMoveBefore
    ? (node) => {
        if (node.parentNode === container) {
          container.moveBefore(node, null);
        } else {
          container.appendChild(node);
        }
      }
    : (node) => container.append(node);

  for (const node of orderedNodes) {
    move(node);
  }

  // Prune any stale element children not in the target set
  const keepSet = new Set(orderedNodes);
  for (const child of Array.from(container.children)) {
    if (!keepSet.has(child)) {
      child.remove();
    }
  }
}

/* ---------- Theme & View Transitions ---------- */

function getStoredTheme() {
  try {
    const saved = localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Ignore storage access errors
  }
  return "dark";
}

function getStoredActiveUid() {
  try {
    const saved = String(localStorage.getItem(ACTIVE_UID_STORAGE_KEY) || "").trim();
    if (/^\d+$/.test(saved)) return saved;
  } catch {
    // Ignore storage access errors
  }
  return "";
}

function setStoredActiveUid(uid) {
  const clean = String(uid || "").trim();
  try {
    if (/^\d+$/.test(clean)) {
      localStorage.setItem(ACTIVE_UID_STORAGE_KEY, clean);
      document.cookie = `bilipulse_uid=${clean}; Path=/; Max-Age=31536000; SameSite=Lax`;
    } else {
      localStorage.removeItem(ACTIVE_UID_STORAGE_KEY);
      document.cookie = "bilipulse_uid=; Path=/; Max-Age=0; SameSite=Lax";
    }
  } catch {
    // Ignore storage access errors
  }
}

function applyTheme(theme, persist = true) {
  const normalized = theme === "light" ? "light" : "dark";
  state.theme = normalized;
  document.documentElement.dataset.theme = normalized;

  if (persist) {
    try {
      localStorage.setItem(THEME_STORAGE_KEY, normalized);
    } catch {
      // Ignore storage access errors
    }
  }

  const sunIcon = document.getElementById("themeIconSun");
  const moonIcon = document.getElementById("themeIconMoon");
  const label = document.getElementById("themeLabel");
  const toggleBtn = document.getElementById("btnThemeToggle");

  if (sunIcon) sunIcon.classList.toggle("hidden", normalized === "dark");
  if (moonIcon) moonIcon.classList.toggle("hidden", normalized === "light");
  if (label) label.textContent = normalized === "dark" ? "暗夜" : "浅色";
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-pressed", String(normalized === "dark"));
    toggleBtn.title = normalized === "dark" ? "切换到浅色主题" : "切换到暗夜主题";
  }
}

function toggleTheme() {
  const btn = document.getElementById("btnThemeToggle");
  const nextTheme = state.theme === "dark" ? "light" : "dark";

  runViewTransition(
    () => {
      applyTheme(nextTheme, true);
      if (state.dashboard) {
        renderOverviewCharts(state.dashboard, false);
      }
      if (state.modalBvid && state.modalPoints) {
        const modal = document.getElementById("videoModal");
        if (modal && modal.open) {
          renderModalCharts(state.modalPoints, false);
        }
      }
    },
    { originEl: btn, type: "theme" }
  );
}

/* ---------- Sliding Indicators ---------- */

function syncModalRangeControls({ immediate = false } = {}) {
  const group = document.getElementById("modalRangeGroup");
  if (!group) return;
  const targetHours = Number(state.modalHours ?? 24);
  const btns = Array.from(group.querySelectorAll(".range-btn"));
  let activeBtn = null;

  for (const btn of btns) {
    const isMatch = Number(btn.dataset.hours) === targetHours;
    btn.classList.toggle("active", isMatch);
    btn.setAttribute("aria-pressed", String(isMatch));
    if (isMatch) activeBtn = btn;
  }

  if (!activeBtn && btns.length > 0) {
    activeBtn = btns[0];
    activeBtn.classList.add("active");
    activeBtn.setAttribute("aria-pressed", "true");
  }

  if (!("focusGroup" in HTMLElement.prototype) && !group.contains(document.activeElement)) {
    btns.forEach((b) => {
      b.tabIndex = b === activeBtn ? 0 : -1;
    });
  }

  const modal = document.getElementById("videoModal");
  const modalBar = document.getElementById("modalRangeActiveBar");
  if (modal?.open && modalBar && activeBtn) {
    positionSlidingIndicator(modalBar, activeBtn, "x", { immediate });
  }
}

function syncRangeControls({ immediate = false } = {}) {
  const group = document.getElementById("rangeGroup");
  if (!group) return;
  const targetHours = Number(state.hours ?? 24);
  const btns = Array.from(group.querySelectorAll(".range-btn"));
  let activeBtn = null;

  for (const btn of btns) {
    const isMatch = Number(btn.dataset.hours) === targetHours;
    btn.classList.toggle("active", isMatch);
    btn.setAttribute("aria-pressed", String(isMatch));
    if (isMatch) activeBtn = btn;
  }

  const rangeBar = document.getElementById("rangeActiveBar");
  if (rangeBar && activeBtn) {
    positionSlidingIndicator(rangeBar, activeBtn, "x", { immediate });
  }
}

function syncSlidingIndicators({ immediate = true } = {}) {
  const rangeBar = document.getElementById("rangeActiveBar");
  const activeRange = document.querySelector("#rangeGroup .range-btn.active");
  if (rangeBar && activeRange) {
    positionSlidingIndicator(rangeBar, activeRange, "x", { immediate });
  }
  const modal = document.getElementById("videoModal");
  if (modal && modal.open) {
    const modalBar = document.getElementById("modalRangeActiveBar");
    const activeModalRange = document.querySelector(
      '#modalRangeGroup .range-btn[aria-pressed="true"]'
    );
    if (modalBar && activeModalRange) {
      positionSlidingIndicator(modalBar, activeModalRange, "x", { immediate });
    }
  }
}

/* ---------- Demo Mode & Live Stream Lifecycle ---------- */

function syncBannersAndDemoControls() {
  const setupBanner = document.getElementById("setupBanner");
  const demoBanner = document.getElementById("demoBanner");
  const demoPulseStatus = document.getElementById("demoPulseStatus");
  const btnLivePulse = document.getElementById("btnLivePulse");
  const btnLoadDemo = document.getElementById("btnLoadDemo");

  const isUnbound = !state.backendUid;

  // Show #setupBanner whenever backend has no real UID bound (even during auto-preview demo)
  if (setupBanner) {
    setupBanner.classList.toggle("hidden", !isUnbound);
  }
  if (btnLoadDemo) {
    btnLoadDemo.textContent = state.demoMode ? "重置示例波形" : "加载示例数据";
  }

  if (demoBanner) {
    demoBanner.classList.toggle("hidden", !state.demoMode);
  }
  if (demoPulseStatus && state.demoMode) {
    demoPulseStatus.textContent = state.demoLivePulse
      ? "本地示例数据流运行中 · 每 3.5 秒实时采样（不写入数据库）"
      : "本地示例数据流已冻结 · 点击顶部「实时脉冲」恢复动态采样";
  }

  if (btnLivePulse) {
    btnLivePulse.classList.toggle("hidden", !state.demoMode);
    btnLivePulse.classList.toggle("is-active", Boolean(state.demoMode && state.demoLivePulse));
    btnLivePulse.setAttribute("aria-pressed", String(Boolean(state.demoMode && state.demoLivePulse)));
    const textSpan = btnLivePulse.querySelector("span:last-child");
    if (textSpan) {
      textSpan.textContent = state.demoLivePulse ? "实时脉冲 · 运行中" : "实时脉冲 · 已暂停";
    }
  }
}

function startDemoPulseLoop() {
  stopDemoPulseLoop();
  state.demoTimer = setInterval(() => {
    if (!state.demoMode || !state.demoLivePulse || document.hidden || !demoMod) return;
    demoMod.tickDemoDataset(state);
    const demoData = demoMod.getDemoDashboard(state, state.hours);
    renderDashboard(demoData, { animateCharts: false, isLiveTick: true });

    if (state.modalBvid) {
      const modal = document.getElementById("videoModal");
      if (modal && modal.open) {
        refreshOpenDemoModal(state.modalBvid);
      }
    }
  }, DEMO_PULSE_INTERVAL_MS);
}

function stopDemoPulseLoop() {
  if (state.demoTimer) {
    clearInterval(state.demoTimer);
    state.demoTimer = null;
  }
}

function clearRankCaches({ resetLimits = false } = {}) {
  state.onlineRowCache.clear();
  state.playsRowCache.clear();
  state.compareFollowersCache.clear();
  state.compareOnlineCache.clear();
  if (resetLimits) {
    state.onlineLimit = LEADERBOARD_PAGE_SIZE;
    state.playsLimit = LEADERBOARD_PAGE_SIZE;
  }
}

function clearPostMutationRefreshes() {
  for (const tid of state.postMutationTimers) {
    clearTimeout(tid);
  }
  state.postMutationTimers = [];
}

function schedulePostMutationRefreshes(delaysMs = [2800, 7500]) {
  clearPostMutationRefreshes();
  for (const delay of delaysMs) {
    const tid = setTimeout(() => {
      state.postMutationTimers = state.postMutationTimers.filter((id) => id !== tid);
      if (state.demoMode || document.hidden) return;
      loadDashboard({ silent: true, animateCharts: false });
    }, delay);
    state.postMutationTimers.push(tid);
  }
}

async function activateDemoMode({ showNotification = true } = {}) {
  const transitionToken = ++state.demoTransitionToken;
  state.dashboardReqSeq += 1;
  clearPostMutationRefreshes();
  disconnectLiveEventStream();
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
    state.pollIntervalMs = 0;
  }
  if (state.dashboardAbortController) {
    state.dashboardAbortController.abort();
    state.dashboardAbortController = null;
  }
  clearAccountSwitchLoading();
  cancelPendingOverviewSnapshots();
  cancelPendingAccountPrefetch();
  cancelPendingVideoHistoryPrefetch();
  cancelPendingVideoExpand();
  closeVideoModal();

  const mod = await ensureDemoModule();
  if (transitionToken !== state.demoTransitionToken) return;

  state.demoMode = true;
  state.demoLivePulse = true;
  state.demoDataset = mod.createDemoDataset();
  clearRankCaches({ resetLimits: true });
  clearChartsInGroup("overview");

  startDemoPulseLoop();
  syncBannersAndDemoControls();

  const demoData = mod.getDemoDashboard(state, state.hours);
  renderDashboard(demoData, { animateCharts: true, isLiveTick: false });

  if (showNotification) {
    showToast("已接入本地示例数据（30天多尺度仿真）");
  }
}

function toggleDemoLivePulse() {
  if (!state.demoMode) return;
  state.demoLivePulse = !state.demoLivePulse;
  syncBannersAndDemoControls();
  showToast(state.demoLivePulse ? "实时脉冲推流已恢复" : "实时脉冲已暂停，波形定格");
}

async function exitDemoMode() {
  state.demoTransitionToken += 1;
  state.demoMode = false;
  state.demoLivePulse = false;
  state.demoDataset = null;
  stopDemoPulseLoop();
  clearPostMutationRefreshes();
  closeVideoModal();
  cancelPendingOverviewSnapshots();
  cancelPendingAccountPrefetch();
  cancelPendingVideoHistoryPrefetch();
  cancelPendingVideoExpand();
  await clearAllClientCaches();
  clearRankCaches({ resetLimits: true });
  clearChartsInGroup("overview");

  syncBannersAndDemoControls();
  await loadDashboard({ animateCharts: true });
  connectLiveEventStream();
  syncFallbackPollInterval();
  showToast(
    state.backendUid
      ? "已退出示例流，切换回真实监控总线"
      : "已退出示例预览，当前显示未绑定原始空状态"
  );
}

/* ---------- Left Sidebar: Multi-Account List & Responsive Drawer ---------- */

function getAccountDotClass(acc, crawlingUid) {
  if (acc.is_crawling || (crawlingUid && crawlingUid === acc.uid)) {
    return "scheduler-crawling";
  }
  if (!acc.enabled) {
    return "scheduler-paused";
  }
  if (acc.last_crawl_status === "error") {
    return "scheduler-error";
  }
  return "scheduler-running";
}

const ACCOUNT_REORDER_HINT_IDLE = "空格排序";
const ACCOUNT_REORDER_HINT_GRABBED = "↑↓移动 · 空格确认 · Esc取消";

const accountDrag = {
  active: false,
  pointerId: null,
  item: null,
  handle: null,
  startY: 0,
  lastClientX: 0,
  lastClientY: 0,
  startScrollTop: 0,
  referenceNode: null,
  initialNextSibling: null,
  generation: 0,
  rafId: 0,
  lastFrameTime: 0,
  pendingSidebarSync: false,
  cleanupDocListeners: null,
};

const accountKb = {
  active: false,
  item: null,
  handle: null,
  originalNextSibling: null,
  originalUids: [],
  isMovingNode: false,
  announceTimer: 0,
};

function getAccountRows(listEl) {
  if (!listEl) return [];
  return Array.from(listEl.children).filter(
    (el) => el instanceof HTMLElement && el.classList.contains("account-nav-row")
  );
}

function getOrderedAccountUids(listEl) {
  return getAccountRows(listEl)
    .map((row) => row.dataset.uid || "")
    .filter(Boolean);
}

function getAccountDisplayName(row) {
  return row?.querySelector(".account-meta-name")?.textContent?.trim() || row?.dataset.uid || "账号";
}

function announceAccountReorder(message, delayMs = 0) {
  const statusEl = createVisuallyHiddenStatus("accountReorderStatus");
  if (accountKb.announceTimer) {
    clearTimeout(accountKb.announceTimer);
    accountKb.announceTimer = 0;
  }
  statusEl.textContent = "";
  if (!message) return;
  if (delayMs > 0) {
    accountKb.announceTimer = setTimeout(() => {
      accountKb.announceTimer = 0;
      statusEl.textContent = message;
    }, delayMs);
  } else {
    requestAnimationFrame(() => {
      statusEl.textContent = message;
    });
  }
}

function moveAccountNodeBefore(container, item, referenceNode) {
  if (typeof Element !== "undefined" && Object.hasOwn(Element.prototype, "moveBefore")) {
    container.moveBefore(item, referenceNode || null);
    return false;
  }
  if (referenceNode) {
    referenceNode.before(item);
  } else {
    container.append(item);
  }
  return true;
}

function createAccountRowActions(uid, displayName) {
  const actions = document.createElement("div");
  actions.className = "account-row-actions";
  actions.innerHTML = `
    <button type="button" class="account-icon-btn" data-account-action="edit" data-uid="${escapeHtml(uid)}" title="配置账号 ${escapeHtml(displayName)}" aria-label="配置账号 ${escapeHtml(displayName)}">
      <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="square" aria-hidden="true">
        <circle cx="12" cy="12" r="3" />
        <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z" />
      </svg>
    </button>
    <button type="button" class="account-icon-btn is-danger" data-account-action="delete" data-uid="${escapeHtml(uid)}" title="移除账号 ${escapeHtml(displayName)}" aria-label="移除账号 ${escapeHtml(displayName)}">
      <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="square" aria-hidden="true">
        <line x1="18" y1="6" x2="6" y2="18" />
        <line x1="6" y1="6" x2="18" y2="18" />
      </svg>
    </button>
  `;
  return actions;
}

function createAccountRowElement(uid) {
  const row = document.createElement("div");
  row.className = "account-nav-row";
  row.dataset.uid = uid;
  row.innerHTML = `
    <button type="button" class="account-drag-handle" aria-pressed="false" aria-label="拖动调整账号顺序">
      <svg viewBox="0 0 12 18" width="11" height="16" fill="currentColor" aria-hidden="true">
        <circle cx="3.5" cy="3.5" r="1.25" />
        <circle cx="8.5" cy="3.5" r="1.25" />
        <circle cx="3.5" cy="9" r="1.25" />
        <circle cx="8.5" cy="9" r="1.25" />
        <circle cx="3.5" cy="14.5" r="1.25" />
        <circle cx="8.5" cy="14.5" r="1.25" />
      </svg>
    </button>
    <button type="button" class="account-switch-btn" data-account-switch="${escapeHtml(uid)}" aria-current="false">
      <div class="account-avatar-box">
        <img referrerpolicy="no-referrer" decoding="async" loading="lazy" alt="" />
      </div>
      <div class="account-meta">
        <div class="account-meta-top">
          <span class="account-meta-name"></span>
          <span class="account-demo-badge mono hidden">示例</span>
          <span class="signal-dot"></span>
        </div>
        <span class="account-reorder-hint mono" aria-hidden="true">${ACCOUNT_REORDER_HINT_IDLE}</span>
      </div>
    </button>
  `;
  const refs = {
    handle: row.querySelector(".account-drag-handle"),
    switchBtn: row.querySelector(".account-switch-btn"),
    imgEl: row.querySelector(".account-avatar-box img"),
    nameEl: row.querySelector(".account-meta-name"),
    demoTagEl: row.querySelector(".account-demo-badge"),
    dotEl: row.querySelector(".signal-dot"),
    actionsEl: null,
    editBtn: null,
    delBtn: null,
  };
  row._refs = refs;
  row._sig = "";
  if (refs.imgEl) {
    attachAvatarFallback(refs.imgEl);
  }
  return row;
}

function updateAccountRowElement(row, acc, { isActive, isDemo, crawlingUid, canReorder }) {
  const uid = String(acc.uid || "");
  const displayName = acc.account_name || `账号 ${uid}`;
  const rawAvatar = safeUrl(acc.account_face, { allowDataSvg: true });
  const avatarSrc = resolveAvatarSrc(rawAvatar);
  const dotClass = getAccountDotClass(acc, crawlingUid);
  const sig = `${uid}|${displayName}|${rawAvatar}|${dotClass}|${isActive ? 1 : 0}|${isDemo ? 1 : 0}|${canReorder ? 1 : 0}|${acc.enabled ? 1 : 0}`;
  if (row._sig === sig) {
    return;
  }
  row._sig = sig;

  const refs = row._refs || {};
  row.dataset.uid = uid;
  row.classList.toggle("is-active", isActive);

  const handle = refs.handle || row.querySelector(".account-drag-handle");
  if (handle) {
    handle.hidden = !canReorder;
    const handleLabel = `调整 ${displayName} 的排序`;
    if (handle.getAttribute("aria-label") !== handleLabel) {
      handle.setAttribute("aria-label", handleLabel);
    }
    if (!canReorder) {
      handle.setAttribute("aria-pressed", "false");
    }
  }

  const switchBtn = refs.switchBtn || row.querySelector(".account-switch-btn");
  if (switchBtn) {
    switchBtn.dataset.accountSwitch = uid;
    switchBtn.setAttribute("aria-current", isActive ? "true" : "false");
  }

  const imgEl = refs.imgEl || row.querySelector(".account-avatar-box img");
  if (imgEl && imgEl.dataset.rawSrc !== avatarSrc) {
    imgEl.dataset.rawSrc = avatarSrc;
    imgEl.dataset.origSrc = rawAvatar ? upgradeBiliHttps(rawAvatar) : "";
    delete imgEl.dataset.retriedOrig;
    imgEl.src = avatarSrc;
  }

  const nameEl = refs.nameEl || row.querySelector(".account-meta-name");
  if (nameEl && nameEl.textContent !== displayName) {
    nameEl.textContent = displayName;
  }

  const demoTagEl = refs.demoTagEl || row.querySelector(".account-demo-badge");
  if (demoTagEl) {
    demoTagEl.classList.toggle("hidden", !isDemo);
  }

  const dotEl = refs.dotEl || row.querySelector(".signal-dot");
  if (dotEl) {
    dotEl.className = `signal-dot ${dotClass}`;
    dotEl.title = acc.enabled ? "监控中" : "已暂停";
  }

  let actionsEl = refs.actionsEl || row.querySelector(".account-row-actions");
  if (isDemo) {
    if (actionsEl) {
      actionsEl.remove();
      refs.actionsEl = null;
      refs.editBtn = null;
      refs.delBtn = null;
    }
  } else {
    if (!actionsEl) {
      actionsEl = createAccountRowActions(uid, displayName);
      row.appendChild(actionsEl);
      refs.actionsEl = actionsEl;
      refs.editBtn = actionsEl.querySelector('[data-account-action="edit"]');
      refs.delBtn = actionsEl.querySelector('[data-account-action="delete"]');
    } else {
      const editBtn = refs.editBtn || actionsEl.querySelector('[data-account-action="edit"]');
      const delBtn = refs.delBtn || actionsEl.querySelector('[data-account-action="delete"]');
      if (editBtn) {
        editBtn.dataset.uid = uid;
        editBtn.title = `配置账号 ${displayName}`;
        editBtn.setAttribute("aria-label", `配置账号 ${displayName}`);
      }
      if (delBtn) {
        delBtn.dataset.uid = uid;
        delBtn.title = `移除账号 ${displayName}`;
        delBtn.setAttribute("aria-label", `移除账号 ${displayName}`);
      }
    }
  }
}

function renderAccountSidebar() {
  const listEl = document.getElementById("accountRailList");
  const countEl = document.getElementById("sidebarAccountCount");
  if (!listEl) return;

  const isDemo = state.demoMode;
  const accounts = isDemo ? (demoMod ? demoMod.getDemoAccounts(state) : []) : state.accounts || [];
  const activeUid = isDemo
    ? state.demoDataset?.activeUid || accounts[0]?.uid || ""
    : state.activeUid || state.backendUid || "";
  const crawlingUid = state.dashboard?.scheduler?.crawling_uid || null;

  if (countEl) {
    countEl.textContent = String(accounts.length);
  }

  if (accountDrag.active || accountKb.active) {
    accountDrag.pendingSidebarSync = true;
    return;
  }

  if (accounts.length === 0) {
    listEl.innerHTML = `<div class="account-rail-empty mono">暂无监控账号<br /><span class="muted">点击上方按钮添加 B站 UID</span></div>`;
    return;
  }

  const existingByUid = new Map();
  for (const row of getAccountRows(listEl)) {
    if (row.dataset.uid) {
      existingByUid.set(row.dataset.uid, row);
    }
  }

  const canReorder = accounts.length >= 2;
  const orderedRows = [];
  for (const acc of accounts) {
    const uid = String(acc.uid || "");
    if (!uid) continue;
    let row = existingByUid.get(uid);
    if (!row) {
      row = createAccountRowElement(uid);
    }
    updateAccountRowElement(row, acc, {
      isActive: uid === activeUid,
      isDemo,
      crawlingUid,
      canReorder,
    });
    orderedRows.push(row);
  }

  reorderChildren(listEl, orderedRows);
}

/* ---------- Account Drag-and-Drop & Keyboard Reordering ---------- */

function getFixedContainingBlockOffset(listEl) {
  let node = listEl?.parentElement;
  while (node && node !== document.documentElement) {
    const style = window.getComputedStyle(node);
    const hasTransform = style.transform && style.transform !== "none";
    const hasFilter = style.filter && style.filter !== "none";
    const hasPerspective = style.perspective && style.perspective !== "none";
    const hasContain = style.contain && /\b(paint|layout|strict|content)\b/.test(style.contain);
    const hasWillChange =
      style.willChange && /\b(transform|filter|perspective)\b/.test(style.willChange);
    if (hasTransform || hasFilter || hasPerspective || hasContain || hasWillChange) {
      const rect = node.getBoundingClientRect();
      return {
        left: rect.left + (node.clientLeft || 0),
        top: rect.top + (node.clientTop || 0),
      };
    }
    node = node.parentElement;
  }
  return { left: 0, top: 0 };
}

function clearDropMarker(listEl) {
  if (!listEl) return;
  delete listEl.dataset.drop;
  listEl.style.removeProperty("--drop-x");
  listEl.style.removeProperty("--drop-y");
  listEl.style.removeProperty("--drop-w");
  listEl.style.removeProperty("--drop-h");
}

function clearSiblingShifts(listEl) {
  for (const row of getAccountRows(listEl)) {
    row.classList.remove("is-sibling-shifting");
    if (!row.classList.contains("is-dragging")) {
      row.style.translate = "";
    }
  }
}

function computeDropReferenceNode(listEl, draggedItem, clientY) {
  const listRect = listEl.getBoundingClientRect();
  const clampedY = Math.max(listRect.top, Math.min(listRect.bottom, clientY));
  const pointerContentY =
    clampedY - listRect.top - (listEl.clientTop || 0) + listEl.scrollTop;

  for (const row of getAccountRows(listEl)) {
    if (row === draggedItem) continue;
    const midpoint = row.offsetTop + row.offsetHeight / 2;
    if (midpoint > pointerContentY) {
      return row;
    }
  }
  return null;
}

function updateDropMarker(listEl, draggedItem, referenceNode) {
  if (!listEl || !draggedItem) return;
  const rows = getAccountRows(listEl);
  const origIdx = rows.indexOf(draggedItem);
  if (origIdx === -1 || rows.length < 2) {
    clearDropMarker(listEl);
    clearSiblingShifts(listEl);
    return;
  }

  let insertIdx = referenceNode ? rows.indexOf(referenceNode) : rows.length;
  if (insertIdx === -1) insertIdx = rows.length;

  const itemHeight = draggedItem.offsetHeight || 52;
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    if (row === draggedItem) continue;
    row.classList.add("is-sibling-shifting");
    let shift = 0;
    if (insertIdx < origIdx && i >= insertIdx && i < origIdx) {
      shift = itemHeight;
    } else if (insertIdx > origIdx + 1 && i > origIdx && i < insertIdx) {
      shift = -itemHeight;
    }
    row.style.translate = shift === 0 ? "" : `0px ${shift}px`;
  }

  if (insertIdx === origIdx || insertIdx === origIdx + 1) {
    clearDropMarker(listEl);
    return;
  }

  let slotTop = 0;
  let anchorRow = null;
  if (insertIdx < origIdx) {
    anchorRow = rows[insertIdx];
    slotTop = anchorRow.offsetTop;
  } else {
    anchorRow = rows[insertIdx - 1];
    slotTop = anchorRow.offsetTop + anchorRow.offsetHeight - itemHeight;
  }

  const listRect = listEl.getBoundingClientRect();
  const anchorRect = anchorRow.getBoundingClientRect();
  const viewportTop =
    listRect.top + (listEl.clientTop || 0) - listEl.scrollTop + slotTop;
  const viewportBottom = viewportTop + itemHeight;
  const visTop = Math.max(listRect.top, viewportTop);
  const visBottom = Math.min(listRect.bottom, viewportBottom);

  if (visBottom - visTop <= 2) {
    clearDropMarker(listEl);
    return;
  }

  const cbOffset = getFixedContainingBlockOffset(listEl);

  listEl.dataset.drop = "vertical";
  listEl.style.setProperty("--drop-x", `${Math.round(anchorRect.left - cbOffset.left)}px`);
  listEl.style.setProperty("--drop-y", `${Math.round(visTop - cbOffset.top)}px`);
  listEl.style.setProperty("--drop-w", `${Math.round(anchorRow.offsetWidth)}px`);
  listEl.style.setProperty("--drop-h", `${Math.round(visBottom - visTop)}px`);
}

function captureRowRects(listEl) {
  const rects = new Map();
  for (const row of getAccountRows(listEl)) {
    rects.set(row, row.getBoundingClientRect());
  }
  return rects;
}

function animateAccountFlip(listEl, beforeRects, movedItem, generation) {
  if (prefersReducedMotion()) return;
  for (const row of getAccountRows(listEl)) {
    const before = beforeRects.get(row);
    if (!before) continue;
    const after = row.getBoundingClientRect();
    const dx = before.left - after.left;
    const dy = before.top - after.top;
    if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) continue;

    if (typeof row.animate === "function") {
      const fromFrame = row === movedItem
        ? { translate: `${dx}px ${dy}px`, scale: "1.008" }
        : { translate: `${dx}px ${dy}px` };
      const toFrame = row === movedItem
        ? { translate: "0px 0px", scale: "1" }
        : { translate: "0px 0px" };

      if (row === movedItem) {
        row.classList.add("is-settling");
      }
      const anim = row.animate([fromFrame, toFrame], {
        duration: 220,
        easing: "cubic-bezier(0.22, 1.2, 0.36, 1)",
      });
      if (row === movedItem) {
        anim.finished
          .catch(() => {})
          .finally(() => {
            if (accountDrag.generation === generation) {
              row.classList.remove("is-settling");
            }
          });
      }
    }
  }
}

async function persistAccountOrder(listEl, orderedUids) {
  if (!orderedUids || orderedUids.length < 2) return;

  if (state.demoMode) {
    if (demoMod) demoMod.reorderDemoAccounts(state, orderedUids);
    renderAccountSidebar();
    renderCompareBoard();
    return;
  }

  const prevAccounts = [...(state.accounts || [])];
  if (state.lastConfirmedAccounts.length === 0 && prevAccounts.length > 0) {
    state.lastConfirmedAccounts = [...prevAccounts];
  }
  const byUid = new Map(prevAccounts.map((a) => [String(a.uid), a]));
  const optimistic = [];
  const seen = new Set();
  for (let i = 0; i < orderedUids.length; i += 1) {
    const uid = orderedUids[i];
    const acc = byUid.get(uid);
    if (acc && !seen.has(uid)) {
      seen.add(uid);
      optimistic.push({ ...acc, sort_order: i });
    }
  }
  for (const acc of prevAccounts) {
    const uid = String(acc.uid);
    if (!seen.has(uid)) {
      optimistic.push({ ...acc, sort_order: optimistic.length });
    }
  }
  state.accounts = optimistic;

  const seq = ++state.accountReorderSeq;
  state.accountReorderInFlight += 1;
  try {
    const res = await apiFetch("/api/accounts/reorder", {
      method: "PUT",
      body: JSON.stringify({ uids: orderedUids }),
    });
    if (seq !== state.accountReorderSeq) return;
    if (Array.isArray(res.accounts)) {
      state.accounts = res.accounts;
      state.lastConfirmedAccounts = [...res.accounts];
    }
    if (!accountDrag.active && !accountKb.active) {
      renderAccountSidebar();
      renderCompareBoard();
    }
  } catch (err) {
    if (seq !== state.accountReorderSeq) return;
    state.accounts =
      state.lastConfirmedAccounts.length > 0 ? [...state.lastConfirmedAccounts] : prevAccounts;
    renderAccountSidebar();
    renderCompareBoard();
    showToast(`调整账号顺序失败: ${err.message}`, "err");
  } finally {
    state.accountReorderInFlight = Math.max(0, state.accountReorderInFlight - 1);
  }
}

function setupAccountRailReorder() {
  const listEl = document.getElementById("accountRailList");
  if (!listEl || listEl.dataset.reorderBound === "1") return;
  listEl.dataset.reorderBound = "1";

  const stopAutoScroll = () => {
    if (accountDrag.rafId) {
      cancelAnimationFrame(accountDrag.rafId);
      accountDrag.rafId = 0;
    }
    accountDrag.lastFrameTime = 0;
  };

  const syncDraggedItemTranslate = () => {
    if (!accountDrag.active || !accountDrag.item) return;
    const scrollDelta = listEl.scrollTop - accountDrag.startScrollTop;
    const dy = accountDrag.lastClientY - accountDrag.startY + scrollDelta;
    accountDrag.item.style.translate = `0px ${dy}px`;
  };

  const updatePointerDropSpot = () => {
    if (!accountDrag.active || !accountDrag.item) return;
    accountDrag.referenceNode = computeDropReferenceNode(
      listEl,
      accountDrag.item,
      accountDrag.lastClientY
    );
    updateDropMarker(listEl, accountDrag.item, accountDrag.referenceNode);
  };

  const startAutoScrollLoop = () => {
    stopAutoScroll();
    const tick = (now) => {
      if (!accountDrag.active || !accountDrag.item) return;
      const dt = accountDrag.lastFrameTime
        ? Math.min(48, Math.max(4, now - accountDrag.lastFrameTime))
        : 16.67;
      accountDrag.lastFrameTime = now;

      if (listEl.scrollHeight > listEl.clientHeight) {
        const listRect = listEl.getBoundingClientRect();
        const zone = Math.min(accountDrag.item.offsetHeight || 52, listEl.clientHeight / 3);
        const y = accountDrag.lastClientY;
        let velocity = 0;

        if (y < listRect.top + zone) {
          const ratio = Math.min(2.5, (listRect.top + zone - y) / Math.max(1, zone));
          velocity = -Math.max(1.5, ratio * 11);
        } else if (y > listRect.bottom - zone) {
          const ratio = Math.min(2.5, (y - (listRect.bottom - zone)) / Math.max(1, zone));
          velocity = Math.max(1.5, ratio * 11);
        }

        if (velocity !== 0) {
          const prevScroll = listEl.scrollTop;
          listEl.scrollTop += velocity * (dt / 16.67);
          if (listEl.scrollTop !== prevScroll) {
            syncDraggedItemTranslate();
            updatePointerDropSpot();
          }
        }
      }

      accountDrag.rafId = requestAnimationFrame(tick);
    };
    accountDrag.rafId = requestAnimationFrame(tick);
  };

  const cleanupActiveDrag = () => {
    stopAutoScroll();
    clearDropMarker(listEl);
    document.documentElement.classList.remove("is-account-dragging");
    if (accountDrag.item) {
      accountDrag.item.classList.remove("is-dragging");
    }
    if (typeof accountDrag.cleanupDocListeners === "function") {
      accountDrag.cleanupDocListeners();
      accountDrag.cleanupDocListeners = null;
    }
    if (
      accountDrag.handle &&
      accountDrag.pointerId !== null &&
      typeof accountDrag.handle.hasPointerCapture === "function"
    ) {
      try {
        if (accountDrag.handle.hasPointerCapture(accountDrag.pointerId)) {
          accountDrag.handle.releasePointerCapture(accountDrag.pointerId);
        }
      } catch {
        // Ignore if capture already released
      }
    }
    accountDrag.active = false;
    accountDrag.pointerId = null;
    accountDrag.item = null;
    accountDrag.handle = null;
    accountDrag.referenceNode = null;
    accountDrag.initialNextSibling = null;
  };

  const finishPointerDrag = ({ cancel = false } = {}) => {
    if (!accountDrag.active || !accountDrag.item) return;
    const item = accountDrag.item;
    const targetRef = accountDrag.referenceNode;
    const gen = accountDrag.generation;

    const beforeRects = captureRowRects(listEl);
    const didChange =
      !cancel && targetRef !== item && targetRef !== item.nextElementSibling;

    cleanupActiveDrag();

    for (const row of getAccountRows(listEl)) {
      row.classList.remove("is-sibling-shifting");
      row.getAnimations?.().forEach((a) => a.finish());
      row.style.translate = "";
    }

    if (didChange) {
      moveAccountNodeBefore(listEl, item, targetRef);
    }
    if (didChange || cancel) {
      item.scrollIntoView({ block: "nearest", inline: "nearest" });
    }

    animateAccountFlip(listEl, beforeRects, item, gen);

    if (cancel) {
      announceAccountReorder(`已取消调整 ${getAccountDisplayName(item)} 的顺序`);
    } else if (didChange) {
      const orderedUids = getOrderedAccountUids(listEl);
      const pos = orderedUids.indexOf(item.dataset.uid || "") + 1;
      announceAccountReorder(
        `${getAccountDisplayName(item)} 已移动到第 ${pos} 位，共 ${orderedUids.length} 项`
      );
      persistAccountOrder(listEl, orderedUids);
    }

    if (accountDrag.pendingSidebarSync) {
      accountDrag.pendingSidebarSync = false;
      renderAccountSidebar();
    }
  };

  listEl.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 || accountDrag.active || !(ev.target instanceof Element)) return;
    const handle = ev.target.closest(".account-drag-handle");
    if (!handle || handle.hidden) return;
    if (!state.demoMode && state.adminAuth.enabled && !state.adminAuth.authenticated) {
      ev.preventDefault();
      ensureAdminAuthorized("调整账号排序");
      return;
    }
    const item = handle.closest(".account-nav-row");
    if (!item || item.parentElement !== listEl) return;
    if (getAccountRows(listEl).length < 2) return;

    if (accountKb.active) {
      finishKeyboardGrab({ cancel: false, announce: false });
    }

    ev.preventDefault();

    for (const row of getAccountRows(listEl)) {
      row.getAnimations?.().forEach((a) => a.finish());
    }

    const gen = ++accountDrag.generation;
    accountDrag.active = true;
    accountDrag.pointerId = ev.pointerId;
    accountDrag.item = item;
    accountDrag.handle = handle;
    accountDrag.startY = ev.clientY;
    accountDrag.lastClientX = ev.clientX;
    accountDrag.lastClientY = ev.clientY;
    accountDrag.startScrollTop = listEl.scrollTop;
    accountDrag.referenceNode = item.nextElementSibling;
    accountDrag.initialNextSibling = item.nextElementSibling;

    document.documentElement.classList.add("is-account-dragging");
    item.classList.remove("is-settling");
    item.classList.add("is-dragging");

    try {
      handle.setPointerCapture(ev.pointerId);
    } catch {
      // Ignore environments without pointer capture support
    }

    const onPointerMove = (moveEv) => {
      if (!accountDrag.active || moveEv.pointerId !== accountDrag.pointerId) return;
      accountDrag.lastClientX = moveEv.clientX;
      accountDrag.lastClientY = moveEv.clientY;
      syncDraggedItemTranslate();
      updatePointerDropSpot();
    };

    const onPointerUp = (upEv) => {
      if (!accountDrag.active || upEv.pointerId !== accountDrag.pointerId) return;
      accountDrag.lastClientX = upEv.clientX;
      accountDrag.lastClientY = upEv.clientY;
      updatePointerDropSpot();
      finishPointerDrag({ cancel: false });
    };

    const onPointerCancel = (cancelEv) => {
      if (!accountDrag.active || cancelEv.pointerId !== accountDrag.pointerId) return;
      finishPointerDrag({ cancel: true });
    };

    const onLostCapture = (capEv) => {
      if (!accountDrag.active || capEv.pointerId !== accountDrag.pointerId) return;
      finishPointerDrag({ cancel: false });
    };

    const onKeyDown = (keyEv) => {
      if (!accountDrag.active || accountDrag.generation !== gen) return;
      if (keyEv.key === "Escape") {
        keyEv.preventDefault();
        keyEv.stopPropagation();
        finishPointerDrag({ cancel: true });
      }
    };

    const onWindowBlur = () => {
      if (!accountDrag.active || accountDrag.generation !== gen) return;
      finishPointerDrag({ cancel: true });
    };

    document.addEventListener("pointermove", onPointerMove);
    document.addEventListener("pointerup", onPointerUp);
    document.addEventListener("pointercancel", onPointerCancel);
    document.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("blur", onWindowBlur);
    handle.addEventListener("lostpointercapture", onLostCapture);

    accountDrag.cleanupDocListeners = () => {
      document.removeEventListener("pointermove", onPointerMove);
      document.removeEventListener("pointerup", onPointerUp);
      document.removeEventListener("pointercancel", onPointerCancel);
      document.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("blur", onWindowBlur);
      handle.removeEventListener("lostpointercapture", onLostCapture);
    };

    startAutoScrollLoop();
  });

  function setKeyboardHintText(item, text) {
    const hint = item?.querySelector(".account-reorder-hint");
    if (hint) hint.textContent = text;
  }

  function finishKeyboardGrab({ cancel = false, announce = true } = {}) {
    if (!accountKb.active || !accountKb.item) return;
    const item = accountKb.item;
    const handle = accountKb.handle;
    const origNext = accountKb.originalNextSibling;
    const origUids = accountKb.originalUids;

    if (cancel && origNext !== item && origNext !== item.nextElementSibling) {
      const beforeRects = captureRowRects(listEl);
      accountKb.isMovingNode = true;
      moveAccountNodeBefore(listEl, item, origNext);
      item.scrollIntoView({ block: "nearest", inline: "nearest" });
      handle?.focus({ preventScroll: true });
      accountKb.isMovingNode = false;
      animateAccountFlip(listEl, beforeRects, item, accountDrag.generation);
    }

    item.classList.remove("is-kb-grabbed");
    handle?.setAttribute("aria-pressed", "false");
    setKeyboardHintText(item, ACCOUNT_REORDER_HINT_IDLE);

    accountKb.active = false;
    accountKb.item = null;
    accountKb.handle = null;
    accountKb.originalNextSibling = null;
    accountKb.originalUids = [];

    const finalUids = getOrderedAccountUids(listEl);
    const changed =
      !cancel &&
      origUids.length === finalUids.length &&
      origUids.some((uid, idx) => uid !== finalUids[idx]);

    if (announce) {
      const name = getAccountDisplayName(item);
      if (cancel) {
        announceAccountReorder(`已取消调整 ${name} 的顺序`);
      } else if (changed) {
        const pos = finalUids.indexOf(item.dataset.uid || "") + 1;
        announceAccountReorder(`已放置 ${name} 到第 ${pos} 位，共 ${finalUids.length} 项`);
      } else {
        announceAccountReorder(`已放置 ${name}，顺序未变更`);
      }
    }

    if (changed) {
      persistAccountOrder(listEl, finalUids);
    }

    if (accountDrag.pendingSidebarSync) {
      accountDrag.pendingSidebarSync = false;
      renderAccountSidebar();
    }
  }

  listEl.addEventListener("keydown", (ev) => {
    if (ev.isComposing || !(ev.target instanceof Element)) return;
    const handle = ev.target.closest(".account-drag-handle");
    if (!handle || handle.hidden) return;
    const item = handle.closest(".account-nav-row");
    if (!item || item.parentElement !== listEl) return;

    if (ev.key === " " || ev.key === "Enter") {
      if (getAccountRows(listEl).length < 2) return;
      ev.preventDefault();
      if (!state.demoMode && state.adminAuth.enabled && !state.adminAuth.authenticated) {
        ensureAdminAuthorized("调整账号排序");
        return;
      }
      if (accountKb.active && accountKb.item === item) {
        finishKeyboardGrab({ cancel: false, announce: true });
      } else {
        if (accountKb.active) {
          finishKeyboardGrab({ cancel: false, announce: false });
        }
        accountKb.active = true;
        accountKb.item = item;
        accountKb.handle = handle;
        accountKb.originalNextSibling = item.nextElementSibling;
        accountKb.originalUids = getOrderedAccountUids(listEl);

        handle.setAttribute("aria-pressed", "true");
        item.classList.add("is-kb-grabbed");
        setKeyboardHintText(item, ACCOUNT_REORDER_HINT_GRABBED);
        item.scrollIntoView({ block: "nearest", inline: "nearest" });

        const uids = accountKb.originalUids;
        const pos = uids.indexOf(item.dataset.uid || "") + 1;
        announceAccountReorder(
          `已抓起 ${getAccountDisplayName(item)}，当前第 ${pos} 位，共 ${uids.length} 项。按上下方向键移动，空格或回车放置，Esc 取消。`
        );
      }
      return;
    }

    if (!accountKb.active || accountKb.item !== item) return;

    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      finishKeyboardGrab({ cancel: true, announce: true });
      return;
    }

    if (ev.key === "ArrowUp" || ev.key === "ArrowDown") {
      ev.preventDefault();
      const rows = getAccountRows(listEl);
      const currentIdx = rows.indexOf(item);
      if (currentIdx === -1) return;

      let refNode = null;
      if (ev.key === "ArrowUp") {
        if (currentIdx === 0) return;
        refNode = rows[currentIdx - 1];
      } else {
        if (currentIdx >= rows.length - 1) return;
        refNode = rows[currentIdx + 2] || null;
      }

      for (const row of rows) {
        row.getAnimations?.().forEach((a) => a.finish());
      }
      const beforeRects = captureRowRects(listEl);

      accountKb.isMovingNode = true;
      const usedFallback = moveAccountNodeBefore(listEl, item, refNode);
      item.scrollIntoView({ block: "nearest", inline: "nearest" });
      handle.focus({ preventScroll: true });
      accountKb.isMovingNode = false;

      animateAccountFlip(listEl, beforeRects, item, accountDrag.generation);

      const nextUids = getOrderedAccountUids(listEl);
      const pos = nextUids.indexOf(item.dataset.uid || "") + 1;
      announceAccountReorder(
        `${getAccountDisplayName(item)} 已移至第 ${pos} 位，共 ${nextUids.length} 项`,
        usedFallback ? 480 : 40
      );
    }
  });

  listEl.addEventListener("focusout", (ev) => {
    if (!accountKb.active || accountKb.isMovingNode) return;
    if (ev.target === accountKb.handle) {
      finishKeyboardGrab({ cancel: false, announce: true });
    }
  });

  listEl.addEventListener("focusin", (ev) => {
    const target = ev.target;
    if (!(target instanceof HTMLElement)) return;
    if (!target.matches(":focus-visible")) return;
    const row = target.closest(".account-nav-row");
    if (!row) return;
    if (typeof row.getAnimations === "function" && row.getAnimations().length > 0) return;
    row.scrollIntoView({ block: "nearest", inline: "nearest" });
  });
}

let sidebarDrawerCtrl = null;

function setupResponsiveSidebar() {
  const sidebar = document.getElementById("accountSidebar");
  const stage = document.getElementById("studioStage");
  const openBtn = document.getElementById("btnOpenSidebar");
  const closeBtn = document.getElementById("btnCloseSidebar");
  const scrim = document.getElementById("sidebarScrim");
  if (!sidebar || !stage || !openBtn) return null;

  const mq = window.matchMedia("(max-width: 959.98px)");
  const supportsPopover = typeof sidebar.showPopover === "function";

  const closeDrawer = ({ restoreFocus = true } = {}) => {
    if (!state.isSidebarOpen) return;
    state.isSidebarOpen = false;
    if (supportsPopover && sidebar.matches(":popover-open")) {
      try {
        sidebar.hidePopover();
      } catch {
        // Ignore if already hidden
      }
    }
    sidebar.classList.remove("is-drawer-open");
    scrim?.classList.remove("is-open");
    sidebar.removeAttribute("aria-modal");
    stage.inert = false;
    openBtn.setAttribute("aria-expanded", "false");
    if (restoreFocus && state.isSidebarMobile) {
      openBtn.focus();
    }
  };

  const openDrawer = () => {
    if (!state.isSidebarMobile || state.isSidebarOpen) return;
    state.isSidebarOpen = true;
    stage.inert = true;
    sidebar.setAttribute("aria-modal", "true");
    openBtn.setAttribute("aria-expanded", "true");
    if (supportsPopover) {
      try {
        sidebar.showPopover();
      } catch {
        sidebar.classList.add("is-drawer-open");
        scrim?.classList.add("is-open");
      }
    } else {
      sidebar.classList.add("is-drawer-open");
      scrim?.classList.add("is-open");
    }
    syncSlidingIndicators({ immediate: true });
    closeBtn?.focus({ preventScroll: true });
  };

  const syncBreakpoint = () => {
    const mobile = mq.matches;
    state.isSidebarMobile = mobile;
    if (mobile) {
      sidebar.setAttribute("role", "dialog");
      if (supportsPopover) {
        sidebar.setAttribute("popover", "manual");
      }
    } else {
      closeDrawer({ restoreFocus: false });
      sidebar.removeAttribute("popover");
      sidebar.removeAttribute("role");
      sidebar.removeAttribute("aria-modal");
      stage.inert = false;
      openBtn.setAttribute("aria-expanded", "false");
      syncSlidingIndicators({ immediate: true });
    }
  };

  syncBreakpoint();
  if (typeof mq.addEventListener === "function") {
    mq.addEventListener("change", syncBreakpoint);
  } else if (typeof mq.addListener === "function") {
    mq.addListener(syncBreakpoint);
  }

  openBtn.addEventListener("click", openDrawer);
  closeBtn?.addEventListener("click", () => closeDrawer({ restoreFocus: true }));
  scrim?.addEventListener("click", () => closeDrawer({ restoreFocus: true }));

  // Dismiss popover drawer on backdrop click (popover light-dismiss is off for popover="manual")
  document.addEventListener("pointerdown", (ev) => {
    if (!state.isSidebarMobile || !state.isSidebarOpen) return;
    if (sidebar.contains(ev.target) || openBtn.contains(ev.target)) return;
    closeDrawer({ restoreFocus: true });
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.isSidebarMobile && state.isSidebarOpen) {
      ev.preventDefault();
      closeDrawer({ restoreFocus: true });
    }
  });

  return { openDrawer, closeDrawer };
}

function cancelPendingVideoExpand() {
  if (state.videosExpandAbortController) {
    state.videosExpandAbortController.abort();
    state.videosExpandAbortController = null;
  }
}

function cancelPendingAccountPrefetch() {
  if (state.accountPrefetchTimer) {
    clearTimeout(state.accountPrefetchTimer);
    state.accountPrefetchTimer = null;
  }
  if (state.accountPrefetch?.controller) {
    state.accountPrefetch.controller.abort();
  }
  state.accountPrefetch = null;
}

function cancelPendingVideoHistoryPrefetch() {
  if (state.videoHistoryPrefetchTimer) {
    clearTimeout(state.videoHistoryPrefetchTimer);
    state.videoHistoryPrefetchTimer = null;
  }
  if (state.videoHistoryPrefetch?.controller) {
    state.videoHistoryPrefetch.controller.abort();
  }
  state.videoHistoryPrefetch = null;
  if (state.videoBenchPrefetch?.controller) {
    state.videoBenchPrefetch.controller.abort();
  }
  if (state.videoDetailPrefetch?.controller) {
    state.videoDetailPrefetch.controller.abort();
  }
  state.videoDetailPrefetch = null;
  state.videoBenchPrefetch = null;
}

function renderAccountPill(settings) {
  const accountPill = document.getElementById("accountPill");
  if (!accountPill) return;
  const s = settings || {};
  if (s.uid) {
    const rawFace = safeUrl(s.account_face, { allowDataSvg: true });
    const faceUrl = rawFace
      ? resolveAvatarSrc(rawFace)
      : state.demoMode
        ? buildDemoAvatarSvg()
        : "";
    const isPersonalEarningsOwner =
      !state.demoMode && String(s.uid).trim() === PERSONAL_EARNINGS_UID;
    const avatarHtml = faceUrl
      ? isPersonalEarningsOwner
        ? `<button type="button" class="account-avatar-btn" id="btnOpenPersonalEarnings" aria-label="打开个人收益统计面板" title="点击查看个人收益统计"><img src="${escapeHtml(faceUrl)}" referrerpolicy="no-referrer" decoding="async" fetchpriority="high" alt="" /></button>`
        : `<img src="${escapeHtml(faceUrl)}" referrerpolicy="no-referrer" decoding="async" fetchpriority="high" alt="" />`
      : "";
    const name = s.account_name || `账号 ${s.uid}`;
    const simChip = state.demoMode ? `<span class="status-chip mono">示例</span>` : "";
    accountPill.innerHTML = `
      ${avatarHtml}
      <strong>${escapeHtml(name)}</strong>
      <a class="mono" href="https://space.bilibili.com/${encodeURIComponent(s.uid)}" target="_blank" rel="noopener noreferrer">编号:${escapeHtml(s.uid)}</a>
      ${simChip}
    `;
    const avImg = accountPill.querySelector("img");
    if (avImg) {
      avImg.dataset.origSrc = rawFace ? upgradeBiliHttps(rawFace) : "";
      attachAvatarFallback(avImg);
    }
    const earningsBtn = document.getElementById("btnOpenPersonalEarnings");
    if (earningsBtn) {
      earningsBtn.addEventListener("click", () => {
        ensureAdminAuthorized("查看个人收益统计", () => openEarningsModal());
      });
    }
  } else {
    accountPill.innerHTML = `<span class="muted mono">尚未绑定监控账号</span>`;
  }
}

function renderOptimisticAccountHeader(targetUid) {
  const acc = (state.accounts || []).find((a) => String(a.uid) === String(targetUid));
  if (!acc) return;

  renderAccountPill({
    uid: acc.uid,
    account_name: acc.account_name || "",
    account_face: acc.account_face || "",
  });

  const kpiFollowers = document.getElementById("kpiFollowers");
  if (kpiFollowers) {
    if (acc.latest_follower_count !== null && acc.latest_follower_count !== undefined) {
      animateNumber(kpiFollowers, Number(acc.latest_follower_count), {
        duration: 240,
        flash: false,
      });
    } else {
      resetNumericReadout(kpiFollowers, "--");
    }
  }

  const kpiOnline = document.getElementById("kpiOnline");
  if (kpiOnline) {
    if (
      acc.latest_online_viewers_total !== null &&
      acc.latest_online_viewers_total !== undefined
    ) {
      animateNumber(kpiOnline, Number(acc.latest_online_viewers_total), {
        duration: 240,
        flash: false,
      });
    } else {
      resetNumericReadout(kpiOnline, "--");
    }
  }

  renderFollowerDailyStats(null);
}

function prefetchAccountNow(uid, { priority = "high" } = {}) {
  const targetUid = String(uid || "").trim();
  if (!targetUid || state.demoMode) return;
  if (accountDrag.active || accountKb.active) return;
  if (targetUid === String(state.activeUid || "").trim()) return;

  const latestHours = Math.max(0, Math.round(Number(state.hours) || 0));
  const freshDash = getCachedDashboardEntry(targetUid);
  const freshSnaps = getCachedOverviewSnapshots(targetUid, latestHours);
  if (freshDash?.isFresh && freshSnaps !== null) return;

  if (
    state.accountPrefetch &&
    state.accountPrefetch.uid === targetUid &&
    state.accountPrefetch.hours === latestHours
  ) {
    return;
  }

  if (state.accountPrefetchTimer) {
    clearTimeout(state.accountPrefetchTimer);
    state.accountPrefetchTimer = null;
  }
  if (state.accountPrefetch?.controller) {
    state.accountPrefetch.controller.abort();
  }
  const controller = new AbortController();
  const promise = fetchDashboardPayload({
    uid: targetUid,
    hours: latestHours,
    includeAccounts: false,
    videoLimit: LEADERBOARD_PAGE_SIZE,
    maxPoints: DASHBOARD_CHART_MAX_POINTS,
    priority,
    signal: controller.signal,
  })
    .catch(() => null)
    .finally(() => {
      if (state.accountPrefetch?.controller === controller) {
        state.accountPrefetch = null;
      }
    });

  state.accountPrefetch = {
    uid: targetUid,
    hours: latestHours,
    controller,
    promise,
  };
}

function scheduleAccountPrefetch(uid) {
  const targetUid = String(uid || "").trim();
  if (!targetUid || state.demoMode) return;
  if (accountDrag.active || accountKb.active) return;
  if (targetUid === String(state.activeUid || "").trim()) return;

  const targetHours = Math.max(0, Math.round(Number(state.hours) || 0));
  const cached = getCachedDashboardEntry(targetUid);
  const cachedSnaps = getCachedOverviewSnapshots(targetUid, targetHours);
  if (cached?.isFresh && cachedSnaps !== null) return;

  if (
    state.accountPrefetch &&
    state.accountPrefetch.uid === targetUid &&
    state.accountPrefetch.hours === targetHours
  ) {
    return;
  }

  if (state.accountPrefetchTimer) {
    clearTimeout(state.accountPrefetchTimer);
    state.accountPrefetchTimer = null;
  }

  state.accountPrefetchTimer = setTimeout(() => {
    state.accountPrefetchTimer = null;
    prefetchAccountNow(targetUid, { priority: "low" });
  }, ACCOUNT_PREFETCH_DELAY_MS);
}

async function switchAccount(uid) {
  const targetUid = String(uid || "").trim();
  if (!targetUid) return;

  if (state.isSidebarMobile && state.isSidebarOpen) {
    sidebarDrawerCtrl?.closeDrawer({ restoreFocus: false });
  }

  if (state.demoMode) {
    if (state.demoDataset?.activeUid === targetUid || !demoMod) return;
    demoMod.switchDemoAccount(state, targetUid);
    clearRankCaches({ resetLimits: true });
    clearChartsInGroup("overview");
    const demoData = demoMod.getDemoDashboard(state, state.hours);
    renderDashboard(demoData, { animateCharts: true, isLiveTick: false });
    return;
  }

  if (targetUid === state.activeUid) return;

  clearPostMutationRefreshes();
  cancelPendingOverviewSnapshots();
  clearAccountSwitchLoading();
  cancelPendingVideoExpand();
  cancelPendingVideoHistoryPrefetch();
  if (state.accountPrefetchTimer) {
    clearTimeout(state.accountPrefetchTimer);
    state.accountPrefetchTimer = null;
  }
  if (state.accountPrefetch && state.accountPrefetch.uid !== targetUid) {
    state.accountPrefetch.controller?.abort();
    state.accountPrefetch = null;
  }

  state.activeUid = targetUid;
  state.backendUid = targetUid;
  setStoredActiveUid(targetUid);
  clearRankCaches({ resetLimits: true });
  renderAccountSidebar();

  const reqId = ++state.dashboardReqSeq;
  const reqHours = Math.max(0, Math.round(Number(state.hours) || 0));
  const cached = getCachedDashboardEntry(targetUid);
  const freshSnaps = getCachedOverviewSnapshots(targetUid, reqHours);

  if (cached) {
    const previewSnaps =
      freshSnaps !== null
        ? freshSnaps
        : getCachedOverviewSnapshots(targetUid, reqHours, { allowStale: true }) || [];
    const hydrated = {
      ...cached.entry,
      snapshots: previewSnaps,
      accounts: state.accounts,
    };
    renderDashboard(hydrated, {
      animateCharts: false,
      isLiveTick: false,
      syncAccounts: false,
      instant: true,
      fromCache: true,
    });

    if (cached.isFresh) {
      if (freshSnaps === null) {
        await loadOverviewSnapshots(reqHours, { animateCharts: false, uid: targetUid });
      }
      return;
    }

    // Stale-while-revalidate: already showing cached account instantaneously; refresh in background
    await loadDashboard({
      animateCharts: false,
      uid: targetUid,
      reqId,
      includeAccounts: false,
      showLoading: false,
    });
    return;
  }

  // First visit to this account: optimistic header/KPI paint + single lightweight request
  renderOptimisticAccountHeader(targetUid);
  await loadDashboard({
    animateCharts: true,
    animateDuration: OVERVIEW_SWITCH_ANIM_MS,
    uid: targetUid,
    reqId,
    includeAccounts: false,
    showLoading: true,
  });
}

/* ---------- Bilibili Image Acceleration & Fallback ---------- */

function upgradeBiliHttps(url) {
  const raw = String(url || "").trim();
  if (raw.startsWith("http://") && /\.hdslb\.com\//i.test(raw)) {
    return `https://${raw.slice(7)}`;
  }
  return raw;
}

function optimizeBiliImageUrl(url, { width = 320, height = 200, crop = true } = {}) {
  const valid = upgradeBiliHttps(safeUrl(url, { allowDataSvg: true }));
  if (!valid) return "";
  if (
    /^https:\/\/[^/]*\.hdslb\.com\/bfs\/(archive|face)\//i.test(valid) &&
    !valid.includes("@") &&
    !valid.includes("?") &&
    /\.(jpg|jpeg|png|webp)$/i.test(valid)
  ) {
    const mode = crop ? "_1c" : "";
    return `${valid}@${width}w_${height}h${mode}.webp`;
  }
  return valid;
}

function resolveCoverSrc(pic, fallbackLabel, { width = 320, height = 200 } = {}) {
  const optimized = optimizeBiliImageUrl(pic, { width, height, crop: true });
  return optimized || buildFallbackCoverSvg(fallbackLabel);
}

function resolveAvatarSrc(faceUrl) {
  const optimized = optimizeBiliImageUrl(faceUrl, { width: 120, height: 120, crop: true });
  return optimized || buildDemoAvatarSvg();
}

function attachCoverFallback(imgEl, fallbackLabel) {
  if (!imgEl) return;
  imgEl.dataset.fallbackLabel = String(fallbackLabel ?? "");
  if (imgEl.dataset.fallbackBound === "1") return;
  imgEl.dataset.fallbackBound = "1";
  imgEl.addEventListener("error", () => {
    const orig = imgEl.dataset.origSrc || "";
    if (orig && imgEl.dataset.retriedOrig !== "1" && imgEl.src !== orig) {
      imgEl.dataset.retriedOrig = "1";
      imgEl.src = orig;
      return;
    }
    const fallbackUri = buildFallbackCoverSvg(imgEl.dataset.fallbackLabel || "");
    if (imgEl.src !== fallbackUri) {
      imgEl.src = fallbackUri;
    }
  });
}

function attachAvatarFallback(imgEl) {
  if (!imgEl || imgEl.dataset.fallbackBound === "1") return;
  imgEl.dataset.fallbackBound = "1";
  imgEl.addEventListener("error", () => {
    const orig = imgEl.dataset.origSrc || "";
    if (orig && imgEl.dataset.retriedOrig !== "1" && imgEl.src !== orig) {
      imgEl.dataset.retriedOrig = "1";
      imgEl.src = orig;
      return;
    }
    const fallbackUri = buildDemoAvatarSvg();
    if (imgEl.src !== fallbackUri) {
      imgEl.src = fallbackUri;
    }
  });
}

/* ---------- Charts ---------- */

const SNAPSHOT_CACHE_MAX_ENTRIES = 96;
const SNAPSHOT_LOADING_DELAY_MS = 120;
const OVERVIEW_SWITCH_ANIM_MS = 200;

function isAbortError(err) {
  return Boolean(err && (err.name === "AbortError" || err.cause?.name === "AbortError"));
}

function getSnapshotEpochSec(snap) {
  const rawTs = Number(snap?.collected_at_ts);
  if (Number.isFinite(rawTs) && rawTs > 0) return rawTs;
  const parsedMs = Date.parse(String(snap?.collected_at || ""));
  return Number.isFinite(parsedMs) ? Math.floor(parsedMs / 1000) : Number.NaN;
}

function getUidCacheStamp(uid) {
  const cleanUid = String(uid || "").trim();
  const uidEpoch = state.uidCacheEpochs.get(cleanUid) || 0;
  return `${state.globalCacheEpoch}:${uidEpoch}`;
}

function invalidateUidCache(uid) {
  const cleanUid = String(uid || "").trim();
  if (!cleanUid) return;
  state.uidCacheEpochs.set(cleanUid, (state.uidCacheEpochs.get(cleanUid) || 0) + 1);
}

function invalidateAllCaches() {
  state.globalCacheEpoch += 1;
}

function clearAllClientCaches() {
  state.snapshotCache.clear();
  state.dashboardCache.clear();
  state.videoHistoryCache.clear();
  state.launchBenchmarkCache.clear();
  state.uidCacheEpochs.clear();
  state.globalCacheEpoch += 1;
  clearCachedEtags();
  clearBootSnapshot();
  return idbClearAll();
}

function cacheDashboardData(
  uid,
  data,
  { allVideosLoaded = null, persist = true } = {}
) {
  const cleanUid = String(uid || "").trim();
  if (!cleanUid || !data || typeof data !== "object") return;

  const stamp = getUidCacheStamp(cleanUid);
  const existing = state.dashboardCache.get(cleanUid);
  const incomingVideos = Array.isArray(data.top_videos) ? data.top_videos : [];
  const totalVideos = Math.max(Number(data.total_videos || 0), incomingVideos.length);
  const incomingFull =
    allVideosLoaded !== null ? Boolean(allVideosLoaded) : incomingVideos.length >= totalVideos;

  // Preserve an already-hydrated full video list if same cache stamp & incoming is a top-N slice
  const keepExistingFullVideos =
    existing &&
    existing.stamp === stamp &&
    existing.allVideosLoaded &&
    !incomingFull &&
    Array.isArray(existing.top_videos) &&
    existing.top_videos.length >= totalVideos;

  const entry = {
    uid: cleanUid,
    stamp,
    fetchedAtMs: Date.now(),
    settings: data.settings ? { ...data.settings } : existing?.settings || null,
    scheduler: data.scheduler ? { ...data.scheduler } : existing?.scheduler || null,
    admin_auth: data.admin_auth || existing?.admin_auth || null,
    latest: data.latest ?? null,
    previous: data.previous ?? null,
    follower_delta: data.follower_delta ?? null,
    online_delta: data.online_delta ?? null,
    follower_daily: data.follower_daily || null,
    total_snapshots: Number(data.total_snapshots || 0),
    total_videos: totalVideos,
    top_videos: keepExistingFullVideos ? existing.top_videos : incomingVideos,
    allVideosLoaded: keepExistingFullVideos ? true : incomingFull,
  };

  state.dashboardCache.delete(cleanUid);
  state.dashboardCache.set(cleanUid, entry);

  while (state.dashboardCache.size > DASHBOARD_CACHE_MAX_ENTRIES) {
    const oldestKey = state.dashboardCache.keys().next().value;
    if (oldestKey === undefined) break;
    state.dashboardCache.delete(oldestKey);
  }

  // Expanded unions are online-first. Slicing one can drop the entire plays board;
  // keep the previous complete default preview on disk instead.
  if (persist && !state.demoMode && entry.top_videos.length <= LEADERBOARD_PAGE_SIZE * 2) {
    idbPut(`dash:${cleanUid}`, entry);
  }
}

function getCachedDashboardEntry(uid) {
  const cleanUid = String(uid || "").trim();
  if (!cleanUid) return null;
  const entry = state.dashboardCache.get(cleanUid);
  if (!entry) return null;
  // Refresh LRU recency on hit
  state.dashboardCache.delete(cleanUid);
  state.dashboardCache.set(cleanUid, entry);
  const isFresh =
    entry.stamp === getUidCacheStamp(cleanUid) &&
    Date.now() - entry.fetchedAtMs < CACHE_SOFT_TTL_MS;
  return { entry, isFresh };
}

function cacheOverviewSnapshots(
  uid,
  hours,
  snapshots,
  { downsampled = false, persist = true } = {}
) {
  const cleanUid = String(uid || "").trim();
  if (!cleanUid || !Array.isArray(snapshots)) return;
  const normHours = Math.max(0, Math.round(Number(hours) || 0));
  const stamp = getUidCacheStamp(cleanUid);

  // Prune stale entries for this UID only so other accounts stay warm
  for (const [key, entry] of state.snapshotCache.entries()) {
    if (entry.uid === cleanUid && entry.stamp !== stamp) {
      state.snapshotCache.delete(key);
    }
  }

  const cacheKey = `${cleanUid}:${normHours}`;
  const entry = {
    uid: cleanUid,
    hours: normHours,
    stamp,
    downsampled: Boolean(downsampled),
    snapshots,
    fetchedAtMs: Date.now(),
  };
  state.snapshotCache.delete(cacheKey);
  state.snapshotCache.set(cacheKey, entry);

  while (state.snapshotCache.size > SNAPSHOT_CACHE_MAX_ENTRIES) {
    const oldestKey = state.snapshotCache.keys().next().value;
    if (oldestKey === undefined) break;
    state.snapshotCache.delete(oldestKey);
  }

  if (persist && !state.demoMode) {
    idbPut(`snaps:${cleanUid}:${normHours}`, entry);
  }
}

function getCachedOverviewSnapshots(uid, hours, { allowStale = false } = {}) {
  const cleanUid = String(uid || "").trim();
  if (!cleanUid) return null;
  const targetHours = Math.max(0, Math.round(Number(hours) || 0));
  const currentStamp = getUidCacheStamp(cleanUid);
  const nowMs = Date.now();

  const matches = (entry) => {
    if (!entry || entry.uid !== cleanUid) return false;
    if (allowStale) return true;
    return entry.stamp === currentStamp && nowMs - entry.fetchedAtMs < CACHE_SOFT_TTL_MS;
  };

  // 1) Exact window hit
  const exactKey = `${cleanUid}:${targetHours}`;
  const exact = state.snapshotCache.get(exactKey);
  if (matches(exact)) {
    state.snapshotCache.delete(exactKey);
    state.snapshotCache.set(exactKey, exact);
    return exact.snapshots;
  }

  // 2) Lossless slice from any cached wider (non-downsampled) window for the same UID
  if (targetHours > 0) {
    let bestSuperset = null;
    let bestSupersetKey = null;
    for (const [key, entry] of state.snapshotCache.entries()) {
      if (!matches(entry) || entry.downsampled) continue;
      const coversTarget = entry.hours === 0 || entry.hours > targetHours;
      if (!coversTarget) continue;
      if (
        !bestSuperset ||
        (bestSuperset.hours === 0 && entry.hours > 0) ||
        (entry.hours > 0 && bestSuperset.hours > 0 && entry.hours < bestSuperset.hours)
      ) {
        bestSuperset = entry;
        bestSupersetKey = key;
      }
    }
    if (bestSuperset) {
      if (bestSupersetKey !== null) {
        state.snapshotCache.delete(bestSupersetKey);
        state.snapshotCache.set(bestSupersetKey, bestSuperset);
      }
      if (bestSuperset.snapshots.length === 0) {
        return [];
      }
      let anchorSec = Math.floor(nowMs / 1000);
      if (allowStale) {
        let latestTs = -Infinity;
        for (const item of bestSuperset.snapshots) {
          const tsSec = getSnapshotEpochSec(item);
          if (Number.isFinite(tsSec) && tsSec > latestTs) {
            latestTs = tsSec;
          }
        }
        if (Number.isFinite(latestTs)) {
          anchorSec = latestTs;
        }
      }
      const cutoffSec = anchorSec - targetHours * 3600;
      const sliced = bestSuperset.snapshots.filter((item) => {
        const tsSec = getSnapshotEpochSec(item);
        return Number.isFinite(tsSec) && tsSec >= cutoffSec;
      });
      if (sliced.length === 0 && bestSuperset.snapshots.length > 0) {
        return null;
      }
      return sliced;
    }
  }

  return null;
}

function clearOverviewChartsLoadingTimer() {
  if (state.snapshotsLoadingTimer) {
    clearTimeout(state.snapshotsLoadingTimer);
    state.snapshotsLoadingTimer = null;
  }
}

function setOverviewChartsLoading(isLoading) {
  const loading = Boolean(isLoading);
  const pairs = [
    ["chartFollowers", "chartFollowersLoading"],
    ["chartOnline", "chartOnlineLoading"],
  ];
  for (const [plotId, badgeId] of pairs) {
    const plotEl = document.getElementById(plotId);
    const cellEl = plotEl?.closest(".scope-cell");
    if (cellEl) {
      cellEl.classList.toggle("is-loading", loading);
      cellEl.setAttribute("aria-busy", String(loading));
    }
    const badgeEl = document.getElementById(badgeId);
    if (badgeEl) {
      badgeEl.classList.toggle("hidden", !loading);
    }
  }
}

function setLeaderboardsLoading(isLoading) {
  const loading = Boolean(isLoading);
  document.querySelectorAll("#tab-overview .leaderboard-pane").forEach((pane) => {
    pane.classList.toggle("is-loading", loading);
    pane.setAttribute("aria-busy", String(loading));
  });
}

function clearAccountSwitchLoading() {
  if (state.accountSwitchLoadingTimer) {
    clearTimeout(state.accountSwitchLoadingTimer);
    state.accountSwitchLoadingTimer = null;
  }
  setOverviewChartsLoading(false);
  setLeaderboardsLoading(false);
}

function scheduleAccountSwitchLoading(reqId) {
  clearAccountSwitchLoading();
  state.accountSwitchLoadingTimer = setTimeout(() => {
    state.accountSwitchLoadingTimer = null;
    if (reqId === state.dashboardReqSeq) {
      setOverviewChartsLoading(true);
      setLeaderboardsLoading(true);
    }
  }, ACCOUNT_SWITCH_LOADING_DELAY_MS);
}

function cancelPendingOverviewSnapshots() {
  clearOverviewChartsLoadingTimer();
  if (state.snapshotsAbortController) {
    state.snapshotsAbortController.abort();
    state.snapshotsAbortController = null;
  }
  setOverviewChartsLoading(false);
}

function renderOverviewCharts(data, animate = true, { animateDuration = 520 } = {}) {
  const snaps = data?.snapshots || [];

  const followerPoints = [];
  const onlinePoints = [];

  for (const item of snaps) {
    if (item.follower_count !== null && item.follower_count !== undefined) {
      const fVal = Number(item.follower_count);
      if (Number.isFinite(fVal)) {
        followerPoints.push({
          ts: item.collected_at,
          time: item.collected_at,
          value: fVal,
        });
      }
    }
    if (item.online_viewers_total !== null && item.online_viewers_total !== undefined) {
      const oVal = Number(item.online_viewers_total);
      if (Number.isFinite(oVal)) {
        onlinePoints.push({
          ts: item.collected_at,
          time: item.collected_at,
          value: oVal,
        });
      }
    }
  }

  const latestRef = data?.latest || state.dashboard?.latest || null;
  if (
    onlinePoints.length > 0 &&
    latestRef &&
    latestRef.online_updated_at &&
    latestRef.online_viewers_total !== null &&
    latestRef.online_viewers_total !== undefined
  ) {
    const liveVal = Number(latestRef.online_viewers_total);
    const liveTsMs = Date.parse(latestRef.online_updated_at);
    const lastOnlineTsMs = Date.parse(onlinePoints[onlinePoints.length - 1].ts);
    if (
      Number.isFinite(liveVal) &&
      Number.isFinite(liveTsMs) &&
      (!Number.isFinite(lastOnlineTsMs) || liveTsMs > lastOnlineTsMs)
    ) {
      onlinePoints.push({
        ts: latestRef.online_updated_at,
        time: latestRef.online_updated_at,
        value: liveVal,
      });
    }
  }

  const chartFollowersEl = document.getElementById("chartFollowers");
  const chartOnlineEl = document.getElementById("chartOnline");

  if (chartFollowersEl) {
    renderTelemetryChart(chartFollowersEl, followerPoints, {
      channelColor: "var(--sig-pink)",
      fillId: "followers",
      label: "粉丝总量",
      formatValue: (v) => fmtNumber(v),
      animate,
      animateDuration,
      syncGroup: "overview",
      emptyText: "暂无粉丝量采样波形",
    });
  }

  if (chartOnlineEl) {
    renderTelemetryChart(chartOnlineEl, onlinePoints, {
      channelColor: "var(--sig-cyan)",
      fillId: "online",
      label: "全视频在看",
      formatValue: (v) => `${fmtNumber(v)} 人`,
      animate,
      animateDuration,
      syncGroup: "overview",
      emptyText: "暂无实时在看采样波形",
    });
  }
}

/* ---------- Split Dual Video Leaderboards (Online & Latest Uploads) ---------- */

const LEADERBOARD_SPECS = [
  {
    key: "online",
    gridId: "onlineVideosGrid",
    countId: "onlineBoardCount",
    expandWrapId: "onlineBoardExpandWrap",
    expandBtnId: "btnExpandOnline",
    limitKey: "onlineLimit",
    cacheKey: "onlineRowCache",
    getSortPrimary: (v) => Math.max(0, Number(v.last_online_count || 0)),
    getSortSecondary: (v) => Math.max(0, Number(v.play_count || 0)),
    getPrimary: (v) => Math.max(0, Number(v.last_online_count || 0)),
    getSecondary: (v) => Math.max(0, Number(v.play_count || 0)),
    formatPrimary: (val, v) => fmtVideoOnlineCount(val, v?.last_online_raw),
    primaryUnit: "人正在看",
    formatSubMeta: (v) => `播放 ${fmtCompact(v.play_count)}`,
  },
  {
    key: "plays",
    gridId: "playsVideosGrid",
    countId: "playsBoardCount",
    expandWrapId: "playsBoardExpandWrap",
    expandBtnId: "btnExpandPlays",
    limitKey: "playsLimit",
    cacheKey: "playsRowCache",
    getSortPrimary: (v) => Math.max(0, Number(v.pubdate || 0)),
    getSortSecondary: (v) => Math.max(0, Number(v.last_online_count || 0)),
    getPrimary: (v) => Math.max(0, Number(v.play_count || 0)),
    getSecondary: (v) => Math.max(0, Number(v.last_online_count || 0)),
    formatPrimary: (val) => fmtCompact(val),
    primaryUnit: "次播放",
    formatPubdate: (v) => fmtPubdate(v.pubdate),
    formatSubMeta: (v) => `${fmtVideoOnlineCount(v.last_online_count || 0, v.last_online_raw)} 人正在看`,
    formatSubMetaParts: (v) => ({
      num: fmtVideoOnlineCount(v.last_online_count || 0, v.last_online_raw),
      suffix: " 人正在看",
      numClass: "rank-sub-num-online",
    }),
  },
];

function formatEngagementRate(count, playCount, hasStats) {
  const plays = Number(playCount || 0);
  const val = Number(count || 0);
  if (!Number.isFinite(plays) || plays <= 0 || (!hasStats && val === 0)) {
    return { text: "--", empty: true };
  }
  const pct = (Math.max(0, val) / plays) * 100;
  return { text: `${pct.toFixed(2)}%`, empty: false };
}

function formatPlayCount7d(video) {
  const rawStatus = String(video?.play_count_7d_status || "").trim();
  const rawVal = video?.play_count_7d;
  const hasNumericVal =
    rawVal !== null && rawVal !== undefined && rawVal !== "" && Number.isFinite(Number(rawVal));
  const pubSec = Number(video?.pubdate || 0);
  const nowSec = Math.floor(Date.now() / 1000);
  const ageDays = pubSec > 0 ? Math.max(0, (nowSec - pubSec) / 86400) : null;

  if (hasNumericVal && (rawStatus === "tracking" || rawStatus === "locked" || !rawStatus)) {
    const val = Math.max(0, Math.round(Number(rawVal)));
    const isTracking = rawStatus === "tracking";
    const text = fmtCompact(val);
    let title;
    if (isTracking) {
      const ageHint = ageDays !== null ? `已发布 ${ageDays.toFixed(1)} 天，` : "";
      title = `发布7日播放量：${fmtNumber(val)} 次（${ageHint}未满7天，满7天自动锁定）`;
    } else {
      title = `发布7日播放量：${fmtNumber(val)} 次（视频发布后7天内累计播放）`;
    }
    return { text, empty: false, isTracking, title };
  }

  return {
    text: "--",
    empty: true,
    isTracking: false,
    title: "发布7日播放量：暂无数据（视频发布满7天时尚未采集）",
  };
}

function formatVideoZone(video) {
  const primary = String(video?.zone_primary || "").trim();
  const sub = String(video?.zone_sub || "").trim();
  const version = String(video?.zone_version || "").trim();
  const hasZone = Boolean(primary || sub);
  const fullLabel = primary && sub ? `${primary} / ${sub}` : primary || sub;
  const versionHint = version === "v1" ? "（旧版分区兜底）" : "";
  const title = hasZone ? `视频分区：${fullLabel}${versionHint}` : "";
  return { primary, sub, version, hasZone, fullLabel, title };
}

function createOrUpdateRankRow(video, rank, maxMetric, spec) {
  const bvid = String(video.bvid || "");
  const cache = state[spec.cacheKey];
  let row = cache.get(bvid);
  const metricVal = spec.getPrimary(video);
  const ratio = maxMetric > 0 && metricVal > 0 ? Math.min(1, Math.max(0.03, metricVal / maxMetric)) : 0;
  const rankCode = String(rank).padStart(2, "0");
  const rawPic = safeUrl(video.pic, { allowDataSvg: true });
  const coverSrc = resolveCoverSrc(rawPic, bvid, { width: 320, height: 200 });
  const isHighPriority = rank <= 6;

  if (!row) {
    row = document.createElement("article");
    row.className = "rank-row";
    row.setAttribute("data-stagger", "");
    row.dataset.bvid = bvid;
    row.tabIndex = 0;
    row.setAttribute("role", "button");

    const bvidEsc = escapeHtml(bvid);
    const titleEsc = escapeHtml(video.title || bvid);

    row.innerHTML = `
      <span class="rank-num mono"></span>
      <div class="rank-thumb">
        <img src="${escapeHtml(coverSrc)}" referrerpolicy="no-referrer" decoding="async" loading="${isHighPriority ? "eager" : "lazy"}"${isHighPriority ? ' fetchpriority="high"' : ""} alt="${titleEsc}" />
      </div>
      <div class="rank-info">
        <div class="rank-info-top">
          <div class="rank-info-main">
            <div class="rank-title"></div>
            <div class="rank-zones hidden" aria-label="视频分区与投稿时间">
              <span class="rank-zone-badge">
                <span class="rank-zone-primary"></span>
                <span class="rank-zone-sub"></span>
              </span>
              <span class="rank-pubdate mono hidden"></span>
            </div>
            <div class="rank-meta mono">
              <a class="bvid-link bvid-pill mono" href="https://www.bilibili.com/video/${encodeURIComponent(bvid)}" target="_blank" rel="noopener noreferrer">${bvidEsc}</a>
              <span class="rank-sub-metric"></span>
              <span class="rank-dur muted"></span>
            </div>
          </div>
          <div class="rank-side-metrics mono">
            <div class="rank-play7d" aria-label="发布7日播放量">
              <span class="rank-play7d-head">
                <span class="rank-play7d-label">7日播放</span>
                <span class="rank-play7d-badge hidden">统计中</span>
              </span>
              <span class="rank-play7d-val"></span>
            </div>
            <div class="rank-rates" aria-label="互动率">
              <span class="rank-rate-item rank-rate-coin">
                <span class="rank-rate-label">投币率</span>
                <span class="rank-rate-val"></span>
              </span>
              <span class="rank-rate-item rank-rate-like">
                <span class="rank-rate-label">点赞率</span>
                <span class="rank-rate-val"></span>
              </span>
            </div>
          </div>
        </div>
        <div class="rank-heat-track" aria-hidden="true">
          <div class="rank-heat-fill"></div>
        </div>
      </div>
      <div class="rank-online mono">
        <span class="rank-online-val"></span>
        <span class="rank-online-unit muted">${escapeHtml(spec.primaryUnit)}</span>
      </div>
    `;

    const refs = {
      numEl: row.querySelector(".rank-num"),
      imgEl: row.querySelector(".rank-thumb img"),
      titleEl: row.querySelector(".rank-title"),
      zonesEl: row.querySelector(".rank-zones"),
      zoneBadgeEl: row.querySelector(".rank-zone-badge"),
      zonePrimaryEl: row.querySelector(".rank-zone-primary"),
      zoneSubEl: row.querySelector(".rank-zone-sub"),
      pubdateEl: row.querySelector(".rank-pubdate"),
      subMetricEl: row.querySelector(".rank-sub-metric"),
      durEl: row.querySelector(".rank-dur"),
      play7dEl: row.querySelector(".rank-play7d"),
      play7dValEl: row.querySelector(".rank-play7d-val"),
      play7dBadgeEl: row.querySelector(".rank-play7d-badge"),
      coinRateEl: row.querySelector(".rank-rate-coin .rank-rate-val"),
      coinItemEl: row.querySelector(".rank-rate-coin"),
      likeRateEl: row.querySelector(".rank-rate-like .rank-rate-val"),
      likeItemEl: row.querySelector(".rank-rate-like"),
      heatFill: row.querySelector(".rank-heat-fill"),
      primaryValEl: row.querySelector(".rank-online-val"),
    };
    row._refs = refs;
    row._sig = "";
    if (refs.imgEl) {
      refs.imgEl.dataset.rawSrc = coverSrc;
      refs.imgEl.dataset.origSrc = rawPic ? upgradeBiliHttps(rawPic) : "";
      attachCoverFallback(refs.imgEl, bvid);
    }
    cache.set(bvid, row);
  }

  const ratioKey = ratio.toFixed(4);
  const sig = `${rank}|${metricVal}|${video.pubdate || 0}|${video.last_online_raw || ""}|${video.play_count || 0}|${video.last_online_count || 0}|${video.like_count || 0}|${video.coin_count || 0}|${video.play_count_7d ?? ""}|${video.play_count_7d_status || ""}|${video.zone_primary || ""}|${video.zone_sub || ""}|${video.title || ""}|${rawPic}|${ratioKey}|${video.cid_count || 1}|${video.duration || 0}`;
  if (row._sig === sig) {
    return row;
  }
  row._sig = sig;

  const r = row._refs;
  row.dataset.title = video.title || bvid;
  row.setAttribute("aria-label", `查看 ${video.title || bvid} 实时在线历史波形`);
  row.classList.toggle("rank-1", rank === 1);
  row.classList.toggle("rank-2", rank === 2);
  row.classList.toggle("rank-3", rank === 3);
  row.classList.toggle("is-top", rank <= 3);

  if (r.numEl) r.numEl.textContent = rankCode;

  if (r.imgEl && r.imgEl.dataset.rawSrc !== coverSrc) {
    r.imgEl.dataset.rawSrc = coverSrc;
    r.imgEl.dataset.origSrc = rawPic ? upgradeBiliHttps(rawPic) : "";
    delete r.imgEl.dataset.retriedOrig;
    r.imgEl.src = coverSrc;
  }

  if (r.titleEl) {
    r.titleEl.textContent = video.title || bvid;
    r.titleEl.title = video.title || bvid;
  }

  const zone = formatVideoZone(video);
  const pubdateText = spec.formatPubdate ? spec.formatPubdate(video) : "";
  const hasPubdate = Boolean(pubdateText && pubdateText !== "--");
  const hasZoneRow = zone.hasZone || hasPubdate;
  if (r.zonesEl) {
    r.zonesEl.classList.toggle("hidden", !hasZoneRow);
    if (zone.hasZone && hasPubdate) {
      r.zonesEl.setAttribute("aria-label", `视频分区 ${zone.fullLabel}，投稿时间 ${pubdateText}`);
    } else if (zone.hasZone) {
      r.zonesEl.setAttribute("aria-label", `视频分区 ${zone.fullLabel}`);
    } else if (hasPubdate) {
      r.zonesEl.setAttribute("aria-label", `投稿时间 ${pubdateText}`);
    }
  }
  if (r.zoneBadgeEl) {
    r.zoneBadgeEl.classList.toggle("hidden", !zone.hasZone);
    r.zoneBadgeEl.title = zone.title;
    r.zoneBadgeEl.classList.toggle("has-both", Boolean(zone.primary && zone.sub));
  }
  if (r.zonePrimaryEl) {
    r.zonePrimaryEl.textContent = zone.primary;
    r.zonePrimaryEl.classList.toggle("hidden", !zone.primary);
  }
  if (r.zoneSubEl) {
    r.zoneSubEl.textContent = zone.sub;
    r.zoneSubEl.classList.toggle("hidden", !zone.sub);
  }
  if (r.pubdateEl) {
    r.pubdateEl.textContent = hasPubdate ? pubdateText : "";
    r.pubdateEl.title = hasPubdate ? `投稿时间：${pubdateText}` : "";
    r.pubdateEl.classList.toggle("hidden", !hasPubdate);
  }

  if (r.subMetricEl) {
    if (spec.formatSubMetaParts) {
      const parts = spec.formatSubMetaParts(video);
      if (!r.subNumEl || !r.subSuffixNode) {
        r.subMetricEl.textContent = "";
        r.subNumEl = document.createElement("span");
        r.subSuffixNode = document.createTextNode("");
        r.subMetricEl.append(r.subNumEl, r.subSuffixNode);
      }
      r.subNumEl.className = parts.numClass || "";
      r.subNumEl.textContent = String(parts.num ?? "");
      r.subSuffixNode.nodeValue = String(parts.suffix ?? "");
    } else {
      r.subMetricEl.textContent = spec.formatSubMeta(video);
    }
    const subTitle = spec.formatSubMetaTitle ? spec.formatSubMetaTitle(video) : "";
    if (subTitle) {
      r.subMetricEl.title = subTitle;
    } else {
      r.subMetricEl.removeAttribute("title");
    }
  }
  if (r.durEl) r.durEl.textContent = `${Number(video.cid_count || 1)}集 · ${fmtDuration(video.duration)}`;

  const play7d = formatPlayCount7d(video);
  if (r.play7dEl) {
    r.play7dEl.title = play7d.title;
    r.play7dEl.classList.toggle("is-tracking", play7d.isTracking);
    r.play7dEl.classList.toggle("is-empty", play7d.empty);
  }
  if (r.play7dValEl) {
    r.play7dValEl.textContent = play7d.text;
    r.play7dValEl.classList.toggle("is-empty", play7d.empty);
  }
  if (r.play7dBadgeEl) {
    r.play7dBadgeEl.classList.toggle("hidden", !play7d.isTracking);
  }

  const playCountVal = Math.max(0, Number(video.play_count || 0));
  const coinCountVal = Math.max(0, Number(video.coin_count || 0));
  const likeCountVal = Math.max(0, Number(video.like_count || 0));
  const hasStats =
    Boolean(video.stats_synced_at) || coinCountVal > 0 || likeCountVal > 0;
  const coinRate = formatEngagementRate(coinCountVal, playCountVal, hasStats);
  const likeRate = formatEngagementRate(likeCountVal, playCountVal, hasStats);

  if (r.coinRateEl) {
    r.coinRateEl.textContent = coinRate.text;
    r.coinRateEl.classList.toggle("is-empty", coinRate.empty);
  }
  if (r.coinItemEl) {
    r.coinItemEl.title = coinRate.empty
      ? "投币率：暂无统计数据"
      : `投币率 ${coinRate.text}（投币 ${fmtNumber(coinCountVal)} / 播放 ${fmtNumber(playCountVal)}）`;
  }

  if (r.likeRateEl) {
    r.likeRateEl.textContent = likeRate.text;
    r.likeRateEl.classList.toggle("is-empty", likeRate.empty);
  }
  if (r.likeItemEl) {
    r.likeItemEl.title = likeRate.empty
      ? "点赞率：暂无统计数据"
      : `点赞率 ${likeRate.text}（点赞 ${fmtNumber(likeCountVal)} / 播放 ${fmtNumber(playCountVal)}）`;
  }

  if (r.heatFill) {
    r.heatFill.style.transform = `scaleX(${ratioKey})`;
  }

  if (r.primaryValEl) r.primaryValEl.textContent = spec.formatPrimary(metricVal, video);

  return row;
}

function renderLeaderboardColumn(videos, spec) {
  const grid = document.getElementById(spec.gridId);
  if (!grid) return;

  const sortPrimary = spec.getSortPrimary || spec.getPrimary;
  const sortSecondary = spec.getSortSecondary || spec.getSecondary;
  const sorted = [...(videos || [])].sort((a, b) => {
    const primaryDiff = sortPrimary(b) - sortPrimary(a);
    return primaryDiff !== 0 ? primaryDiff : sortSecondary(b) - sortSecondary(a);
  });

  const limit = Math.max(LEADERBOARD_PAGE_SIZE, Number(state[spec.limitKey] || LEADERBOARD_PAGE_SIZE));
  const visible = sorted.slice(0, limit);
  const totalCount = state.demoMode
    ? sorted.length
    : Math.max(sorted.length, Number(state.totalVideos || 0));

  const countChip = document.getElementById(spec.countId);
  if (countChip) {
    countChip.textContent =
      totalCount > visible.length
        ? `显示 ${visible.length} / ${totalCount}`
        : `${totalCount} 个视频`;
  }

  const expandWrap = document.getElementById(spec.expandWrapId);
  const expandBtn = document.getElementById(spec.expandBtnId);
  const remaining = Math.max(0, totalCount - visible.length);
  if (expandWrap && expandBtn) {
    if (remaining > 0) {
      const nextStep = Math.min(LEADERBOARD_PAGE_SIZE, remaining);
      expandBtn.textContent = `展开更多 (+${nextStep} 条 · 剩余 ${remaining} 条)`;
      expandWrap.classList.remove("hidden");
    } else {
      expandWrap.classList.add("hidden");
    }
  }

  if (visible.length === 0) {
    state[spec.cacheKey].clear();
    grid.innerHTML = `<div class="chart-empty mono">暂无视频数据，请配置账号编号采集或开启示例数据</div>`;
    return;
  }

  const maxMetric = Math.max(1, ...visible.map((v) => spec.getPrimary(v)));
  const orderedNodes = visible.map((v, idx) => createOrUpdateRankRow(v, idx + 1, maxMetric, spec));
  reorderChildren(grid, orderedNodes);
}

function renderLeaderboards(videos) {
  for (const spec of LEADERBOARD_SPECS) {
    renderLeaderboardColumn(videos, spec);
  }
}

/* ---------- Multi-Account Horizontal Progress Comparison Board ---------- */

const COMPARE_PANE_SPECS = [
  {
    key: "followers",
    listId: "compareFollowersList",
    axisId: "compareFollowersAxis",
    peakChipId: "compareFollowersPeakChip",
    cacheKey: "compareFollowersCache",
    getVal: (acc) =>
      acc.latest_follower_count !== null && acc.latest_follower_count !== undefined
        ? Math.max(0, Number(acc.latest_follower_count))
        : null,
    getDelta: (acc) =>
      acc.follower_delta !== null && acc.follower_delta !== undefined
        ? Number(acc.follower_delta)
        : null,
    formatVal: (v) => fmtNumber(v),
    formatCompactVal: (v) => fmtCompact(v),
    unitLabel: "粉丝",
    peakPrefix: "最高",
  },
  {
    key: "online",
    listId: "compareOnlineList",
    axisId: "compareOnlineAxis",
    peakChipId: "compareOnlinePeakChip",
    cacheKey: "compareOnlineCache",
    getVal: (acc) =>
      acc.latest_online_viewers_total !== null && acc.latest_online_viewers_total !== undefined
        ? Math.max(0, Number(acc.latest_online_viewers_total))
        : null,
    getDelta: (acc) =>
      acc.online_delta !== null && acc.online_delta !== undefined
        ? Number(acc.online_delta)
        : null,
    formatVal: (v) => `${fmtNumber(v)} 人`,
    formatCompactVal: (v) => `${fmtCompact(v)} 人`,
    unitLabel: "实时在线",
    peakPrefix: "峰值",
  },
];

function computeNiceAxisMax(maxVal) {
  const num = Number(maxVal || 0);
  if (!Number.isFinite(num) || num <= 0) return 4;
  const magnitude = Math.pow(10, Math.floor(Math.log10(num)));
  const norm = num / magnitude;
  const steps = [1.2, 1.6, 2, 2.4, 2.8, 3.2, 4, 4.8, 6, 8, 10];
  const step = steps.find((s) => s >= norm - 1e-9) || 10;
  return Math.max(4, Math.round(step * magnitude));
}

function formatAxisTick(val) {
  if (!Number.isFinite(val) || val <= 0) return "0";
  return fmtCompact(val);
}

function formatCompareDelta(delta) {
  if (delta === null || delta === undefined || Number.isNaN(Number(delta))) {
    return { text: "", cls: "is-flat" };
  }
  const n = Math.round(Number(delta));
  if (n > 0) return { text: `▲ +${fmtNumber(n)}`, cls: "is-up" };
  if (n < 0) return { text: `▼ ${fmtNumber(n)}`, cls: "is-down" };
  return { text: "● 0", cls: "is-flat" };
}

function createCompareBarItem(uid) {
  const li = document.createElement("li");
  li.className = "compare-bar-item";
  li.setAttribute("data-stagger", "");
  li.dataset.uid = uid;
  li.innerHTML = `
    <button type="button" class="compare-bar-row" data-compare-uid="${escapeHtml(uid)}">
      <div class="compare-row-identity">
        <span class="compare-rank mono">01</span>
        <div class="compare-avatar">
          <img referrerpolicy="no-referrer" decoding="async" loading="lazy" alt="" />
        </div>
      </div>
      <div class="compare-row-main">
        <div class="compare-row-header">
          <div class="compare-row-name-wrap">
            <span class="signal-dot"></span>
            <span class="compare-row-name"></span>
            <span class="compare-row-tag mono hidden"></span>
          </div>
          <div class="compare-row-stats mono">
            <span class="compare-row-delta hidden"></span>
            <span class="compare-row-value"></span>
          </div>
        </div>
        <div class="compare-progress-track">
          <progress class="compare-progress" value="0" max="4"></progress>
        </div>
      </div>
    </button>
  `;
  const refs = {
    rowBtn: li.querySelector(".compare-bar-row"),
    rankEl: li.querySelector(".compare-rank"),
    imgEl: li.querySelector(".compare-avatar img"),
    nameEl: li.querySelector(".compare-row-name"),
    dotEl: li.querySelector(".signal-dot"),
    tagEl: li.querySelector(".compare-row-tag"),
    deltaEl: li.querySelector(".compare-row-delta"),
    valEl: li.querySelector(".compare-row-value"),
    progressEl: li.querySelector("progress.compare-progress"),
  };
  li._refs = refs;
  li._sig = "";
  if (refs.imgEl) {
    attachAvatarFallback(refs.imgEl);
  }
  return li;
}

function updateCompareBarItem(li, acc, { rank, axisMax, isActive, isDemo, crawlingUid, spec }) {
  const uid = String(acc.uid || "");
  const displayName = acc.account_name || `账号 ${uid}`;
  const rawAvatar = safeUrl(acc.account_face, { allowDataSvg: true });
  const avatarSrc = resolveAvatarSrc(rawAvatar);
  const dotClass = getAccountDotClass(acc, crawlingUid);
  const val = spec.getVal(acc);
  const delta = spec.getDelta(acc);
  const sig = `${uid}|${rank}|${axisMax}|${isActive ? 1 : 0}|${isDemo ? 1 : 0}|${dotClass}|${val ?? ""}|${delta ?? ""}|${displayName}|${rawAvatar}|${acc.enabled ? 1 : 0}`;
  if (li._sig === sig) {
    return;
  }
  li._sig = sig;

  const deltaInfo = formatCompareDelta(delta);
  const r = li._refs || {};

  li.dataset.uid = uid;
  const rowBtn = r.rowBtn || li.querySelector(".compare-bar-row");
  if (rowBtn) {
    rowBtn.dataset.compareUid = uid;
    rowBtn.classList.toggle("is-active", isActive);
    rowBtn.classList.toggle("rank-1", rank === 1);
    rowBtn.classList.toggle("rank-2", rank === 2);
    rowBtn.classList.toggle("rank-3", rank === 3);
    const valDesc = val !== null ? spec.formatVal(val) : "待采集";
    rowBtn.setAttribute("aria-label", `${displayName}，${spec.unitLabel} ${valDesc}，点击查看单账号详情`);
  }

  const rankEl = r.rankEl || li.querySelector(".compare-rank");
  if (rankEl) rankEl.textContent = String(rank).padStart(2, "0");

  const imgEl = r.imgEl || li.querySelector(".compare-avatar img");
  if (imgEl && imgEl.dataset.rawSrc !== avatarSrc) {
    imgEl.dataset.rawSrc = avatarSrc;
    imgEl.dataset.origSrc = rawAvatar ? upgradeBiliHttps(rawAvatar) : "";
    delete imgEl.dataset.retriedOrig;
    imgEl.src = avatarSrc;
  }

  const nameEl = r.nameEl || li.querySelector(".compare-row-name");
  if (nameEl && nameEl.textContent !== displayName) {
    nameEl.textContent = displayName;
    nameEl.title = displayName;
  }

  const dotEl = r.dotEl || li.querySelector(".signal-dot");
  if (dotEl) {
    dotEl.className = `signal-dot ${dotClass}`;
    dotEl.title = acc.enabled ? "监控中" : "已暂停";
  }

  const tagEl = r.tagEl || li.querySelector(".compare-row-tag");
  if (tagEl) {
    if (isDemo) {
      tagEl.textContent = "示例";
      tagEl.className = "compare-row-tag mono is-demo";
    } else if (!acc.enabled) {
      tagEl.textContent = "已暂停";
      tagEl.className = "compare-row-tag mono";
    } else {
      tagEl.textContent = "";
      tagEl.className = "compare-row-tag mono hidden";
    }
  }

  const deltaEl = r.deltaEl || li.querySelector(".compare-row-delta");
  if (deltaEl) {
    if (deltaInfo.text) {
      deltaEl.textContent = deltaInfo.text;
      deltaEl.className = `compare-row-delta ${deltaInfo.cls}`;
    } else {
      deltaEl.textContent = "";
      deltaEl.className = "compare-row-delta hidden";
    }
  }

  const valEl = r.valEl || li.querySelector(".compare-row-value");
  if (valEl) {
    if (val !== null) {
      valEl.textContent = spec.formatVal(val);
      valEl.classList.remove("is-pending");
    } else {
      valEl.textContent = "待采集";
      valEl.classList.add("is-pending");
    }
  }

  const progressEl = r.progressEl || li.querySelector("progress.compare-progress");
  if (progressEl) {
    progressEl.max = axisMax;
    progressEl.value = val !== null ? Math.min(axisMax, val) : 0;
    progressEl.setAttribute(
      "aria-label",
      `${displayName} ${spec.unitLabel} ${val !== null ? spec.formatVal(val) : "待采集"}`
    );
  }
}

function renderComparePane(accounts, { activeUid, isDemo, crawlingUid }, spec) {
  const listEl = document.getElementById(spec.listId);
  const axisEl = document.getElementById(spec.axisId);
  const peakChip = document.getElementById(spec.peakChipId);
  if (!listEl) return;

  const sorted =
    state.compareSortMode === "order"
      ? [...accounts]
      : [...accounts].sort((a, b) => {
          const av = spec.getVal(a);
          const bv = spec.getVal(b);
          if (av === null && bv === null) return 0;
          if (av === null) return 1;
          if (bv === null) return -1;
          return bv - av;
        });

  const numericVals = sorted.map((a) => spec.getVal(a)).filter((v) => v !== null);
  const highestVal = numericVals.length > 0 ? Math.max(...numericVals) : null;
  const axisMax = computeNiceAxisMax(highestVal ?? 0);

  if (peakChip) {
    peakChip.textContent =
      highestVal !== null
        ? `${spec.peakPrefix} ${spec.formatCompactVal(highestVal)}`
        : `${spec.peakPrefix} --`;
  }

  if (axisEl) {
    const tickSpans = axisEl.querySelectorAll(".compare-axis-ticks > span");
    const ratios = [0, 0.25, 0.5, 0.75, 1];
    tickSpans.forEach((span, idx) => {
      const r = ratios[idx] ?? 1;
      span.textContent = formatAxisTick(axisMax * r);
    });
  }

  const cache = state[spec.cacheKey];
  if (sorted.length === 0) {
    cache.clear();
    listEl.innerHTML = `<li class="chart-empty mono">暂无监控账号数据，请点击左侧「添加监控账号」或加载示例数据</li>`;
    return;
  }

  const orderedNodes = [];
  for (let i = 0; i < sorted.length; i += 1) {
    const acc = sorted[i];
    const uid = String(acc.uid || "");
    if (!uid) continue;
    let item = cache.get(uid);
    if (!item) {
      item = createCompareBarItem(uid);
      cache.set(uid, item);
    }
    updateCompareBarItem(item, acc, {
      rank: i + 1,
      axisMax,
      isActive: uid === activeUid,
      isDemo,
      crawlingUid,
      spec,
    });
    orderedNodes.push(item);
  }

  reorderChildren(listEl, orderedNodes);
}

function renderCompareBoard({ stagger = false, force = false } = {}) {
  const isDemo = state.demoMode;
  const accounts = isDemo ? (demoMod ? demoMod.getDemoAccounts(state) : []) : state.accounts || [];
  const activeUid = isDemo
    ? state.demoDataset?.activeUid || accounts[0]?.uid || ""
    : state.activeUid || state.backendUid || "";
  const crawlingUid = state.dashboard?.scheduler?.crawling_uid || null;

  const tabCountEl = document.getElementById("compareTabCount");
  if (tabCountEl) {
    tabCountEl.textContent = String(accounts.length);
  }

  // Defer DOM work for hidden compare tab until user actually switches to it
  if (!force && state.activeTab !== "tab-compare") {
    state.compareBoardDirty = true;
    return;
  }
  state.compareBoardDirty = false;

  const totalAccEl = document.getElementById("compareTotalAccounts");
  if (totalAccEl) {
    totalAccEl.textContent = `${accounts.length} 个`;
  }

  const followerVals = accounts
    .map((a) => a.latest_follower_count)
    .filter((v) => v !== null && v !== undefined && Number.isFinite(Number(v)));
  const onlineVals = accounts
    .map((a) => a.latest_online_viewers_total)
    .filter((v) => v !== null && v !== undefined && Number.isFinite(Number(v)));

  const totalFollowersEl = document.getElementById("compareTotalFollowers");
  if (totalFollowersEl) {
    totalFollowersEl.textContent =
      followerVals.length > 0
        ? fmtNumber(followerVals.reduce((sum, v) => sum + Number(v), 0))
        : "--";
  }

  const totalOnlineEl = document.getElementById("compareTotalOnline");
  if (totalOnlineEl) {
    totalOnlineEl.textContent =
      onlineVals.length > 0
        ? `${fmtNumber(onlineVals.reduce((sum, v) => sum + Number(v), 0))} 人`
        : "--";
  }

  for (const spec of COMPARE_PANE_SPECS) {
    renderComparePane(accounts, { activeUid, isDemo, crawlingUid }, spec);
  }

  if (stagger) {
    const compareLists = COMPARE_PANE_SPECS.map((spec) =>
      document.getElementById(spec.listId)
    ).filter(Boolean);
    if (compareLists.length > 0) {
      staggerEnter(compareLists, ":scope > .compare-bar-item", {
        useSiblingIndex: true,
      });
    }
  }
}

let mainTabSwitchToken = 0;

function switchMainTab(targetId, { animate = true, focusTab = false } = {}) {
  const nextId = targetId === "tab-compare" ? "tab-compare" : "tab-overview";
  const tabList = document.getElementById("viewTabList");
  const tabs = tabList ? Array.from(tabList.querySelectorAll('[role="tab"]')) : [];
  const overviewPanel = document.getElementById("tab-overview");
  const comparePanel = document.getElementById("tab-compare");
  const targetTab = tabs.find((t) => t.dataset.tabTarget === nextId) || null;
  const switchToken = ++mainTabSwitchToken;
  const willStageCompareStagger =
    animate &&
    nextId === "tab-compare" &&
    typeof document.startViewTransition === "function" &&
    !prefersReducedMotion();

  if (state.isSidebarMobile && state.isSidebarOpen && !focusTab) {
    sidebarDrawerCtrl?.closeDrawer({ restoreFocus: false });
  }

  const applyTabState = () => {
    state.activeTab = nextId;
    for (const tab of tabs) {
      const selected = tab.dataset.tabTarget === nextId;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }

    if (overviewPanel) {
      const showOverview = nextId === "tab-overview";
      overviewPanel.classList.toggle("active", showOverview);
      if (showOverview) {
        overviewPanel.removeAttribute("hidden");
      } else {
        overviewPanel.setAttribute("hidden", "until-found");
      }
    }

    if (comparePanel) {
      const showCompare = nextId === "tab-compare";
      comparePanel.classList.toggle("active", showCompare);
      if (showCompare) {
        comparePanel.removeAttribute("hidden");
        // Keep compare rows hidden during the tab View Transition so they do not
        // flash at opacity: 1 right before staggerEnter resets them to opacity: 0.
        comparePanel.classList.toggle("is-stagger-pending", willStageCompareStagger);
        renderCompareBoard({ stagger: false });
      } else {
        comparePanel.classList.remove("is-stagger-pending");
        comparePanel.setAttribute("hidden", "until-found");
      }
    }
  };

  if (animate) {
    runViewTransition(applyTabState, { originEl: targetTab, type: "tab" }).then(() => {
      if (switchToken !== mainTabSwitchToken) return;
      if (nextId === "tab-compare") {
        renderCompareBoard({ stagger: true });
        comparePanel?.classList.remove("is-stagger-pending");
      } else if (state.dashboard) {
        requestAnimationFrame(() => {
          if (
            switchToken === mainTabSwitchToken &&
            state.activeTab === "tab-overview" &&
            state.dashboard
          ) {
            renderOverviewCharts(state.dashboard, false);
          }
        });
      }
    });
  } else {
    applyTabState();
    comparePanel?.classList.remove("is-stagger-pending");
    if (nextId === "tab-compare") {
      renderCompareBoard({ stagger: false });
    } else if (state.dashboard) {
      requestAnimationFrame(() => {
        if (
          switchToken === mainTabSwitchToken &&
          state.activeTab === "tab-overview" &&
          state.dashboard
        ) {
          renderOverviewCharts(state.dashboard, false);
        }
      });
    }
  }

  if (focusTab && targetTab) {
    targetTab.focus();
  }
}

/* ---------- Main Dashboard Renderer ---------- */

function syncAccountsFromDashboard(data, { confirmed = true } = {}) {
  if (!data || state.demoMode) return;
  if (Array.isArray(data.accounts) && data.accounts.length > 0) {
    state.accounts = data.accounts;
  } else if (data.settings?.uid) {
    state.accounts = [
      {
        uid: String(data.settings.uid),
        account_name: data.settings.account_name || "",
        account_face: data.settings.account_face || "",
        has_cookie: Boolean(data.settings.has_cookie),
        enabled: data.settings.enabled !== false,
        is_crawling: Boolean(data.scheduler?.is_crawling),
      },
    ];
  } else if (Array.isArray(data.accounts)) {
    state.accounts = data.accounts;
  }
  if (confirmed) {
    state.lastConfirmedAccounts = [...(state.accounts || [])];
  }
}

function applyFollowerDailyCell(valueEl, dateEl, delta, dateStr, emptyHint) {
  if (dateEl) {
    const shortDate =
      typeof dateStr === "string" && dateStr.length >= 10 ? dateStr.slice(5) : dateStr || "--";
    dateEl.textContent = shortDate;
    dateEl.title = dateStr ? `北京时间 ${dateStr}` : "";
  }
  if (!valueEl) return;

  valueEl.classList.remove("is-up", "is-down", "is-flat", "is-empty");
  if (delta === null || delta === undefined || Number.isNaN(Number(delta))) {
    valueEl.textContent = "--";
    valueEl.classList.add("is-empty");
    valueEl.title = emptyHint;
    return;
  }

  const num = Math.round(Number(delta));
  if (num > 0) {
    valueEl.textContent = `▲ +${fmtNumber(num)}`;
    valueEl.classList.add("is-up");
  } else if (num < 0) {
    valueEl.textContent = `▼ ${fmtNumber(num)}`;
    valueEl.classList.add("is-down");
  } else {
    valueEl.textContent = "0";
    valueEl.classList.add("is-flat");
  }
  valueEl.title = dateStr
    ? `北京时间 ${dateStr} 粉丝变化: ${valueEl.textContent}`
    : `粉丝变化: ${valueEl.textContent}`;
}

function renderFollowerDailyStats(daily) {
  const yValEl = document.getElementById("kpiFollowersYesterday");
  const yDateEl = document.getElementById("kpiFollowersYesterdayDate");
  const tValEl = document.getElementById("kpiFollowersToday");
  const tDateEl = document.getElementById("kpiFollowersTodayDate");
  const ySameRowEl = document.getElementById("kpiFollowersYesterdaySameTime");
  const ySameValEl = document.getElementById("kpiFollowersYesterdaySameTimeValue");

  applyFollowerDailyCell(
    yValEl,
    yDateEl,
    daily?.yesterday,
    daily?.yesterday_date,
    "昨日暂无足够采样数据"
  );
  applyFollowerDailyCell(
    tValEl,
    tDateEl,
    daily?.today,
    daily?.today_date,
    "今日暂无足够采样数据"
  );

  if (ySameRowEl && ySameValEl) {
    const rawSameTime = daily?.yesterday_same_time;
    if (
      rawSameTime === null ||
      rawSameTime === undefined ||
      Number.isNaN(Number(rawSameTime))
    ) {
      ySameRowEl.classList.add("hidden");
      ySameRowEl.removeAttribute("title");
      ySameValEl.textContent = "--";
    } else {
      const num = Math.round(Number(rawSameTime));
      const formatted = num > 0 ? `+${fmtNumber(num)}` : num < 0 ? fmtNumber(num) : "0";
      ySameValEl.textContent = formatted;
      ySameRowEl.classList.remove("hidden");

      const datePrefix = daily?.yesterday_date ? `北京时间 ${daily.yesterday_date}` : "昨日";
      const timeSuffix = daily?.yesterday_same_time_at
        ? ` 截至 ${daily.yesterday_same_time_at}`
        : " 同时刻";
      let tooltip = `${datePrefix}${timeSuffix} 累计变化: ${formatted}`;
      if (
        daily?.today !== null &&
        daily?.today !== undefined &&
        !Number.isNaN(Number(daily.today))
      ) {
        const diff = Math.round(Number(daily.today)) - num;
        const diffText = diff > 0 ? `+${fmtNumber(diff)}` : diff < 0 ? fmtNumber(diff) : "0";
        tooltip += `（今日较昨日同时刻 ${diffText}）`;
      }
      ySameRowEl.title = tooltip;
    }
  }
}

function patchSingleAccountSummary(data) {
  if (!data || state.demoMode || !Array.isArray(state.accounts) || state.accounts.length === 0) {
    return;
  }
  const targetUid = String(data.settings?.uid || "").trim();
  if (!targetUid) return;
  const idx = state.accounts.findIndex((a) => String(a.uid) === targetUid);
  if (idx === -1) return;

  const prev = state.accounts[idx];
  const latest = data.latest;
  const next = {
    ...prev,
    account_name: data.settings?.account_name || prev.account_name || "",
    account_face: data.settings?.account_face || prev.account_face || "",
    enabled: data.settings?.enabled !== undefined ? Boolean(data.settings.enabled) : prev.enabled,
    video_count:
      data.total_videos !== undefined && data.total_videos !== null
        ? Number(data.total_videos)
        : prev.video_count,
    is_crawling:
      data.scheduler?.crawling_uid !== undefined
        ? String(data.scheduler.crawling_uid || "") === targetUid
        : prev.is_crawling,
  };
  if (latest) {
    next.latest_follower_count = latest.follower_count;
    next.latest_online_viewers_total = latest.online_viewers_total;
    next.follower_delta = data.follower_delta ?? prev.follower_delta;
    next.online_delta = data.online_delta ?? prev.online_delta;
    next.last_crawl_at = latest.collected_at || prev.last_crawl_at;
    next.last_crawl_status = latest.status || prev.last_crawl_status;
  }
  state.accounts[idx] = next;
}

function renderDashboard(
  data,
  {
    animateCharts = true,
    animateDuration = 240,
    isLiveTick = false,
    syncAccounts = true,
    instant = false,
    fromCache = false,
  } = {}
) {
  if (!data) return;
  if (data.admin_auth && !fromCache && !instant) {
    syncAdminAuthState(data.admin_auth);
  }
  state.dashboard = data;
  state.videos = data.top_videos || [];
  state.totalVideos = state.demoMode
    ? state.videos.length
    : Math.max(Number(data.total_videos || 0), state.videos.length);
  state.allVideosLoaded = state.demoMode || state.videos.length >= state.totalVideos;

  if (syncAccounts) {
    syncAccountsFromDashboard(data, { confirmed: !fromCache && !instant });
  } else {
    patchSingleAccountSummary(data);
  }

  syncBannersAndDemoControls();
  renderAccountSidebar();

  renderAccountPill(data.settings || {});

  // Unified Card KPIs
  const latest = data.latest;
  const kpiDur = instant ? 0 : isLiveTick ? 220 : 260;
  const kpiFollowers = document.getElementById("kpiFollowers");
  if (kpiFollowers) {
    if (latest && latest.follower_count !== null && latest.follower_count !== undefined) {
      animateNumber(kpiFollowers, Number(latest.follower_count), {
        duration: kpiDur,
        flash: !instant,
      });
    } else {
      resetNumericReadout(kpiFollowers, "--");
    }
  }

  renderFollowerDailyStats(data.follower_daily);

  const kpiOnline = document.getElementById("kpiOnline");
  if (kpiOnline) {
    if (latest && latest.online_viewers_total !== null && latest.online_viewers_total !== undefined) {
      animateNumber(kpiOnline, Number(latest.online_viewers_total), {
        duration: kpiDur,
        flash: !instant,
      });
    } else {
      resetNumericReadout(kpiOnline, "--");
    }
  }

  renderOverviewCharts(data, instant ? false : animateCharts, { animateDuration });
  renderLeaderboards(state.videos);
  renderCompareBoard();

  if (!state.demoMode && !instant && data.settings?.uid) {
    writeBootSnapshot(data.settings.uid, data, state.hours, state.accounts);
  }
}

/* ---------- Native <dialog id="videoModal"> Centered Multi-Channel Modal ---------- */

const MODAL_DELTA_BUCKET_SEC = 3600;
const MODAL_DELTA_BUCKET_MS = MODAL_DELTA_BUCKET_SEC * 1000;
const MODAL_DELTA_JITTER_MS = 5 * 60 * 1000;

function getModalMaxPoints(hours) {
  const h = Math.max(0, Math.round(Number(hours) || 0));
  if (h > 0 && h <= 24) return 720;
  if (h > 24 && h <= 168) return 840;
  return 1200;
}

function getVideoHistoryCacheUid(bvid, explicitUid = "") {
  const cleanExplicit = String(explicitUid || "").trim();
  if (cleanExplicit) return cleanExplicit;
  const video = (state.videos || []).find((v) => v.bvid === bvid);
  return String(video?.uid || state.activeUid || state.backendUid || "").trim();
}

function cacheVideoHistory(bvid, hours, history, { downsampled = false, uid = "" } = {}) {
  const cleanBvid = String(bvid || "").trim();
  if (!cleanBvid || !Array.isArray(history)) return null;
  const normHours = Math.max(0, Math.round(Number(hours) || 0));
  const cleanUid = getVideoHistoryCacheUid(cleanBvid, uid);
  const stamp = getUidCacheStamp(cleanUid);
  const series = buildModalSeriesFromHistory(history);

  for (const [key, entry] of state.videoHistoryCache.entries()) {
    if (entry.bvid === cleanBvid && entry.stamp !== stamp) {
      state.videoHistoryCache.delete(key);
    }
  }

  const cacheKey = `${cleanBvid}:${normHours}`;
  const entry = {
    bvid: cleanBvid,
    uid: cleanUid,
    hours: normHours,
    stamp,
    downsampled: Boolean(downsampled),
    history,
    series,
    fetchedAtMs: Date.now(),
  };
  state.videoHistoryCache.delete(cacheKey);
  state.videoHistoryCache.set(cacheKey, entry);

  while (state.videoHistoryCache.size > VIDEO_HISTORY_CACHE_MAX_ENTRIES) {
    const oldestKey = state.videoHistoryCache.keys().next().value;
    if (oldestKey === undefined) break;
    state.videoHistoryCache.delete(oldestKey);
  }
  return entry;
}

function getCachedVideoHistory(bvid, hours, { allowStale = false, uid = "" } = {}) {
  const cleanBvid = String(bvid || "").trim();
  if (!cleanBvid) return null;
  const targetHours = Math.max(0, Math.round(Number(hours) || 0));
  const cleanUid = getVideoHistoryCacheUid(cleanBvid, uid);
  const currentStamp = getUidCacheStamp(cleanUid);
  const nowMs = Date.now();

  const isFreshEntry = (entry) =>
    Boolean(entry) &&
    entry.bvid === cleanBvid &&
    entry.stamp === currentStamp &&
    nowMs - entry.fetchedAtMs < CACHE_SOFT_TTL_MS;

  const exactKey = `${cleanBvid}:${targetHours}`;
  const exact = state.videoHistoryCache.get(exactKey);
  if (exact) {
    const fresh = isFreshEntry(exact);
    if (fresh || allowStale) {
      state.videoHistoryCache.delete(exactKey);
      state.videoHistoryCache.set(exactKey, exact);
      return {
        history: exact.history,
        series: exact.series,
        downsampled: exact.downsampled,
        isFresh: fresh,
      };
    }
  }

  // Lossless slice from a fresh wider non-downsampled window for the same video
  if (targetHours > 0) {
    let bestSuperset = null;
    let bestSupersetKey = null;
    for (const [key, entry] of state.videoHistoryCache.entries()) {
      if (entry.bvid !== cleanBvid || entry.downsampled || !isFreshEntry(entry)) continue;
      const coversTarget = entry.hours === 0 || entry.hours > targetHours;
      if (!coversTarget) continue;
      if (
        !bestSuperset ||
        (bestSuperset.hours === 0 && entry.hours > 0) ||
        (entry.hours > 0 && bestSuperset.hours > 0 && entry.hours < bestSuperset.hours)
      ) {
        bestSuperset = entry;
        bestSupersetKey = key;
      }
    }
    if (bestSuperset) {
      if (bestSupersetKey !== null) {
        state.videoHistoryCache.delete(bestSupersetKey);
        state.videoHistoryCache.set(bestSupersetKey, bestSuperset);
      }
      const cutoffSec = Math.floor(nowMs / 1000) - targetHours * 3600;
      const sliced = bestSuperset.history.filter((item) => {
        const tsSec = getSnapshotEpochSec(item);
        return Number.isFinite(tsSec) && tsSec >= cutoffSec;
      });
      return {
        history: sliced,
        series: buildModalSeriesFromHistory(sliced),
        downsampled: false,
        isFresh: true,
      };
    }
  }

  return null;
}

function clearModalLoadingTimer() {
  if (state.modalLoadingTimer) {
    clearTimeout(state.modalLoadingTimer);
    state.modalLoadingTimer = null;
  }
}

async function fetchVideoHistoryPayload(bvid, hours, { signal, priority } = {}) {
  const cleanBvid = String(bvid || "").trim();
  const targetHours = Math.max(0, Math.round(Number(hours) || 0));
  const maxPoints = getModalMaxPoints(targetHours);
  const uid = getVideoHistoryCacheUid(cleanBvid);
  const reqStamp = getUidCacheStamp(uid);
  const params = new URLSearchParams({
    hours: String(targetHours),
    max_points: String(maxPoints),
  });
  const fetchOptions = { timeoutMs: 15000 };
  if (signal) fetchOptions.signal = signal;
  if (priority) fetchOptions.priority = priority;
  const res = await apiFetch(
    `/api/videos/${encodeURIComponent(cleanBvid)}/history?${params.toString()}`,
    fetchOptions
  );
  const history = Array.isArray(res?.history) ? res.history : [];
  const downsampled = Boolean(res?.downsampled);
  if (getUidCacheStamp(uid) === reqStamp) {
    return cacheVideoHistory(cleanBvid, targetHours, history, { downsampled, uid });
  }
  return {
    bvid: cleanBvid,
    uid,
    hours: targetHours,
    stamp: reqStamp,
    downsampled,
    history,
    series: buildModalSeriesFromHistory(history),
    fetchedAtMs: Date.now(),
  };
}

function scheduleVideoHistoryPrefetch(bvid, row) {
  const cleanBvid = String(bvid || "").trim();
  if (!cleanBvid || state.demoMode) return;
  if (state.modalBvid === cleanBvid) return;

  const targetHours = Math.max(0, Math.round(Number(state.hours ?? 24)));
  const cached = getCachedVideoHistory(cleanBvid, targetHours);
  if (cached?.isFresh) return;

  if (
    state.videoHistoryPrefetch &&
    state.videoHistoryPrefetch.bvid === cleanBvid &&
    state.videoHistoryPrefetch.hours === targetHours
  ) {
    return;
  }

  if (state.videoHistoryPrefetchTimer) {
    clearTimeout(state.videoHistoryPrefetchTimer);
    state.videoHistoryPrefetchTimer = null;
  }

  state.videoHistoryPrefetchTimer = setTimeout(() => {
    state.videoHistoryPrefetchTimer = null;
    // A quick pass over a row or a pointerdown that already requested /detail
    // should not start a second history request.
    if (
      state.demoMode || document.hidden || state.modalBvid === cleanBvid ||
      state.videoDetailPrefetch?.bvid === cleanBvid || !row.matches(":hover, :focus-within")
    ) return;

    const latestHours = Math.max(0, Math.round(Number(state.hours ?? 24)));
    const fresh = getCachedVideoHistory(cleanBvid, latestHours);
    if (fresh?.isFresh) return;

    if (state.videoHistoryPrefetch?.controller) {
      state.videoHistoryPrefetch.controller.abort();
    }
    const controller = new AbortController();
    const promise = fetchVideoHistoryPayload(cleanBvid, latestHours, {
      priority: "low",
      signal: controller.signal,
    })
      .catch(() => null)
      .finally(() => {
        if (state.videoHistoryPrefetch?.controller === controller) {
          state.videoHistoryPrefetch = null;
        }
      });

    state.videoHistoryPrefetch = {
      bvid: cleanBvid,
      hours: latestHours,
      controller,
      promise,
    };
  }, VIDEO_PREFETCH_DELAY_MS);
}

function parseModalPointMs(rawTs, rawEpochSec) {
  if (rawEpochSec !== null && rawEpochSec !== undefined && Number.isFinite(Number(rawEpochSec))) {
    const sec = Number(rawEpochSec);
    if (sec > 0) return sec * 1000;
  }
  if (!rawTs) return Number.NaN;
  const str = String(rawTs).trim();
  if (!str) return Number.NaN;
  let ms = Date.parse(str);
  if (Number.isNaN(ms) && str.includes(" ")) {
    ms = Date.parse(str.replace(" ", "T"));
  }
  return ms;
}

function fmtSignedDelta(val) {
  if (val === null || val === undefined || val === "" || Number.isNaN(Number(val))) {
    return "--";
  }
  const num = Math.round(Number(val));
  if (num > 0) return `+${fmtNumber(num)}`;
  return fmtNumber(num);
}

const WEEKDAY_LABELS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function formatBucketRangeHud(startMs, endMs, bucketLabel) {
  const d0 = new Date(startMs);
  const d1 = new Date(endMs);
  if (Number.isNaN(d0.getTime()) || Number.isNaN(d1.getTime())) {
    return bucketLabel ? `区间 (${bucketLabel})` : "--:--";
  }
  const pad2 = (n) => String(n).padStart(2, "0");
  const wd0 = WEEKDAY_LABELS[d0.getDay()];
  const wd1 = WEEKDAY_LABELS[d1.getDay()];
  const md0 = `${pad2(d0.getMonth() + 1)}-${pad2(d0.getDate())}`;
  const md1 = `${pad2(d1.getMonth() + 1)}-${pad2(d1.getDate())}`;
  const hm0 = `${pad2(d0.getHours())}:${pad2(d0.getMinutes())}`;
  const hm1 = `${pad2(d1.getHours())}:${pad2(d1.getMinutes())}`;
  const rangeStr =
    md0 === md1
      ? `${wd0} ${md0} ${hm0} → ${hm1}`
      : `${wd0} ${md0} ${hm0} → ${wd1} ${md1} ${hm1}`;
  return bucketLabel ? `${rangeStr} · ${bucketLabel}` : rangeStr;
}

function interpolateCumulativeAt(pts, targetTsMs) {
  const n = pts.length;
  if (n === 0) return 0;
  if (n === 1 || targetTsMs <= pts[0].tsMs) return pts[0].value;
  if (targetTsMs >= pts[n - 1].tsMs) return pts[n - 1].value;

  let lo = 0;
  let hi = n - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (pts[mid].tsMs <= targetTsMs) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  const t0 = pts[lo].tsMs;
  const t1 = pts[hi].tsMs;
  if (t1 <= t0 || targetTsMs === t0) return pts[lo].value;
  if (targetTsMs === t1) return pts[hi].value;
  const ratio = (targetTsMs - t0) / (t1 - t0);
  return pts[lo].value + (pts[hi].value - pts[lo].value) * ratio;
}

function buildHourlyDeltaSeries(rawCumPoints) {
  if (!Array.isArray(rawCumPoints) || rawCumPoints.length < 2) {
    return {
      points: [],
      bucketSec: MODAL_DELTA_BUCKET_SEC,
      bucketLabel: "小时",
      isPartialHour: false,
      partialMinutes: 0,
      totalDelta: null,
    };
  }

  const sorted = [];
  for (const p of rawCumPoints) {
    const tsMs = Number(p.tsMs);
    const val = Number(p.value);
    if (!Number.isFinite(tsMs) || !Number.isFinite(val)) continue;
    sorted.push({ tsMs, value: val });
  }
  if (sorted.length < 2) {
    return {
      points: [],
      bucketSec: MODAL_DELTA_BUCKET_SEC,
      bucketLabel: "小时",
      isPartialHour: false,
      partialMinutes: 0,
      totalDelta: null,
    };
  }
  sorted.sort((a, b) => a.tsMs - b.tsMs);

  // Deduplicate identical timestamps, keeping latest reading
  const pts = [];
  for (const item of sorted) {
    if (pts.length > 0 && pts[pts.length - 1].tsMs === item.tsMs) {
      pts[pts.length - 1] = item;
    } else {
      pts.push(item);
    }
  }
  if (pts.length < 2) {
    return {
      points: [],
      bucketSec: MODAL_DELTA_BUCKET_SEC,
      bucketLabel: "小时",
      isPartialHour: false,
      partialMinutes: 0,
      totalDelta: null,
    };
  }

  const tStart = pts[0].tsMs;
  const tEnd = pts[pts.length - 1].tsMs;
  const spanMs = tEnd - tStart;
  const totalDelta = Math.round(pts[pts.length - 1].value - pts[0].value);
  if (spanMs <= 0) {
    return {
      points: [],
      bucketSec: MODAL_DELTA_BUCKET_SEC,
      bucketLabel: "小时",
      isPartialHour: false,
      partialMinutes: 0,
      totalDelta,
    };
  }

  // When total collected span is shorter than 1 hour (~55m), emit the single accumulated point
  if (spanMs + MODAL_DELTA_JITTER_MS < MODAL_DELTA_BUCKET_MS) {
    const partialMinutes = Math.max(1, Math.round(spanMs / 60000));
    return {
      points: [
        {
          ts: new Date(tEnd).toISOString(),
          tsMs: tEnd,
          value: totalDelta,
          hudTime: formatBucketRangeHud(tStart, tEnd, `近${partialMinutes}分钟（不足1小时）`),
        },
      ],
      bucketSec: MODAL_DELTA_BUCKET_SEC,
      bucketLabel: "小时",
      isPartialHour: true,
      partialMinutes,
      totalDelta,
    };
  }

  const MAX_DELTA_BUCKETS = 600;
  const rawHours = Math.max(
    1,
    Math.floor((spanMs + MODAL_DELTA_JITTER_MS) / MODAL_DELTA_BUCKET_MS)
  );
  const bucketHours = rawHours > MAX_DELTA_BUCKETS ? Math.ceil(rawHours / MAX_DELTA_BUCKETS) : 1;
  const bucketMs = bucketHours * MODAL_DELTA_BUCKET_MS;
  const bucketSec = bucketHours * MODAL_DELTA_BUCKET_SEC;
  const bucketCount = Math.max(
    1,
    Math.min(MAX_DELTA_BUCKETS, Math.floor((spanMs + MODAL_DELTA_JITTER_MS) / bucketMs))
  );
  const bucketLabel = bucketHours === 1 ? "小时" : `${bucketHours}小时`;
  const hudBucketLabel = `${bucketHours}小时`;
  const points = [];
  for (let k = bucketCount; k >= 1; k -= 1) {
    const b0 = Math.max(tStart, tEnd - k * bucketMs);
    const b1 = tEnd - (k - 1) * bucketMs;
    const v0 = Math.round(interpolateCumulativeAt(pts, b0));
    const v1 = Math.round(interpolateCumulativeAt(pts, b1));
    const delta = v1 - v0;
    points.push({
      ts: new Date(b1).toISOString(),
      tsMs: b1,
      value: delta,
      hudTime: formatBucketRangeHud(b0, b1, hudBucketLabel),
    });
  }

  return {
    points,
    bucketSec,
    bucketHours,
    bucketLabel,
    isPartialHour: false,
    partialMinutes: 0,
    totalDelta,
  };
}

function buildModalSeriesFromHistory(history) {
  const onlinePoints = [];
  const playPoints = [];
  const likePoints = [];
  for (const h of history || []) {
    const tsMs = parseModalPointMs(h.collected_at, h.collected_at_ts);
    onlinePoints.push({
      ts: h.collected_at,
      tsMs,
      time: h.collected_at,
      value: Number(h.online_count || 0),
      raw: h.online_raw,
    });
    if (h.play_count !== null && h.play_count !== undefined && Number.isFinite(Number(h.play_count))) {
      playPoints.push({
        ts: h.collected_at,
        tsMs,
        time: h.collected_at,
        value: Number(h.play_count),
      });
    }
    if (h.like_count !== null && h.like_count !== undefined && Number.isFinite(Number(h.like_count))) {
      likePoints.push({
        ts: h.collected_at,
        tsMs,
        time: h.collected_at,
        value: Number(h.like_count),
      });
    }
  }

  const playDeltaSeries = buildHourlyDeltaSeries(playPoints);
  const likeDeltaSeries = buildHourlyDeltaSeries(likePoints);

  return {
    onlinePoints,
    playPoints,
    likePoints,
    playDeltaPoints: playDeltaSeries.points,
    playDeltaBucketHours: playDeltaSeries.bucketHours || 1,
    playDeltaBucketLabel: playDeltaSeries.bucketLabel || "小时",
    playDeltaIsPartial: playDeltaSeries.isPartialHour,
    playDeltaPartialMinutes: playDeltaSeries.partialMinutes,
    likeDeltaPoints: likeDeltaSeries.points,
    likeDeltaBucketHours: likeDeltaSeries.bucketHours || 1,
    likeDeltaBucketLabel: likeDeltaSeries.bucketLabel || "小时",
    likeDeltaIsPartial: likeDeltaSeries.isPartialHour,
    likeDeltaPartialMinutes: likeDeltaSeries.partialMinutes,
  };
}

function renderModalCharts(series, animate = true) {
  const onlineEl = document.getElementById("modalVideoChart");
  const playEl = document.getElementById("modalVideoPlayChart");
  const playDeltaEl = document.getElementById("modalVideoPlayDeltaChart");
  const likeDeltaEl = document.getElementById("modalVideoLikeDeltaChart");
  const onlinePoints = series?.onlinePoints || [];
  const playPoints = series?.playPoints || [];
  const likePoints = series?.likePoints || [];
  const playDeltaPoints = series?.playDeltaPoints || [];
  const likeDeltaPoints = series?.likeDeltaPoints || [];

  if (onlineEl) {
    renderTelemetryChart(onlineEl, onlinePoints, {
      channelColor: "var(--sig-cyan)",
      fillId: "modal-video-online",
      label: "实时在线",
      formatValue: (v, pt) => `${fmtVideoOnlineCount(v, pt?.raw)} 人`,
      animate,
      syncGroup: "video-modal",
      emptyText: "该时间窗口暂无在线人数采样点",
    });
  }

  if (playEl) {
    renderTelemetryChart(playEl, playPoints, {
      channelColor: "var(--sig-pink)",
      fillId: "modal-video-plays",
      label: "累计播放",
      formatValue: (v) => fmtNumber(v),
      animate,
      syncGroup: "video-modal",
      emptyText: "该时间窗口暂无播放量采样点",
    });
  }

  if (playDeltaEl) {
    const playBucketLbl = series?.playDeltaBucketLabel || "小时";
    renderTelemetryChart(playDeltaEl, playDeltaPoints, {
      channelColor: "var(--sig-emerald)",
      fillId: "modal-video-play-delta",
      label: series?.playDeltaIsPartial
        ? `播放增量 (近${series.playDeltaPartialMinutes}分钟)`
        : `每${playBucketLbl}播放增量`,
      formatValue: (v) => fmtSignedDelta(v),
      animate,
      syncGroup: "video-modal",
      emptyText:
        playPoints.length === 1
          ? "需至少 2 个采样点以计算每小时播放增量"
          : "该时间窗口暂无播放增量数据",
    });
  }

  if (likeDeltaEl) {
    const likeBucketLbl = series?.likeDeltaBucketLabel || "小时";
    renderTelemetryChart(likeDeltaEl, likeDeltaPoints, {
      channelColor: "var(--sig-violet)",
      fillId: "modal-video-like-delta",
      label: series?.likeDeltaIsPartial
        ? `点赞增量 (近${series.likeDeltaPartialMinutes}分钟)`
        : `每${likeBucketLbl}点赞增量`,
      formatValue: (v) => fmtSignedDelta(v),
      animate,
      syncGroup: "video-modal",
      emptyText:
        likePoints.length === 1
          ? "已记录首笔基准，下次采样后生成点赞增量曲线"
          : "等待至少 2 次点赞采样后生成每小时增量曲线",
    });
  }
}

function applySignedModalDeltaReadout(el, deltaVal) {
  if (!el) return;
  if (Number.isFinite(deltaVal)) {
    const rounded = Math.round(deltaVal);
    el.textContent = fmtSignedDelta(rounded);
    el.classList.toggle("is-up", rounded > 0);
    el.classList.toggle("is-down", rounded < 0);
  } else {
    el.textContent = "--";
    el.classList.remove("is-up", "is-down");
  }
}

function updateModalStatsFromVideoAndPoints(bvid, series) {
  const video = (state.videos || []).find((v) => v.bvid === bvid);
  const currentEl = document.getElementById("modalCurrentOnline");
  const peakEl = document.getElementById("modalPeakOnline");
  const playEl = document.getElementById("modalPlayCount");
  const playDeltaEl = document.getElementById("modalPlayDelta");
  const likeEl = document.getElementById("modalLikeCount");
  const likeDeltaEl = document.getElementById("modalLikeDelta");
  const onlineChipEl = document.getElementById("modalOnlineChip");
  const playChipEl = document.getElementById("modalPlayChip");
  const playDeltaChipEl = document.getElementById("modalPlayDeltaChip");
  const likeDeltaChipEl = document.getElementById("modalLikeDeltaChip");
  const playDeltaKickerEl = document.getElementById("modalPlayDeltaKicker");
  const likeDeltaKickerEl = document.getElementById("modalLikeDeltaKicker");

  const onlinePoints = series?.onlinePoints || [];
  const playPoints = series?.playPoints || [];
  const likePoints = series?.likePoints || [];
  const playDeltaPoints = series?.playDeltaPoints || [];
  const likeDeltaPoints = series?.likeDeltaPoints || [];

  const validOnlinePoints = onlinePoints
    .map((p) => ({ value: Number(p.value), raw: p.raw }))
    .filter((p) => Number.isFinite(p.value));
  const latestPt = validOnlinePoints.length > 0 ? validOnlinePoints[validOnlinePoints.length - 1] : null;
  const hasVideoOnline =
    video?.last_online_count !== undefined && video?.last_online_count !== null;
  const currentOnline = hasVideoOnline
    ? Number(video.last_online_count)
    : latestPt
      ? latestPt.value
      : null;
  const currentOnlineRaw = hasVideoOnline ? video.last_online_raw : latestPt?.raw;
  let peakOnlinePoint = null;
  for (const pt of validOnlinePoints) {
    if (
      !peakOnlinePoint ||
      pt.value > peakOnlinePoint.value ||
      (pt.value === peakOnlinePoint.value && Boolean(extractApproxOnlineLabel(pt.raw)))
    ) {
      peakOnlinePoint = pt;
    }
  }
  const peakOnline = peakOnlinePoint ? peakOnlinePoint.value : null;
  const peakOnlineRaw = peakOnlinePoint ? peakOnlinePoint.raw : "";

  const latestPlayVal =
    video?.play_count !== undefined && video?.play_count !== null
      ? Number(video.play_count)
      : playPoints.length > 0
        ? Number(playPoints[playPoints.length - 1].value)
        : null;

  const playDelta =
    playPoints.length >= 2
      ? Number(playPoints[playPoints.length - 1].value) - Number(playPoints[0].value)
      : null;

  const hasVideoLikeStat =
    Boolean(video?.stats_synced_at) || Number(video?.like_count || 0) > 0;
  const latestLikeVal = hasVideoLikeStat
    ? Number(video.like_count)
    : likePoints.length > 0
      ? Number(likePoints[likePoints.length - 1].value)
      : null;

  const likeDelta =
    likePoints.length >= 2
      ? Number(likePoints[likePoints.length - 1].value) - Number(likePoints[0].value)
      : null;

  if (currentEl) {
    currentEl.textContent = Number.isFinite(currentOnline)
      ? `${fmtVideoOnlineCount(currentOnline, currentOnlineRaw)} 人`
      : "--";
  }
  if (peakEl) {
    peakEl.textContent = Number.isFinite(peakOnline)
      ? `${fmtVideoOnlineCount(peakOnline, peakOnlineRaw)} 人`
      : "--";
  }
  if (playEl) {
    playEl.textContent = Number.isFinite(latestPlayVal) ? fmtNumber(latestPlayVal) : "--";
  }
  applySignedModalDeltaReadout(playDeltaEl, playDelta);

  if (likeEl) {
    likeEl.textContent = Number.isFinite(latestLikeVal) ? fmtNumber(latestLikeVal) : "--";
  }
  applySignedModalDeltaReadout(likeDeltaEl, likeDelta);

  if (onlineChipEl) {
    onlineChipEl.textContent = Number.isFinite(currentOnline)
      ? `${fmtVideoOnlineCount(currentOnline, currentOnlineRaw)} 人`
      : "--";
  }
  if (playChipEl) {
    playChipEl.textContent = Number.isFinite(latestPlayVal) ? fmtNumber(latestPlayVal) : "--";
  }

  const playBucketLbl = series?.playDeltaBucketLabel || "小时";
  if (playDeltaKickerEl) {
    playDeltaKickerEl.textContent = `每${playBucketLbl}增量`;
  }
  if (playDeltaChipEl) {
    if (playDeltaPoints.length > 0) {
      const latestBucketPlay = playDeltaPoints[playDeltaPoints.length - 1].value;
      playDeltaChipEl.textContent = series?.playDeltaIsPartial
        ? `${fmtSignedDelta(latestBucketPlay)} / 近${series.playDeltaPartialMinutes}分钟`
        : `${fmtSignedDelta(latestBucketPlay)} / ${playBucketLbl}`;
    } else {
      playDeltaChipEl.textContent = "--";
    }
  }

  const likeBucketLbl = series?.likeDeltaBucketLabel || "小时";
  if (likeDeltaKickerEl) {
    likeDeltaKickerEl.textContent = `每${likeBucketLbl}增量`;
  }
  if (likeDeltaChipEl) {
    if (likeDeltaPoints.length > 0) {
      const latestBucketLike = likeDeltaPoints[likeDeltaPoints.length - 1].value;
      likeDeltaChipEl.textContent = series?.likeDeltaIsPartial
        ? `${fmtSignedDelta(latestBucketLike)} / 近${series.likeDeltaPartialMinutes}分钟`
        : `${fmtSignedDelta(latestBucketLike)} / ${likeBucketLbl}`;
    } else {
      likeDeltaChipEl.textContent = "--";
    }
  }
}

function setModalChartsPlaceholder(message) {
  for (const id of [
    "modalVideoChart",
    "modalVideoPlayChart",
    "modalVideoPlayDeltaChart",
    "modalVideoLikeDeltaChart",
  ]) {
    const el = document.getElementById(id);
    if (el) {
      el.innerHTML = `<div class="chart-empty mono">${escapeHtml(message)}</div>`;
    }
  }
}

function formatBenchPlayLabel(value) {
  const n = Number(value || 0);
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 10000) {
    const w = n / 10000;
    return `${w >= 100 ? Math.round(w) : Number(w.toFixed(1))}万`;
  }
  if (n >= 1000) {
    const k = n / 1000;
    return `${k >= 10 ? Math.round(k) : Number(k.toFixed(1))}k`;
  }
  return String(Math.round(n));
}

function toBenchFinite(val) {
  if (val == null || val === "") return null;
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

function getBenchStageTone(code) {
  if (code === "private_base") return "is-cyan";
  if (code === "gate1_probe" || code === "gate2_push") return "is-mid";
  if (code === "gate3_breakout") return "is-hit";
  return "is-low";
}

function getBenchConfidenceTone(level) {
  if (level === "very_high") return "is-hit";
  if (level === "high") return "is-cyan";
  if (level === "medium") return "is-mid";
  return "is-low";
}

function syncModalBenchmarkControls(payload = null) {
  const group = document.getElementById("modalBenchmarkHoursGroup");
  const sameAgeBtn = document.getElementById("btnBenchSameAge");
  if (group) {
    const ageH = Number(payload?.target_age_hours ?? 0);
    const canSameAge =
      Boolean(payload?.target_has_birth_tracking) && Number.isFinite(ageH) && ageH > 0 && ageH < 72;
    const effectiveHours = Number(payload?.hours ?? (state.modalBenchHours ?? 24));
    const isSameAgeActive =
      state.modalBenchHours === null
        ? payload?.mode === "same_age" || (canSameAge && ageH < 48)
        : false;

    if (sameAgeBtn) {
      sameAgeBtn.classList.toggle("hidden", !canSameAge);
      if (canSameAge) {
        const clampedAge = Math.max(0.5, Number(ageH.toFixed(1)));
        sameAgeBtn.textContent = `同龄 ${clampedAge}h`;
      } else {
        sameAgeBtn.textContent = "同龄";
      }
      sameAgeBtn.classList.toggle("active", isSameAgeActive && canSameAge);
      sameAgeBtn.setAttribute("aria-pressed", String(isSameAgeActive && canSameAge));
    }

    for (const btn of group.querySelectorAll(".bench-hour-btn[data-bench-hours]")) {
      const h = Number(btn.dataset.benchHours || 0);
      const active = !isSameAgeActive && Math.abs(h - effectiveHours) < 0.05;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
  }

  const viewGroup = document.getElementById("modalBenchmarkViewGroup");
  if (viewGroup) {
    const activeView = state.modalBenchScatterView === "momentum" ? "momentum" : "scale";
    for (const btn of viewGroup.querySelectorAll(".bench-hour-btn[data-bench-scatter-view]")) {
      const active = btn.dataset.benchScatterView === activeView;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
  }
}

function formatBenchShortDate(tsSec) {
  const ts = Number(tsSec || 0);
  if (!Number.isFinite(ts) || ts <= 0) return "";
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${m}-${day}`;
}

function renderModalBenchmarkLegend(payload) {
  const legendEl = document.getElementById("modalBenchmarkLegend");
  if (!legendEl) return;
  if (!payload || (!payload.target && (!payload.peers || payload.peers.length === 0))) {
    legendEl.innerHTML = "";
    return;
  }
  const t = payload.thresholds || {};
  const s = payload.summary || {};
  const hitLbl = `${formatBenchPlayLabel(t.hit_play || 50000)}+ 爆款`;
  const midLbl = `${formatBenchPlayLabel(t.mid_play || 15000)}–${formatBenchPlayLabel(t.hit_play || 50000)} 中热`;
  const lowLbl = `<${formatBenchPlayLabel(t.mid_play || 15000)} 平淡`;

  const items = [];
  if (payload.target) {
    const tTag = payload.target.reached_checkpoint
      ? `★ 当前稿件 (${payload.target.age_hours}h)`
      : `★ 当前稿件 (仅 ${payload.target.age_hours}h)`;
    items.push(
      `<span class="bench-legend-item is-target-legend"><span class="bench-dot-swatch is-target"></span><span>${escapeHtml(tTag)}</span></span>`
    );
  } else {
    const pubDate = formatBenchShortDate(payload.target_pubdate);
    const monDate = formatBenchShortDate(payload.monitoring_started_ts);
    const reason =
      pubDate && monDate
        ? `当前稿件未落点：发布于 ${pubDate}，早于监控起点 ${monDate}，无早期起量快照`
        : "当前稿件未落点：早于本号监控起点，无发布初期起量快照";
    items.push(`<span class="bench-legend-notice mono">${escapeHtml(reason)}</span>`);
  }
  items.push(
    `<span class="bench-legend-item"><span class="bench-dot-swatch is-hit"></span><span>${escapeHtml(hitLbl)} (${Number(s.hit_count || 0)})</span></span>`
  );
  items.push(
    `<span class="bench-legend-item"><span class="bench-dot-swatch is-mid"></span><span>${escapeHtml(midLbl)} (${Number(s.mid_count || 0)})</span></span>`
  );
  items.push(
    `<span class="bench-legend-item"><span class="bench-dot-swatch is-low"></span><span>${escapeHtml(lowLbl)} (${Number(s.low_count || 0)})</span></span>`
  );

  if (state.modalBenchScatterView === "momentum") {
    const h = Number(payload.hours || 0);
    const isEarly = h <= 1.2;
    const peers = Array.isArray(payload.peers) ? payload.peers : [];
    const validPeers = peers.filter((p) =>
      isEarly
        ? toBenchFinite(p.checkpoint_like_rate) != null
        : toBenchFinite(p.play_mult_vs_1h) != null && toBenchFinite(p.online_mult_vs_1h) != null
    ).length;
    const axisDesc = isEarly ? "动量轴：首小时播放 × 点赞率" : "动量轴：相对1h倍增 × 在线反超";
    const sampleDesc =
      peers.length > 0 && validPeers < peers.length
        ? ` · 有效样本 ${validPeers}/${peers.length}`
        : "";
    items.push(`<span class="bench-legend-mode mono">${escapeHtml(axisDesc + sampleDesc)}</span>`);
  }

  legendEl.innerHTML = items.join("");
}

function renderModalBenchmarkHeader(payload) {
  const titleEl = document.getElementById("modalBenchmarkTitle");
  const metaEl = document.getElementById("modalBenchmarkMeta");
  if (!payload) {
    if (titleEl) titleEl.textContent = "同龄起量位置对标";
    if (metaEl) metaEl.textContent = "--";
    return;
  }

  const h = Number(payload.hours || 24);
  const peerCnt = Number(payload.peer_count || 0);
  const peerDays = Number(payload.peer_days ?? 90);
  const scopeLabel =
    peerDays === 90 ? "近3个月" : peerDays > 0 ? `近${peerDays}天` : "全部";
  const stage = payload.stage || null;
  if (titleEl) {
    titleEl.textContent = `发布后 ${h}h 起量位置对标`;
  }
  if (metaEl) {
    const parts = [`${scopeLabel}同账号 ${peerCnt} 支历史稿`];
    if (!payload.target_has_birth_tracking) {
      parts.push("本稿早于监控起点，仅展示历史对标");
    } else if (!payload.target_reached_checkpoint) {
      parts.push(`本稿发布仅 ${payload.target_age_hours}h，尚未达 ${h}h 节点`);
    } else if (
      payload.summary?.play_percentile != null &&
      payload.summary?.online_percentile != null &&
      peerCnt > 0
    ) {
      parts.push(
        `播放超过 ${Math.round(payload.summary.play_percentile)}% · 在线超过 ${Math.round(payload.summary.online_percentile)}%`
      );
    }
    const metaText = parts.join(" · ");
    if (stage?.label) {
      const stageTone = getBenchStageTone(stage.code);
      const stageTxt = stage.window ? `${stage.label} · ${stage.window}` : stage.label;
      metaEl.innerHTML = `<span class="bench-stage-pill ${stageTone} mono">${escapeHtml(stageTxt)}</span><span>${escapeHtml(metaText)}</span>`;
    } else {
      metaEl.textContent = metaText;
    }
  }
}

function syncModalBenchmarkRailHover(bvid) {
  const railEl = document.getElementById("modalBenchmarkRail");
  if (!railEl) return;
  const targetBvid = String(bvid || "");
  for (const row of railEl.querySelectorAll(".bench-peer-row")) {
    row.classList.toggle("is-hovered", Boolean(targetBvid) && row.dataset.bvid === targetBvid);
  }
}

function renderModalBenchmarkRail(payload) {
  const railEl = document.getElementById("modalBenchmarkRail");
  if (!railEl) return;
  const peers = Array.isArray(payload?.peers) ? payload.peers : [];
  const target = payload?.target || null;
  if (!payload || (!target && peers.length === 0)) {
    railEl.innerHTML = "";
    return;
  }

  const h = Number(payload.hours || 24);
  const hoursLabel = `${h}h`;
  const viewMode = state.modalBenchScatterView === "momentum" ? "momentum" : "scale";
  const stage = payload.stage || null;
  const stageCode = stage?.code || "";
  const stageTone = getBenchStageTone(stageCode);
  const t = payload.thresholds || {};
  const s = payload.summary || {};
  const hitMinPlay = toBenchFinite(t.hit_zone_min_play);
  const hitMinOnl = toBenchFinite(t.hit_zone_min_online);
  const hitMinPlayMult = toBenchFinite(t.hit_zone_min_play_mult);
  const hitMinOnlMult = toBenchFinite(t.hit_zone_min_online_mult);
  const hitMinLikeRate = toBenchFinite(t.hit_zone_min_like_rate);
  const playPct = s.play_percentile != null ? Math.round(Number(s.play_percentile)) : null;
  const onlPct = s.online_percentile != null ? Math.round(Number(s.online_percentile)) : null;

  let verdictText = "历史样本对标";
  let verdictTone = "is-low";
  if (!target) {
    verdictText = "仅展示历史分布";
    verdictTone = "is-low";
  } else if (stageCode === "private_base") {
    verdictText = "私域基线观察";
    verdictTone = "is-cyan";
  } else if (!target.reached_checkpoint) {
    verdictText = `观测中 · 已发 ${target.age_hours}h`;
    verdictTone = "is-cyan";
  } else if (hitMinPlay != null && hitMinOnl != null) {
    const hitPlayOk = Number(target.checkpoint_play || 0) >= hitMinPlay;
    const hitOnlOk = Number(target.checkpoint_max_online || 0) >= hitMinOnl;
    if (hitPlayOk && hitOnlOk) {
      verdictText = "已入爆款门槛区";
      verdictTone = "is-hit";
    } else if (hitPlayOk || hitOnlOk) {
      verdictText = "单项触达爆款线";
      verdictTone = "is-mid";
    } else if (playPct != null && playPct >= 50) {
      verdictText = "中游起量区间";
      verdictTone = "is-mid";
    } else {
      verdictText = "低于历史中位";
      verdictTone = "is-low";
    }
  } else if (playPct != null && playPct >= 75) {
    verdictText = "起量位居前列";
    verdictTone = "is-hit";
  }

  let statusBodyHtml = "";
  let gateMetricsHtml = "";
  if (target) {
    const cpLabel = target.reached_checkpoint ? hoursLabel : `${target.checkpoint_actual_hours}h`;
    const playBarPct = playPct != null ? Math.max(4, Math.min(100, playPct)) : 0;
    const onlBarPct = onlPct != null ? Math.max(4, Math.min(100, onlPct)) : 0;
    statusBodyHtml = `
      <div class="bench-meter-list">
        <div class="bench-meter-row">
          <div class="bench-meter-head mono">
            <span class="bench-meter-label">${escapeHtml(cpLabel)} 播放</span>
            <span class="bench-meter-vals">
              <strong>${escapeHtml(formatBenchPlayLabel(target.checkpoint_play || 0))}</strong>
              ${playPct != null && peers.length > 0 ? `<em class="bench-meter-pct ${verdictTone}">超 ${playPct}%</em>` : ""}
            </span>
          </div>
          ${
            playPct != null && peers.length > 0
              ? `<div class="bench-meter-track" aria-hidden="true"><span class="bench-meter-fill is-play" style="width:${playBarPct}%"></span></div>`
              : ""
          }
        </div>
        <div class="bench-meter-row">
          <div class="bench-meter-head mono">
            <span class="bench-meter-label">${escapeHtml(cpLabel)} 最高在线</span>
            <span class="bench-meter-vals">
              <strong>${Number(target.checkpoint_max_online || 0).toLocaleString("zh-CN")}</strong>
              ${onlPct != null && peers.length > 0 ? `<em class="bench-meter-pct ${verdictTone}">超 ${onlPct}%</em>` : ""}
            </span>
          </div>
          ${
            onlPct != null && peers.length > 0
              ? `<div class="bench-meter-track" aria-hidden="true"><span class="bench-meter-fill is-online" style="width:${onlBarPct}%"></span></div>`
              : ""
          }
        </div>
      </div>
    `;

    // Gate-passage momentum summary chips (up to 3)
    const gateChips = [];
    const playMult = toBenchFinite(target.play_mult_vs_1h);
    const onlMult = toBenchFinite(target.online_mult_vs_1h);
    const mlrRet = toBenchFinite(target.mlr_1_4h_retention);
    const cpLikeRate = toBenchFinite(target.checkpoint_like_rate);
    const velPerH = toBenchFinite(target.recent_vel_per_hour);

    if (playMult != null) {
      const tone =
        hitMinPlayMult != null && playMult >= hitMinPlayMult
          ? "is-hit"
          : playMult >= 2.0
            ? "is-mid"
            : "";
      gateChips.push({
        label: "相对1h倍增",
        val: `${playMult.toFixed(1)}×`,
        tone,
      });
    }
    if (onlMult != null) {
      const tone = onlMult >= 1.0 ? "is-hit" : "is-low";
      gateChips.push({
        label: "在线反超",
        val: `${onlMult.toFixed(2)}×`,
        tone,
      });
    }
    if (mlrRet != null) {
      const retPct = Math.round(mlrRet * 100);
      const tone = retPct >= 90 ? "is-hit" : retPct >= 70 ? "is-mid" : "is-warn";
      gateChips.push({
        label: "1–4h点赞保持",
        val: `${retPct}%`,
        tone,
      });
    } else if (cpLikeRate != null) {
      const tone =
        hitMinLikeRate != null && cpLikeRate >= hitMinLikeRate ? "is-hit" : "";
      gateChips.push({
        label: "节点点赞率",
        val: `${cpLikeRate.toFixed(1)}%`,
        tone,
      });
    }
    if (gateChips.length < 2 && velPerH != null && velPerH > 0) {
      gateChips.push({
        label: "当前增速",
        val: `${formatBenchPlayLabel(velPerH)}/h`,
        tone: "is-cyan",
      });
    }
    if (gateChips.length > 0) {
      const colsCls = gateChips.length === 2 ? "is-cols-2" : "is-cols-3";
      gateMetricsHtml = `
        <div class="bench-gate-metrics ${colsCls} mono">
          ${gateChips
            .slice(0, 3)
            .map(
              (c) => `
                <div class="bench-gate-chip ${c.tone}">
                  <span class="bench-gate-label">${escapeHtml(c.label)}</span>
                  <strong class="bench-gate-val">${escapeHtml(c.val)}</strong>
                </div>
              `
            )
            .join("")}
        </div>
      `;
    }
  } else {
    statusBodyHtml = `<p class="bench-rail-empty-note">当前稿件早于本号监控起点，右侧为近期历史稿件在 ${escapeHtml(hoursLabel)} 节点的起量标杆。</p>`;
  }

  const stageHintHtml = stage?.hint
    ? `<p class="bench-stage-hint">${escapeHtml(stage.hint)}</p>`
    : "";

  let thresholdHtml = "";
  if (viewMode === "momentum" && h <= 1.2 && hitMinPlay != null && hitMinLikeRate != null) {
    thresholdHtml = `<div class="bench-rail-threshold mono"><span>${stageCode === "private_base" ? "历史1h参考" : "首小时门槛"}</span><strong>≥${escapeHtml(formatBenchPlayLabel(hitMinPlay))} 播 · ≥${hitMinLikeRate.toFixed(1)}% 赞率</strong></div>`;
  } else if (
    viewMode === "momentum" &&
    h > 1.2 &&
    hitMinPlayMult != null &&
    hitMinOnlMult != null
  ) {
    thresholdHtml = `<div class="bench-rail-threshold mono"><span>破圈动量门槛</span><strong>≥${hitMinPlayMult.toFixed(1)}× 播 · ≥${hitMinOnlMult.toFixed(2)}× 在线</strong></div>`;
  } else if (hitMinPlay != null && hitMinOnl != null) {
    thresholdHtml = `<div class="bench-rail-threshold mono"><span>${stageCode === "private_base" ? "历史1h参考" : "爆款门槛"}</span><strong>≥${escapeHtml(formatBenchPlayLabel(hitMinPlay))} 播 · ≥${hitMinOnl} 在线</strong></div>`;
  }

  // Section 2: Calibrated stage-aware 72h play forecast & hit-probability panel
  let forecastSectionHtml = "";
  const fc = payload.forecast || null;
  if (fc && typeof fc === "object") {
    const isSettled = Boolean(fc.is_settled);
    const isBacktest = Boolean(fc.is_backtest) && !isSettled;
    const fcTitle = isSettled ? "72h 结算实测" : isBacktest ? "72h 回测预测" : "72h 终播预测";
    const confScore = Math.max(0, Math.min(100, Math.round(Number(fc.confidence_score || 0))));
    const confLabel = fc.confidence_label || "置信度";
    const confTone = getBenchConfidenceTone(fc.confidence_level);
    const p25 = Math.max(0, Number(fc.pred_p25 || 0));
    const p50 = Math.max(0, Number(fc.pred_p50 || 0));
    const p75 = Math.max(p50, Number(fc.pred_p75 || 0));
    const actualFinal = Math.max(0, Number(fc.actual_final_play || 0));
    const hitThresh = Math.max(0, Number(fc.hit_play_threshold || t.hit_play || 0));
    const hitProb = Math.max(0, Math.min(100, Math.round(Number(fc.hit_probability || 0))));
    const hitProbTone = hitProb >= 60 ? "is-hit" : hitProb >= 30 ? "is-mid" : "is-low";

    const primaryVal = isSettled && actualFinal > 0 ? actualFinal : p50;
    const rangeMax = Math.max(1, p75, hitThresh, isBacktest ? actualFinal : 0) * 1.12;
    const toPct = (v) => Math.max(0, Math.min(100, (Math.max(0, v) / rangeMax) * 100));
    const bandLeft = toPct(Math.min(p25, p75));
    const bandRight = toPct(Math.max(p25, p75));
    const bandWidth = Math.max(3, bandRight - bandLeft);
    const p50Pct = toPct(p50);
    const hitPct = hitThresh > 0 ? toPct(hitThresh) : null;
    const actualPct = isBacktest && actualFinal > 0 ? toPct(actualFinal) : null;

    const signals = Array.isArray(fc.signals) ? fc.signals.slice(0, 4) : [];
    const signalsHtml =
      signals.length > 0
        ? `
          <div class="bench-signal-list">
            ${signals
              .map((sig) => {
                const dir = sig?.direction === "up" ? "up" : sig?.direction === "down" ? "down" : "neutral";
                const arrow = dir === "up" ? "↑" : dir === "down" ? "↓" : "·";
                const lbl = String(sig?.label || "").trim();
                const det = String(sig?.detail || "").trim();
                const hasBoth = Boolean(lbl && det && lbl !== det);
                const fullTip = hasBoth ? `${lbl}：${det}` : det || lbl;
                if (hasBoth) {
                  return `<div class="bench-signal-row is-${dir}" title="${escapeHtml(fullTip)}"><span class="bench-signal-key"><span class="bench-signal-arrow mono" aria-hidden="true">${arrow}</span><span>${escapeHtml(lbl)}</span></span><span class="bench-signal-val mono">${escapeHtml(det)}</span></div>`;
                }
                return `<div class="bench-signal-row is-${dir}" title="${escapeHtml(fullTip)}"><span class="bench-signal-key"><span class="bench-signal-arrow mono" aria-hidden="true">${arrow}</span><span>${escapeHtml(det || lbl)}</span></span></div>`;
              })
              .join("")}
          </div>
        `
        : "";

    forecastSectionHtml = `
      <div class="bench-rail-section bench-rail-forecast">
        <div class="bench-rail-head">
          <span class="bench-rail-kicker">${escapeHtml(fcTitle)}</span>
          <span class="bench-conf-tag ${confTone} mono" title="基于 ${Number(fc.peer_train_count || 0)} 支历史样本校准">${escapeHtml(confLabel)} ${confScore}%</span>
        </div>
        <div class="bench-forecast-hero">
          <div class="bench-forecast-primary">
            <strong class="bench-forecast-p50 mono" title="${Math.round(primaryVal).toLocaleString("zh-CN")}">${escapeHtml(formatBenchPlayLabel(primaryVal))}</strong>
            ${
              isBacktest && actualFinal > 0
                ? `<span class="bench-forecast-actual mono" title="实测终播 ${Math.round(actualFinal).toLocaleString("zh-CN")}">实测 <strong>${escapeHtml(formatBenchPlayLabel(actualFinal))}</strong></span>`
                : ""
            }
          </div>
          <div class="bench-hit-prob-stat ${hitProbTone} mono">
            <span class="bench-hit-prob-label">冲爆概率</span>
            <strong class="bench-hit-prob-val">${hitProb}%</strong>
          </div>
        </div>
        <div class="bench-forecast-range">
          <div class="bench-forecast-track" aria-hidden="true">
            <span class="bench-forecast-band" style="left:${bandLeft.toFixed(1)}%;width:${bandWidth.toFixed(1)}%"></span>
            <span class="bench-forecast-p50-tick" style="left:${p50Pct.toFixed(1)}%"></span>
            ${
              hitPct != null
                ? `<span class="bench-forecast-hit-line" style="left:${hitPct.toFixed(1)}%" title="爆款门槛 ${escapeHtml(formatBenchPlayLabel(hitThresh))}"></span>`
                : ""
            }
            ${
              actualPct != null
                ? `<span class="bench-forecast-actual-mark" style="left:${actualPct.toFixed(1)}%" title="实测终播 ${escapeHtml(formatBenchPlayLabel(actualFinal))}"></span>`
                : ""
            }
          </div>
          <div class="bench-forecast-range-meta mono">
            <span>P25 ${escapeHtml(formatBenchPlayLabel(p25))} – P75 ${escapeHtml(formatBenchPlayLabel(p75))}</span>
            ${hitThresh > 0 ? `<span class="is-hit-thresh">爆款线 ${escapeHtml(formatBenchPlayLabel(hitThresh))}</span>` : ""}
          </div>
        </div>
        ${signalsHtml}
      </div>
    `;
  }

  // Section 3: Select up to 3–4 most informative peers (nearest to target + top final-play hits/peers)
  const maxPeers = fc ? 3 : 4;
  const featured = [];
  const used = new Set();
  if (target && peers.length > 0) {
    const maxPlay = Math.max(
      1,
      Number(target.checkpoint_play || 0),
      ...peers.map((p) => Number(p.checkpoint_play || 0))
    );
    const maxOnl = Math.max(
      1,
      Number(target.checkpoint_max_online || 0),
      ...peers.map((p) => Number(p.checkpoint_max_online || 0))
    );
    let nearest = null;
    let bestD = Infinity;
    for (const p of peers) {
      const dx = (Number(p.checkpoint_play || 0) - Number(target.checkpoint_play || 0)) / maxPlay;
      const dy =
        (Number(p.checkpoint_max_online || 0) - Number(target.checkpoint_max_online || 0)) / maxOnl;
      const d = Math.hypot(dx, dy);
      if (d < bestD) {
        bestD = d;
        nearest = p;
      }
    }
    if (nearest) {
      used.add(nearest.bvid);
      featured.push({ peer: nearest, tag: "最相似", tagTone: "is-similar" });
    }
  }

  const byFinalDesc = [...peers].sort((a, b) => Number(b.final_play || 0) - Number(a.final_play || 0));
  let hitRank = 0;
  for (const p of byFinalDesc) {
    if (featured.length >= maxPeers) break;
    if (used.has(p.bvid)) continue;
    used.add(p.bvid);
    if (p.tier === "hit") {
      hitRank += 1;
      featured.push({ peer: p, tag: `爆款 #${hitRank}`, tagTone: "is-hit" });
    } else if (p.tier === "mid") {
      featured.push({ peer: p, tag: "中热", tagTone: "is-mid" });
    } else {
      featured.push({ peer: p, tag: "参考", tagTone: "is-low" });
    }
  }

  const peerRowsHtml = featured
    .map(({ peer, tag, tagTone }) => {
      const cpPlay = formatBenchPlayLabel(peer.checkpoint_play || 0);
      const cpOnl = Number(peer.checkpoint_max_online || 0).toLocaleString("zh-CN");
      const finalPlay = formatBenchPlayLabel(peer.final_play || 0);
      const pm = toBenchFinite(peer.play_mult_vs_1h);
      const om = toBenchFinite(peer.online_mult_vs_1h);
      const clr = toBenchFinite(peer.checkpoint_like_rate);
      let leftMetric = `${hoursLabel} ${cpPlay} · ${cpOnl}在线`;
      if (viewMode === "momentum" && h > 1.2 && pm != null && om != null) {
        leftMetric = `${pm.toFixed(1)}×播 · ${om.toFixed(2)}×在线`;
      } else if (viewMode === "momentum" && h <= 1.2 && clr != null) {
        leftMetric = `${cpPlay} · 赞率 ${clr.toFixed(1)}%`;
      }
      return `
        <button type="button" class="bench-peer-row" data-bvid="${escapeHtml(peer.bvid || "")}" data-title="${escapeHtml(peer.title || "")}">
          <div class="bench-peer-top">
            <span class="bench-peer-tag ${tagTone} mono">${escapeHtml(tag)}</span>
            <span class="bench-peer-title">${escapeHtml(peer.title || peer.bvid || "")}</span>
          </div>
          <div class="bench-peer-metrics mono">
            <span>${escapeHtml(leftMetric)}</span>
            <strong class="bench-peer-final">终播 ${escapeHtml(finalPlay)}</strong>
          </div>
        </button>
      `;
    })
    .join("");

  railEl.innerHTML = `
    <div class="bench-rail-section bench-rail-summary">
      <div class="bench-rail-header-block">
        <div class="bench-rail-head">
          <div class="bench-rail-title-cluster">
            <span class="bench-rail-kicker">${stage?.label ? escapeHtml(stage.label) : "当前站位"}</span>
            ${stage?.window ? `<span class="bench-stage-window mono">${escapeHtml(stage.window)}</span>` : ""}
          </div>
          <span class="bench-verdict-badge ${verdictTone} mono">${escapeHtml(verdictText)}</span>
        </div>
        ${stageHintHtml}
      </div>
      ${statusBodyHtml}
      ${gateMetricsHtml}
      ${thresholdHtml}
    </div>
    ${forecastSectionHtml}
    ${
      featured.length > 0
        ? `
      <div class="bench-rail-section bench-rail-peers">
        <div class="bench-rail-head">
          <span class="bench-rail-kicker">关键对标稿件</span>
          <span class="bench-rail-hint mono">悬停联动 · 点击切入</span>
        </div>
        <div class="bench-peer-list">${peerRowsHtml}</div>
      </div>
    `
        : ""
    }
  `;

  if (!railEl.dataset.bound) {
    railEl.dataset.bound = "1";
    const getChartEl = () => document.getElementById("modalBenchmarkChart");
    railEl.addEventListener("pointerover", (ev) => {
      if (!(ev.target instanceof Element)) return;
      const row = ev.target.closest(".bench-peer-row");
      if (!row) return;
      syncModalBenchmarkRailHover(row.dataset.bvid);
      getChartEl()?._benchHighlightBvid?.(row.dataset.bvid);
    });
    railEl.addEventListener("pointerleave", () => {
      syncModalBenchmarkRailHover(null);
      getChartEl()?._benchClearHighlight?.();
    });
    railEl.addEventListener("focusin", (ev) => {
      if (!(ev.target instanceof Element)) return;
      const row = ev.target.closest(".bench-peer-row");
      if (!row) return;
      syncModalBenchmarkRailHover(row.dataset.bvid);
      getChartEl()?._benchHighlightBvid?.(row.dataset.bvid);
    });
    railEl.addEventListener("focusout", (ev) => {
      if (railEl.contains(ev.relatedTarget)) return;
      syncModalBenchmarkRailHover(null);
      getChartEl()?._benchClearHighlight?.();
    });
    railEl.addEventListener("click", (ev) => {
      if (!(ev.target instanceof Element)) return;
      const row = ev.target.closest(".bench-peer-row");
      if (!row) return;
      const peerBvid = row.dataset.bvid;
      const peerTitle = row.dataset.title || peerBvid;
      if (peerBvid && peerBvid !== state.modalBvid) {
        openVideoModal(peerBvid, peerTitle);
      }
    });
  }
}

function paintModalBenchmarkPayload(payload) {
  const chartEl = document.getElementById("modalBenchmarkChart");
  if (!chartEl) return;
  state.modalBenchPayload = payload;
  syncModalBenchmarkControls(payload);
  renderModalBenchmarkHeader(payload);
  renderModalBenchmarkLegend(payload);
  renderModalBenchmarkRail(payload);
  renderLaunchBenchmarkChart(chartEl, payload, {
    viewMode: state.modalBenchScatterView,
    onSelectVideo: (peerBvid, peerTitle) => {
      if (peerBvid && peerBvid !== state.modalBvid) {
        openVideoModal(peerBvid, peerTitle);
      }
    },
    onHoverBvid: (bvid) => {
      syncModalBenchmarkRailHover(bvid);
    },
  });
}

function getCachedLaunchBenchmark(cacheKey) {
  const entry = state.launchBenchmarkCache.get(cacheKey);
  if (!entry) return null;
  state.launchBenchmarkCache.delete(cacheKey);
  state.launchBenchmarkCache.set(cacheKey, entry);
  return entry;
}

function setCachedLaunchBenchmark(cacheKey, entry) {
  state.launchBenchmarkCache.delete(cacheKey);
  state.launchBenchmarkCache.set(cacheKey, entry);
  while (state.launchBenchmarkCache.size > 64) {
    const oldestKey = state.launchBenchmarkCache.keys().next().value;
    if (oldestKey === undefined) break;
    state.launchBenchmarkCache.delete(oldestKey);
  }
}

async function fetchVideoDetailPayload(
  bvid,
  hours,
  { includeBenchmark = true, signal, priority } = {}
) {
  const cleanBvid = String(bvid || "").trim();
  const targetHours = Math.max(0, Math.round(Number(hours) || 0));
  const maxPoints = getModalMaxPoints(targetHours);
  const uid = getVideoHistoryCacheUid(cleanBvid);
  const reqStamp = getUidCacheStamp(uid);
  const reqGlobalEpoch = state.globalCacheEpoch;
  const params = new URLSearchParams({
    hours: String(targetHours),
    max_points: String(maxPoints),
    include_benchmark: includeBenchmark ? "true" : "false",
  });
  const fetchOptions = { timeoutMs: 15000 };
  if (signal) fetchOptions.signal = signal;
  if (priority) fetchOptions.priority = priority;
  const res = await apiFetch(
    `/api/videos/${encodeURIComponent(cleanBvid)}/detail?${params.toString()}`,
    fetchOptions
  );
  const history = Array.isArray(res?.history) ? res.history : [];
  const downsampled = Boolean(res?.downsampled);
  const histEntry =
    getUidCacheStamp(uid) === reqStamp
      ? cacheVideoHistory(cleanBvid, targetHours, history, { downsampled, uid })
      : {
          bvid: cleanBvid,
          uid,
          hours: targetHours,
          stamp: reqStamp,
          downsampled,
          history,
          series: buildModalSeriesFromHistory(history),
          fetchedAtMs: Date.now(),
        };
  const benchmark = res?.benchmark || null;
  if (benchmark) {
    const benchUid = String(benchmark.uid || uid || "").trim();
    const benchStampOk =
      benchUid === uid
        ? getUidCacheStamp(benchUid) === reqStamp
        : state.globalCacheEpoch === reqGlobalEpoch;
    if (benchStampOk) {
      const benchKey = `bench::${cleanBvid}::auto`;
      setCachedLaunchBenchmark(benchKey, {
        payload: benchmark,
        fetchedAt: Date.now(),
        stamp: getUidCacheStamp(benchUid),
      });
    }
  }
  return { histEntry, benchmark };
}

function prefetchVideoOnPointerDown(bvid) {
  const cleanBvid = String(bvid || "").trim();
  if (!cleanBvid || state.demoMode || state.modalBvid === cleanBvid) return;

  const targetHours = Math.max(0, Math.round(Number(state.hours ?? 24)));
  const cachedHist = getCachedVideoHistory(cleanBvid, targetHours);
  const uid = getVideoHistoryCacheUid(cleanBvid);
  const stamp = getUidCacheStamp(uid);
  const benchKey = `bench::${cleanBvid}::auto`;
  const cachedBench = getCachedLaunchBenchmark(benchKey);
  const benchFresh =
    Boolean(cachedBench) &&
    cachedBench.stamp === stamp &&
    Date.now() - cachedBench.fetchedAt < VIDEO_BENCH_CACHE_FRESH_MS;

  if (cachedHist?.isFresh && benchFresh) return;

  if (
    state.videoDetailPrefetch &&
    state.videoDetailPrefetch.bvid === cleanBvid &&
    state.videoDetailPrefetch.hours === targetHours
  ) {
    return;
  }

  if (state.videoHistoryPrefetchTimer) {
    clearTimeout(state.videoHistoryPrefetchTimer);
    state.videoHistoryPrefetchTimer = null;
  }
  if (state.videoHistoryPrefetch?.controller) {
    state.videoHistoryPrefetch.controller.abort();
    state.videoHistoryPrefetch = null;
  }
  if (state.videoBenchPrefetch?.controller) {
    state.videoBenchPrefetch.controller.abort();
    state.videoBenchPrefetch = null;
  }
  if (state.videoDetailPrefetch?.controller) {
    state.videoDetailPrefetch.controller.abort();
    state.videoDetailPrefetch = null;
  }

  const controller = new AbortController();
  const promise = fetchVideoDetailPayload(cleanBvid, targetHours, {
    includeBenchmark: !benchFresh,
    priority: "high",
    signal: controller.signal,
  })
    .catch(() => null)
    .finally(() => {
      if (state.videoDetailPrefetch?.controller === controller) {
        state.videoDetailPrefetch = null;
      }
    });

  state.videoDetailPrefetch = {
    bvid: cleanBvid,
    hours: targetHours,
    controller,
    promise,
  };
}

async function loadVideoLaunchBenchmark(bvid, hours = null, { silent = false } = {}) {
  const chartEl = document.getElementById("modalBenchmarkChart");
  if (!bvid || !chartEl) return;

  const reqId = ++state.modalBenchReqSeq;
  if (state.modalBenchAbortController) {
    state.modalBenchAbortController.abort();
    state.modalBenchAbortController = null;
  }

  if (state.demoMode) {
    const payload = demoMod ? demoMod.getDemoVideoLaunchBenchmark(state, bvid, hours) : null;
    if (state.modalBvid !== bvid || reqId !== state.modalBenchReqSeq) return;
    if (payload) {
      requestAnimationFrame(() => {
        if (state.modalBvid === bvid && reqId === state.modalBenchReqSeq) {
          paintModalBenchmarkPayload(payload);
        }
      });
    }
    return;
  }

  // Reuse matching in-flight pointerdown prefetch if available
  let reusedBenchPrefetch = null;
  if (
    state.videoBenchPrefetch &&
    state.videoBenchPrefetch.bvid === bvid &&
    state.videoBenchPrefetch.hours === hours
  ) {
    reusedBenchPrefetch = state.videoBenchPrefetch;
    state.videoBenchPrefetch = null;
  } else if (state.videoBenchPrefetch) {
    state.videoBenchPrefetch.controller?.abort();
    state.videoBenchPrefetch = null;
  }

  const uid = getVideoHistoryCacheUid(bvid);
  const currentStamp = getUidCacheStamp(uid);
  const reqGlobalEpoch = state.globalCacheEpoch;
  const cacheKey = `bench::${bvid}::${hours == null ? "auto" : Number(hours).toFixed(1)}`;
  const cached = !silent ? getCachedLaunchBenchmark(cacheKey) : null;
  const nowMs = Date.now();
  let paintedFromCache = false;
  if (cached && nowMs - cached.fetchedAt < VIDEO_BENCH_CACHE_STALE_MS) {
    paintedFromCache = true;
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && reqId === state.modalBenchReqSeq) {
        paintModalBenchmarkPayload(cached.payload);
      }
    });
    const isFresh =
      cached.stamp === currentStamp &&
      nowMs - cached.fetchedAt < VIDEO_BENCH_CACHE_FRESH_MS;
    if (isFresh) {
      if (reusedBenchPrefetch?.controller) {
        reusedBenchPrefetch.controller.abort();
      }
      return;
    }
  }

  if (!silent && !paintedFromCache) {
    clearLaunchBenchmarkChart(chartEl);
    chartEl.innerHTML = '<div class="chart-empty mono">正在计算同龄起量对标位置…</div>';
  }

  let activeController = reusedBenchPrefetch ? reusedBenchPrefetch.controller : new AbortController();
  state.modalBenchAbortController = activeController;
  try {
    const qs = hours != null ? `?hours=${encodeURIComponent(String(hours))}` : "";
    const url = `/api/videos/${encodeURIComponent(bvid)}/launch-benchmark${qs}`;
    let payload = null;
    if (reusedBenchPrefetch) {
      payload = await reusedBenchPrefetch.promise;
      if (!payload && !activeController.signal.aborted) {
        activeController = new AbortController();
        state.modalBenchAbortController = activeController;
        payload = await apiFetch(url, { signal: activeController.signal, timeoutMs: 15000 });
      }
    } else {
      payload = await apiFetch(url, { signal: activeController.signal, timeoutMs: 15000 });
    }
    const modal = document.getElementById("videoModal");
    if (state.modalBvid !== bvid || reqId !== state.modalBenchReqSeq) return;
    if (silent && (!modal || !modal.open)) return;

    if (payload) {
      const benchUid = String(payload.uid || uid || "").trim();
      const benchStampOk =
        benchUid === uid
          ? getUidCacheStamp(benchUid) === currentStamp
          : state.globalCacheEpoch === reqGlobalEpoch;
      if (benchStampOk) {
        setCachedLaunchBenchmark(cacheKey, {
          payload,
          fetchedAt: Date.now(),
          stamp: getUidCacheStamp(benchUid),
        });
      }
    }

    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && reqId === state.modalBenchReqSeq && payload) {
        paintModalBenchmarkPayload(payload);
      }
    });
  } catch (err) {
    if (isAbortError(err)) return;
    if (silent || paintedFromCache || state.modalBvid !== bvid || reqId !== state.modalBenchReqSeq) {
      return;
    }
    clearLaunchBenchmarkChart(chartEl);
    renderModalBenchmarkRail(null);
    chartEl.innerHTML = `<div class="chart-empty mono">起量对标加载失败: ${escapeHtml(err.message)}</div>`;
  } finally {
    if (state.modalBenchAbortController === activeController) {
      state.modalBenchAbortController = null;
    }
  }
}

function refreshOpenDemoModal(bvid) {
  if (!demoMod) return;
  const history = demoMod.getDemoVideoHistory(state, bvid, {
    hours: state.modalHours,
    maxPoints: getModalMaxPoints(state.modalHours),
  });
  const series = buildModalSeriesFromHistory(history);
  state.modalPoints = series;
  updateModalStatsFromVideoAndPoints(bvid, series);
  renderModalCharts(series, false);
  const bench = demoMod.getDemoVideoLaunchBenchmark(state, bvid, state.modalBenchHours);
  if (bench) {
    paintModalBenchmarkPayload(bench);
  }
}

async function loadVideoModalSeries(bvid, hours, { animate = true, silent = false } = {}) {
  const chartEl = document.getElementById("modalVideoChart");
  const playChartEl = document.getElementById("modalVideoPlayChart");
  if (!bvid || !chartEl || !playChartEl) return;

  const reqId = ++state.modalReqSeq;
  const targetHours = Math.max(0, Math.round(Number(hours ?? 24)));
  clearModalLoadingTimer();
  if (state.modalAbortController) {
    state.modalAbortController.abort();
    state.modalAbortController = null;
  }

  if (state.demoMode) {
    if (!demoMod) return;
    const history = demoMod.getDemoVideoHistory(state, bvid, {
      hours: targetHours,
      maxPoints: getModalMaxPoints(targetHours),
    });
    if (state.modalBvid !== bvid || reqId !== state.modalReqSeq) return;
    const series = buildModalSeriesFromHistory(history);
    state.modalPoints = series;
    updateModalStatsFromVideoAndPoints(bvid, series);
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && reqId === state.modalReqSeq) {
        renderModalCharts(series, animate);
      }
    });
    return;
  }

  // Cancel unrelated hover prefetch, but keep a matching in-flight prefetch to reuse it
  if (state.videoHistoryPrefetchTimer) {
    clearTimeout(state.videoHistoryPrefetchTimer);
    state.videoHistoryPrefetchTimer = null;
  }
  let reusedPrefetch = null;
  if (
    state.videoHistoryPrefetch &&
    state.videoHistoryPrefetch.bvid === bvid &&
    state.videoHistoryPrefetch.hours === targetHours
  ) {
    reusedPrefetch = state.videoHistoryPrefetch;
    state.videoHistoryPrefetch = null;
  } else if (state.videoHistoryPrefetch) {
    state.videoHistoryPrefetch.controller?.abort();
    state.videoHistoryPrefetch = null;
  }

  // Check client LRU cache (exact window or lossless wider-window slice)
  const cached = !silent
    ? getCachedVideoHistory(bvid, targetHours, { allowStale: true })
    : null;
  let paintedFromCache = false;
  if (cached) {
    paintedFromCache = true;
    state.modalPoints = cached.series;
    updateModalStatsFromVideoAndPoints(bvid, cached.series);
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && reqId === state.modalReqSeq) {
        renderModalCharts(cached.series, animate);
      }
    });
    if (cached.isFresh) {
      return;
    }
  }

  if (!silent && !paintedFromCache) {
    clearChartsInGroup("video-modal");
    updateModalStatsFromVideoAndPoints(bvid, null);
    state.modalLoadingTimer = setTimeout(() => {
      state.modalLoadingTimer = null;
      if (state.modalBvid === bvid && reqId === state.modalReqSeq) {
        setModalChartsPlaceholder("正在拉取视频趋势与每小时增量采样序列...");
      }
    }, VIDEO_MODAL_LOADING_DELAY_MS);
  }

  let activeController = reusedPrefetch ? reusedPrefetch.controller : new AbortController();
  state.modalAbortController = activeController;
  try {
    let entry = null;
    if (reusedPrefetch) {
      entry = await reusedPrefetch.promise;
      if (!entry && !activeController.signal.aborted) {
        activeController = new AbortController();
        state.modalAbortController = activeController;
        entry = await fetchVideoHistoryPayload(bvid, targetHours, {
          signal: activeController.signal,
        });
      }
    } else {
      entry = await fetchVideoHistoryPayload(bvid, targetHours, {
        signal: activeController.signal,
      });
    }
    const modal = document.getElementById("videoModal");
    if (state.modalBvid !== bvid || reqId !== state.modalReqSeq) return;
    clearModalLoadingTimer();
    if (silent && (!modal || !modal.open)) return;
    const series = entry?.series || buildModalSeriesFromHistory([]);
    state.modalPoints = series;
    updateModalStatsFromVideoAndPoints(bvid, series);
    const shouldAnimate = animate && !paintedFromCache && !silent;
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && reqId === state.modalReqSeq) {
        renderModalCharts(series, shouldAnimate);
      }
    });
  } catch (err) {
    clearModalLoadingTimer();
    if (isAbortError(err)) return;
    if (silent || paintedFromCache || state.modalBvid !== bvid || reqId !== state.modalReqSeq) {
      return;
    }
    setModalChartsPlaceholder(`波形拉取失败: ${err.message}`);
  } finally {
    if (state.modalAbortController === activeController) {
      state.modalAbortController = null;
    }
  }
}

async function openVideoModal(bvid, fallbackTitle = "") {
  if (!bvid) return;
  const modal = document.getElementById("videoModal");
  const titleEl = document.getElementById("modalVideoTitle");
  const metaEl = document.getElementById("modalVideoMeta");
  const linkEl = document.getElementById("modalBiliLink");
  const coverWrap = document.getElementById("modalCoverWrap");
  const coverImg = document.getElementById("modalVideoCover");
  const chartEl = document.getElementById("modalVideoChart");
  const playChartEl = document.getElementById("modalVideoPlayChart");
  if (!modal || !chartEl || !playChartEl) return;

  const video = (state.videos || []).find((v) => v.bvid === bvid);
  const resolvedTitle = video?.title || fallbackTitle || bvid;

  state.modalBvid = bvid;
  state.modalTitle = resolvedTitle;
  state.modalHours = Number(state.hours ?? 24);
  state.modalPoints = null;
  state.modalBenchHours = null;
  state.modalBenchPayload = null;
  const openedPub = Number(video?.pubdate || 0);
  const openedAgeH = openedPub > 0 ? Math.max(0, (Date.now() / 1000 - openedPub) / 3600) : 48;
  state.modalCurveHorizon = openedAgeH > 0 && openedAgeH < 18 ? 24 : 48;
  renderModalBenchmarkHeader(null);
  renderModalBenchmarkLegend(null);
  renderModalBenchmarkRail(null);
  syncModalBenchmarkControls(null);

  if (titleEl) titleEl.textContent = resolvedTitle;
  if (metaEl) {
    const zone = formatVideoZone(video);
    const partInfo = video ? `${Number(video.cid_count || 1)}集 · ${fmtDuration(video.duration)}` : "单视频监控";
    const metaParts = [];
    if (zone.hasZone) metaParts.push(zone.fullLabel);
    metaParts.push(bvid, partInfo);
    if (state.demoMode) metaParts.push("示例数据");
    metaEl.textContent = metaParts.join(" · ");
  }
  if (linkEl) {
    linkEl.href = `https://www.bilibili.com/video/${encodeURIComponent(bvid)}`;
  }
  if (coverWrap && coverImg) {
    const rawPic = safeUrl(video?.pic, { allowDataSvg: true });
    coverImg.dataset.origSrc = rawPic ? upgradeBiliHttps(rawPic) : "";
    delete coverImg.dataset.retriedOrig;
    coverImg.src = resolveCoverSrc(rawPic, bvid, { width: 480, height: 300 });
    attachCoverFallback(coverImg, bvid);
    coverWrap.classList.remove("hidden");
  }

  updateModalStatsFromVideoAndPoints(bvid, null);

  if (!modal.open) {
    if (typeof modal.showModal === "function") {
      try {
        modal.showModal();
      } catch {
        modal.setAttribute("open", "");
      }
    } else {
      modal.setAttribute("open", "");
    }
  }

  syncModalRangeControls({ immediate: true });
  requestAnimationFrame(() => syncModalRangeControls({ immediate: true }));

  if (state.demoMode) {
    await Promise.all([
      loadVideoModalSeries(bvid, state.modalHours, { animate: true }),
      loadVideoLaunchBenchmark(bvid, null, { silent: false }),
    ]);
    return;
  }

  // Fast 1-RTT combined detail path (reuses pointerdown detail prefetch if matching)
  const targetHours = Math.max(0, Math.round(Number(state.modalHours ?? 24)));
  const cachedHist = getCachedVideoHistory(bvid, targetHours, { allowStale: true });
  const uid = getVideoHistoryCacheUid(bvid);
  const currentStamp = getUidCacheStamp(uid);
  const benchKey = `bench::${bvid}::auto`;
  const cachedBench = getCachedLaunchBenchmark(benchKey);
  const nowMs = Date.now();
  const benchFresh =
    Boolean(cachedBench) &&
    cachedBench.stamp === currentStamp &&
    nowMs - cachedBench.fetchedAt < VIDEO_BENCH_CACHE_FRESH_MS;

  const histReqId = ++state.modalReqSeq;
  const benchReqId = ++state.modalBenchReqSeq;
  clearModalLoadingTimer();
  if (state.modalAbortController) {
    state.modalAbortController.abort();
    state.modalAbortController = null;
  }
  if (state.modalBenchAbortController) {
    state.modalBenchAbortController.abort();
    state.modalBenchAbortController = null;
  }

  if (cachedHist?.isFresh && benchFresh) {
    state.modalPoints = cachedHist.series;
    updateModalStatsFromVideoAndPoints(bvid, cachedHist.series);
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && histReqId === state.modalReqSeq) {
        renderModalCharts(cachedHist.series, false);
      }
      if (state.modalBvid === bvid && benchReqId === state.modalBenchReqSeq) {
        paintModalBenchmarkPayload(cachedBench.payload);
      }
    });
    return;
  }

  // Paint any available stale cache immediately while revalidating in 1 single HTTP request
  let paintedHist = false;
  if (cachedHist) {
    paintedHist = true;
    state.modalPoints = cachedHist.series;
    updateModalStatsFromVideoAndPoints(bvid, cachedHist.series);
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && histReqId === state.modalReqSeq) {
        renderModalCharts(cachedHist.series, false);
      }
    });
  }
  let paintedBench = false;
  if (cachedBench && nowMs - cachedBench.fetchedAt < VIDEO_BENCH_CACHE_STALE_MS) {
    paintedBench = true;
    requestAnimationFrame(() => {
      if (state.modalBvid === bvid && benchReqId === state.modalBenchReqSeq) {
        paintModalBenchmarkPayload(cachedBench.payload);
      }
    });
  }

  if (!paintedHist) {
    clearChartsInGroup("video-modal");
    state.modalLoadingTimer = setTimeout(() => {
      state.modalLoadingTimer = null;
      if (state.modalBvid === bvid && histReqId === state.modalReqSeq) {
        setModalChartsPlaceholder("正在拉取视频趋势与每小时增量采样序列...");
      }
    }, VIDEO_MODAL_LOADING_DELAY_MS);
  }
  if (!paintedBench) {
    const benchChartEl = document.getElementById("modalBenchmarkChart");
    if (benchChartEl) {
      clearLaunchBenchmarkChart(benchChartEl);
      benchChartEl.innerHTML = '<div class="chart-empty mono">正在计算同龄起量对标位置…</div>';
    }
  }

  let reusedDetail = null;
  if (
    state.videoDetailPrefetch &&
    state.videoDetailPrefetch.bvid === bvid &&
    state.videoDetailPrefetch.hours === targetHours
  ) {
    reusedDetail = state.videoDetailPrefetch;
    state.videoDetailPrefetch = null;
  } else if (state.videoDetailPrefetch) {
    state.videoDetailPrefetch.controller?.abort();
    state.videoDetailPrefetch = null;
  }

  let activeController = reusedDetail ? reusedDetail.controller : new AbortController();
  state.modalAbortController = activeController;
  state.modalBenchAbortController = activeController;

  try {
    let detail = reusedDetail ? await reusedDetail.promise : null;
    if (!detail && !activeController.signal.aborted) {
      activeController = new AbortController();
      state.modalAbortController = activeController;
      state.modalBenchAbortController = activeController;
      detail = await fetchVideoDetailPayload(bvid, targetHours, {
        includeBenchmark: !benchFresh,
        signal: activeController.signal,
      });
    }
    if (state.modalBvid !== bvid) return;
    clearModalLoadingTimer();
    if (detail && histReqId === state.modalReqSeq) {
      const series = detail.histEntry?.series || buildModalSeriesFromHistory([]);
      state.modalPoints = series;
      updateModalStatsFromVideoAndPoints(bvid, series);
      requestAnimationFrame(() => {
        if (state.modalBvid === bvid && histReqId === state.modalReqSeq) {
          renderModalCharts(series, !paintedHist);
        }
      });
    }
    if (detail?.benchmark && benchReqId === state.modalBenchReqSeq) {
      requestAnimationFrame(() => {
        if (state.modalBvid === bvid && benchReqId === state.modalBenchReqSeq) {
          paintModalBenchmarkPayload(detail.benchmark);
        }
      });
    } else if (!benchFresh && !paintedBench && benchReqId === state.modalBenchReqSeq) {
      const benchChartEl = document.getElementById("modalBenchmarkChart");
      if (benchChartEl) {
        benchChartEl.innerHTML = '<div class="chart-empty mono">暂无同龄起量对标数据</div>';
      }
    }
  } catch (err) {
    clearModalLoadingTimer();
    if (isAbortError(err)) return;
    if (!paintedHist && state.modalBvid === bvid && histReqId === state.modalReqSeq) {
      setModalChartsPlaceholder(`波形拉取失败: ${err.message}`);
    }
    if (!paintedBench && state.modalBvid === bvid && benchReqId === state.modalBenchReqSeq) {
      const benchChartEl = document.getElementById("modalBenchmarkChart");
      if (benchChartEl) {
        benchChartEl.innerHTML = `<div class="chart-empty mono">起量对标加载失败: ${escapeHtml(err.message)}</div>`;
      }
    }
  } finally {
    if (state.modalAbortController === activeController) {
      state.modalAbortController = null;
    }
    if (state.modalBenchAbortController === activeController) {
      state.modalBenchAbortController = null;
    }
  }
}

function closeVideoModal() {
  state.modalReqSeq += 1;
  state.modalBenchReqSeq += 1;
  clearModalLoadingTimer();
  if (state.modalAbortController) {
    state.modalAbortController.abort();
    state.modalAbortController = null;
  }
  if (state.modalBenchAbortController) {
    state.modalBenchAbortController.abort();
    state.modalBenchAbortController = null;
  }
  const modal = document.getElementById("videoModal");
  if (modal && modal.open) {
    if (typeof modal.close === "function") {
      modal.close();
    } else {
      modal.removeAttribute("open");
    }
  }
  clearChartsInGroup("video-modal");
  clearLaunchBenchmarkChart(document.getElementById("modalBenchmarkChart"));
  renderModalBenchmarkRail(null);
  state.modalBvid = null;
  state.modalPoints = null;
  state.modalBenchPayload = null;
}

function syncAdminAuthState(adminAuth) {
  if (!adminAuth || typeof adminAuth !== "object") return;
  state.adminAuth = {
    enabled: Boolean(adminAuth.enabled),
    authenticated: adminAuth.authenticated !== false,
    source: String(adminAuth.source || "none"),
  };
  syncAdminAuthControls();
}

function setPasswordFieldVisibility(inputEl, toggleBtn, visible) {
  if (!inputEl || !toggleBtn) return;
  inputEl.type = visible ? "text" : "password";
  toggleBtn.setAttribute("aria-pressed", visible ? "true" : "false");
  toggleBtn.setAttribute("aria-label", visible ? "隐藏密码" : "显示密码");
  toggleBtn.querySelector(".icon-eye")?.classList.toggle("hidden", visible);
  toggleBtn.querySelector(".icon-eye-off")?.classList.toggle("hidden", !visible);
}

function setupPasswordToggleButton(btnId, inputId) {
  const btn = document.getElementById(btnId);
  const input = document.getElementById(inputId);
  if (!btn || !input || btn.dataset.toggleBound === "1") return;
  btn.dataset.toggleBound = "1";
  btn.addEventListener("click", () => {
    const nextVisible = input.type === "password";
    setPasswordFieldVisibility(input, btn, nextVisible);
  });
}

function syncAdminAuthControls() {
  const { enabled, authenticated, source } = state.adminAuth;

  // Left sidebar lock status button
  const sidebarBtn = document.getElementById("btnSidebarLockAdmin");
  const sidebarLabel = document.getElementById("sidebarLockLabel");
  const iconLocked = document.getElementById("sidebarLockIconLocked");
  const iconUnlocked = document.getElementById("sidebarLockIconUnlocked");

  if (sidebarBtn) {
    sidebarBtn.classList.toggle("hidden", !enabled);
    sidebarBtn.classList.toggle("is-unlocked", enabled && authenticated);
    sidebarBtn.classList.toggle("is-locked", enabled && !authenticated);
    sidebarBtn.setAttribute(
      "title",
      authenticated ? "点击立即锁定管理员配置权限" : "点击验证管理员密码"
    );
  }
  if (sidebarLabel) {
    sidebarLabel.textContent = authenticated ? "已解锁 · 锁定" : "需密码验证";
  }
  if (iconLocked) iconLocked.classList.toggle("hidden", authenticated);
  if (iconUnlocked) iconUnlocked.classList.toggle("hidden", !authenticated);

  // Settings drawer admin password controls
  const badge = document.getElementById("adminPasswordStatusBadge");
  const pwInput = document.getElementById("inputAdminPassword");
  const pwToggle = document.getElementById("btnToggleSettingsAdminPassword");
  const clearBtn = document.getElementById("btnClearAdminPassword");
  const lockBtn = document.getElementById("btnLockAdmin");

  if (badge) {
    badge.classList.remove("set", "status-success", "status-warn", "warn");
    if (source === "env") {
      badge.textContent = "环境变量已启用";
      badge.classList.add("set", "status-success");
    } else if (source === "db") {
      badge.textContent = "已启用密码保护";
      badge.classList.add("set", "status-success");
    } else {
      badge.textContent = "未设置";
    }
  }

  if (pwInput) {
    const managedByEnv = source === "env";
    pwInput.disabled = managedByEnv;
    if (managedByEnv) {
      pwInput.value = "";
      pwInput.placeholder = "当前由环境变量 BILI_ADMIN_PASSWORD 托管";
    } else {
      pwInput.placeholder =
        source === "db"
          ? "留空保持当前密码；输入新密码以修改"
          : "输入新密码以启用；留空则不设密码";
    }
  }
  if (pwToggle) {
    pwToggle.disabled = source === "env";
  }
  if (clearBtn) {
    clearBtn.classList.toggle("hidden", source !== "db");
  }
  if (lockBtn) {
    lockBtn.classList.toggle("hidden", !(enabled && authenticated));
  }
}

function openAdminAuthModal() {
  const modal = document.getElementById("adminAuthModal");
  const input = document.getElementById("adminAuthInput");
  const toggleBtn = document.getElementById("btnToggleAdminAuthPassword");
  const errBox = document.getElementById("adminAuthErrorBox");
  if (!modal) return;

  if (input) {
    input.value = "";
    input.setCustomValidity("");
    input.setAttribute("aria-invalid", "false");
  }
  setPasswordFieldVisibility(input, toggleBtn, false);
  if (errBox) {
    errBox.classList.add("hidden");
    errBox.textContent = "";
  }

  showDialogModal(modal);
  requestAnimationFrame(() => input?.focus());
}

function closeAdminAuthModal({ clearPending = true } = {}) {
  if (clearPending) {
    state.pendingAdminAction = null;
  }
  closeDialogModal(document.getElementById("adminAuthModal"));
}

function ensureAdminAuthorized(actionLabel, onAuthorized = null) {
  if (!state.adminAuth.enabled || state.adminAuth.authenticated) {
    if (typeof onAuthorized === "function") {
      onAuthorized();
    }
    return true;
  }
  state.pendingAdminAction = {
    label: actionLabel || "管理配置",
    callback: typeof onAuthorized === "function" ? onAuthorized : null,
  };
  openAdminAuthModal(state.pendingAdminAction.label);
  return false;
}

async function lockAdminSession({ closeSettings = false } = {}) {
  try {
    const res = await apiFetch("/api/admin/logout", { method: "POST" });
    syncAdminAuthState(res);
    clearAllClientCaches();
    if (closeSettings) {
      closeSettingsModal();
    }
    closeEarningsModal();
    showToast("已锁定管理权限，下次配置需重新验证密码");
  } catch (err) {
    showToast(`锁定失败: ${err.message}`, "err");
  }
}

/* ---------- Personal Creator Earnings Modal (Owner Account Only) ---------- */

let earningsLoading = false;

function formatCurrencyYuan(amount) {
  const num = Number(amount || 0);
  if (!Number.isFinite(num)) return "¥0.00";
  return `¥${num.toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function formatRemainingWindow(seconds) {
  const sec = Math.max(0, Number(seconds || 0));
  if (sec <= 0) return "已结束";
  const days = Math.floor(sec / 86400);
  const hours = Math.floor((sec % 86400) / 3600);
  if (days >= 1) return `剩余 ${days} 天 ${hours} 小时`;
  const mins = Math.max(1, Math.floor((sec % 3600) / 60));
  return hours >= 1 ? `剩余 ${hours} 小时 ${mins} 分` : `剩余 ${mins} 分钟`;
}

function formatUnixDateShort(ts) {
  const n = Number(ts || 0);
  if (!Number.isFinite(n) || n <= 0) return "--";
  const d = new Date(n * 1000);
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${m}-${day} ${hh}:${mm}`;
}

function setEarningsStatus(message, tone = "info") {
  const box = document.getElementById("earningsStatusBox");
  if (!box) return;
  if (!message) {
    box.classList.add("hidden");
    box.classList.remove("ok", "fail", "is-ok", "is-err");
    box.textContent = "";
    return;
  }
  box.textContent = message;
  box.classList.remove("hidden", "ok", "fail", "is-ok", "is-err");
  if (tone === "err") {
    box.classList.add("fail", "is-err");
  } else if (tone === "ok") {
    box.classList.add("ok", "is-ok");
  }
}

function renderEarningsModal(data) {
  if (!data || typeof data !== "object") return;
  const period = data.period || {};
  const rules = data.rules || {};
  const summary = data.summary || {};
  const tiers = Array.isArray(data.tiers) ? data.tiers : [];
  const videos = Array.isArray(data.videos) ? data.videos : [];

  const startDate = String(period.start_date || "");
  const submissionEndDate = String(period.submission_end_date || period.end_date || "");
  const statsEndDate = String(period.stats_end_date || submissionEndDate);
  const hasSeparateStatsWindow = Boolean(statsEndDate && statsEndDate !== submissionEndDate);
  const statsGraceDays = Number(period.stats_grace_days || 0);

  const periodChip = document.getElementById("earningsPeriodChip");
  if (periodChip) {
    const startShort = startDate.slice(5).replace("-", ".");
    const endShort = submissionEndDate.slice(5).replace("-", ".");
    periodChip.textContent = hasSeparateStatsWindow
      ? `${period.short_name || "第一期"} · 投稿 ${startShort} — ${endShort}`
      : `${period.short_name || "第一期"} · ${startShort} — ${endShort}`;
    periodChip.title = `投稿窗口：${startDate} 00:00:00 至 ${submissionEndDate} 23:59:59`;
  }

  const statsChip = document.getElementById("earningsStatsChip");
  if (statsChip) {
    if (hasSeparateStatsWindow) {
      const statsShort = statsEndDate.slice(5).replace("-", ".");
      statsChip.textContent =
        statsGraceDays > 0
          ? `统计至 ${statsShort} (+${statsGraceDays}天)`
          : `统计至 ${statsShort}`;
      statsChip.title =
        statsGraceDays > 0
          ? `数据统计截止：${statsEndDate} 23:59:59（投稿截止后 +${statsGraceDays} 天定格）`
          : `数据统计截止：${statsEndDate} 23:59:59`;
      statsChip.classList.remove("hidden");
    } else {
      statsChip.classList.add("hidden");
    }
  }

  const statusChip = document.getElementById("earningsPeriodStatusChip");
  if (statusChip) {
    statusChip.classList.remove("status-success", "status-warn");
    if (period.status === "ended") {
      statusChip.textContent = period.frozen ? "已结期 · 已定格" : "已结期";
      statusChip.title = `数据统计已于 ${statsEndDate} 23:59:59 截止`;
    } else if (period.status === "counting") {
      const statsRem = period.stats_remaining_seconds ?? period.remaining_seconds;
      statusChip.textContent = `投稿已截止 · 数据统计${formatRemainingWindow(statsRem)}`;
      statusChip.title = `投稿已于 ${submissionEndDate} 23:59:59 截止，新稿不再计入；数据统计持续至 ${statsEndDate} 23:59:59`;
      statusChip.classList.add("status-warn");
    } else if (period.status === "upcoming") {
      statusChip.textContent = "未开始";
      statusChip.title = `活动将于 ${startDate} 00:00:00 开始`;
    } else {
      const subRem = period.submission_remaining_seconds ?? period.remaining_seconds;
      statusChip.textContent = hasSeparateStatsWindow
        ? `投稿中 · ${formatRemainingWindow(subRem)}`
        : `进行中 · ${formatRemainingWindow(subRem)}`;
      statusChip.title = hasSeparateStatsWindow
        ? `投稿截止：${submissionEndDate} 23:59:59；数据统计截止：${statsEndDate} 23:59:59`
        : `活动截止：${submissionEndDate} 23:59:59`;
      statusChip.classList.add("status-success");
    }
  }

  const periodTags =
    Array.isArray(period.tags) && period.tags.length > 0
      ? period.tags.map((t) => String(t || "").trim()).filter(Boolean)
      : [String(period.tag || "崩坏：因缘精灵创作者激励计划")];

  const tagPillsEl = document.getElementById("earningsTagPills");
  if (tagPillsEl) {
    tagPillsEl.innerHTML = periodTags
      .map((tag) => `<span class="earnings-tag-pill mono"># ${escapeHtml(tag)}</span>`)
      .join("");
  }

  const updatedMeta = document.getElementById("earningsUpdatedMeta");
  if (updatedMeta) {
    const timeStr = period.frozen && period.frozen_at
      ? `定格于 ${fmtTime(period.frozen_at)}`
      : data.computed_at
        ? `实时更新于 ${fmtTime(data.computed_at)}`
        : "实时统计";
    updatedMeta.textContent = timeStr;
  }

  const cpmChip = document.getElementById("earningsCurrentCpmChip");
  if (cpmChip) {
    cpmChip.textContent =
      Number(summary.current_cpm || 0) > 0
        ? `当前档 ¥${summary.current_cpm}/千播`
        : "已达 80 万封顶";
  }

  const estEl = document.getElementById("earningsEstPayout");
  if (estEl) estEl.textContent = formatCurrencyYuan(summary.estimated_payout);

  const capFill = document.getElementById("earningsCapBarFill");
  const capPct = document.getElementById("earningsCapPct");
  const pct = Math.max(0, Math.min(100, Number(summary.payout_progress_pct || 0)));
  if (capFill) capFill.style.width = `${pct}%`;
  if (capPct) capPct.textContent = `${pct.toFixed(1)}%`;

  const settledCard = document.querySelector(".earnings-hero-settled");
  const settledEl = document.getElementById("earningsSettledPayout");
  const settledChip = document.getElementById("earningsSettledChip");
  const blockersList = document.getElementById("earningsBlockersList");
  const isReady = Boolean(summary.is_settled_ready);

  if (settledCard) settledCard.classList.toggle("is-locked", !isReady);
  if (settledEl) settledEl.textContent = formatCurrencyYuan(summary.settled_payout);
  if (settledChip) {
    settledChip.classList.remove("status-success", "status-warn");
    if (isReady) {
      settledChip.textContent = `已达标 · 解锁第 ${summary.unlocked_tier_index} 档`;
      settledChip.classList.add("status-success");
    } else {
      settledChip.textContent = "待满足门槛";
      settledChip.classList.add("status-warn");
    }
  }
  if (blockersList) {
    const blockers = Array.isArray(summary.blockers) ? summary.blockers : [];
    if (blockers.length === 0) {
      blockersList.classList.add("is-ready");
      blockersList.innerHTML = `<li>✓ 稿件数量与 TOP10 均赞已达当前播放档位要求，按阶梯全额计入</li>`;
    } else {
      blockersList.classList.remove("is-ready");
      blockersList.innerHTML = blockers.map((b) => `<li>${escapeHtml(b)}</li>`).join("");
    }
  }

  // 4-cell KPI Strip
  const minVideos = Number(rules.min_qualified_videos || 8);
  const minPlay = Number(rules.min_video_play || 3000);
  const qualEl = document.getElementById("earningsQualifiedCount");
  const qualSub = document.getElementById("earningsQualifiedSub");
  if (qualEl) {
    qualEl.textContent = `${summary.qualified_video_count ?? 0} / ${minVideos} 条`;
    qualEl.classList.toggle("is-ok", Boolean(summary.meets_video_count));
  }
  if (qualSub) {
    qualSub.textContent = `单条 ≥ ${minPlay.toLocaleString("zh-CN")} 播放计入 · 带标签共 ${summary.matched_video_count ?? 0} 条`;
  }

  const playEl = document.getElementById("earningsTotalPlay");
  const playSub = document.getElementById("earningsTotalPlaySub");
  if (playEl) playEl.textContent = fmtCompact(summary.total_play ?? 0);
  if (playSub) {
    const extraPending = Math.max(0, Number(summary.all_matched_play || 0) - Number(summary.total_play || 0));
    playSub.textContent =
      extraPending > 0
        ? `计费上限 80 万 · 待达标稿件另有 ${fmtCompact(extraPending)} 播`
        : `计费上限 80 万播放（已计 ${fmtCompact(summary.billable_play ?? 0)}）`;
  }

  const avgLikesEl = document.getElementById("earningsAvgLikes");
  const avgLikesSub = document.getElementById("earningsAvgLikesSub");
  if (avgLikesEl) {
    avgLikesEl.textContent = Number(summary.avg_top10_likes || 0).toLocaleString("zh-CN", {
      maximumFractionDigits: 1,
    });
    avgLikesEl.classList.toggle("is-ok", Boolean(summary.meets_min_avg_likes));
  }
  if (avgLikesSub) {
    const sampleSize = Number(summary.top_likes_sample_size || 0);
    const tierNote =
      Number(summary.unlocked_tier_index || 0) > 0
        ? `已解锁至第 ${summary.unlocked_tier_index} 档`
        : "未达第 1 档(1,000)";
    avgLikesSub.textContent =
      sampleSize > 0
        ? `取前 ${sampleSize} 条有效稿件均值 · ${tierNote}`
        : "暂无有效计入稿件";
  }

  const engEl = document.getElementById("earningsEngagement");
  const engSub = document.getElementById("earningsEngagementSub");
  if (engEl) engEl.textContent = `${Number(summary.engagement_rate || 0).toFixed(2)}%`;
  if (engSub) {
    engSub.textContent = `仅参考 · 评/赞 ${Number(summary.reply_to_like_rate || 0).toFixed(2)}%（赞 ${fmtCompact(summary.total_like ?? 0)} / 评 ${fmtCompact(summary.total_reply ?? 0)}）`;
  }

  // 3-Tier CPM Breakdown
  const tiersGrid = document.getElementById("earningsTiersGrid");
  if (tiersGrid) {
    tiersGrid.innerHTML = tiers
      .map((t) => {
        const rangeText = `${(Number(t.play_start) / 10000).toFixed(0)}万 — ${(Number(t.play_end) / 10000).toFixed(0)}万播放`;
        const likesTag = t.likes_unlocked
          ? `<span class="earnings-badge earnings-badge-ok mono">均赞 ≥${Number(t.min_avg_likes).toLocaleString("zh-CN")} ✓</span>`
          : `<span class="earnings-badge earnings-badge-pending mono">需均赞 ≥${Number(t.min_avg_likes).toLocaleString("zh-CN")}</span>`;
        const cardCls = [
          "earnings-tier-card",
          t.likes_unlocked ? "is-unlocked" : "",
          Number(t.counted_play || 0) > 0 ? "is-active" : "",
        ]
          .filter(Boolean)
          .join(" ");
        return `
          <div class="${cardCls}">
            <div class="earnings-tier-head">
              <strong>${escapeHtml(t.label)}</strong>
              <span class="earnings-tier-cpm mono">¥${escapeHtml(String(t.cpm))}/千播</span>
            </div>
            <div class="earnings-tier-range mono">${escapeHtml(rangeText)}</div>
            <div class="earnings-tier-bar">
              <div class="earnings-tier-bar-fill" style="width:${Math.max(0, Math.min(100, Number(t.progress_pct || 0)))}%"></div>
            </div>
            <div class="earnings-tier-foot mono">
              <span class="muted">已计 ${fmtCompact(t.counted_play ?? 0)}</span>
              <span class="earnings-tier-payout">${formatCurrencyYuan(t.payout)} / ¥${Number(t.max_segment_payout).toLocaleString("zh-CN")}</span>
            </div>
            <div>${likesTag}</div>
          </div>
        `;
      })
      .join("");
  }

  // Matched Videos List
  const videosCountChip = document.getElementById("earningsVideosCountChip");
  if (videosCountChip) {
    videosCountChip.textContent = `已计入 ${summary.qualified_video_count ?? 0} · 待达标 ${summary.pending_video_count ?? 0}`;
  }

  const listEl = document.getElementById("earningsVideosList");
  if (listEl) {
    if (!videos.length) {
      const unsyncedNote =
        Number(summary.tags_unsynced_count || 0) > 0
          ? `（当前有 ${summary.tags_unsynced_count} 条活动期稿件尚未拉取标签，可点击右上角「立即同步」）`
          : "";
      const tagLabels = periodTags.map((t) => `「${t}」`).join(" / ");
      listEl.innerHTML = `<div class="chart-empty mono">暂未检测到活动期内带${escapeHtml(tagLabels)}标签的稿件${escapeHtml(unsyncedNote)}</div>`;
    } else {
      listEl.innerHTML = videos
        .map((v) => {
          const bvid = String(v.bvid || "");
          const href = `https://www.bilibili.com/video/${encodeURIComponent(bvid)}`;
          const pic = safeUrl(v.pic, { allowDataSvg: true });
          const statusBadge = v.qualified
            ? `<span class="earnings-badge earnings-badge-ok mono">已计入</span>`
            : `<span class="earnings-badge earnings-badge-pending mono">待达标 · 差 ${Number(v.plays_to_qualify || 0).toLocaleString("zh-CN")} 播</span>`;
          const topBadge = v.in_top10_likes
            ? `<span class="earnings-badge earnings-badge-top mono">TOP10赞</span>`
            : "";
          const shareHtml = v.qualified
            ? `<span class="earnings-video-share mono">预估占比 ${formatCurrencyYuan(v.allocated_estimated_payout)}</span>`
            : `<span class="muted mono">未满 3,000 播暂不计费</span>`;
          return `
            <article class="earnings-video-row${v.qualified ? "" : " is-pending"}">
              <a class="earnings-video-thumb" href="${href}" target="_blank" rel="noopener noreferrer">
                ${pic ? `<img src="${escapeHtml(pic)}" referrerpolicy="no-referrer" loading="lazy" alt="" />` : ""}
              </a>
              <div class="earnings-video-main">
                <a class="earnings-video-title" href="${href}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(v.title || bvid)}">${escapeHtml(v.title || bvid)}</a>
                <div class="earnings-video-meta mono">
                  ${statusBadge}
                  ${topBadge}
                  <a class="bvid-link bvid-pill" href="${href}" target="_blank" rel="noopener noreferrer">${escapeHtml(bvid)}</a>
                  <span class="muted">发布 ${escapeHtml(formatUnixDateShort(v.pubdate))}</span>
                  <span class="muted">赞 ${fmtCompact(v.like_count ?? 0)}</span>
                  <span class="muted">评 ${fmtCompact(v.reply_count ?? 0)}</span>
                </div>
              </div>
              <div class="earnings-video-metrics">
                <span class="earnings-video-play mono">${fmtCompact(v.play_count ?? 0)} 播</span>
                ${shareHtml}
              </div>
            </article>
          `;
        })
        .join("");
    }
  }
}

async function loadPersonalEarnings({ refresh = false } = {}) {
  if (earningsLoading) return;
  earningsLoading = true;
  const refreshBtn = document.getElementById("btnRefreshEarnings");
  const refreshLabel = document.getElementById("btnRefreshEarningsLabel");
  if (refreshBtn) refreshBtn.disabled = true;
  if (refreshLabel) refreshLabel.textContent = refresh ? "同步中…" : "加载中…";

  if (refresh) {
    setEarningsStatus("正在从 B站同步活动期投稿标签与实时播放点赞数据…");
  } else {
    setEarningsStatus("");
  }

  try {
    const query = `uid=${encodeURIComponent(PERSONAL_EARNINGS_UID)}&period=${encodeURIComponent(PERSONAL_EARNINGS_DEFAULT_PERIOD)}`;
    const data = refresh
      ? await apiFetch(`/api/earnings/refresh?${query}`, { method: "POST", timeoutMs: 30000 })
      : await apiFetch(`/api/earnings?${query}`, { timeoutMs: 25000 });
    renderEarningsModal(data);
    if (refresh) {
      const synced = Number(data?.sync_info?.synced_count || 0);
      const errs = Array.isArray(data?.sync_info?.errors) ? data.sync_info.errors : [];
      if (data?.sync_info?.skipped_frozen) {
        setEarningsStatus("本期数据统计已截止并定格，当前展示最终结算快照", "ok");
      } else if (errs.length > 0) {
        setEarningsStatus(`已同步 ${synced} 条视频，部分请求失败：${errs[0]}`, "err");
      } else {
        setEarningsStatus(`同步完成，已更新 ${synced} 条活动期稿件数据`, "ok");
      }
    } else {
      setEarningsStatus("");
    }
  } catch (err) {
    if (err.status === 401) {
      closeEarningsModal();
      ensureAdminAuthorized("查看个人收益统计", () => openEarningsModal());
      return;
    }
    setEarningsStatus(`获取个人收益失败：${err.message}`, "err");
  } finally {
    earningsLoading = false;
    if (refreshBtn) refreshBtn.disabled = false;
    if (refreshLabel) refreshLabel.textContent = "立即同步";
  }
}

function openEarningsModal() {
  const modal = document.getElementById("earningsModal");
  if (!modal) return;
  showDialogModal(modal);
  loadPersonalEarnings({ refresh: false });
}

function closeEarningsModal() {
  closeDialogModal(document.getElementById("earningsModal"));
}

/* ---------- Settings Slide-Over Modal & Form ---------- */

function openSettingsModal({ focusUid = false } = {}) {
  const modal = document.getElementById("settingsModal");
  if (!modal) return;
  loadSettings();
  if (!modal.open) {
    if (typeof modal.showModal === "function") {
      try {
        modal.showModal();
      } catch {
        modal.setAttribute("open", "");
      }
    } else {
      modal.setAttribute("open", "");
    }
  }
  if (focusUid) {
    requestAnimationFrame(() => document.getElementById("inputUid")?.focus());
  }
}

function closeSettingsModal() {
  state.settingsReqSeq += 1;
  if (state.settingsAbortController) {
    state.settingsAbortController.abort();
    state.settingsAbortController = null;
  }
  const modal = document.getElementById("settingsModal");
  if (modal && modal.open) {
    if (typeof modal.close === "function") {
      modal.close();
    } else {
      modal.removeAttribute("open");
    }
  }
}

function showDialogModal(modal) {
  if (!modal) return;
  if (!modal.open) {
    if (typeof modal.showModal === "function") {
      try {
        modal.showModal();
      } catch {
        modal.setAttribute("open", "");
      }
    } else {
      modal.setAttribute("open", "");
    }
  }
}

function closeDialogModal(modal) {
  if (modal && modal.open) {
    if (typeof modal.close === "function") {
      modal.close();
    } else {
      modal.removeAttribute("open");
    }
  }
}

function populateSettingsForm(settings, { preserveActiveUid = false } = {}) {
  if (!settings) return;
  state.backendSettings = settings;
  const settingsUid = String(settings.uid || "").trim();
  if (!preserveActiveUid) {
    state.backendUid = settingsUid;
    if (state.backendUid) {
      state.activeUid = state.backendUid;
    }
  }

  const uidEl = document.getElementById("inputUid");
  const intervalEl = document.getElementById("inputInterval");
  const syncEl = document.getElementById("inputVideoSync");
  const delayEl = document.getElementById("inputDelay");
  const enabledEl = document.getElementById("inputEnabled");
  const cookieEl = document.getElementById("inputCookie");
  const adminPwEl = document.getElementById("inputAdminPassword");
  const adminPwToggle = document.getElementById("btnToggleSettingsAdminPassword");
  const badge = document.getElementById("cookieStatusBadge");

  if (uidEl) {
    uidEl.value = state.demoMode
      ? settings.uid || ""
      : preserveActiveUid
        ? state.activeUid || settings.uid || ""
        : settings.uid || "";
    uidEl.setCustomValidity("");
    uidEl.setAttribute("aria-invalid", "false");
  }
  if (intervalEl) intervalEl.value = settings.interval_minutes ?? 5;
  if (syncEl) syncEl.value = settings.video_sync_interval_minutes ?? 30;
  if (delayEl) delayEl.value = settings.request_delay_ms ?? 200;
  if (enabledEl) enabledEl.checked = Boolean(settings.enabled);
  if (cookieEl) cookieEl.value = "";
  if (adminPwEl) {
    adminPwEl.value = "";
    adminPwEl.setCustomValidity("");
    adminPwEl.setAttribute("aria-invalid", "false");
  }
  setPasswordFieldVisibility(adminPwEl, adminPwToggle, false);

  if (settings.admin_auth) {
    syncAdminAuthState(settings.admin_auth);
  } else {
    syncAdminAuthControls();
  }

  if (badge) {
    if (settings.has_cookie) {
      badge.textContent = `已配置 · ${settings.cookie_preview}`;
      badge.classList.add("set", "status-success");
    } else {
      badge.textContent = "未配置";
      badge.classList.remove("set", "status-success");
    }
  }
}

/* ---------- Account Add/Edit & Delete Confirmation Modals ---------- */

function openAccountModal({ mode = "add", uid = "" } = {}) {
  const modal = document.getElementById("accountModal");
  const kicker = document.getElementById("accountModalKicker");
  const title = document.getElementById("accountModalTitle");
  const uidEl = document.getElementById("accountInputUid");
  const enabledEl = document.getElementById("accountInputEnabled");
  const saveBtn = document.getElementById("btnAccountSave");
  const testBox = document.getElementById("accountTestResultBox");
  if (!modal) return;

  state.accountModalMode = mode === "edit" ? "edit" : "add";
  state.accountModalUid = String(uid || "").trim();

  if (testBox) {
    testBox.className = "test-result hidden";
    testBox.textContent = "";
  }

  const targetAcc =
    state.accountModalMode === "edit"
      ? (state.accounts || []).find((a) => a.uid === state.accountModalUid)
      : null;

  if (state.accountModalMode === "edit" && targetAcc) {
    if (kicker) kicker.textContent = "编辑监控频道";
    if (title) title.textContent = `配置账号 · ${targetAcc.account_name || targetAcc.uid}`;
    if (uidEl) {
      uidEl.value = targetAcc.uid;
      uidEl.readOnly = true;
      uidEl.setCustomValidity("");
      uidEl.setAttribute("aria-invalid", "false");
    }
    if (enabledEl) enabledEl.checked = Boolean(targetAcc.enabled);
    if (saveBtn) saveBtn.textContent = "保存配置";
  } else {
    state.accountModalMode = "add";
    state.accountModalUid = "";
    if (kicker) kicker.textContent = "新增监控频道";
    if (title) title.textContent = "添加监控账号";
    if (uidEl) {
      uidEl.value = "";
      uidEl.readOnly = false;
      uidEl.setCustomValidity("");
      uidEl.setAttribute("aria-invalid", "false");
    }
    if (enabledEl) enabledEl.checked = true;
    if (saveBtn) saveBtn.textContent = "添加并监控";
  }

  showDialogModal(modal);
  requestAnimationFrame(() => {
    if (state.accountModalMode === "add") {
      uidEl?.focus();
    } else {
      enabledEl?.focus();
    }
  });
}

function closeAccountModal() {
  closeDialogModal(document.getElementById("accountModal"));
}

function openDeleteAccountModal(uid) {
  const modal = document.getElementById("confirmDeleteModal");
  const msgEl = document.getElementById("confirmDeleteMessage");
  const checkEl = document.getElementById("deleteDataCheckbox");
  if (!modal) return;

  const targetAcc = (state.accounts || []).find((a) => a.uid === uid);
  state.deleteTargetUid = uid;

  if (msgEl) {
    const label = targetAcc?.account_name
      ? `${targetAcc.account_name} (UID: ${uid})`
      : `账号 UID: ${uid}`;
    msgEl.textContent = `确定要从左侧监控列表中移除「${label}」吗？`;
  }
  if (checkEl) checkEl.checked = false;

  showDialogModal(modal);
}

function closeDeleteAccountModal() {
  closeDialogModal(document.getElementById("confirmDeleteModal"));
  state.deleteTargetUid = "";
}

/* ---------- Accessible Form Validation Wiring (modern-web-guidance: forms, accessible-error-announcement) ---------- */

function wireAccessibleForm(formId, fieldErrorSpecs, techInputIds = []) {
  const form = document.getElementById(formId);
  if (!form) return null;

  const errorAnnouncer = createVisuallyHiddenStatus("formErrorAnnouncer");
  let announceTimer = 0;
  const dirtyFields = new WeakMap();
  const flaggedFields = new WeakSet();
  const announcedFields = new WeakSet();

  techInputIds.forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.setAttribute("autocorrect", "off");
    el.setAttribute("autocapitalize", "none");
    el.setAttribute("spellcheck", "false");
  });

  const specByElement = new Map();

  for (const spec of fieldErrorSpecs) {
    const el = document.getElementById(spec.id);
    if (!el) continue;
    if (spec.pattern && !el.hasAttribute("pattern")) {
      el.setAttribute("pattern", spec.pattern);
    }
    el.dataset.error = spec.errId;
    el.setAttribute("aria-invalid", "false");

    let errNode = document.getElementById(spec.errId);
    if (!errNode && el.parentElement) {
      errNode = document.createElement("div");
      errNode.id = spec.errId;
      errNode.className = "field-error mono hidden";
      errNode.style.color = "var(--sig-danger)";
      errNode.style.fontSize = "12px";
      el.parentElement.appendChild(errNode);
    }
    specByElement.set(el, { ...spec, errNode });
  }

  // Link error id in aria-describedby ONLY while shown so hidden text isn't read prematurely
  const linkError = (el, shown) => {
    const errorId = el.dataset.error;
    if (!errorId) return;
    const ids = (el.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length > 0) {
      el.setAttribute("aria-describedby", ids.join(" "));
    } else {
      el.removeAttribute("aria-describedby");
    }
  };

  const evaluateCustomConstraint = (el) => {
    const spec = specByElement.get(el);
    if (!spec || !spec.customValidity) return;
    const msg = spec.getMessage(el);
    el.setCustomValidity(msg);
  };

  const syncFieldState = (el, { forceShow = false, announce = false } = {}) => {
    const spec = specByElement.get(el);
    if (!spec) return true;

    evaluateCustomConstraint(el);
    const meta = dirtyFields.get(el) || { edited: false, blurred: false };
    const supportsUserInvalid =
      typeof CSS !== "undefined" &&
      typeof CSS.supports === "function" &&
      CSS.supports("selector(:user-invalid)");

    const shouldReflectError =
      forceShow ||
      (meta.edited && meta.blurred) ||
      (supportsUserInvalid && el.matches(":user-invalid"));

    const isInvalid = !el.validity.valid && shouldReflectError;
    const errMsg = !el.validity.valid ? spec.getMessage(el) || el.validationMessage : "";

    if (isInvalid) {
      el.setAttribute("aria-invalid", "true");
      el.classList.add("user-invalid-fallback");
      if (spec.errNode) {
        spec.errNode.textContent = `输入有误：${errMsg}`;
        spec.errNode.classList.remove("hidden");
      }
      linkError(el, true);
      flaggedFields.add(el);

      if (announce && !announcedFields.has(el)) {
        announcedFields.add(el);
        clearTimeout(announceTimer);
        errorAnnouncer.textContent = "";
        announceTimer = window.setTimeout(() => {
          errorAnnouncer.textContent = errMsg;
        }, 500);
      }
    } else if (flaggedFields.has(el) || el.validity.valid) {
      el.setAttribute("aria-invalid", "false");
      el.classList.remove("user-invalid-fallback");
      if (spec.errNode) {
        spec.errNode.textContent = "";
        spec.errNode.classList.add("hidden");
      }
      linkError(el, false);
      flaggedFields.delete(el);
      announcedFields.delete(el);
    }

    return el.validity.valid;
  };

  form.addEventListener("input", (ev) => {
    const el = ev.target;
    if (!specByElement.has(el)) return;
    const meta = dirtyFields.get(el) || { edited: false, blurred: false };
    meta.edited = true;
    dirtyFields.set(el, meta);

    if (specByElement.get(el)?.customValidity) {
      el.setCustomValidity("");
    }
    evaluateCustomConstraint(el);
    if (el.validity.valid || flaggedFields.has(el)) {
      syncFieldState(el, { forceShow: false, announce: false });
    }
  });

  form.addEventListener(
    "blur",
    (ev) => {
      const el = ev.target;
      if (!specByElement.has(el)) return;
      const meta = dirtyFields.get(el) || { edited: false, blurred: false };
      meta.blurred = true;
      dirtyFields.set(el, meta);
      if (meta.edited) {
        syncFieldState(el, { forceShow: true, announce: true });
      }
    },
    true
  );

  form.addEventListener(
    "invalid",
    (ev) => {
      const el = ev.target;
      if (!specByElement.has(el)) return;
      announcedFields.add(el);
      dirtyFields.set(el, { edited: true, blurred: true });
      syncFieldState(el, { forceShow: true, announce: false });
    },
    true
  );

  return {
    validateAllForSubmit() {
      let firstInvalid = null;
      for (const el of specByElement.keys()) {
        dirtyFields.set(el, { edited: true, blurred: true });
        const valid = syncFieldState(el, { forceShow: true, announce: false });
        if (!valid && !firstInvalid) {
          firstInvalid = el;
        }
      }
      if (firstInvalid) {
        firstInvalid.focus();
        return false;
      }
      return true;
    },
    resetValidation() {
      for (const [el, spec] of specByElement.entries()) {
        dirtyFields.delete(el);
        flaggedFields.delete(el);
        announcedFields.delete(el);
        el.setCustomValidity("");
        el.setAttribute("aria-invalid", "false");
        el.classList.remove("user-invalid-fallback");
        if (spec.errNode) {
          spec.errNode.textContent = "";
          spec.errNode.classList.add("hidden");
        }
        linkError(el, false);
      }
    },
  };
}

function wireAccessibleSettingsForm() {
  const uidMsg = (el) => {
    const val = el.value.trim();
    if (!val) return "请填写 B站纯数字账号编号（例如：100001001）。";
    if (!/^\d+$/.test(val)) return "账号编号必须为纯数字，请移除空格或非数字字符。";
    return "";
  };

  return wireAccessibleForm(
    "settingsForm",
    [
      {
        id: "inputUid",
        errId: "err-inputUid",
        pattern: "\\d+",
        customValidity: true,
        getMessage: uidMsg,
      },
      {
        id: "inputInterval",
        errId: "err-inputInterval",
        getMessage: (el) =>
          el.validity.valid ? "" : "采集间隔需在 1 ~ 1440 分钟之间。",
      },
      {
        id: "inputVideoSync",
        errId: "err-inputVideoSync",
        getMessage: (el) =>
          el.validity.valid ? "" : "视频同步周期需在 5 ~ 1440 分钟之间。",
      },
      {
        id: "inputDelay",
        errId: "err-inputDelay",
        getMessage: (el) =>
          el.validity.valid ? "" : "单视频请求间隔需在 50 ~ 5000 毫秒之间。",
      },
    ],
    ["inputUid", "inputCookie"]
  );
}

function wireAccessibleAccountForm() {
  return wireAccessibleForm(
    "accountForm",
    [
      {
        id: "accountInputUid",
        errId: "err-accountInputUid",
        pattern: "\\d+",
        customValidity: true,
        getMessage: (el) => {
          const val = el.value.trim();
          if (!val) return "请填写 B站纯数字账号编号（例如：100001001）。";
          if (!/^\d+$/.test(val)) return "账号编号必须为纯数字，请移除空格或非数字字符。";
          return "";
        },
      },
    ],
    ["accountInputUid"]
  );
}

function wireAccessibleZoneLookupForm() {
  return wireAccessibleForm(
    "zoneLookupForm",
    [
      {
        id: "zoneLookupInput",
        errId: "zoneLookupFieldError",
        customValidity: true,
        getMessage: (el) => {
          const val = el.value.trim();
          if (!val) return "请输入 B站视频 BV 号、av 号或完整视频链接。";
          return "";
        },
      },
    ],
    ["zoneLookupInput"]
  );
}

/* ---------- Copy Button (modern-web-guidance: copy-button) ---------- */

const copyFeedbackTimers = new WeakMap();
let lastCopyAnnouncement = "";

function legacyCopyText(text) {
  const field = Object.assign(document.createElement("textarea"), { value: text });
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
  }
}

function reportCopyFeedback(button, ok) {
  if (!button) return;
  const tip = button.nextElementSibling;
  clearTimeout(copyFeedbackTimers.get(button));
  button.removeAttribute("data-copied");
  button.removeAttribute("data-failed");

  let message = ok ? "已复制" : "复制失败";
  if (message === lastCopyAnnouncement) {
    message += "\u00A0";
  }
  lastCopyAnnouncement = message;

  if (tip) tip.textContent = "";
  void button.offsetWidth;
  button.setAttribute(ok ? "data-copied" : "data-failed", "");
  if (tip) {
    requestAnimationFrame(() => {
      tip.textContent = message;
    });
  }
  copyFeedbackTimers.set(
    button,
    window.setTimeout(() => {
      button.removeAttribute("data-copied");
      button.removeAttribute("data-failed");
      if (tip) tip.textContent = "";
    }, 2000)
  );
}

async function copyFromTargetElement(button, target) {
  if (!button || !target) return;
  const text = target.matches("input, textarea")
    ? String(target.value || "").trim()
    : String(target.innerText || target.textContent || "").trim();
  if (!text || text === "--") return;

  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
    } else if (!legacyCopyText(text)) {
      throw new Error("Copy failed");
    }
    reportCopyFeedback(button, true);
  } catch {
    if (legacyCopyText(text)) {
      reportCopyFeedback(button, true);
    } else {
      reportCopyFeedback(button, false);
    }
  }
}

function wireCopyButtons() {
  if ("CommandEvent" in window) {
    document.addEventListener(
      "command",
      (ev) => {
        if (typeof ev.command === "string" && ev.command.startsWith("--copy")) {
          copyFromTargetElement(ev.source, ev.target);
        }
      },
      true
    );
  } else {
    document.addEventListener("click", (ev) => {
      if (!(ev.target instanceof Element)) return;
      const button = ev.target.closest('button[command^="--copy"]');
      if (!button) return;
      const targetId = button.getAttribute("commandfor");
      const target = targetId ? document.getElementById(targetId) : null;
      if (target) {
        copyFromTargetElement(button, target);
      }
    });
  }
}

/* ---------- Standalone One-Off Video Partition Lookup Modal ---------- */

function openZoneLookupModal(zoneLookupValidator) {
  const modal = document.getElementById("zoneLookupModal");
  const inputEl = document.getElementById("zoneLookupInput");
  if (!modal) return;

  if (inputEl && !inputEl.value.trim()) {
    zoneLookupValidator?.resetValidation();
  }
  showDialogModal(modal);
  requestAnimationFrame(() => {
    if (inputEl) {
      inputEl.focus();
      if (inputEl.value) {
        inputEl.select();
      }
    }
  });
}

function closeZoneLookupModal() {
  if (state.zoneLookupAbortController) {
    state.zoneLookupAbortController.abort();
    state.zoneLookupAbortController = null;
  }
  closeDialogModal(document.getElementById("zoneLookupModal"));
}

function resetZoneLookupView(
  zoneLookupValidator,
  { clearInput = true, focusInput = true } = {}
) {
  state.zoneLookupReqSeq += 1;
  if (state.zoneLookupAbortController) {
    state.zoneLookupAbortController.abort();
    state.zoneLookupAbortController = null;
  }

  const inputEl = document.getElementById("zoneLookupInput");
  const statusEl = document.getElementById("zoneLookupStatus");
  const resultEl = document.getElementById("zoneLookupResult");
  const formatsEl = document.getElementById("zoneLookupFormats");
  const submitBtn = document.getElementById("btnZoneLookupSubmit");

  if (clearInput && inputEl) {
    inputEl.value = "";
  }
  zoneLookupValidator?.resetValidation();

  if (statusEl) {
    statusEl.className = "test-result hidden";
    statusEl.textContent = "";
  }
  if (resultEl) {
    resultEl.classList.add("hidden");
  }
  if (formatsEl) {
    formatsEl.classList.remove("hidden");
  }
  if (submitBtn) {
    submitBtn.disabled = false;
    submitBtn.textContent = "查询分区";
  }
  if (focusInput && inputEl) {
    inputEl.focus();
  }
}

function renderZoneLookupResult(data) {
  const resultEl = document.getElementById("zoneLookupResult");
  if (!resultEl || !data) return;

  const zone = formatVideoZone(data);
  const primaryEl = document.getElementById("zoneLookupPrimary");
  const subEl = document.getElementById("zoneLookupSub");
  const versionChipEl = document.getElementById("zoneLookupVersionChip");
  const pathTextEl = document.getElementById("zoneLookupPathText");
  const idsEl = document.getElementById("zoneLookupIds");
  const legacyRowEl = document.getElementById("zoneLookupLegacyRow");
  const legacyTextEl = document.getElementById("zoneLookupLegacyText");

  if (primaryEl) primaryEl.textContent = zone.primary || "未分类";
  if (subEl) subEl.textContent = zone.sub || "未细分";

  if (versionChipEl) {
    if (zone.version === "v2") {
      versionChipEl.textContent = "V2 新版分区";
    } else if (zone.version === "v1") {
      versionChipEl.textContent = "V1 旧版分区";
    } else {
      versionChipEl.textContent = "未识别分区";
    }
  }

  if (pathTextEl) {
    pathTextEl.textContent = zone.fullLabel || "暂无分区信息";
  }

  if (idsEl) {
    const idParts = [];
    if (Number(data.tid_v2) > 0) idParts.push(`tid_v2: ${data.tid_v2}`);
    if (Number(data.tid) > 0) idParts.push(`tid: ${data.tid}`);
    idsEl.textContent = idParts.join(" · ");
  }

  const legacyPrimary = String(data.legacy_zone_primary || "").trim();
  const legacySub = String(data.legacy_zone_sub || "").trim();
  const legacyLabel =
    legacyPrimary && legacySub
      ? `${legacyPrimary} / ${legacySub}`
      : legacyPrimary || legacySub;
  if (legacyRowEl && legacyTextEl) {
    const showLegacy =
      zone.version === "v2" && Boolean(legacyLabel) && legacyLabel !== zone.fullLabel;
    legacyRowEl.classList.toggle("hidden", !showLegacy);
    if (showLegacy) {
      legacyTextEl.textContent =
        Number(data.tid) > 0 ? `${legacyLabel} (tid: ${data.tid})` : legacyLabel;
    }
  }

  const bvid = String(data.bvid || "").trim();
  const videoHref =
    safeUrl(data.url) ||
    (bvid
      ? `https://www.bilibili.com/video/${encodeURIComponent(bvid)}`
      : "https://www.bilibili.com");

  const coverEl = document.getElementById("zoneLookupCover");
  if (coverEl) {
    const fallbackLabel = bvid || String(data.aid || "");
    coverEl.dataset.fallbackLabel = fallbackLabel;
    if (coverEl.dataset.fallbackBound !== "1") {
      coverEl.dataset.fallbackBound = "1";
      coverEl.addEventListener("error", () => {
        const fallbackUri = buildFallbackCoverSvg(coverEl.dataset.fallbackLabel || "");
        if (coverEl.src !== fallbackUri) {
          coverEl.src = fallbackUri;
        }
      });
    }
    coverEl.src = resolveCoverSrc(data.pic, fallbackLabel);
    coverEl.alt = data.title || bvid || "视频封面";
  }

  const titleEl = document.getElementById("zoneLookupVideoTitle");
  if (titleEl) {
    titleEl.textContent = data.title || bvid || "--";
    titleEl.href = videoHref;
  }

  const bvidLinkEl = document.getElementById("zoneLookupBvidLink");
  if (bvidLinkEl) {
    bvidLinkEl.textContent = bvid || (data.aid ? `av${data.aid}` : "--");
    bvidLinkEl.href = videoHref;
  }

  const ownerLinkEl = document.getElementById("zoneLookupOwnerLink");
  if (ownerLinkEl) {
    const ownerName = String(data.owner_name || "").trim();
    const ownerMid = String(data.owner_mid || "").trim();
    ownerLinkEl.textContent = ownerName ? `UP主：${ownerName}` : "UP主：--";
    if (ownerMid) {
      ownerLinkEl.href = `https://space.bilibili.com/${encodeURIComponent(ownerMid)}`;
      ownerLinkEl.classList.remove("hidden");
    } else {
      ownerLinkEl.href = videoHref;
      ownerLinkEl.classList.toggle("hidden", !ownerName);
    }
  }

  const pubdateEl = document.getElementById("zoneLookupPubdate");
  if (pubdateEl) {
    pubdateEl.textContent = data.pubdate ? `发布 ${fmtEpochDate(data.pubdate)}` : "";
  }

  const durationEl = document.getElementById("zoneLookupDuration");
  if (durationEl) {
    durationEl.textContent = data.duration ? fmtDuration(data.duration) : "";
  }

  const statBindings = [
    ["zoneLookupPlay", data.play_count],
    ["zoneLookupLike", data.like_count],
    ["zoneLookupCoin", data.coin_count],
    ["zoneLookupFav", data.favorite_count],
  ];
  for (const [id, val] of statBindings) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.textContent = fmtCompact(val);
    el.title = fmtNumber(val);
  }

  const openBiliEl = document.getElementById("zoneLookupOpenBili");
  if (openBiliEl) {
    openBiliEl.href = videoHref;
  }

  const formatsEl = document.getElementById("zoneLookupFormats");
  if (formatsEl) {
    formatsEl.classList.add("hidden");
  }
  resultEl.classList.remove("hidden");
}

async function performZoneLookup(rawQuery) {
  const query = String(rawQuery || "").trim();
  const statusEl = document.getElementById("zoneLookupStatus");
  const resultEl = document.getElementById("zoneLookupResult");
  const formatsEl = document.getElementById("zoneLookupFormats");
  const submitBtn = document.getElementById("btnZoneLookupSubmit");

  if (state.zoneLookupAbortController) {
    state.zoneLookupAbortController.abort();
  }
  const controller = new AbortController();
  state.zoneLookupAbortController = controller;
  const reqSeq = ++state.zoneLookupReqSeq;

  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = "查询中...";
  }
  if (statusEl) {
    statusEl.className = "test-result";
    statusEl.textContent = "正在实时查询 B站视频分区信息...";
  }

  try {
    const data = await apiFetch(
      `/api/video-zone/lookup?q=${encodeURIComponent(query)}`,
      {
        timeoutMs: 15000,
        signal: controller.signal,
      }
    );
    if (reqSeq !== state.zoneLookupReqSeq) return;

    renderZoneLookupResult(data);
    const zone = formatVideoZone(data);
    if (statusEl) {
      statusEl.className = "test-result ok is-ok";
      statusEl.textContent = zone.hasZone
        ? `查询完成：${data.bvid || ""} 所属分区为「${zone.fullLabel}」`
        : `查询完成：已获取视频 ${data.bvid || ""}，但未返回分区标签`;
    }
  } catch (err) {
    if (err?.name === "AbortError" || reqSeq !== state.zoneLookupReqSeq) return;
    if (resultEl) {
      resultEl.classList.add("hidden");
    }
    if (formatsEl) {
      formatsEl.classList.remove("hidden");
    }
    if (statusEl) {
      statusEl.className = "test-result fail err is-err";
      statusEl.textContent = `查询失败：${err.message || "未知异常"}`;
    }
  } finally {
    if (state.zoneLookupAbortController === controller) {
      state.zoneLookupAbortController = null;
    }
    if (reqSeq === state.zoneLookupReqSeq && submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = "查询分区";
    }
  }
}

/* ---------- Data Loaders & Mutations ---------- */

async function fetchDashboardPayload({
  uid = "",
  hours = state.hours,
  includeAccounts = true,
  videoLimit = LEADERBOARD_PAGE_SIZE,
  maxPoints = DASHBOARD_CHART_MAX_POINTS,
  priority = undefined,
  signal = undefined,
} = {}) {
  const cleanUid = String(uid || "").trim();
  const normHours = Math.max(0, Math.round(Number(hours) || 0));
  const reqGlobalEpoch = state.globalCacheEpoch;
  const reqStamp = cleanUid ? getUidCacheStamp(cleanUid) : null;
  const params = new URLSearchParams({
    hours: String(normHours),
    max_points: String(maxPoints),
    include_accounts: includeAccounts ? "true" : "false",
  });
  if (cleanUid) {
    params.set("uid", cleanUid);
  }
  if (Number.isFinite(videoLimit) && videoLimit > 0) {
    params.set("video_limit", String(Math.round(videoLimit)));
  }
  if (normHours === 24) params.set("include_snapshot_total", "false");

  const data = await apiFetch(`/api/dashboard?${params.toString()}`, {
    timeoutMs: 25000,
    ...(signal ? { signal } : {}),
    ...(priority ? { priority } : {}),
  });

  const resolvedUid = String(data?.settings?.uid || cleanUid || "").trim();
  if (resolvedUid && !state.demoMode) {
    const isStampValid = cleanUid
      ? resolvedUid === cleanUid
        ? getUidCacheStamp(resolvedUid) === reqStamp
        : state.globalCacheEpoch === reqGlobalEpoch
      : state.globalCacheEpoch === reqGlobalEpoch;
    if (isStampValid) {
      const fetchedSnaps = Array.isArray(data?.snapshots) ? data.snapshots : [];
      cacheDashboardData(resolvedUid, data);
      cacheOverviewSnapshots(resolvedUid, normHours, fetchedSnaps, {
        downsampled: Boolean(data?.snapshots_downsampled),
      });
    }
  }
  return data;
}

// Both boards share the union of their top N. Omit the cap only past the API limit.
function leaderboardVideoLimit(nextLimit = 0) {
  const limit = Math.max(LEADERBOARD_PAGE_SIZE, state.onlineLimit, state.playsLimit, nextLimit);
  return limit <= LEADERBOARD_API_MAX ? limit : null;
}

async function expandLeaderboard(spec) {
  if (!spec) return;
  const prevLimit = Number(state[spec.limitKey] || LEADERBOARD_PAGE_SIZE);
  const nextLimit = prevLimit + LEADERBOARD_PAGE_SIZE;

  if (
    state.demoMode || state.allVideosLoaded || state.videos.length >= state.totalVideos ||
    nextLimit <= Math.max(state.onlineLimit, state.playsLimit)
  ) {
    state[spec.limitKey] = nextLimit;
    renderLeaderboardColumn(state.videos, spec);
    return;
  }

  const targetUid = String(state.activeUid || state.backendUid || "").trim();
  if (!targetUid) {
    state[spec.limitKey] = nextLimit;
    renderLeaderboardColumn(state.videos, spec);
    return;
  }

  cancelPendingVideoExpand();
  const controller = new AbortController();
  state.videosExpandAbortController = controller;

  const expandBtn = document.getElementById(spec.expandBtnId);
  const prevLabel = expandBtn?.textContent || "";
  if (expandBtn) {
    expandBtn.disabled = true;
    expandBtn.textContent = "正在加载更多视频...";
  }

  let committed = false;
  try {
    const params = new URLSearchParams({
      uid: targetUid,
      lightweight: "true",
    });
    const limit = leaderboardVideoLimit(nextLimit);
    if (limit !== null) params.set("top_limit", String(limit));
    const res = await apiFetch(`/api/videos?${params.toString()}`, {
      timeoutMs: 15000,
      signal: controller.signal,
    });
    if (state.demoMode) return;
    if (String(state.activeUid || state.backendUid || "").trim() !== targetUid) return;
    if (controller.signal.aborted || (res?.uid && String(res.uid) !== targetUid)) return;
    const videos = Array.isArray(res?.videos) ? res.videos : [];
    state[spec.limitKey] = nextLimit;
    state.videos = videos;
    state.totalVideos = Math.max(Number(res?.total_videos || 0), videos.length);
    state.allVideosLoaded = videos.length >= state.totalVideos;
    if (state.dashboard) {
      state.dashboard = {
        ...state.dashboard,
        top_videos: videos,
        total_videos: state.totalVideos,
      };
      cacheDashboardData(targetUid, state.dashboard);
    }
    committed = true;
    renderLeaderboards(state.videos);
  } catch (err) {
    if (isAbortError(err)) return;
    showToast(`加载更多视频失败: ${err.message}`, "err");
  } finally {
    if (expandBtn) {
      expandBtn.disabled = false;
      if (!committed && prevLabel) {
        expandBtn.textContent = prevLabel;
      }
    }
    if (state.videosExpandAbortController === controller) {
      state.videosExpandAbortController = null;
    }
  }
}

async function loadOverviewSnapshots(
  hours = state.hours,
  { animateCharts = true, uid = null } = {}
) {
  const targetHours = Math.max(0, Math.round(Number(hours) || 0));

  if (state.demoMode) {
    cancelPendingOverviewSnapshots();
    if (!demoMod) return [];
    const demoData = demoMod.getDemoDashboard(state, targetHours);
    if (state.dashboard) {
      state.dashboard = {
        ...state.dashboard,
        snapshots: demoData.snapshots || [],
      };
    } else {
      state.dashboard = demoData;
    }
    renderOverviewCharts(state.dashboard, animateCharts, {
      animateDuration: OVERVIEW_SWITCH_ANIM_MS,
    });
    return state.dashboard.snapshots;
  }

  const targetUid = String(uid !== null ? uid : state.activeUid || state.backendUid || "").trim();
  if (!targetUid) {
    return loadDashboard({ animateCharts });
  }

  const reqSeq = ++state.snapshotsReqSeq;

  // Fast path: exact per-UID cache hit or lossless slice from a cached wider window
  const cachedSnapshots = getCachedOverviewSnapshots(targetUid, targetHours);
  if (cachedSnapshots !== null) {
    cancelPendingOverviewSnapshots();
    if (state.dashboard) {
      state.dashboard = {
        ...state.dashboard,
        snapshots: cachedSnapshots,
      };
    }
    renderOverviewCharts({ snapshots: cachedSnapshots }, animateCharts, {
      animateDuration: OVERVIEW_SWITCH_ANIM_MS,
    });
    return cachedSnapshots;
  }

  cancelPendingOverviewSnapshots();
  const controller = new AbortController();
  state.snapshotsAbortController = controller;

  state.snapshotsLoadingTimer = setTimeout(() => {
    state.snapshotsLoadingTimer = null;
    if (reqSeq === state.snapshotsReqSeq && state.snapshotsAbortController === controller) {
      setOverviewChartsLoading(true);
    }
  }, SNAPSHOT_LOADING_DELAY_MS);

  const reqStamp = getUidCacheStamp(targetUid);
  const params = new URLSearchParams({
    hours: String(targetHours),
    uid: targetUid,
  });

  try {
    const res = await apiFetch(`/api/snapshots?${params.toString()}`, {
      timeoutMs: 20000,
      signal: controller.signal,
    });
    if (state.demoMode) return null;
    if (reqSeq !== state.snapshotsReqSeq) return null;
    const currentUid = String(state.activeUid || state.backendUid || "").trim();
    if (currentUid && currentUid !== targetUid) return null;

    const snapshots = Array.isArray(res?.snapshots) ? res.snapshots : [];
    if (getUidCacheStamp(targetUid) === reqStamp) {
      cacheOverviewSnapshots(targetUid, targetHours, snapshots, {
        downsampled: Boolean(res?.downsampled),
      });
    }

    if (state.dashboard) {
      state.dashboard = {
        ...state.dashboard,
        snapshots,
      };
    }

    clearOverviewChartsLoadingTimer();
    setOverviewChartsLoading(false);
    renderOverviewCharts({ snapshots }, animateCharts, {
      animateDuration: OVERVIEW_SWITCH_ANIM_MS,
    });
    return snapshots;
  } catch (err) {
    if (isAbortError(err)) return null;
    if (reqSeq === state.snapshotsReqSeq) {
      clearOverviewChartsLoadingTimer();
      setOverviewChartsLoading(false);
      showToast(`切换采样窗口失败: ${err.message}`, "err");
    }
    return null;
  } finally {
    if (state.snapshotsAbortController === controller) {
      state.snapshotsAbortController = null;
    }
  }
}

async function loadDashboard({
  animateCharts = false,
  animateDuration = 520,
  uid = null,
  reqId = null,
  silent = false,
  includeAccounts = true,
  showLoading = false,
} = {}) {
  if (state.demoMode) {
    if (!demoMod) return null;
    const demoData = demoMod.getDemoDashboard(state, state.hours);
    renderDashboard(demoData, { animateCharts, animateDuration, isLiveTick: false });
    return demoData;
  }

  if (silent && state.dashboardAbortController) {
    // A user-initiated dashboard load is already in flight; skip silent background refresh
    return null;
  }

  const targetUid = String(
    uid !== null ? uid : state.activeUid || getStoredActiveUid() || ""
  ).trim();
  const reqHours = Math.max(0, Math.round(Number(state.hours) || 0));
  const activeReqId = reqId !== null ? reqId : ++state.dashboardReqSeq;
  if (!silent) {
    clearLiveRefreshTimer();
    state.liveRefreshPending = false;
    cancelPendingOverviewSnapshots();
    if (state.dashboardAbortController) {
      state.dashboardAbortController.abort();
      state.dashboardAbortController = null;
    }
  }

  if (showLoading && !silent) {
    scheduleAccountSwitchLoading(activeReqId);
  }

  // Reuse an already in-flight hover/focus prefetch for the exact same (uid, hours)
  let reusedPrefetch = null;
  if (
    !includeAccounts &&
    targetUid &&
    state.accountPrefetch &&
    state.accountPrefetch.uid === targetUid &&
    state.accountPrefetch.hours === reqHours
  ) {
    reusedPrefetch = state.accountPrefetch;
    state.accountPrefetch = null;
  }

  const controller = reusedPrefetch ? reusedPrefetch.controller : new AbortController();
  if (!silent) {
    state.dashboardAbortController = controller;
  }

  const videoLimit =
    targetUid && targetUid === String(state.activeUid || "").trim()
      ? leaderboardVideoLimit()
      : LEADERBOARD_PAGE_SIZE;

  try {
    let data = reusedPrefetch ? await reusedPrefetch.promise : null;
    if (!data) {
      if (activeReqId !== state.dashboardReqSeq) return null;
      data = await fetchDashboardPayload({
        uid: targetUid,
        hours: reqHours,
        includeAccounts,
        videoLimit,
        maxPoints: DASHBOARD_CHART_MAX_POINTS,
        priority: silent ? "low" : undefined,
        signal: controller.signal,
      });
    }
    if (state.demoMode) return null;
    if (activeReqId !== state.dashboardReqSeq) return null;

    clearAccountSwitchLoading();
    state.lastDashboardSyncMs = Date.now();
    state.liveSyncDirty = false;

    if (data?.admin_auth) {
      syncAdminAuthState(data.admin_auth);
    }
    if (data?.settings) {
      state.backendSettings = data.settings;
      state.backendUid = String(data.settings.uid || "").trim();
      if (state.backendUid) {
        state.activeUid = state.backendUid;
      } else {
        state.activeUid = "";
      }
    }

    const resolvedUid = String(state.activeUid || state.backendUid || "").trim();
    if (targetUid && resolvedUid !== targetUid && getStoredActiveUid() === targetUid) {
      setStoredActiveUid("");
    }
    // An expansion can finish while an earlier, smaller dashboard poll is in flight.
    if (resolvedUid === targetUid && videoLimit !== leaderboardVideoLimit() &&
        state.dashboard?.settings?.uid === resolvedUid) {
      data = { ...data, top_videos: state.videos, total_videos: state.totalVideos };
    }
    const fetchedSnaps = Array.isArray(data?.snapshots) ? data.snapshots : [];

    // If the user switched horizon while this dashboard fetch was in flight,
    // keep the user's selected horizon instead of clobbering charts with stale reqHours.
    const currentHours = Math.max(0, Math.round(Number(state.hours) || 0));
    const horizonChangedInFlight = currentHours !== reqHours;
    if (horizonChangedInFlight) {
      const preservedSnaps =
        getCachedOverviewSnapshots(resolvedUid, currentHours) ||
        (state.dashboard?.snapshots ?? fetchedSnaps);
      renderDashboard(
        { ...data, snapshots: preservedSnaps },
        { animateCharts: false, animateDuration, isLiveTick: false, syncAccounts: includeAccounts }
      );
      if (resolvedUid && getCachedOverviewSnapshots(resolvedUid, currentHours) === null) {
        loadOverviewSnapshots(currentHours, { animateCharts: false, uid: resolvedUid });
      }
    } else {
      renderDashboard(data, {
        animateCharts,
        animateDuration,
        isLiveTick: false,
        syncAccounts: includeAccounts,
      });
    }

    if (!state.demoMode && !document.hidden && !state.liveEventSource) {
      connectLiveEventStream();
    }
    return data;
  } catch (err) {
    if (isAbortError(err)) return null;
    if (activeReqId === state.dashboardReqSeq) {
      clearAccountSwitchLoading();
    }
    if (!silent) {
      showToast(`加载遥测面板失败: ${err.message}`, "err");
    }
    return null;
  } finally {
    if (state.dashboardAbortController === controller) {
      state.dashboardAbortController = null;
    }
  }
}

/* ---------- Real-Time Live Sync (SSE + Visibility Resume + Fallback Poll) ---------- */

function clearLiveRefreshTimer() {
  if (state.liveRefreshTimer) {
    clearTimeout(state.liveRefreshTimer);
    state.liveRefreshTimer = null;
  }
}

function clearAccountsRefreshTimer() {
  if (state.accountsRefreshTimer) {
    clearTimeout(state.accountsRefreshTimer);
    state.accountsRefreshTimer = null;
  }
}

async function refreshAccountsSummary() {
  if (state.demoMode || document.hidden) return;
  if (state.accountsRefreshInFlight) {
    state.accountsRefreshPending = true;
    return;
  }
  clearAccountsRefreshTimer();
  state.accountsRefreshInFlight = true;
  state.accountsRefreshPending = false;
  try {
    const res = await apiFetch("/api/accounts", {
      timeoutMs: 12000,
      priority: "low",
    });
    if (state.demoMode) return;
    if (state.accountReorderInFlight > 0) {
      state.accountsRefreshPending = true;
      return;
    }
    if (Array.isArray(res?.accounts)) {
      state.accounts = res.accounts;
      state.lastConfirmedAccounts = [...res.accounts];
      renderAccountSidebar();
      renderCompareBoard();
    }
  } catch {
    // Silent background sync; fallback poll will recover
  } finally {
    state.accountsRefreshInFlight = false;
    if (state.accountsRefreshPending && !state.demoMode && !document.hidden) {
      state.accountsRefreshPending = false;
      scheduleAccountsSummaryRefresh(ACCOUNTS_REFRESH_DEBOUNCE_MS);
    }
  }
}

function scheduleAccountsSummaryRefresh(delayMs = ACCOUNTS_REFRESH_DEBOUNCE_MS) {
  if (state.demoMode) return;
  if (document.hidden) {
    state.liveSyncDirty = true;
    return;
  }
  clearAccountsRefreshTimer();
  state.accountsRefreshTimer = setTimeout(() => {
    state.accountsRefreshTimer = null;
    refreshAccountsSummary();
  }, Math.max(0, Number(delayMs) || 0));
}

async function refreshLiveData({ force = false, queueIfInFlight = true } = {}) {
  if (state.demoMode) return;
  if (document.hidden && !force) {
    state.liveSyncDirty = true;
    return;
  }
  if (state.liveRefreshInFlight) {
    if (queueIfInFlight) {
      state.liveRefreshPending = true;
    }
    return;
  }

  clearLiveRefreshTimer();
  state.liveRefreshInFlight = true;
  state.liveRefreshPending = false;
  try {
    await loadDashboard({ animateCharts: false, silent: true, includeAccounts: true });
    const modal = document.getElementById("videoModal");
    if (!state.demoMode && state.modalBvid && modal?.open) {
      await Promise.all([
        loadVideoModalSeries(state.modalBvid, state.modalHours, {
          animate: false,
          silent: true,
        }),
        loadVideoLaunchBenchmark(state.modalBvid, state.modalBenchHours, {
          silent: true,
        }),
      ]);
    }
    const earningsModal = document.getElementById("earningsModal");
    if (!state.demoMode && earningsModal?.open && !earningsLoading) {
      await loadPersonalEarnings({ refresh: false });
    }
  } finally {
    state.liveRefreshInFlight = false;
    if (state.liveRefreshPending && !state.demoMode && !document.hidden) {
      state.liveRefreshPending = false;
      scheduleLiveRefresh(LIVE_SYNC_DEBOUNCE_MS);
    }
  }
}

function scheduleLiveRefresh(delayMs = LIVE_SYNC_DEBOUNCE_MS) {
  if (state.demoMode) return;
  if (document.hidden) {
    state.liveSyncDirty = true;
    return;
  }
  clearLiveRefreshTimer();
  state.liveRefreshTimer = setTimeout(() => {
    state.liveRefreshTimer = null;
    refreshLiveData();
  }, Math.max(0, Number(delayMs) || 0));
}

function syncFallbackPollInterval() {
  if (state.demoMode) {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      state.pollIntervalMs = 0;
    }
    return;
  }
  const targetMs = state.liveEventConnected
    ? REAL_POLL_INTERVAL_MS
    : FALLBACK_POLL_INTERVAL_MS;
  if (state.pollTimer && state.pollIntervalMs === targetMs) {
    return;
  }
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  state.pollIntervalMs = targetMs;
  state.pollTimer = setInterval(() => {
    if (state.demoMode || document.hidden) return;
    if (!state.liveEventConnected) {
      connectLiveEventStream();
    }
    refreshLiveData({ queueIfInFlight: false });
  }, targetMs);
}

function disconnectLiveEventStream() {
  clearLiveRefreshTimer();
  clearAccountsRefreshTimer();
  if (state.liveEventSource) {
    try {
      state.liveEventSource.close();
    } catch {
      // Ignore close errors
    }
    state.liveEventSource = null;
  }
  state.liveEventConnected = false;
  state.liveEventWasDisconnected = false;
  syncFallbackPollInterval();
}

function connectLiveEventStream() {
  if (state.demoMode || typeof EventSource === "undefined") {
    return;
  }
  if (state.liveEventSource && state.liveEventSource.readyState !== EventSource.CLOSED) {
    return;
  }
  if (state.liveEventSource) {
    try {
      state.liveEventSource.close();
    } catch {
      // Ignore close errors
    }
    state.liveEventSource = null;
  }

  let es;
  try {
    es = new EventSource("/api/events");
  } catch {
    state.liveEventConnected = false;
    syncFallbackPollInterval();
    return;
  }
  state.liveEventSource = es;

  es.addEventListener("ready", (ev) => {
    if (state.liveEventSource !== es) return;
    let payload = {};
    try {
      payload = ev.data ? JSON.parse(ev.data) : {};
    } catch {
      payload = {};
    }

    const wasDisconnected = state.liveEventWasDisconnected;
    state.liveEventConnected = true;
    state.liveEventWasDisconnected = false;
    syncFallbackPollInterval();

    if (state.dashboard?.scheduler && typeof payload.is_crawling === "boolean") {
      state.dashboard.scheduler.is_crawling = payload.is_crawling;
      state.dashboard.scheduler.crawling_uid = payload.crawling_uid || null;
      renderAccountSidebar();
    }

    const serverRev = Number(payload.rev || 0);
    const serverRestarted =
      Number.isFinite(serverRev) &&
      state.liveEventRev > 0 &&
      serverRev < state.liveEventRev;
    const missedUpdate =
      Number.isFinite(serverRev) &&
      serverRev > 0 &&
      state.liveEventRev > 0 &&
      serverRev > state.liveEventRev;

    if (serverRestarted) {
      state.liveEventRev = serverRev;
      invalidateAllCaches();
      scheduleLiveRefresh(80);
    } else {
      if (Number.isFinite(serverRev) && serverRev > state.liveEventRev) {
        state.liveEventRev = serverRev;
      }
      if (wasDisconnected || missedUpdate || state.liveSyncDirty) {
        invalidateAllCaches();
        scheduleLiveRefresh(80);
      }
    }
  });

  es.addEventListener("update", (ev) => {
    if (state.liveEventSource !== es || state.demoMode) return;
    let payload = {};
    try {
      payload = ev.data ? JSON.parse(ev.data) : {};
    } catch {
      payload = {};
    }

    const serverRev = Number(payload.rev || 0);
    const isAlreadySeenRev =
      Number.isFinite(serverRev) && serverRev > 0 && serverRev <= state.liveEventRev;
    if (Number.isFinite(serverRev) && serverRev > state.liveEventRev) {
      state.liveEventRev = serverRev;
    }

    if (payload.kind === "crawl_started") {
      if (state.dashboard?.scheduler) {
        state.dashboard.scheduler.is_crawling = true;
        state.dashboard.scheduler.crawling_uid = payload.uid || null;
        renderAccountSidebar();
      }
      return;
    }

    const eventUid = String(payload.uid || "").trim();
    const currentUid = String(state.activeUid || state.backendUid || "").trim();

    if (isAlreadySeenRev) {
      if (
        payload.kind === "crawl_finished" &&
        eventUid &&
        state.dashboard?.scheduler?.crawling_uid === eventUid
      ) {
        state.dashboard.scheduler.crawling_uid = null;
        renderAccountSidebar();
      }
      return;
    }

    if (
      payload.kind === "snapshot" ||
      payload.kind === "fast_pulse" ||
      payload.kind === "account_profile"
    ) {
      if (eventUid) {
        invalidateUidCache(eventUid);
      } else {
        invalidateAllCaches();
      }
    } else if (payload.kind === "accounts_changed" || payload.kind === "settings_changed") {
      invalidateAllCaches();
    }

    if (
      (payload.kind === "fast_pulse" || (payload.kind === "crawl_finished" && payload.pulse)) &&
      eventUid &&
      currentUid &&
      eventUid !== currentUid
    ) {
      if (state.dashboard?.scheduler && state.dashboard.scheduler.crawling_uid === eventUid) {
        state.dashboard.scheduler.crawling_uid = null;
      }
      if (
        payload.kind === "fast_pulse" &&
        state.accountReorderInFlight <= 0 &&
        "online_viewers_total" in payload &&
        payload.online_viewers_total !== null &&
        payload.online_viewers_total !== undefined
      ) {
        const patchPulseAcc = (list) => {
          if (!Array.isArray(list)) return false;
          const idx = list.findIndex((a) => String(a?.uid || "").trim() === eventUid);
          if (idx < 0) return false;
          const prevAcc = list[idx];
          list[idx] = {
            ...prevAcc,
            latest_online_viewers_total: payload.online_viewers_total,
            online_delta:
              payload.online_delta !== undefined ? payload.online_delta : prevAcc.online_delta,
            is_crawling: false,
          };
          return true;
        };
        const patched = patchPulseAcc(state.accounts);
        patchPulseAcc(state.lastConfirmedAccounts);
        if (patched) {
          renderAccountSidebar();
          renderCompareBoard();
          return;
        }
      }
      if (state.dashboard?.scheduler) {
        renderAccountSidebar();
      }
      return;
    }

    if (document.hidden) {
      state.liveSyncDirty = true;
      return;
    }

    // Another account finished a crawl: apply inline SSE metrics directly to sidebar & compare board
    // with zero extra HTTP round-trips whenever the account is already known.
    if (
      (payload.kind === "snapshot" || payload.kind === "account_profile") &&
      eventUid &&
      currentUid &&
      eventUid !== currentUid
    ) {
      if (state.dashboard?.scheduler && state.dashboard.scheduler.crawling_uid === eventUid) {
        state.dashboard.scheduler.crawling_uid = null;
      }
      if (
        payload.kind === "snapshot" &&
        state.accountReorderInFlight <= 0 &&
        ("follower_count" in payload || "online_viewers_total" in payload)
      ) {
        const patchList = (list) => {
          if (!Array.isArray(list)) return false;
          const idx = list.findIndex((a) => String(a?.uid || "").trim() === eventUid);
          if (idx < 0) return false;
          const prevAcc = list[idx];
          list[idx] = {
            ...prevAcc,
            latest_follower_count:
              payload.follower_count !== undefined
                ? payload.follower_count
                : prevAcc.latest_follower_count,
            latest_online_viewers_total:
              payload.online_viewers_total !== undefined
                ? payload.online_viewers_total
                : prevAcc.latest_online_viewers_total,
            follower_delta:
              payload.follower_delta !== undefined
                ? payload.follower_delta
                : prevAcc.follower_delta,
            online_delta:
              payload.online_delta !== undefined ? payload.online_delta : prevAcc.online_delta,
            video_count:
              typeof payload.video_count === "number" && payload.video_count > 0
                ? payload.video_count
                : prevAcc.video_count,
            last_crawl_at: payload.collected_at || prevAcc.last_crawl_at,
            last_crawl_status: payload.status || prevAcc.last_crawl_status,
            is_crawling: false,
          };
          return true;
        };
        const patched = patchList(state.accounts);
        patchList(state.lastConfirmedAccounts);
        if (patched) {
          renderAccountSidebar();
          renderCompareBoard();
          return;
        }
      }
      renderAccountSidebar();
      scheduleAccountsSummaryRefresh(ACCOUNTS_REFRESH_DEBOUNCE_MS);
      return;
    }

    scheduleLiveRefresh(LIVE_SYNC_DEBOUNCE_MS);
  });

  es.onerror = () => {
    if (state.liveEventSource !== es) return;
    state.liveEventConnected = false;
    state.liveEventWasDisconnected = true;
    if (es.readyState === EventSource.CLOSED) {
      state.liveEventSource = null;
    }
    syncFallbackPollInterval();
  };
}

function bindLiveSyncLifecycle() {
  const triggerResumeSync = () => {
    connectLiveEventStream();
    if (
      state.liveSyncDirty ||
      !state.liveEventConnected ||
      Date.now() - state.lastDashboardSyncMs >= FOCUS_SYNC_MIN_GAP_MS
    ) {
      refreshLiveData({ queueIfInFlight: false });
    }
  };

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" || state.demoMode) return;
    triggerResumeSync();
  });

  window.addEventListener("focus", () => {
    if (state.demoMode || document.hidden) return;
    triggerResumeSync();
  });

  window.addEventListener("online", () => {
    if (state.demoMode) return;
    connectLiveEventStream();
    refreshLiveData({ queueIfInFlight: false });
  });

  window.addEventListener("pageshow", (ev) => {
    if (!ev.persisted || state.demoMode) return;
    connectLiveEventStream();
    refreshLiveData({ queueIfInFlight: false });
  });

  window.addEventListener("beforeunload", () => {
    disconnectLiveEventStream();
  });
}

async function loadSettings() {
  if (state.settingsAbortController) {
    state.settingsAbortController.abort();
    state.settingsAbortController = null;
  }
  const reqSeq = ++state.settingsReqSeq;
  const controller = new AbortController();
  state.settingsAbortController = controller;
  try {
    const targetUid = state.demoMode ? state.backendUid : state.activeUid || state.backendUid;
    const url = targetUid
      ? `/api/settings?uid=${encodeURIComponent(targetUid)}`
      : "/api/settings";
    const s = await apiFetch(url, { signal: controller.signal });
    if (reqSeq !== state.settingsReqSeq) return;
    const modal = document.getElementById("settingsModal");
    if (modal && !modal.open) return;
    populateSettingsForm(s, { preserveActiveUid: true });
    syncBannersAndDemoControls();
  } catch (err) {
    if (isAbortError(err) || reqSeq !== state.settingsReqSeq) return;
    if (err?.status === 401) {
      closeSettingsModal();
      ensureAdminAuthorized("监控设置", () => openSettingsModal({ focusUid: false }));
      return;
    }
    showToast(`读取系统配置失败: ${err.message}`, "err");
  } finally {
    if (state.settingsAbortController === controller) {
      state.settingsAbortController = null;
    }
  }
}

async function triggerCrawl(forceSyncVideos = false) {
  if (state.demoMode && !state.backendUid) {
    showToast("当前处于未绑定示例模式，请先添加真实账号编号", "warn");
    ensureAdminAuthorized("添加监控账号", () => openAccountModal({ mode: "add" }));
    return;
  }
  if (state.demoMode && state.backendUid) {
    await exitDemoMode();
  }

  const targetUid = state.activeUid || state.backendUid;
  const btnSync = document.getElementById("btnSyncVideos");
  state.isManualCrawling = true;
  if (btnSync) btnSync.disabled = true;
  renderAccountSidebar();

  showToast(
    forceSyncVideos
      ? "正在全量同步投稿列表并采集实时在看人数..."
      : "正在执行即时遥测采样..."
  );

  try {
    const uidParam = targetUid ? `&uid=${encodeURIComponent(targetUid)}` : "";
    const res = await apiFetch(
      `/api/crawl/now?force_sync_videos=${forceSyncVideos}${uidParam}`,
      { method: "POST" }
    );
    showToast(
      `采样完成 · 粉丝 ${fmtNumber(res.follower_count)} · 实时在看 ${fmtNumber(res.online_viewers_total)} 人`
    );
    if (targetUid) {
      invalidateUidCache(targetUid);
    }
    await loadDashboard({ animateCharts: false });
  } catch (err) {
    showToast(`采样未执行: ${err.message}`, "err");
  } finally {
    state.isManualCrawling = false;
    if (btnSync) btnSync.disabled = false;
    renderAccountSidebar();
  }
}

async function runConnectionTest({ uidInputId, cookieInputId = "", boxId, btnId }) {
  const uidEl = document.getElementById(uidInputId);
  const uid = uidEl?.value.trim() || "";
  const cookieVal = cookieInputId
    ? document.getElementById(cookieInputId)?.value.trim() || ""
    : "";
  const box = document.getElementById(boxId);
  const btnTest = document.getElementById(btnId);

  if (!uid || !/^\d+$/.test(uid)) {
    showToast("请先输入有效的纯数字 B站账号编号", "err");
    uidEl?.focus();
    return;
  }
  if (!box) return;

  if (btnTest) btnTest.disabled = true;
  box.className = "test-result mono";
  box.textContent = "正在测试连接 B站接口...";
  box.classList.remove("hidden");

  try {
    const payload = { uid };
    if (cookieVal) payload.cookie = cookieVal;
    const res = await apiFetch("/api/test-connection", {
      method: "POST",
      body: JSON.stringify(payload),
    });

    if (res.ok) {
      box.className = "test-result ok is-ok";
      const sampleList =
        Array.isArray(res.sample_videos) && res.sample_videos.length > 0
          ? `<div class="muted" style="margin-top:6px">近期投稿示例：${res.sample_videos
              .map((v) => `<span class="mono">[${escapeHtml(v.bvid)}]</span> ${escapeHtml(v.title)}`)
              .join(" / ")}</div>`
          : "";

      box.innerHTML = `
        <div><span class="status-chip status-success success mono">连接成功</span> <strong>${escapeHtml(res.name || `账号 ${res.uid}`)}</strong> <span class="mono muted">(编号: ${escapeHtml(res.uid)})</span></div>
        <div class="mono" style="margin-top:6px">粉丝：<strong>${fmtNumber(res.follower)}</strong> · 关注：${fmtNumber(res.following)} · 投稿视频：<strong>${fmtNumber(res.video_total)}</strong></div>
        ${sampleList}
      `;
    } else {
      box.className = "test-result fail err is-err";
      box.textContent = `连接失败：${res.error || "未知响应异常"}`;
    }
  } catch (err) {
    box.className = "test-result fail err is-err";
    box.textContent = `测试请求失败：${err.message}`;
  } finally {
    if (btnTest) btnTest.disabled = false;
  }
}

/* ---------- Light-Dismiss Fallback for <dialog closedby="any"> (modern-web-guidance: dialog) ---------- */

function installDialogLightDismissFallback(dialog) {
  if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
  const outside = (ev) => {
    const r = dialog.getBoundingClientRect();
    return (
      ev.clientX < r.left ||
      ev.clientX > r.right ||
      ev.clientY < r.top ||
      ev.clientY > r.bottom
    );
  };
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", (ev) => {
    pressedOutside = outside(ev);
  });
  dialog.addEventListener("pointerup", (ev) => {
    if (pressedOutside && outside(ev)) {
      dialog.close();
    }
    pressedOutside = false;
  });
}

/* ---------- Roving-Tabindex Fallback for focusgroup="toolbar wrap" (modern-web-guidance: toolbar) ---------- */

function installToolbarRovingFocusFallback(bar, itemSelector) {
  if (!bar || "focusGroup" in HTMLElement.prototype) return;
  const getItems = () => Array.from(bar.querySelectorAll(itemSelector));
  const initialItems = getItems();
  const activeIdx = Math.max(
    0,
    initialItems.findIndex(
      (b) => b.getAttribute("aria-pressed") === "true" || b.classList.contains("active")
    )
  );
  initialItems.forEach((b, i) => {
    b.tabIndex = i === activeIdx ? 0 : -1;
  });

  bar.addEventListener("focusin", ({ target }) => {
    const items = getItems();
    if (items.includes(target)) {
      items.forEach((b) => {
        b.tabIndex = b === target ? 0 : -1;
      });
    }
  });

  bar.addEventListener("keydown", (ev) => {
    const items = getItems();
    const idx = items.indexOf(ev.target);
    if (idx === -1 || items.length === 0) return;

    const vertical = bar.getAttribute("aria-orientation") === "vertical";
    const rtl = getComputedStyle(bar).direction === "rtl";
    const steps = vertical
      ? { ArrowDown: 1, ArrowUp: -1 }
      : { ArrowRight: rtl ? -1 : 1, ArrowLeft: rtl ? 1 : -1 };

    let nextIdx = -1;
    if (Object.hasOwn(steps, ev.key)) {
      nextIdx = (idx + steps[ev.key] + items.length) % items.length;
    } else if (ev.key === "Home") {
      nextIdx = 0;
    } else if (ev.key === "End") {
      nextIdx = items.length - 1;
    }

    if (nextIdx !== -1) {
      ev.preventDefault();
      items[nextIdx].focus();
    }
  });
}

/* ---------- Event Binding ---------- */

function bindEvents(settingsValidator, accountValidator, zoneLookupValidator) {
  // Theme & Action Controls
  document.getElementById("btnThemeToggle")?.addEventListener("click", toggleTheme);
  document.getElementById("btnOpenZoneLookup")?.addEventListener("click", () =>
    openZoneLookupModal(zoneLookupValidator)
  );
  document.getElementById("btnLivePulse")?.addEventListener("click", toggleDemoLivePulse);
  document.getElementById("btnLoadDemo")?.addEventListener("click", () =>
    activateDemoMode({ showNotification: true })
  );
  document.getElementById("btnExitDemo")?.addEventListener("click", exitDemoMode);
  document.getElementById("btnOpenSettings")?.addEventListener("click", () =>
    ensureAdminAuthorized("监控设置", () => openSettingsModal({ focusUid: false }))
  );
  document.getElementById("btnGoSettings")?.addEventListener("click", () =>
    ensureAdminAuthorized("添加监控账号", () => {
      accountValidator?.resetValidation();
      openAccountModal({ mode: "add" });
    })
  );
  document.getElementById("btnAddAccount")?.addEventListener("click", () => {
    ensureAdminAuthorized("添加监控账号", () => {
      accountValidator?.resetValidation();
      openAccountModal({ mode: "add" });
    });
  });
  document.getElementById("btnSidebarLockAdmin")?.addEventListener("click", () => {
    if (!state.adminAuth.enabled) return;
    if (state.adminAuth.authenticated) {
      lockAdminSession({ closeSettings: false });
    } else {
      ensureAdminAuthorized("解锁管理权限");
    }
  });
  document.getElementById("btnLockAdmin")?.addEventListener("click", () => {
    lockAdminSession({ closeSettings: true });
  });
  setupPasswordToggleButton("btnToggleAdminAuthPassword", "adminAuthInput");
  setupPasswordToggleButton("btnToggleSettingsAdminPassword", "inputAdminPassword");
  document.getElementById("btnSyncVideos")?.addEventListener("click", () => triggerCrawl(true));

  // Left Sidebar Account Delegation (switch / edit / delete / hover prefetch) & Drag Reorder
  setupAccountRailReorder();
  const accountRailListEl = document.getElementById("accountRailList");
  accountRailListEl?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    if (ev.target.closest(".account-drag-handle")) return;
    const actionBtn = ev.target.closest("[data-account-action]");
    if (actionBtn) {
      const uid = actionBtn.dataset.uid || "";
      const action = actionBtn.dataset.accountAction;
      if (action === "edit" && uid) {
        ensureAdminAuthorized("编辑监控账号", () => {
          accountValidator?.resetValidation();
          openAccountModal({ mode: "edit", uid });
        });
      } else if (action === "delete" && uid) {
        ensureAdminAuthorized("移除监控账号", () => openDeleteAccountModal(uid));
      }
      return;
    }

    const switchBtn = ev.target.closest("[data-account-switch]");
    if (switchBtn && switchBtn.dataset.accountSwitch) {
      if (state.activeTab !== "tab-overview") {
        switchMainTab("tab-overview", { animate: false });
      }
      switchAccount(switchBtn.dataset.accountSwitch);
    }
  });
  accountRailListEl?.addEventListener("pointerover", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const switchBtn = ev.target.closest("[data-account-switch]");
    if (switchBtn?.dataset.accountSwitch) {
      scheduleAccountPrefetch(switchBtn.dataset.accountSwitch);
    }
  });
  accountRailListEl?.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 || !(ev.target instanceof Element)) return;
    if (ev.target.closest(".account-drag-handle, [data-account-action]")) return;
    const switchBtn = ev.target.closest("[data-account-switch]");
    if (switchBtn?.dataset.accountSwitch) {
      prefetchAccountNow(switchBtn.dataset.accountSwitch, { priority: "high" });
    }
  });
  accountRailListEl?.addEventListener("focusin", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const switchBtn = ev.target.closest("[data-account-switch]");
    if (switchBtn?.dataset.accountSwitch) {
      scheduleAccountPrefetch(switchBtn.dataset.accountSwitch);
    }
  });

  // View Tablist Switching (WAI-ARIA Tabs: Click, Arrow Keys & beforematch for hidden="until-found")
  const viewTabList = document.getElementById("viewTabList");
  if (viewTabList) {
    const getViewTabs = () => Array.from(viewTabList.querySelectorAll('[role="tab"]'));

    viewTabList.addEventListener("click", (ev) => {
      if (!(ev.target instanceof Element)) return;
      const tab = ev.target.closest('[role="tab"]');
      if (!tab || !tab.dataset.tabTarget) return;
      if (state.activeTab !== tab.dataset.tabTarget) {
        switchMainTab(tab.dataset.tabTarget, { animate: true });
      }
    });

    viewTabList.addEventListener("keydown", (ev) => {
      const tabs = getViewTabs();
      const idx = tabs.indexOf(ev.target);
      if (idx === -1 || tabs.length === 0) return;

      let nextIdx = -1;
      if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
      else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = tabs.length - 1;

      if (nextIdx !== -1) {
        ev.preventDefault();
        const nextTab = tabs[nextIdx];
        if (nextTab?.dataset.tabTarget) {
          switchMainTab(nextTab.dataset.tabTarget, { animate: false, focusTab: true });
        }
      }
    });
  }

  for (const panelId of ["tab-overview", "tab-compare"]) {
    document.getElementById(panelId)?.addEventListener("beforematch", () => {
      if (state.activeTab !== panelId) {
        switchMainTab(panelId, { animate: false });
      }
    });
  }

  // Multi-Account Comparison Board Sort & Drill-Down
  document.getElementById("compareSortGroup")?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const btn = ev.target.closest(".compare-sort-btn");
    if (!btn) return;
    const mode = btn.dataset.sort === "order" ? "order" : "metric";
    if (state.compareSortMode === mode) return;
    state.compareSortMode = mode;
    document.querySelectorAll("#compareSortGroup .compare-sort-btn").forEach((b) => {
      const active = b === btn;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    renderCompareBoard();
  });

  const comparePanelEl = document.getElementById("tab-compare");
  comparePanelEl?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const rowBtn = ev.target.closest("[data-compare-uid]");
    if (!rowBtn || !rowBtn.dataset.compareUid) return;
    const uid = rowBtn.dataset.compareUid;
    switchMainTab("tab-overview", { animate: false });
    switchAccount(uid);
  });
  comparePanelEl?.addEventListener("pointerover", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const rowBtn = ev.target.closest("[data-compare-uid]");
    if (rowBtn?.dataset.compareUid) {
      scheduleAccountPrefetch(rowBtn.dataset.compareUid);
    }
  });

  for (const spec of LEADERBOARD_SPECS) {
    document.getElementById(spec.expandBtnId)?.addEventListener("click", () => {
      expandLeaderboard(spec);
    });
  }

  // Horizon Time-Window Selector
  document.getElementById("rangeGroup")?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const btn = ev.target.closest(".range-btn");
    if (!btn) return;
    const nextHours = Number(btn.dataset.hours || 0);
    if (nextHours === Number(state.hours) && state.dashboard) {
      syncRangeControls();
      return;
    }
    state.hours = nextHours;
    syncRangeControls();
    if (state.dashboard || state.demoMode) {
      loadOverviewSnapshots(nextHours, { animateCharts: true });
    } else {
      loadDashboard({ animateCharts: true });
    }
  });

  // Video Modal Time-Window Toolbar (focusgroup fallback + range switch)
  const modalRangeGroup = document.getElementById("modalRangeGroup");
  installToolbarRovingFocusFallback(modalRangeGroup, ".range-btn");
  modalRangeGroup?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const btn = ev.target.closest(".range-btn");
    if (!btn || btn.getAttribute("aria-disabled") === "true") return;
    const nextHours = Number(btn.dataset.hours || 0);
    if (nextHours === Number(state.modalHours) && state.modalPoints) return;
    state.modalHours = nextHours;
    syncModalRangeControls();
    if (state.modalBvid) {
      loadVideoModalSeries(state.modalBvid, nextHours, { animate: true });
    }
  });

  // Delegated click, hover prefetch & keyboard trigger for Video Oscilloscope Drawer
  const overviewPanelEl = document.getElementById("tab-overview");
  overviewPanelEl?.addEventListener("pointerover", (ev) => {
    if (ev.pointerType === "touch" || !(ev.target instanceof Element)) return;
    const trigger = ev.target.closest(".rank-row");
    if (trigger?.dataset.bvid) {
      scheduleVideoHistoryPrefetch(trigger.dataset.bvid, trigger);
    }
  });
  overviewPanelEl?.addEventListener("focusin", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const trigger = ev.target.closest(".rank-row");
    if (trigger?.dataset.bvid) {
      scheduleVideoHistoryPrefetch(trigger.dataset.bvid, trigger);
    }
  });

  overviewPanelEl?.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 || !(ev.target instanceof Element)) return;
    if (ev.target.closest("a.bvid-link, a.bvid-pill")) return;
    const trigger = ev.target.closest(".rank-row");
    if (trigger?.dataset.bvid) {
      prefetchVideoOnPointerDown(trigger.dataset.bvid);
    }
  });

  document.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    if (ev.target.closest("a.bvid-link, a.bvid-pill")) return;
    const trigger = ev.target.closest(".rank-row");
    if (trigger && trigger.dataset.bvid) {
      openVideoModal(trigger.dataset.bvid, trigger.dataset.title || "");
    }
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.isComposing) return;
    if (
      (ev.key === "Enter" || ev.key === " ") &&
      ev.target instanceof HTMLElement &&
      ev.target.classList.contains("rank-row")
    ) {
      ev.preventDefault();
      openVideoModal(ev.target.dataset.bvid, ev.target.dataset.title || "");
    }
  });

  // Video Modal Launch Benchmark Checkpoint Switcher (同龄 / 1h / 3h / 6h / 12h / 24h / 72h)
  const modalBenchGroup = document.getElementById("modalBenchmarkHoursGroup");
  modalBenchGroup?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const btn = ev.target.closest(".bench-hour-btn");
    if (!btn || !state.modalBvid) return;
    if (btn.dataset.benchMode === "same_age") {
      state.modalBenchHours = null;
      syncModalBenchmarkControls(state.modalBenchPayload);
      loadVideoLaunchBenchmark(state.modalBvid, null, { silent: false });
      return;
    }
    const nextH = Number(btn.dataset.benchHours || 0);
    if (!Number.isFinite(nextH) || nextH <= 0) return;
    state.modalBenchHours = nextH;
    syncModalBenchmarkControls(state.modalBenchPayload);
    loadVideoLaunchBenchmark(state.modalBvid, nextH, { silent: false });
  });

  // Video Modal Launch Benchmark Scatter View Switcher (规模 / 动量 — local re-paint, 0 network calls)
  const modalBenchViewGroup = document.getElementById("modalBenchmarkViewGroup");
  modalBenchViewGroup?.addEventListener("click", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const btn = ev.target.closest(".bench-hour-btn[data-bench-scatter-view]");
    if (!btn) return;
    const nextView = btn.dataset.benchScatterView === "momentum" ? "momentum" : "scale";
    if (state.modalBenchScatterView === nextView) return;
    state.modalBenchScatterView = nextView;
    syncModalBenchmarkControls(state.modalBenchPayload);
    if (state.modalBenchPayload) {
      paintModalBenchmarkPayload(state.modalBenchPayload);
    }
  });

  // Native <dialog id="videoModal"> Close & Light-Dismiss Fallback
  const videoModal = document.getElementById("videoModal");
  document.getElementById("btnCloseModal")?.addEventListener("click", closeVideoModal);
  videoModal?.addEventListener("close", () => {
    videoModal.returnValue = "";
    state.modalReqSeq += 1;
    state.modalBenchReqSeq += 1;
    clearModalLoadingTimer();
    if (state.modalAbortController) {
      state.modalAbortController.abort();
      state.modalAbortController = null;
    }
    if (state.modalBenchAbortController) {
      state.modalBenchAbortController.abort();
      state.modalBenchAbortController = null;
    }
    clearChartsInGroup("video-modal");
    clearLaunchBenchmarkChart(document.getElementById("modalBenchmarkChart"));
    state.modalBvid = null;
    state.modalPoints = null;
    state.modalBenchPayload = null;
  });
  installDialogLightDismissFallback(videoModal);

  // Native <dialog id="settingsModal"> Close & Light-Dismiss Fallback
  const settingsModal = document.getElementById("settingsModal");
  document.getElementById("btnCloseSettingsModal")?.addEventListener("click", closeSettingsModal);
  settingsModal?.addEventListener("close", () => {
    settingsModal.returnValue = "";
    state.settingsReqSeq += 1;
    if (state.settingsAbortController) {
      state.settingsAbortController.abort();
      state.settingsAbortController = null;
    }
  });
  installDialogLightDismissFallback(settingsModal);

  // Native <dialog id="accountModal"> Close & Light-Dismiss Fallback
  const accountModal = document.getElementById("accountModal");
  document.getElementById("btnCloseAccountModal")?.addEventListener("click", closeAccountModal);
  accountModal?.addEventListener("close", () => {
    accountModal.returnValue = "";
  });
  installDialogLightDismissFallback(accountModal);

  // Native <dialog id="adminAuthModal"> Close, Light-Dismiss & Verify Form
  const adminAuthModal = document.getElementById("adminAuthModal");
  const adminAuthInput = document.getElementById("adminAuthInput");
  const adminAuthErrorBox = document.getElementById("adminAuthErrorBox");
  document.getElementById("btnCloseAdminAuthModal")?.addEventListener("click", () =>
    closeAdminAuthModal({ clearPending: true })
  );
  document.getElementById("btnCancelAdminAuth")?.addEventListener("click", () =>
    closeAdminAuthModal({ clearPending: true })
  );
  adminAuthModal?.addEventListener("close", () => {
    adminAuthModal.returnValue = "";
    state.pendingAdminAction = null;
    if (adminAuthInput) {
      adminAuthInput.value = "";
      adminAuthInput.setCustomValidity("");
      adminAuthInput.setAttribute("aria-invalid", "false");
    }
    if (adminAuthErrorBox) {
      adminAuthErrorBox.classList.add("hidden");
      adminAuthErrorBox.textContent = "";
    }
  });
  installDialogLightDismissFallback(adminAuthModal);

  adminAuthInput?.addEventListener("input", () => {
    adminAuthInput.setCustomValidity("");
    adminAuthInput.setAttribute("aria-invalid", "false");
    if (adminAuthErrorBox) {
      adminAuthErrorBox.classList.add("hidden");
      adminAuthErrorBox.textContent = "";
    }
  });

  document.getElementById("adminAuthForm")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const password = adminAuthInput?.value ?? "";
    const submitBtn = document.getElementById("btnSubmitAdminAuth");

    if (!password) {
      if (adminAuthInput) {
        adminAuthInput.setCustomValidity("请输入管理员密码");
        adminAuthInput.setAttribute("aria-invalid", "true");
        adminAuthInput.focus();
      }
      if (adminAuthErrorBox) {
        adminAuthErrorBox.textContent = "请输入管理员密码后再继续。";
        adminAuthErrorBox.classList.remove("hidden");
      }
      return;
    }

    if (submitBtn) submitBtn.disabled = true;
    try {
      const remember = document.getElementById("adminAuthRemember")?.checked !== false;
      const res = await apiFetch("/api/admin/verify", {
        method: "POST",
        body: JSON.stringify({ password, remember }),
      });
      syncAdminAuthState(res);
      clearAllClientCaches();
      const pending = state.pendingAdminAction;
      state.pendingAdminAction = null;
      closeAdminAuthModal({ clearPending: false });
      showToast("管理员身份验证通过");
      if (typeof pending?.callback === "function") {
        pending.callback();
      }
    } catch (err) {
      if (adminAuthInput) {
        adminAuthInput.setAttribute("aria-invalid", "true");
        adminAuthInput.focus();
        adminAuthInput.select();
      }
      if (adminAuthErrorBox) {
        adminAuthErrorBox.textContent = err.message || "管理员密码验证失败";
        adminAuthErrorBox.classList.remove("hidden");
      }
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Native <dialog id="earningsModal"> Close & Refresh
  const earningsModal = document.getElementById("earningsModal");
  document.getElementById("btnCloseEarningsModal")?.addEventListener("click", closeEarningsModal);
  document.getElementById("btnRefreshEarnings")?.addEventListener("click", () => {
    loadPersonalEarnings({ refresh: true });
  });
  earningsModal?.addEventListener("close", () => {
    earningsModal.returnValue = "";
  });
  installDialogLightDismissFallback(earningsModal);

  // Native <dialog id="confirmDeleteModal"> Close & Actions
  const confirmDeleteModal = document.getElementById("confirmDeleteModal");
  document.getElementById("btnCancelDelete")?.addEventListener("click", closeDeleteAccountModal);
  document.getElementById("btnCancelDeleteFooter")?.addEventListener("click", closeDeleteAccountModal);
  confirmDeleteModal?.addEventListener("close", () => {
    confirmDeleteModal.returnValue = "";
    state.deleteTargetUid = "";
  });
  installDialogLightDismissFallback(confirmDeleteModal);

  document.getElementById("btnConfirmDelete")?.addEventListener("click", async () => {
    const uid = state.deleteTargetUid;
    if (!uid) return;
    const deleteData = Boolean(document.getElementById("deleteDataCheckbox")?.checked);
    const confirmBtn = document.getElementById("btnConfirmDelete");
    if (confirmBtn) confirmBtn.disabled = true;

    try {
      const res = await apiFetch(
        `/api/accounts/${encodeURIComponent(uid)}?delete_data=${deleteData}`,
        { method: "DELETE" }
      );
      clearPostMutationRefreshes();
      state.accounts = res.accounts || [];
      state.lastConfirmedAccounts = [...state.accounts];
      const deletedCurrent = String(state.activeUid || "") === String(uid);
      const remainingHasActive = state.accounts.some(
        (a) => String(a.uid || "") === String(state.activeUid || "")
      );
      if (deletedCurrent || !remainingHasActive) {
        const fallbackUid = String(state.accounts[0]?.uid || res.active_uid || "").trim();
        state.activeUid = fallbackUid;
        state.backendUid = fallbackUid;
        if (getStoredActiveUid() === String(uid) || !fallbackUid) {
          setStoredActiveUid("");
        }
      } else {
        state.backendUid = state.activeUid;
      }
      state.dashboardCache.delete(uid);
      for (const [key, entry] of state.snapshotCache.entries()) {
        if (entry.uid === uid) state.snapshotCache.delete(key);
      }
      for (const [key, entry] of state.videoHistoryCache.entries()) {
        if (entry.uid === uid) state.videoHistoryCache.delete(key);
      }
      state.launchBenchmarkCache.clear();
      clearBootSnapshot();
      clearCachedEtags();
      await Promise.all([idbDelete(`dash:${uid}`), idbDeleteByPrefix(`snaps:${uid}:`)]);
      invalidateAllCaches();
      clearRankCaches({ resetLimits: true });
      clearChartsInGroup("overview");
      closeDeleteAccountModal();
      showToast(`已移除监控账号 ${uid}`);

      if (!state.activeUid) {
        activateDemoMode({ showNotification: false });
      } else {
        await loadDashboard({ animateCharts: true });
      }
    } catch (err) {
      showToast(`移除账号失败: ${err.message}`, "err");
    } finally {
      if (confirmBtn) confirmBtn.disabled = false;
    }
  });

  // Connection Tests (Settings + Account Drawer)
  document.getElementById("btnTestConn")?.addEventListener("click", () =>
    runConnectionTest({
      uidInputId: "inputUid",
      cookieInputId: "inputCookie",
      boxId: "testResultBox",
      btnId: "btnTestConn",
    })
  );
  document.getElementById("btnAccountTestConn")?.addEventListener("click", () =>
    runConnectionTest({
      uidInputId: "accountInputUid",
      boxId: "accountTestResultBox",
      btnId: "btnAccountTestConn",
    })
  );

  // Clear Saved Global Cookie (Settings Drawer)
  document.getElementById("btnClearCookie")?.addEventListener("click", async () => {
    const btnClear = document.getElementById("btnClearCookie");
    if (btnClear) btnClear.disabled = true;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        body: JSON.stringify({ cookie: "" }),
      });
      populateSettingsForm(updated, { preserveActiveUid: true });
      showToast("已清空服务端保存的全局账号凭证");
      await loadDashboard({ animateCharts: false });
    } catch (err) {
      showToast(`清空凭证失败: ${err.message}`, "err");
    } finally {
      if (btnClear) btnClear.disabled = false;
    }
  });

  // Clear Admin Password (Settings Drawer)
  document.getElementById("btnClearAdminPassword")?.addEventListener("click", async () => {
    const btnClear = document.getElementById("btnClearAdminPassword");
    if (btnClear) btnClear.disabled = true;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        body: JSON.stringify({ admin_password: "" }),
      });
      populateSettingsForm(updated, { preserveActiveUid: true });
      clearAllClientCaches();
      showToast("已清除管理员密码保护");
      await loadDashboard({ animateCharts: false });
    } catch (err) {
      showToast(`清除管理密码失败: ${err.message}`, "err");
    } finally {
      if (btnClear) btnClear.disabled = false;
    }
  });

  // Save Account Add/Edit Drawer
  document.getElementById("accountForm")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (accountValidator && !accountValidator.validateAllForSubmit()) {
      showToast("请填写有效的纯数字 B站账号编号", "err");
      return;
    }

    const saveBtn = document.getElementById("btnAccountSave");
    const uid = document.getElementById("accountInputUid")?.value.trim() || "";
    const enabledVal = Boolean(document.getElementById("accountInputEnabled")?.checked);

    if (saveBtn) saveBtn.disabled = true;

    try {
      if (state.accountModalMode === "edit" && state.accountModalUid) {
        const payload = { enabled: enabledVal };
        const res = await apiFetch(
          `/api/accounts/${encodeURIComponent(state.accountModalUid)}`,
          { method: "PUT", body: JSON.stringify(payload) }
        );
        state.accounts = res.accounts || state.accounts;
        state.lastConfirmedAccounts = [...state.accounts];
        invalidateUidCache(state.accountModalUid);
        showToast(`已更新账号 ${state.accountModalUid} 配置`);
        closeAccountModal();
        await loadDashboard({ animateCharts: false });
      } else {
        const res = await apiFetch("/api/accounts", {
          method: "POST",
          body: JSON.stringify({
            uid,
            enabled: enabledVal,
            set_active: true,
          }),
        });
        const addedUid = String(res.account?.uid || uid || res.active_uid || "").trim();
        state.accounts = res.accounts || [];
        state.lastConfirmedAccounts = [...state.accounts];
        state.activeUid = addedUid;
        state.backendUid = addedUid;
        setStoredActiveUid(addedUid);
        const wasDemo = state.demoMode;
        state.demoTransitionToken += 1;
        stopDemoPulseLoop();
        state.demoMode = false;
        state.demoLivePulse = false;
        state.demoDataset = null;
        closeVideoModal();
        if (wasDemo) {
          await clearAllClientCaches();
        } else {
          invalidateAllCaches();
        }
        clearRankCaches({ resetLimits: true });
        clearChartsInGroup("overview");

        syncBannersAndDemoControls();
        showToast(`已添加监控账号 ${uid}`);
        closeAccountModal();
        await loadDashboard({ animateCharts: true });
        connectLiveEventStream();
        syncFallbackPollInterval();

        if (enabledVal) {
          schedulePostMutationRefreshes([2800, 7500]);
        }
      }
    } catch (err) {
      showToast(`保存账号失败: ${err.message}`, "err");
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  });

  // Save Settings Blueprint
  const settingsForm = document.getElementById("settingsForm");
  settingsForm?.setAttribute("novalidate", "");
  settingsForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (settingsValidator && !settingsValidator.validateAllForSubmit()) {
      showToast("请修正表单中标红的参数项后再保存", "err");
      return;
    }

    const saveBtn = document.getElementById("btnSaveSettings");
    const prevUid = state.backendUid;
    const payload = {
      uid: document.getElementById("inputUid")?.value.trim() || "",
      interval_minutes: Number(document.getElementById("inputInterval")?.value || 5),
      video_sync_interval_minutes: Number(document.getElementById("inputVideoSync")?.value || 30),
      request_delay_ms: Number(document.getElementById("inputDelay")?.value || 200),
      enabled: Boolean(document.getElementById("inputEnabled")?.checked),
    };
    const cookieVal = document.getElementById("inputCookie")?.value.trim() || "";
    if (cookieVal) {
      payload.cookie = cookieVal;
    }
    const adminPwEl = document.getElementById("inputAdminPassword");
    const rawAdminPw =
      state.adminAuth.source !== "env" && adminPwEl ? adminPwEl.value : "";
    const adminPwChanged = Boolean(rawAdminPw);
    if (rawAdminPw) {
      if (!rawAdminPw.trim()) {
        adminPwEl?.setAttribute("aria-invalid", "true");
        adminPwEl?.focus();
        showToast("管理员密码不能为空白字符", "err");
        return;
      }
      payload.admin_password = rawAdminPw;
    }

    if (saveBtn) saveBtn.disabled = true;

    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      populateSettingsForm(updated);
      if (updated.uid && updated.uid !== prevUid) {
        setStoredActiveUid(updated.uid);
      }

      const wasDemo = state.demoMode;
      if (updated.uid) {
        state.demoTransitionToken += 1;
        stopDemoPulseLoop();
        state.demoMode = false;
        state.demoLivePulse = false;
        state.demoDataset = null;
        closeVideoModal();
        clearRankCaches({ resetLimits: updated.uid !== prevUid || wasDemo });
        clearChartsInGroup("overview");
      }

      if (adminPwChanged || (updated.uid && wasDemo)) {
        await clearAllClientCaches();
      } else {
        invalidateAllCaches();
      }

      syncBannersAndDemoControls();
      if (adminPwChanged) {
        showToast("配置已保存 · 已更新管理员密码，下次配置时需验证密码");
      } else {
        showToast(
          updated.uid
            ? `配置已保存 · 已绑定账号 ${updated.uid}`
            : "配置已保存"
        );
      }

      closeSettingsModal();
      await loadDashboard({ animateCharts: true });
      if (!state.demoMode) {
        connectLiveEventStream();
        syncFallbackPollInterval();
      }

      if (updated.uid && updated.uid !== prevUid && updated.enabled) {
        schedulePostMutationRefreshes([2800, 7500]);
      }
    } catch (err) {
      showToast(`保存配置失败: ${err.message}`, "err");
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  });

  // Native <dialog id="zoneLookupModal"> One-Off Video Partition Query
  const zoneLookupModal = document.getElementById("zoneLookupModal");
  document.getElementById("btnCloseZoneLookupModal")?.addEventListener("click", closeZoneLookupModal);
  document.getElementById("btnZoneLookupClear")?.addEventListener("click", () =>
    resetZoneLookupView(zoneLookupValidator, { clearInput: true, focusInput: true })
  );
  zoneLookupModal?.addEventListener("close", () => {
    zoneLookupModal.returnValue = "";
    state.zoneLookupReqSeq += 1;
    if (state.zoneLookupAbortController) {
      state.zoneLookupAbortController.abort();
      state.zoneLookupAbortController = null;
    }
    const submitBtn = document.getElementById("btnZoneLookupSubmit");
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = "查询分区";
    }
  });
  installDialogLightDismissFallback(zoneLookupModal);

  const zoneLookupForm = document.getElementById("zoneLookupForm");
  zoneLookupForm?.setAttribute("novalidate", "");
  zoneLookupForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (zoneLookupValidator && !zoneLookupValidator.validateAllForSubmit()) {
      return;
    }
    const rawQuery = document.getElementById("zoneLookupInput")?.value.trim() || "";
    if (!rawQuery) return;
    await performZoneLookup(rawQuery);
  });

  // Resize Sync for Sliding Rails
  let resizeRaf = 0;
  window.addEventListener("resize", () => {
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(() => {
      syncSlidingIndicators();
    });
  });
}

/* ---------- Persistent Cache Hydration ---------- */

async function hydrateCachesFromIndexedDB() {
  try {
    const rows = await idbGetAllRecent();
    if (!Array.isArray(rows) || rows.length === 0) return;
    for (const row of rows) {
      const k = String(row.k || "");
      const v = row.v;
      if (!v || typeof v !== "object") continue;
      if (k.startsWith("dash:")) {
        const uid = k.slice(5);
        if (uid && !state.dashboardCache.has(uid)) {
          // Mark IDB-hydrated entries from prior sessions as stale so UI paints instantly AND always revalidates
          state.dashboardCache.set(uid, {
            ...v,
            uid,
            stamp: "idb-hydrated",
            fetchedAtMs: Number(v.fetchedAtMs || row.t || 0),
          });
        }
      } else if (k.startsWith("snaps:")) {
        const parts = k.split(":");
        const uid = parts[1] || "";
        const hours = Number(parts[2] || 0);
        const mapKey = `${uid}:${hours}`;
        if (uid && Array.isArray(v.snapshots) && !state.snapshotCache.has(mapKey)) {
          state.snapshotCache.set(mapKey, {
            ...v,
            uid,
            hours,
            stamp: "idb-hydrated",
            fetchedAtMs: Number(v.fetchedAtMs || row.t || 0),
          });
        }
      }
    }
  } catch {
    // Ignore IDB hydration failures cleanly
  }
}

/* ---------- Application Boot ---------- */

async function init() {
  window.__biliAppBooted = true;
  try {
    sessionStorage.removeItem("bilipulse_sw_recover");
  } catch {}
  applyTheme(getStoredTheme(), false);
  sidebarDrawerCtrl = setupResponsiveSidebar();
  wireCopyButtons();
  const settingsValidator = wireAccessibleSettingsForm();
  const accountValidator = wireAccessibleAccountForm();
  const zoneLookupValidator = wireAccessibleZoneLookupForm();
  bindEvents(settingsValidator, accountValidator, zoneLookupValidator);

  // Sync sliding indicators immediately (no fly-in from 0,0)
  syncSlidingIndicators({ immediate: true });
  requestAnimationFrame(() => {
    syncSlidingIndicators({ immediate: true });
  });
  if (document.fonts && typeof document.fonts.ready?.then === "function") {
    document.fonts.ready.then(() => syncSlidingIndicators({ immediate: true })).catch(() => {});
  }

  // 1) Synchronous instant boot hydration from localStorage (<15ms first paint, 0ms network wait!)
  const storedUid = getStoredActiveUid();
  const initHours = Math.max(0, Math.round(Number(state.hours) || 0));
  let hydratedFromBoot = false;
  const early = window.__biliEarlyBootstrap;
  window.__biliEarlyBootstrap = null;
  const bootSnap = readBootSnapshot(storedUid, initHours, early?.snapshot);
  if (bootSnap?.dashboard?.settings?.uid) {
    const bootData = bootSnap.dashboard;
    const bootUid = String(bootData.settings.uid).trim();
    state.backendSettings = bootData.settings;
    state.backendUid = bootUid;
    state.activeUid = bootUid;
    if (bootData.admin_auth && bootData.admin_auth.enabled) {
      // Never trust localStorage to promote authenticated=true; wait for fresh network response
      syncAdminAuthState({
        ...bootData.admin_auth,
        authenticated: false,
      });
    }
    syncAccountsFromDashboard(bootData, { confirmed: false });
    populateSettingsForm(
      bootData.settings?.admin_auth
        ? { ...bootData.settings, admin_auth: null }
        : bootData.settings
    );
    renderDashboard(bootData, {
      animateCharts: false,
      isLiveTick: false,
      instant: true,
      fromCache: true,
    });
    hydratedFromBoot = true;
  }

  // 2) Load multi-account / multi-window IndexedDB cache in parallel with network fetch
  void hydrateCachesFromIndexedDB();

  // 3) Consume early <head> parallel fetch (already in flight while CSS/JS loaded!) or fetch fresh
  let initialData = null;
  let initialNotModified = false;
  const bootSeq = state.dashboardReqSeq;
  const bootUid = state.activeUid;
  const reqGlobalEpoch = state.globalCacheEpoch;
  try {
    if (early && early.hours === initHours && early.uid === storedUid && early.promise) {
      const earlyRes = await early.promise;
      if (earlyRes?.notModified) {
        if (earlyRes.rev > state.liveEventRev) {
          state.liveEventRev = earlyRes.rev;
        }
        if (
          hydratedFromBoot &&
          bootSnap?.validator?.url === earlyRes.url &&
          bootSnap.validator.etag === earlyRes.etag
        ) {
          initialData = bootSnap.dashboard;
          initialNotModified = true;
          if (earlyRes.etag && earlyRes.url && !state.demoMode) {
            setCachedEtagEntry(earlyRes.url, earlyRes.etag, initialData);
          }
          const resolvedEarlyUid = String(initialData?.settings?.uid || storedUid || "").trim();
          if (resolvedEarlyUid && !state.demoMode && state.globalCacheEpoch === reqGlobalEpoch) {
            cacheDashboardData(resolvedEarlyUid, initialData, { persist: false });
            cacheOverviewSnapshots(
              resolvedEarlyUid,
              initHours,
              Array.isArray(initialData.snapshots) ? initialData.snapshots : [],
              { downsampled: Boolean(initialData.snapshots_downsampled), persist: false }
            );
          }
        }
      } else if (earlyRes?.data) {
        initialData = earlyRes.data;
        if (earlyRes.rev > state.liveEventRev) {
          state.liveEventRev = earlyRes.rev;
        }
        if (earlyRes.etag && earlyRes.url && !state.demoMode) {
          setCachedEtagEntry(earlyRes.url, earlyRes.etag, initialData);
        }
        const resolvedEarlyUid = String(initialData?.settings?.uid || storedUid || "").trim();
        if (resolvedEarlyUid && !state.demoMode && state.globalCacheEpoch === reqGlobalEpoch) {
          cacheDashboardData(resolvedEarlyUid, initialData);
          cacheOverviewSnapshots(
            resolvedEarlyUid,
            initHours,
            Array.isArray(initialData.snapshots) ? initialData.snapshots : [],
            { downsampled: Boolean(initialData.snapshots_downsampled) }
          );
        }
      }
    }
    if (!initialData && !state.demoMode && state.dashboardReqSeq === bootSeq) {
      initialData = await fetchDashboardPayload({
        uid: storedUid,
        hours: initHours,
        includeAccounts: true,
        videoLimit: LEADERBOARD_PAGE_SIZE,
        maxPoints: DASHBOARD_CHART_MAX_POINTS,
      });
    }
    state.lastDashboardSyncMs = Date.now();
  } catch (err) {
    if (!hydratedFromBoot && !state.demoMode && state.dashboardReqSeq === bootSeq) {
      showToast(`后端连接异常，已启动本地示例数据: ${err.message}`, "warn");
    }
  }

  const userInteractedDuringBoot =
    state.demoMode || state.dashboardReqSeq !== bootSeq || state.activeUid !== bootUid;

  if (!userInteractedDuringBoot) {
    if (initialData) {
      syncAccountsFromDashboard(initialData, { confirmed: true });
      if (initialData.admin_auth) {
        syncAdminAuthState(initialData.admin_auth);
      }
      if (initialData.settings) {
        populateSettingsForm(initialData.settings);
        const resolvedInitUid = String(initialData.settings.uid || "").trim();
        if (storedUid && resolvedInitUid !== storedUid) {
          setStoredActiveUid("");
        }
      }
    }

    if (!state.backendUid) {
      await activateDemoMode({ showNotification: false });
    } else if (initialData) {
      if (!initialNotModified) {
        renderDashboard(initialData, {
          animateCharts: !hydratedFromBoot,
          animateDuration: 220,
          isLiveTick: false,
        });
      }
      if (Number(state.hours) !== initHours) {
        loadOverviewSnapshots(state.hours, { animateCharts: false, uid: state.backendUid });
      }
    }
  } else if (initialData?.admin_auth) {
    syncAdminAuthState(initialData.admin_auth);
  }

  bindLiveSyncLifecycle();
  if (!state.demoMode) {
    connectLiveEventStream();
  }
  syncFallbackPollInterval();
}

init();
