// Keeps the emergency card page itself available with no connection.
// Network first, so an edited card is always fresh when online; the cached
// page then shows the last data the page saved for itself.
const CACHE = 'mc-card-v1';

self.addEventListener('install', (e) => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then((c) => c.add('/card.html')).catch(() => {}));
});

self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin || url.pathname !== '/card.html') return;
  e.respondWith(
    fetch(e.request)
      .then((res) => {
        // Only keep the real page, never a sign-in redirect.
        if (res.ok && !res.redirected) caches.open(CACHE).then((c) => c.put('/card.html', res.clone()));
        return res;
      })
      .catch(() => caches.match('/card.html'))
  );
});
