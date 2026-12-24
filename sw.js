// sw.js — Taiwan Lottery Board Service Worker (PWA 離線快取 + 熱更新即時刷新)
// 策略：
// - JSON 資料、API 與 HTML（/, *.html, *.json, /api/*）：Network-First（刷新頁面即載入新版，斷網回退快取）
// - 帶版號 ?v= 的底圖與靜態圖檔（PNG / JPG / WEBP / SVG）：Cache-First

const CACHE_STATIC = "lottery-static-v2026-12-24-r03";
const CACHE_DATA = "lottery-data-v2026-12-24-r03";

const PRECACHE_ASSETS = [
  "/",
  "/index.html",
  "/manifest.json",
  "/bg.png?v=2026.12.24-r03"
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
  if (url.pathname.endsWith("sw.js")) return;
  if (url.pathname.startsWith("/api/")) return;

  const isNetworkFirst =
    url.pathname === "/" ||
    url.pathname.endsWith(".html") ||
    url.pathname.endsWith(".json");

  if (isNetworkFirst) {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_DATA).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req).then((cached) => cached || new Response("", { status: 503, statusText: "Offline" })))
    );
    return;
  }

  // Cache-First for versioned images & static assets
  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) return cached;
      return fetch(req).then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_STATIC).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      });
    })
  );
});
