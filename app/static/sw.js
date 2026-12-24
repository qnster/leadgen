// Приложение на телефоне: без сети показываем понятную страницу. Лидов и переписку в памяти телефона не храним.
const CACHE = 'lg-shell-12', OFFLINE = '/static/offline.html';
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll([OFFLINE, '/static/icon-192.png']))); self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(k => Promise.all(k.filter(n => n !== CACHE).map(n => caches.delete(n)))).then(() => self.clients.claim())); });
self.addEventListener('fetch', e => { if (e.request.mode === 'navigate' && e.request.method === 'GET') e.respondWith(fetch(e.request).catch(() => caches.match(OFFLINE))); });
