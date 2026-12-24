// Приложение на телефоне. Без сети открываются последние «Новые», «В работе» и просмотренные лиды: чтобы записать заметку.
// Эти страницы лежат в памяти телефона и стираются при выходе из аккаунта.
importScripts('/static/notes-queue.js');
const CACHE = 'lg-shell-17', PAGES = 'lg-pages', OFFLINE = '/static/offline.html';
const page = u => u.origin === location.origin && !u.search && /^\/(leads(\/\d+)?)?$/.test(u.pathname);
const keep = async (name, key, r) => { if (r.ok && !r.redirected && r.type === 'basic') await (await caches.open(name)).put(key, r); };

self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll([OFFLINE, '/static/icon-192.png']))); self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(k => Promise.all(k.filter(n => n !== CACHE && n !== PAGES).map(n => caches.delete(n)))).then(() => self.clients.claim())); });

self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin) return;
  if (e.request.mode === 'navigate') {
    if (u.pathname === '/login' || u.pathname === '/logout') e.waitUntil(caches.delete(PAGES));
    e.respondWith(fetch(e.request).then(r => { if (page(u)) e.waitUntil(keep(PAGES, u.pathname, r.clone())); return r; })
      .catch(async () => (/^\/(leads(\/\d+)?)?$/.test(u.pathname) && await caches.match(u.pathname, {cacheName: PAGES})) || caches.match(OFFLINE)));
  } else if (u.pathname.startsWith('/static/') && u.searchParams.has('v')) {
    e.respondWith(caches.match(e.request).then(hit => hit || fetch(e.request).then(r => { e.waitUntil(keep(CACHE, e.request, r.clone())); return r; })));
  }
});
self.addEventListener('message', e => {
  if (!e.data?.warm) return;
  e.waitUntil(Promise.all([
    ...e.data.files.map(async f => { if (!await caches.match(f)) await keep(CACHE, f, await fetch(f)); }),
    ...e.data.warm.map(async p => keep(PAGES, p, await fetch(p, {redirect: 'error'})))]).catch(() => {}));
});
self.addEventListener('sync', e => { if (e.tag === 'notes') e.waitUntil(NoteQueue.sync().then(r => { if (r === 'later') throw new Error(r); })); });
