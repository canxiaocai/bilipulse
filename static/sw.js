/**
 * BiliPulse // SIGNAL STUDIO — Instant App-Shell Service Worker
 * - Versioned /static/*?v=... assets: Cache-First (0ms disk hit)
 * - Navigation '/' (App Shell): Stale-While-Revalidate (~5ms instant paint, background update)
 * - /api/* and SSE (/api/events): Always bypass SW completely
 */

const CACHE_VERSION = "bilipulse-shell-v20261211a";
const ASSET_CACHE = "bilipulse-assets-v20261211a";
const ALLOWED_CACHES = new Set([CACHE_VERSION, ASSET_CACHE]);

const PRECACHE_URLS = [
  "/static/tokens-layout.css?v=20261211a",
  "/static/styles.css?v=20261211a",
  "/static/app.js?v=20261211a",
  "/static/cache-store.js?v=20261211a",
  "/static/charts.js?v=20261211a",
  "/static/motion.js?v=20261211a",
  "/static/demo-data.js?v=20261211a",
];

const INLINE_BOOTSTRAP_RE =
  /<script id="bili-inline-bootstrap" type="application\/json">[\s\S]*?<\/script>/;

async function stripInlineBootstrap(response) {
  try {
    const html = await response.text();
    const cleaned = INLINE_BOOTSTRAP_RE.test(html)
      ? html.replace(INLINE_BOOTSTRAP_RE, "")
      : html;
    return new Response(cleaned, {
      status: 200,
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-cache",
      },
    });
  } catch {
    return response;
  }
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    Promise.all([
      caches
        .open(CACHE_VERSION)
        .then(async (cache) => {
          try {
            const resp = await fetch(
              new Request("/", { credentials: "same-origin", cache: "no-cache" })
            );
            if (resp && resp.ok && resp.status === 200) {
              const shellResp = await stripInlineBootstrap(resp);
              await cache.put(new Request("/", { credentials: "same-origin" }), shellResp);
            }
          } catch {}
        }),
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

  // App shell navigation ('/' or '/index.html' ONLY): Stale-While-Revalidate
  if (url.pathname === "/" || url.pathname === "/index.html") {
    event.respondWith(
      caches.open(CACHE_VERSION).then(async (cache) => {
        const cacheKey = new Request("/", { credentials: "same-origin" });
        const cached = await cache.match(cacheKey);
        const networkPromise = fetch(request)
          .then(async (fresh) => {
            if (fresh && fresh.ok && fresh.status === 200) {
              const shellCopy = await stripInlineBootstrap(fresh.clone());
              cache.put(cacheKey, shellCopy).catch(() => {});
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
