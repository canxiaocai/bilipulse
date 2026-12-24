/**
 * BiliPulse // SIGNAL STUDIO — versioned, public app shell.
 * The server still inlines live data on an uncontrolled first visit to /.
 * Only the static template goes into Cache Storage, never a personalized page.
 */

const CACHE_VERSION = "bilipulse-shell-v20261224c";
const ASSET_CACHE = "bilipulse-assets-v20261224c";
const ALLOWED_CACHES = new Set([CACHE_VERSION, ASSET_CACHE]);
const SHELL_URL = "/static/index.html?v=20261224c";

const PRECACHE_URLS = [
  "/static/tokens-layout.css?v=20261224c",
  "/static/styles.css?v=20261224c",
  "/static/app.js?v=20261224c",
  "/static/cache-store.js?v=20261224c",
  "/static/charts.js?v=20261224c",
  "/static/motion.js?v=20261224c",
  "/static/demo-data.js?v=20261224c",
];

async function cachePublicShell() {
  const response = await fetch(SHELL_URL, { credentials: "omit", redirect: "error" });
  if (!response.ok) throw new Error("App shell unavailable");
  const html = await response.clone().text();
  if (!html.includes("<!--__BILI_INLINE_BOOTSTRAP__-->") || html.includes('id="bili-inline-bootstrap"')) {
    throw new Error("Expected a public app shell");
  }
  const cache = await caches.open(CACHE_VERSION);
  await cache.put(SHELL_URL, response);
}

self.addEventListener("install", (event) => {
  // Keep the previous worker active if any required file fails to download.
  event.waitUntil(
    Promise.all([
      cachePublicShell(),
      caches.open(ASSET_CACHE).then((cache) => cache.addAll(PRECACHE_URLS)),
    ]).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => /^bilipulse-(shell|assets)-v/.test(key) && !ALLOWED_CACHES.has(key))
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Never intercept API calls, SSE streams, or SW script itself
  if (url.pathname.startsWith("/api/") || url.pathname === "/sw.js") {
    return;
  }

  // Versioned static assets (/static/*?v=...): Cache-First (immutable)
  if (url.pathname.startsWith("/static/") && url.searchParams.has("v")) {
    event.respondWith(
      caches.open(ASSET_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        if (cached) return cached;
        const fresh = await fetch(request);
        if (fresh && fresh.ok && fresh.status === 200) {
          cache.put(request, fresh.clone()).catch(() => {});
        }
        return fresh;
      })
    );
    return;
  }

  if (url.pathname === "/" || url.pathname === "/index.html") {
    event.respondWith(
      caches.open(CACHE_VERSION).then(async (cache) => {
        const shell = await cache.match(SHELL_URL);
        if (shell) return shell;
        // Cache eviction: allow the server to bootstrap this visit, without caching user data.
        return fetch(url.pathname === "/" ? request : "/")
          .catch(() => new Response("Offline", { status: 503 }));
      })
    );
  }
});
