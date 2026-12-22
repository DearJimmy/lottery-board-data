// sw.js — Taiwan Lottery Board Service Worker (PWA 離線快取)
// 策略：
// - JSON 資料（*.json, /api/*）：Network-First（失敗時回退快取，避免看板斷網全空）
// - 靜態資源與底圖（HTML / PNG / JPG / SVG / JS / CSS）：Cache-First

const CACHE_STATIC = "lottery-static-v2026-12-22-r02";
const CACHE_DATA = "lottery-data-v2026-12-22-r02";

const PRECACHE_ASSETS = [
  "/",
  "/index.html",
  "/manifest.json",
  "/bg.png?v=2026.12.22-r02"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_STATIC).then((cache) => cache.addAll(PRECACHE_ASSETS).catch(() => {}))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  const validCaches = new Set([CACHE_STATIC, CACHE_DATA]);
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.filter((k) => !validCaches.has(k)).map((k) => caches.delete(k))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  const isData =
    url.pathname.endsWith(".json") ||
    url.pathname.startsWith("/api/");

  if (isData) {
    // Network-First
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_DATA).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req))
    );
    return;
  }

  // Cache-First for static assets & background images
  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) return cached;
      return fetch(req).then((res) => {
        if (res && res.ok && !url.pathname.endsWith("sw.js")) {
          const copy = res.clone();
          caches.open(CACHE_STATIC).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      });
    })
  );
});
