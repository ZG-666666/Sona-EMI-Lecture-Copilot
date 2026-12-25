const CACHE_NAME = "sona-v6-6";
const DICT_CACHE_NAME = "sona-dict-v1";
const STATIC_ASSETS = [
  "/",
  "/manifest.json",
  "/static/styles.css?v=66",
  "/static/app.js?v=66",
  "/static/draft_store.js",
  "/static/auto_crop.js"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((k) => k !== CACHE_NAME && k !== DICT_CACHE_NAME)
          .map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (url.pathname === "/api/dict/core") {
    event.respondWith(
      caches.open(DICT_CACHE_NAME).then((cache) =>
        cache.match(event.request).then((hit) => {
          if (hit) return hit;
          return fetch(event.request).then((resp) => {
            if (resp && resp.ok) cache.put(event.request, resp.clone());
            return resp;
          });
        })
      )
    );
    return;
  }
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/ws/") || url.pathname.endsWith("pcm_worklet.js")) {
    return;
  }
  event.respondWith(
    fetch(event.request).catch(() => caches.match(event.request))
  );
});
