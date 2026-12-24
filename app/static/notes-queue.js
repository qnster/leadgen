// Заметки, которые ещё не дошли до сервера. Лежат в памяти телефона (IndexedDB) и уходят сами, когда есть сеть.
// Файл общий для страницы и для sw.js: на Android заметки отправляются и при закрытом приложении.
const NoteQueue = (() => {
  let base;
  const open = () => base = base || new Promise((ok, fail) => {
    const r = indexedDB.open('lg-notes', 1);
    r.onupgradeneeded = () => r.result.createObjectStore('notes', {keyPath: 'uid'});
    r.onsuccess = () => ok(r.result);
    r.onerror = () => { base = null; fail(r.error); };
  });
  const run = async (mode, make) => {
    const tx = (await open()).transaction('notes', mode), req = make(tx.objectStore('notes'));
    return new Promise((ok, fail) => { tx.oncomplete = () => ok(req.result); tx.onerror = tx.onabort = () => fail(tx.error); });
  };
  const all = () => run('readonly', s => s.getAll());
  const get = uid => run('readonly', s => s.get(uid));
  const put = note => run('readwrite', s => s.put(note));
  const del = uid => run('readwrite', s => s.delete(uid));

  async function send(n) {
    const body = new FormData();
    if (n.nid) body.set('me', n.me);
    else {
      for (const k of ['uid', 'me', 'lead', 'at', 'text']) body.set(k, n[k] ?? '');
      if (n.audio) { body.set('secs', n.secs); body.set('audio', new Blob([n.audio], {type: n.mime}), 'note'); }
      if (n.hidden) body.set('hidden', '1');
    }
    const r = await fetch(n.nid ? `/notes/${n.nid}/hide` : '/notes/sync',
      {method: 'POST', headers: {'X-Ajax': '1'}, body, redirect: 'manual', credentials: 'same-origin'});
    if (r.type === 'opaqueredirect') return 'login';
    if (r.ok) return 'ok';
    return r.status >= 500 || r.status === 429 ? 'later' : r.status === 409 ? 'other' : 'refused';
  }

  async function flush() {                        // по одной, от старых к новым; ничего не удаляем, пока сервер не подтвердил
    const week = Date.now() - 7 * 864e5;
    for (const n of (await all()).sort((a, b) => a.at - b.at)) {
      if (n.sent) { if (n.sentAt < week) await del(n.uid); continue; }
      const got = await send(n);                  // нет сети — fetch бросит ошибку, заметка останется в очереди
      if (got === 'login' || got === 'later') return got;
      if (got === 'other') continue;
      const now = await get(n.uid);
      if (!now) continue;
      if (got === 'refused') { now.refused = true; await put(now); continue; }
      if (!!now.hidden !== !!n.hidden) continue;  // удалили, пока отправлялась: уйдёт ещё раз с отметкой
      Object.assign(now, {sent: true, sentAt: Date.now(), refused: false});
      await put(now);
    }
    return 'ok';
  }
  const sync = () => self.navigator.locks ? navigator.locks.request('lg-notes', flush) : flush();
  return {all, get, put, sync};
})();
