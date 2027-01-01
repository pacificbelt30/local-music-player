const CACHE = "lmp-v20";
const SHELL = ["/fonts/noto-sans-jp-ui.woff2", "/", "/css/app.css", "/js/api.js", "/js/app.js", "/js/workspace.js", "/js/sync-tracks.js", "/js/panel-lifecycle.js", "/js/download-preferences.js", "/js/redownload.js", "/js/queue.js", "/js/library.js", "/js/player.js", "/js/navigation.js", "/js/playlists.js", "/js/settings.js", "/js/syncthing.js", "/js/debug.js", "/js/oauth-status.js", "/js/syncthing-status.js"];

self.addEventListener("install", (e) => {
  // A new Cache Storage name alone can still reuse the previous build's HTTP cache.
  const requests = SHELL.map(path => new Request(new URL(path, self.location.origin), {cache: "reload"}));
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(requests)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k.startsWith("lmp-v") && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);

  // Network-first for API calls and media streams
  if (url.pathname.startsWith("/api/")) {
    e.respondWith(fetch(e.request).catch(() => new Response(
      JSON.stringify({detail: "接続できません。通信状態を確認して再試行してください"}),
      {status: 503, headers: {"Content-Type": "application/json"}},
    )));
    return;
  }

  // Cache-first for shell assets
  e.respondWith(
    caches.match(e.request, {cacheName: CACHE}).then((cached) => cached || fetch(e.request).then((res) => {
      if (res.ok && e.request.method === "GET") {
        caches.open(CACHE).then((c) => c.put(e.request, res.clone()));
      }
      return res;
    }))
  );
});
