// Приложение на телефоне. Без сети открываются последние «Новые», «В работе» и просмотренные лиды: чтобы записать заметку.
// Эти страницы лежат в памяти телефона и стираются при выходе из аккаунта.
importScripts('/static/notes-queue.js');
const CACHE = 'lg-shell-34', PAGES = 'lg-pages', OFFLINE = '/static/offline.html';
const page = u => u.origin === location.origin && !u.search && /^\/(leads(\/\d+)?|about(\/offers)?)?$/.test(u.pathname);
const keep = async (name, key, r) => { if (r.ok && !r.redirected && r.type === 'basic') await (await caches.open(name)).put(key, r); };

// Сервер перезапускается или просыпается: Render отвечает 502–504. Для нас это то же, что нет связи
const up = r => { if (r.status >= 502 && r.status <= 504) throw new Error('server ' + r.status); return r; };

// Куски списков и открытые карточки: без сети видно то, что уже открывали. Храним последние 300
const PART = /^\/leads\/(rows|\d+\/card)$/;
const trim = async () => { const c = await caches.open(PAGES), k = (await c.keys()).filter(r => PART.test(new URL(r.url).pathname)); await Promise.all(k.slice(0, -300).map(r => c.delete(r))); };

self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll([OFFLINE, '/static/logo.svg'].map(f => new Request(f, {cache: 'reload'}))))); self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(k => Promise.all(k.filter(n => n !== CACHE && n !== PAGES).map(n => caches.delete(n)))).then(() => self.clients.claim())); });

self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin) return;
  if (e.request.mode === 'navigate') {
    if (u.pathname === '/login' || u.pathname === '/logout') e.waitUntil(caches.delete(PAGES));
    e.respondWith(fetch(e.request).then(up).then(r => { if (page(u)) e.waitUntil(keep(PAGES, u.pathname, r.clone())); return r; })
      .catch(async () => (/^\/(leads(\/\d+)?|about(\/offers)?)?$/.test(u.pathname) && await caches.match(u.pathname, {cacheName: PAGES})) || caches.match(OFFLINE)));
  } else if (PART.test(u.pathname)) {
    e.respondWith(fetch(e.request).then(up).then(r => { e.waitUntil(keep(PAGES, e.request, r.clone()).then(trim)); return r; })
      .catch(async () => await caches.match(e.request, {cacheName: PAGES}) || Response.error()));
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
