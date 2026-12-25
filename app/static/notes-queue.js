// Заметки, которые ещё не дошли до сервера. Лежат в памяти телефона (IndexedDB) и уходят сами, когда есть сеть.
// Голос хранится кусочками по 5 секунд: каждый сразу пишется на диск, поэтому сбой не портит уже записанное.
// Файл общий для страницы и для sw.js: на Android заметки отправляются и при закрытом приложении.
const NoteQueue = (() => {
  const BATCH = 700 * 1024;
  let base;
  const open = () => base = base || new Promise((ok, fail) => {
    const r = indexedDB.open('lg-notes', 2);
    r.onupgradeneeded = () => {
      const names = r.result.objectStoreNames;
      if (!names.contains('notes')) r.result.createObjectStore('notes', {keyPath: 'uid'});
      if (!names.contains('parts')) r.result.createObjectStore('parts', {keyPath: ['uid', 'i']});
    };
    r.onsuccess = () => { const d = r.result; d.onversionchange = () => { d.close(); base = null; }; d.onclose = () => { base = null; }; ok(d); };
    r.onerror = () => { base = null; fail(r.error); };
  });
  const run = async (mode, make, stores = ['notes']) => {
    const tx = (await open()).transaction(stores, mode), out = {};
    return new Promise((ok, fail) => {
      tx.oncomplete = () => ok(out.value !== undefined ? out.value : out.req && out.req.result);
      tx.onerror = tx.onabort = () => fail(tx.error || new DOMException('aborted', 'AbortError'));
      out.req = make(tx.objectStore('notes'), stores[1] && tx.objectStore('parts'), out);
    });
  };
  const range = (uid, from = 0, to = Infinity) => IDBKeyRange.bound([uid, from], [uid, to]);
  const both = ['notes', 'parts'];
  const all = () => run('readonly', s => s.getAll());
  const get = uid => run('readonly', s => s.get(uid));
  const put = note => run('readwrite', s => s.put(note));
  const del = uid => run('readwrite', (s, p) => { p.delete(range(uid)); s.delete(uid); }, both);
  const edit = (uid, change) => run('readwrite', (s, _, out) => {          // прочитать и записать за один шаг
    s.get(uid).onsuccess = e => { const n = e.target.result; if (n) { Object.assign(n, change); s.put(n); out.value = n; } };
  });
  const addPart = (uid, i, data, secs) => run('readwrite', (s, p) => {     // кусочек и счётчик — вместе или никак
    p.put({uid, i, data});
    s.get(uid).onsuccess = e => { const n = e.target.result; n.parts = i + 1; n.secs = secs; s.put(n); };
  }, both);
  const parts = (uid, from = 0, limit = Infinity) => run('readonly', (s, p, out) => {
    let size = 0; out.value = [];
    p.openCursor(range(uid, from)).onsuccess = e => {
      const c = e.target.result;
      if (!c || (size && size + c.value.data.byteLength > limit)) return;
      size += c.value.data.byteLength; out.value.push(c.value); c.continue();
    };
  }, both);
  const drop = (uid, below = Infinity) => run('readwrite', (s, p) => { p.delete(range(uid, 0, below - 1)); }, both);

  async function post(url, body) {
    const r = await fetch(url, {method: 'POST', headers: {'X-Ajax': '1'}, body, redirect: 'manual', credentials: 'same-origin',
      signal: AbortSignal.timeout ? AbortSignal.timeout(90000) : undefined});
    if (r.type === 'opaqueredirect') return {state: 'login'};
    if (r.ok) return {state: 'ok', ...await r.json()};
    return {state: r.status === 507 ? 'full' : r.status >= 500 || r.status === 429 || r.status === 408 ? 'later' : r.status === 409 ? 'other' : 'refused'};
  }
  const form = (n, keys) => { const f = new FormData(); for (const k of keys) f.set(k, n[k] ?? ''); return f; };

  async function sendVoice(n) {                   // сервер говорит, сколько кусочков у него есть, шлём следующие
    let have = n.have || 0, stuck = 0;
    for (;;) {
      const list = await parts(n.uid, have, BATCH);
      if (!list.length) break;
      if (list[0].i !== have) return 'refused';
      const f = form(n, ['uid', 'me', 'lead', 'at', 'mime', 'kind']);
      f.set('start', have); f.set('count', list.length); f.set('secs', Math.round((await get(n.uid))?.secs || 0));
      f.set('audio', new Blob(list.map(p => p.data), {type: n.mime}), 'note');
      const r = await post('/notes/audio', f);
      if (r.state !== 'ok') return r.state;
      if (r.have <= have && ++stuck > 2) return 'later';
      have = r.have;
      let known;
      try { known = await edit(n.uid, {have, sid: r.id}); } catch (e) {      // память полна: стираем то, что сервер уже получил
        await drop(n.uid, have); known = await edit(n.uid, {have, sid: r.id}).catch(() => n);
      }
      if (!known) return 'ok';
    }
    return 'ok';
  }

  async function send(n) {
    if (n.nid) return (await post(`/notes/${n.nid}/hide`, form(n, ['me']))).state;
    if (n.parts !== undefined) {
      const got = await sendVoice(n);
      n = await get(n.uid) || n;
      if (got !== 'ok' || n.rec) return got === 'ok' ? 'going' : got;
      if ((n.have || 0) < n.parts) return 'later';
    }
    const f = form(n, ['uid', 'me', 'lead', 'at', 'text']);
    if (n.secs) f.set('secs', Math.round(n.secs));
    if (n.state) f.set('state', n.state);
    if (n.audio) f.set('audio', new Blob([n.audio], {type: n.mime}), 'note');   // записи прежней версии приложения
    if (n.hidden) f.set('hidden', '1');
    const r = await post('/notes/sync', f);
    if (r.state === 'ok') await edit(n.uid, {sid: r.id});
    return r.state;
  }

  async function flush() {                        // короткие заметки вперёд, длинные записи следом
    const week = Date.now() - 7 * 864e5;
    let result = 'ok';
    for (const n of (await all()).sort((a, b) => (a.parts || 0) - (b.parts || 0) || a.at - b.at)) {
      if (n.sent) { if (n.sentAt < week) await del(n.uid); continue; }
      const got = await send(n);                  // нет сети — fetch бросит ошибку, заметка останется в очереди
      if (got === 'login') return got;
      if (got === 'later') { result = got; continue; }
      if (got === 'other' || got === 'going') continue;
      if (got === 'refused' || got === 'full') { await edit(n.uid, {problem: got}); continue; }
      const now = await get(n.uid);
      if (!now || !!now.hidden !== !!n.hidden) continue;   // удалили, пока отправлялась: уйдёт ещё раз с отметкой
      await edit(n.uid, {sent: true, sentAt: Date.now(), problem: '', audio: null});
      if (now.parts !== undefined) await drop(n.uid);      // запись уже на сервере, место в телефоне освобождаем
    }
    return result;
  }
  const sync = () => self.navigator.locks ? navigator.locks.request('lg-notes', flush) : flush();
  const free = async () => {                      // срочно освободить место: стереть то, что сервер уже получил
    for (const n of await all()) if (n.have) await drop(n.uid, n.have);
  };
  return {all, get, put, del, edit, addPart, parts, sync, free};
})();
