/* Service worker dell'app Campane.
   Tiene in memoria solo la "scatola" dell'app (pagina, icone, caratteri) così si
   apre subito anche con rete lenta. I comandi e lo stato (/api, /registro/api)
   passano SEMPRE dalla rete: mai dati vecchi per le campane. */
var CACHE = 'campane-app-v1';
var SHELL = ['/', '/manifest.webmanifest', '/icons/icon-192.png', '/icons/apple-touch-icon.png',
  '/fonts/Barlow-Medium.woff2', '/fonts/Barlow-SemiBold.woff2', '/fonts/Barlow-Bold.woff2',
  '/fonts/BarlowCondensed-SemiBold.woff2', '/fonts/BarlowCondensed-Bold.woff2'];

self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) {
    return Promise.all(SHELL.map(function (u) {
      return fetch(u, { credentials: 'include', cache: 'no-cache' }).then(function (r) {
        if (r.ok && !r.redirected) return c.put(u, r);
      }).catch(function () {});
    }));
  }).then(function () { return self.skipWaiting(); }));
});

self.addEventListener('activate', function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;
  var url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.indexOf('/api/') === 0 || url.pathname.indexOf('/registro/api/') === 0) return;

  // pagina: prima la rete (sempre aggiornata), se manca la rete quella salvata
  if (req.mode === 'navigate') {
    if (url.pathname !== '/' && url.pathname !== '/index.html') return;
    e.respondWith(fetch(req).then(function (r) {
      if (r.ok && r.type === 'basic' && !r.redirected) {
        var copy = r.clone();
        caches.open(CACHE).then(function (c) { c.put('/', copy); });
      }
      return r;
    }).catch(function () {
      return caches.match('/');
    }));
    return;
  }

  // icone e caratteri: dalla memoria, poi rete
  if (url.pathname.indexOf('/fonts/') === 0 || url.pathname.indexOf('/icons/') === 0 || url.pathname === '/manifest.webmanifest') {
    e.respondWith(caches.match(req).then(function (hit) {
      return hit || fetch(req).then(function (r) {
        if (r.ok) { var copy = r.clone(); caches.open(CACHE).then(function (c) { c.put(req, copy); }); }
        return r;
      });
    }));
  }
});
