/**
 * BiliPulse // SIGNAL STUDIO — Persistent Local Telemetry Cache (localStorage + IndexedDB)
 * Enables <15ms instant cold-boot hydration, cross-reload multi-account & multi-window cache,
 * and client-side ETag/304 zero-body revalidation.
 */

const BOOT_STORAGE_KEY = "bilipulse_boot_v1";
const BOOT_MAX_AGE_MS = 24 * 3600 * 1000;
const IDB_NAME = "bilipulse_cache_v1";
const IDB_VERSION = 1;
const IDB_STORE = "kv";
const IDB_MAX_AGE_MS = 24 * 3600 * 1000;
const ETAG_CACHE_MAX_ENTRIES = 160;

let idbPromise = null;
const etagMemoryCache = new Map();
let dashboardValidators = new WeakMap();

/* ---------- Synchronous Boot Snapshot (localStorage) ---------- */

export function readBootSnapshot(expectedUid = "", expectedHours = 24, snapshot = undefined) {
  try {
    const parsed = snapshot === undefined
      ? JSON.parse(localStorage.getItem(BOOT_STORAGE_KEY) || "null")
      : snapshot;
    if (!parsed || typeof parsed !== "object" || !parsed.dashboard) return null;
    if (Date.now() - Number(parsed.savedAtMs || 0) > BOOT_MAX_AGE_MS) {
      return null;
    }
    const cachedUid = String(parsed.uid || parsed.dashboard?.settings?.uid || "").trim();
    if (expectedUid && cachedUid && cachedUid !== expectedUid) {
      return null;
    }
    if (
      expectedHours != null &&
      typeof parsed.hours === "number" &&
      parsed.hours !== Number(expectedHours)
    ) {
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

export function writeBootSnapshot(uid, dashboard, hours = 24, accounts = dashboard?.accounts) {
  const cleanUid = String(uid || dashboard?.settings?.uid || "").trim();
  if (!cleanUid || !dashboard || typeof dashboard !== "object") return;
  // The default request can return two disjoint top-50 boards. Never truncate a
  // representation and then advertise its original ETag, or overwrite it with an expanded view.
  if (Number(hours) !== 24 || dashboard.top_videos?.length > 100 || dashboard.snapshots?.length > 480) {
    return;
  }
  try {
    const validator = accounts === dashboard.accounts ? dashboardValidators.get(dashboard) : null;
    const payload = {
      v: 2,
      uid: cleanUid,
      hours: 24,
      savedAtMs: Date.now(),
      validator: validator || null,
      dashboard: { ...dashboard, accounts: Array.isArray(accounts) ? accounts : [] },
    };
    localStorage.setItem(BOOT_STORAGE_KEY, JSON.stringify(payload));
  } catch {
    // QuotaExceededError or private mode — ignore cleanly
  }
}

export function clearBootSnapshot() {
  try {
    localStorage.removeItem(BOOT_STORAGE_KEY);
    localStorage.removeItem("bilipulse_boot_etag_v1"); // Legacy, unpaired validator
  } catch {
    // Ignore storage errors
  }
}

/* ---------- Asynchronous Multi-Account & History Cache (IndexedDB) ---------- */

function openIdb() {
  if (idbPromise) return idbPromise;
  if (typeof indexedDB === "undefined") {
    idbPromise = Promise.resolve(null);
    return idbPromise;
  }
  idbPromise = new Promise((resolve) => {
    try {
      const req = indexedDB.open(IDB_NAME, IDB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(IDB_STORE)) {
          db.createObjectStore(IDB_STORE, { keyPath: "k" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
      req.onblocked = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
  return idbPromise;
}

export async function idbPut(key, value) {
  const db = await openIdb();
  if (!db) return;
  try {
    await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, "readwrite");
      tx.objectStore(IDB_STORE).put({ k: String(key), v: value, t: Date.now() });
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    });
  } catch {
    // Ignore IDB write errors
  }
}

export async function idbPutMany(entries) {
  if (!Array.isArray(entries) || entries.length === 0) return;
  const db = await openIdb();
  if (!db) return;
  try {
    const now = Date.now();
    await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, "readwrite");
      const store = tx.objectStore(IDB_STORE);
      for (const [k, v] of entries) {
        store.put({ k: String(k), v, t: now });
      }
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    });
  } catch {
    // Ignore IDB write errors
  }
}

export async function idbGetAllRecent(maxAgeMs = IDB_MAX_AGE_MS) {
  const db = await openIdb();
  if (!db) return [];
  try {
    return await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, "readonly");
      const req = tx.objectStore(IDB_STORE).getAll();
      req.onsuccess = () => {
        const now = Date.now();
        const rows = Array.isArray(req.result) ? req.result : [];
        resolve(rows.filter((r) => r && now - Number(r.t || 0) <= maxAgeMs));
      };
      req.onerror = () => resolve([]);
    });
  } catch {
    return [];
  }
}

export async function idbDelete(key) {
  const db = await openIdb();
  if (!db) return;
  try {
    await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, "readwrite");
      tx.objectStore(IDB_STORE).delete(String(key));
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    });
  } catch {
    // Ignore IDB delete errors
  }
}

export async function idbDeleteByPrefix(prefix) {
  const cleanPrefix = String(prefix || "");
  if (!cleanPrefix) return;
  const db = await openIdb();
  if (!db) return;
  try {
    await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, "readwrite");
      const store = tx.objectStore(IDB_STORE);
      const range =
        typeof IDBKeyRange !== "undefined"
          ? IDBKeyRange.bound(cleanPrefix, `${cleanPrefix}\uffff`)
          : null;
      const req = range ? store.openCursor(range) : store.openCursor();
      req.onsuccess = () => {
        const cursor = req.result;
        if (!cursor) return;
        if (String(cursor.key).startsWith(cleanPrefix)) {
          cursor.delete();
        }
        cursor.continue();
      };
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    });
  } catch {
    // Ignore IDB delete-by-prefix errors
  }
}

export async function idbClearAll() {
  const db = await openIdb();
  if (!db) return;
  try {
    await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, "readwrite");
      tx.objectStore(IDB_STORE).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    });
  } catch {
    // Ignore IDB clear errors
  }
}

/* ---------- Client-Side ETag Conditional GET Cache (304 Not Modified) ---------- */

export function getCachedEtagEntry(url) {
  const key = String(url || "");
  const entry = etagMemoryCache.get(key);
  if (!entry) return null;
  etagMemoryCache.delete(key);
  etagMemoryCache.set(key, entry);
  return entry;
}

export function setCachedEtagEntry(url, etag, data) {
  const key = String(url || "");
  const cleanEtag = String(etag || "").trim();
  if (!key || !cleanEtag) return;
  etagMemoryCache.delete(key);
  etagMemoryCache.set(key, { etag: cleanEtag, data });
  if (key.startsWith("/api/dashboard?") && data && typeof data === "object") {
    dashboardValidators.set(data, { url: key, etag: cleanEtag });
  }
  while (etagMemoryCache.size > ETAG_CACHE_MAX_ENTRIES) {
    const oldest = etagMemoryCache.keys().next().value;
    if (oldest === undefined) break;
    etagMemoryCache.delete(oldest);
  }
}

export function clearCachedEtags() {
  etagMemoryCache.clear();
  dashboardValidators = new WeakMap();
}
