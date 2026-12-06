/**
 * BiliPulse // SIGNAL STUDIO — Instant App-Shell Service Worker
 * - Versioned /static/*?v=... assets: Cache-First (0ms disk hit)
 * - Navigation '/' (App Shell): Stale-While-Revalidate (~5ms instant paint, background update)
 * - /api/* and SSE (/api/events): Always bypass SW completely
 */

const CACHE_VERSION = "bilipulse-shell-v20261206a";
const ASSET_CACHE = "bilipulse-assets-v20261206a";
const ALLOWED_CACHES = new Set([CACHE_VERSION, ASSET_CACHE]);

const PRECACHE_URLS = [
  "/static/tokens-layout.css?v=20261206a",
  "/static/styles.css?v=20261206a",
  "/static/app.js?v=20261206a",
  "/static/cache-store.js?v=20261206a",
  "/static/charts.js?v=20261206a",
  "/static/motion.js?v=20261206a",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    Promise.all([
      caches
        .open(CACHE_VERSION)
        .then((cache) =>
          cache
            .add(new Request("/", { credentials: "same-origin", cache: "no-cache" }))
            .catch(() => {})
        ),
      caches.open(ASSET_CACHE).then((cache) =>
        Promise.allSettled(
          PRECACHE_URLS.map((url) =>
            cache.add(new Request(url, { credentials: "same-origin" }))
          )
        )
      ),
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
            .filter((key) => !ALLOWED_CACHES.has(key))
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

  // App shell navigation ('/' or '/index.html'): Stale-While-Revalidate
  if (
    request.mode === "navigate" ||
    url.pathname === "/" ||
    url.pathname === "/index.html"
  ) {
    event.respondWith(
      caches.open(CACHE_VERSION).then(async (cache) => {
        const cacheKey = new Request("/", { credentials: "same-origin" });
        const cached = await cache.match(cacheKey);
        const networkPromise = fetch(request)
          .then((fresh) => {
            if (fresh && fresh.ok && fresh.status === 200) {
              cache.put(cacheKey, fresh.clone()).catch(() => {});
            }
            return fresh;
          })
          .catch(() => null);

        if (cached) {
          event.waitUntil(networkPromise);
          return cached;
        }
        const net = await networkPromise;
        return net || new Response("Offline", { status: 503 });
      })
    );
  }
});
