const VERSION = "v24";
const CACHE = "spice-villa-" + VERSION;
const SHELL = ["/", "/static/style.css?v=" + VERSION, "/static/app.js?v=" + VERSION,
  "/static/manifest.webmanifest", "/static/img/restaurant-ambience.svg",
  "/static/icons/icon-192.png", "/static/icons/icon-512.png"];
self.addEventListener("install", e => {
  // Fetch the fresh shell bypassing HTTP cache so a new version never
  // precaches stale assets, then activate immediately.
  e.waitUntil(caches.open(CACHE)
    .then(c => c.addAll(SHELL.map(u => new Request(u, {cache: "reload"}))))
    .then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)));
    await self.clients.claim();
    // Force every open tab onto the new version exactly once. This rescues
    // pages still running an old shell that has no update listener of its
    // own (the stale-cache bug). Activate fires once per version, and the
    // page-side sessionStorage guard prevents any reload loop.
    const wins = await self.clients.matchAll({type: "window", includeUncontrolled: true});
    await Promise.all(wins.map(w => {
      try { return w.navigate(w.url); } catch (_) { return null; }
    }));
  })());
});
self.addEventListener("message", e => {
  if (e.data === "SKIP_WAITING") self.skipWaiting();
  if (e.data === "VERSION" && e.source) e.source.postMessage({type: "VERSION", version: VERSION});
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (url.pathname.startsWith("/api/")) return; // live data always from network
  if (e.request.mode === "navigate") {
    // Page shell: cache-first = instant open; fresh shell fetched in
    // background. A new SW version force-reloads tabs on activate, so a
    // cached shell can never pin the user to an old release.
    e.respondWith(caches.match("/").then(cached => {
      const network = fetch(e.request).then(r => {
        const copy = r.clone();
        caches.open(CACHE).then(c => c.put("/", copy));
        return r;
      }).catch(() => cached);
      return cached || network;
    }));
    return;
  }
  // Static assets are versioned (?v=v24) in index.html, so a new release
  // uses new URLs; stale-while-revalidate keeps repeat loads instant.
  e.respondWith(caches.match(e.request).then(cached => {
    const network = fetch(e.request).then(r => {
      const copy = r.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy));
      return r;
    }).catch(() => cached);
    return cached || network;
  }));
});
