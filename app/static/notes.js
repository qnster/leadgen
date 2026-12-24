// Окно заметки: текст или голос. Сначала сохраняем на телефон, потом отправляем на сервер.
(() => {
  const T = JSON.parse(document.getElementById('note-words').textContent), ME = T.me, MAX = 300;
  const box = document.getElementById('note-box'), area = box.querySelector('textarea'), list = box.querySelector('.note-list');
  const idle = box.querySelector('.note-idle'), rec = box.querySelector('.note-rec'), clock = box.querySelector('.note-clock');
  const bar = document.getElementById('offline-bar');
  let btn = null, recorder = null, urls = [];
  const draftKey = () => `note-${ME}-${btn.dataset.lead}`;
  const uid = () => crypto.randomUUID ? crypto.randomUUID() : [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, '0')).join('');
  const mmss = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
  const when = at => new Date(at).toLocaleString(document.documentElement.lang, {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
  const mine = async () => { try { return (await NoteQueue.all()).filter(n => n.me === ME); } catch (e) { return []; } };
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };

  function row(n) {
    const div = el('div', 'note' + (n.gone ? ' gone' : '')), head = el('div', 'note-meta small muted');
    head.append(el('span', '', [when(n.at), n.who].filter(Boolean).join(' · ')));
    if (n.state) head.append(el('span', n.state === T.refused ? 'bad-text' : 'warn-text', n.state));
    if (n.remove) { const x = el('button', 'link-btn', '×'); x.type = 'button'; x.title = x.ariaLabel = T.remove; x.onclick = n.remove; head.append(x); }
    div.append(head);
    if (n.play) {
      const p = el('button', 'note-play', '▶ ' + mmss(n.secs || 0)); p.type = 'button';
      p.onclick = async () => {
        p.disabled = true;
        try {
          const url = URL.createObjectURL(await n.play()); urls.push(url);
          const a = el('audio'); a.controls = true; a.src = url; p.replaceWith(a); a.play().catch(() => {});
        } catch (e) { p.disabled = false; toast(T.noplay); }
      };
      div.append(p);
    }
    if (n.text) div.append(el('div', 'note-text', n.text));
    return div;
  }

  async function show() {
    if (!btn) return;
    const local = await mine(), hidden = new Set(local.filter(n => n.hidden).map(n => n.nid || n.uid)), rows = [];
    const known = new Set();
    for (const s of btn.nextElementSibling.content.children) {
      const d = s.dataset; known.add(d.uid);
      if (hidden.has(+d.id) || hidden.has(d.uid)) continue;
      rows.push({at: Date.parse(d.at), who: d.who, text: s.textContent, gone: d.gone, state: d.gone ? T.gone : '', secs: +d.secs,
        play: d.secs && (async () => { const r = await fetch(`/notes/${d.id}/audio`); if (!r.ok) throw 0; return r.blob(); }),
        remove: d.own && (() => hide({uid: 'hide-' + d.id, nid: +d.id}))});
    }
    for (const n of local) {
      if (n.nid || n.hidden || n.lead !== btn.dataset.lead || known.has(n.uid)) continue;
      rows.push({at: n.at, text: n.text, secs: n.secs, state: n.sent ? '' : n.refused ? T.refused : T.waiting,
        play: n.audio && (async () => new Blob([n.audio], {type: n.mime})), remove: () => hide(n)});
    }
    list.replaceChildren(...rows.sort((a, b) => b.at - a.at).map(row));
  }

  async function marks() {                        // жёлтая заливка — заметки есть, точка — ещё не ушли на сервер
    const local = await mine();
    document.querySelectorAll('.note-btn').forEach(b => {
      const n = local.filter(x => x.lead === b.dataset.lead && !x.hidden && !x.nid);
      b.classList.toggle('has', b.nextElementSibling.content.children.length > 0 || n.length > 0);
      b.classList.toggle('wait', n.some(x => !x.sent));
    });
  }

  async function push() {
    try { await NoteQueue.sync(); } catch (e) {}
    if ((await mine()).some(n => !n.sent)) navigator.serviceWorker?.ready.then(r => r.sync?.register('notes')).catch(() => {});
    marks(); if (box.open) show();
  }
  async function keep(note, done) {
    try { await NoteQueue.put(note); } catch (e) { toast(T.full); return false; }
    navigator.storage?.persist?.().catch(() => {});
    await marks(); await show(); toast(done); push();
    return true;
  }
  const add = (lead, extra) => keep({uid: uid(), me: ME, lead, at: Date.now(), text: '', ...extra}, navigator.onLine ? T.saved : T.offline);
  async function hide(n) {
    const now = n.nid ? null : await NoteQueue.get(n.uid);
    if (now) { if (now.sent) now.audio = null; Object.assign(now, {hidden: true, sent: false}); }
    keep(now || {...n, me: ME, at: Date.now(), hidden: true}, T.removed);
  }

  window.openNotes = b => {
    btn = b; box.querySelector('h2').textContent = b.dataset.name;
    try { area.value = localStorage.getItem(draftKey()) || ''; } catch (e) {}
    list.replaceChildren(); show(); box.showModal();
    if (matchMedia('(hover:hover)').matches) area.focus(); else box.focus();      // на телефоне клавиатура не закрывает кнопку диктовки
  };
  area.addEventListener('input', () => { try { area.value ? localStorage.setItem(draftKey(), area.value) : localStorage.removeItem(draftKey()); } catch (e) {} });
  box.querySelector('form').addEventListener('submit', async e => {
    e.preventDefault();
    const text = area.value.trim();
    if (!text) return area.focus();
    const key = draftKey();
    if (await add(btn.dataset.lead, {text})) { area.value = ''; try { localStorage.removeItem(key); } catch (e) {} }
  });

  // ---------------------------------------------------------------- диктовка
  const stop = save => { if (recorder && recorder.state !== 'inactive') { recorder.keep = save; recorder.stop(); } };
  async function dictate() {
    if (recorder) return;
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) return toast(T.nomic);
    let stream; const lead = btn.dataset.lead;
    try { stream = await navigator.mediaDevices.getUserMedia({audio: true}); } catch (e) { return toast(T.denied); }
    const drop = () => stream.getTracks().forEach(t => t.stop());
    if (!box.open) return drop();
    const mime = ['audio/mp4;codecs=mp4a.40.2', 'audio/mp4', 'audio/webm;codecs=opus', 'audio/ogg;codecs=opus'].find(m => MediaRecorder.isTypeSupported(m));
    const parts = [], start = Date.now(), r = new MediaRecorder(stream, {...(mime && {mimeType: mime}), audioBitsPerSecond: 32000});
    const tick = setInterval(() => { const s = (Date.now() - start) / 1000; clock.textContent = mmss(s); if (s >= MAX) stop(true); }, 250);
    recorder = r; r.keep = true;
    r.ondataavailable = e => { if (e.data.size) parts.push(e.data); };
    r.onstop = async () => {
      clearInterval(tick); drop(); recorder = null; idle.hidden = false; rec.hidden = true;
      const secs = Math.max(1, Math.round((Date.now() - start) / 1000)), blob = new Blob(parts, {type: (r.mimeType || 'audio/webm').split(';')[0]});
      if (r.keep && blob.size) add(lead, {audio: await blob.arrayBuffer(), mime: blob.type, secs});
    };
    clock.textContent = '0:00'; idle.hidden = true; rec.hidden = false; r.start(1000);
  }
  box.querySelector('.note-mic').onclick = dictate;
  box.querySelector('.note-stop').onclick = () => stop(true);
  box.querySelector('.note-cancel').onclick = () => stop(false);
  box.addEventListener('click', e => { if (e.target === box) box.close(); });
  box.addEventListener('close', () => { stop(true); urls.forEach(u => URL.revokeObjectURL(u)); urls = []; list.replaceChildren(); });
  addEventListener('pagehide', () => stop(true));

  // ---------------------------------------------------------------- сеть
  const net = () => { bar.hidden = navigator.onLine; };
  addEventListener('online', () => { net(); push(); }); addEventListener('offline', net);
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(true); else push(); });
  setInterval(async () => { if ((await mine()).some(n => !n.sent && !n.refused)) push(); }, 30000);
  net(); push();
  navigator.serviceWorker?.ready.then(r => {     // обе вкладки держим готовыми к работе без сети
    let last = 0; try { last = +sessionStorage.getItem('warm') || 0; } catch (e) {}
    if (!navigator.onLine || Date.now() - last < 6e5) return;
    try { sessionStorage.setItem('warm', Date.now()); } catch (e) {}
    r.active?.postMessage({warm: ['/', '/leads'], files: [...document.querySelectorAll('link[rel=stylesheet],script[src]')].map(x => x.href || x.src)});
  });
})();
