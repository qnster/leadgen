// Окно заметки: текст или голос. Сначала сохраняем на телефон, потом отправляем на сервер.
(() => {
  const T = JSON.parse(document.getElementById('note-words').textContent), ME = T.me, MAX = 3 * 3600, CHUNK = 5000, LOW = 4 * 1024 * 1024;
  const box = document.getElementById('note-box'), area = box.querySelector('textarea'), list = box.querySelector('.note-list');
  const idle = box.querySelector('.note-idle'), rec = box.querySelector('.note-rec'), clock = box.querySelector('.note-clock'), alarm = box.querySelector('.note-alarm');
  const bar = document.getElementById('offline-bar');
  const input = box.querySelector('.call-input'), texts = new Map();
  let btn = null, recorder = null, urls = [], busyFile = false;
  const draftKey = () => `note-${ME}-${btn.dataset.lead}`;
  const uid = () => crypto.randomUUID ? crypto.randomUUID() : [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, '0')).join('');
  const two = n => String(Math.floor(n)).padStart(2, '0'), mmss = s => s >= 3600 ? `${Math.floor(s / 3600)}:${two(s % 3600 / 60)}:${two(s % 60)}` : `${Math.floor(s / 60)}:${two(s % 60)}`;
  const when = at => new Date(at).toLocaleString(document.documentElement.lang, {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
  const mine = async () => { try { return (await NoteQueue.all()).filter(n => n.me === ME); } catch (e) { return []; } };
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };

  function row(n) {
    const div = el('div', 'note' + (n.gone ? ' gone' : '')), head = el('div', 'note-meta small muted');
    if (n.src) {                                  // «Google» — ссылка на сам отзыв
      const a = el(/^https?:\/\//.test(n.link) ? 'a' : 'b', '', n.src);
      if (a.tagName === 'A') { a.className = 'note-src'; a.href = n.link; a.target = '_blank'; a.rel = 'noopener noreferrer'; a.title = T.open; }
      head.append(a);
    }
    if (n.kind) head.append(el('b', '', T.call));
    head.append(el('span', '', [n.src ? new Date(n.at).toLocaleDateString(document.documentElement.lang) : when(n.at), n.who].filter(Boolean).join(' · ')));
    if (n.state) head.append(el('span', 'warn-text', n.state));
    if (n.remove) { const x = el('button', 'link-btn', '×'); x.type = 'button'; x.title = x.ariaLabel = T.remove; x.onclick = n.remove; head.append(x); }
    div.append(head);
    if (n.play) {
      const p = el('button', 'note-play', '▶ ' + mmss(n.secs || 0)); p.type = 'button';
      p.onclick = async () => {
        p.disabled = true;
        try {
          const url = URL.createObjectURL(await n.play()); urls.push(url);
          const a = el('audio'); a.controls = true; a.src = url; a.onloadedmetadata = () => { if (a.duration === Infinity) { a.currentTime = 1e7; a.ontimeupdate = () => { a.ontimeupdate = null; a.currentTime = 0; }; } }; p.replaceWith(a); a.play().catch(() => {});
        } catch (e) { p.disabled = false; toast(T.noplay); }
      };
      const line = el('div', 'note-line'); line.append(p); div.append(line);
      const t = el('button', 'note-totext'); t.type = 'button'; t.title = t.ariaLabel = T.totext; line.append(t);
      t.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7V4h16v3M12 4v16M9 20h6"/></svg>';
      const out = el('div', 'note-tr'); div.append(out);
      if (n.server && texts.has(n.server)) { t.hidden = true; paint(n.server, out); }
      t.onclick = () => { if (!n.server) return toast(T.why.wait); t.hidden = true; texts.set(n.server, {view: ''}); paint(n.server, out); step(n.server, '', true); };
    }
    if (n.src) {                                  // жалоба или отзыв: текст с переводом и ссылка
      if (!texts.has(n.server)) texts.set(n.server, {view: '', data: {done: true, text: n.text, lang: n.src.startsWith('Şikayetvar') ? 'tr' : null, tr: n.ru ? {ru: {text: n.ru, done: true}} : {}}});
      const out = el('div', 'note-tr'); out.pickAt = el('span', 'note-slot'); head.append(out.pickAt); div.append(out); paint(n.server, out);
    } else if (n.text) div.append(el('div', 'note-text', n.text));
    return div;
  }

  // ---------------------------------------------------------------- голос в текст: один запрос — пять минут записи
  const guess = t => /[а-яё]/i.test(t) ? 'ru' : /[çğışöüİ]/i.test(t) || /\b(ve|bir|bu|icin|cok|degil)\b/i.test(t) ? 'tr' : /\b(the|and|is|was|very|not)\b/i.test(t) ? 'en' : 'tr';
  function paint(id, out) {
    const s = texts.get(id), d = s.data || {}; out.dataset.nid = id;
    const lang = s.view && s.view !== d.lang ? s.view : '', tr = lang && d.tr?.[lang], text = lang ? tr?.text : d.text, kids = [];
    out.pickAt?.replaceChildren();
    if (d.done && d.text) {                       // одна кнопка: сначала язык оригинала, остальные в списке
      const own = d.lang || guess(d.text), pick = el('select', 'note-lang'); pick.title = pick.ariaLabel = T.language;
      pick.append(new Option(T.langs[own], ''), ...Object.keys(T.langs).filter(k => k !== own).map(k => new Option(T.langs[k], k)));
      pick.value = lang;
      pick.onchange = () => { const k = pick.value; s.view = k; s.why = ''; repaint(id); if (k && !d.tr?.[k]?.done) step(id, k); };
      if (out.pickAt) out.pickAt.append(pick); else kids.push(pick);
    }
    if (text || (s.why && d.text)) kids.push(el('div', 'note-text', text || d.text));      // перевод не вышел — остаётся оригинал
    if (d.done && !d.text) kids.push(el('div', 'small muted', T.nospeech));
    if (s.busy) kids.push(el('div', 'small muted', s.busy === 'tr' ? T.translating : T.reading.replace('{p}', d.pct || 0)));
    else if (s.why) {
      kids.push(el('div', 'small warn-text', (s.why === 'off' && d.done ? T.notr : T.why[s.why]).replace('{m}', Math.max(1, Math.ceil((s.wait || 60) / 60)))));
      if (s.why !== 'bad') { const b = el('button', 'note-play', T.more); b.type = 'button'; b.onclick = () => step(id, lang); kids.push(b); }
    }
    out.replaceChildren(...kids);
  }
  const repaint = id => { const out = list.querySelector(`.note-tr[data-nid="${id}"]`); if (out) paint(id, out); };
  async function step(id, lang, first) {
    const s = texts.get(id);
    if (s.busy) return;
    s.busy = lang ? 'tr' : 'text'; s.why = ''; repaint(id);
    const ready = () => s.data?.done && (!lang || lang === s.data.lang || s.data.tr?.[lang]?.done || !s.data.text);
    try {
      if (first) { const r = await fetch(`/notes/${id}/text`); if (r.ok && !r.redirected) s.data = await r.json(); }
      while (!ready()) {
        const r = await fetch(`/notes/${id}/text`, {method: 'POST', headers: {'X-Ajax': '1'}, body: new URLSearchParams({lang})});
        if (r.redirected || r.status >= 500) throw 0;
        const d = await r.json();
        if (d.started !== undefined) s.data = d;
        if (!d.ok) { s.why = T.why[d.why] ? d.why : 'later'; s.wait = d.wait; break; }
        repaint(id);
      }
    } catch (e) { s.why = navigator.onLine ? 'later' : 'net'; }
    s.busy = ''; repaint(id);
  }

  async function show() {
    if (!btn) return;
    const local = await mine(), hidden = new Set(local.filter(n => n.hidden).map(n => n.nid || n.uid)), rows = [];
    const known = new Set();
    for (const s of btn.nextElementSibling.content.children) {
      const d = s.dataset; known.add(d.uid);
      if (hidden.has(+d.id) || hidden.has(d.uid)) continue;
      rows.push({at: Date.parse(d.at), who: d.who, text: s.textContent, gone: d.gone, state: [d.gone && T.gone, T.cuts[d.state]].filter(Boolean).join(' · '), secs: +d.secs, kind: d.kind, src: d.src, link: d.link, ru: d.ru, server: (d.secs || d.src) && +d.id,
        play: d.secs && (async () => { const r = await fetch(`/notes/${d.id}/audio`); if (!r.ok) throw 0; return r.blob(); }),
        remove: d.own && (() => hide({uid: 'hide-' + d.id, nid: +d.id}))});
    }
    for (const n of local) {
      if (n.nid || n.hidden || n.lead !== btn.dataset.lead || known.has(n.uid)) continue;
      rows.push({at: n.at, text: n.text, secs: n.secs, kind: n.kind, server: n.sent && n.sid, state: [!n.sent && T.problems[n.problem], T.cuts[n.state]].filter(Boolean).join(' · '),
        play: (n.audio || n.parts) && (() => voice(n)), remove: n.rec ? null : () => hide(n)});
    }
    const all = rows.filter(r => box.dataset.mode !== 'rec' || r.play).sort((a, b) => b.at - a.at);
    const claim = r => /^(Google|Şikayetvar)/.test(r.src || ''), claims = all.filter(claim), was = list.querySelector('.note-claims')?.open;
    list.replaceChildren(...all.filter(r => !claim(r)).map(row));
    if (claims.length) {                          // жалобы одной строкой, развернуть можно нажатием
      const fold = el('details', 'note-claims'), sum = el('summary', '', T.claims + ': '); sum.append(el('b', '', claims.length));
      fold.open = !!was; fold.append(sum, ...claims.map(row)); list.prepend(fold);
    }
  }

  async function voice(n) {                       // из телефона, а если место уже освободили — с сервера
    if (n.audio) return new Blob([n.audio], {type: n.mime});
    const list = await NoteQueue.parts(n.uid);
    if (list.length && list[0].i === 0) return new Blob(list.map(p => p.data), {type: n.mime});
    const r = await fetch(`/notes/${n.sid}/audio`); if (!r.ok) throw 0;
    return r.blob();
  }

  async function marks() {                        // точка: на листке — есть текст, на микрофоне — есть записи
    const local = await mine();
    const gone = new Set(local.filter(n => n.hidden).map(n => String(n.nid || n.uid)));
    document.querySelectorAll('.note-btn:not(.mic-btn)').forEach(b => {
      const n = local.filter(x => x.lead === b.dataset.lead && !x.hidden && !x.nid);
      const s = [...b.nextElementSibling.content.children].filter(x => !gone.has(x.dataset.id) && !gone.has(x.dataset.uid));
      if (b.closest('[data-far]')) {              // заметки ещё не загружены: точки посчитал сервер, добавляем только своё
        if (n.some(x => x.text)) b.classList.add('own', 'has');
        if (n.some(x => x.parts || x.audio)) b.nextElementSibling.nextElementSibling.classList.add('has');
        return;
      }
      const own = s.some(x => x.textContent && !x.dataset.src) || n.some(x => x.text);
      b.classList.toggle('own', own);             // зелёная точка — писал человек, красная — только программа
      b.classList.toggle('has', own || s.some(x => x.textContent));
      b.nextElementSibling.nextElementSibling.classList.toggle('has', s.some(x => x.dataset.secs) || n.some(x => x.parts || x.audio));
    });
  }

  window.noteMarks = marks;

  async function push() {
    try { await NoteQueue.sync(); } catch (e) {}
    if ((await mine()).some(n => !n.sent)) navigator.serviceWorker?.ready.then(r => r.sync?.register('notes')).catch(() => {});
    marks(); if (box.open) show();
  }
  async function keep(note, done) {
    try { await NoteQueue.put(note); } catch (e) { toast(T.full); return false; }
    navigator.storage?.persist?.().catch(() => {});
    await marks(); await show(); if (done) toast(done); push();
    return true;
  }
  const add = (lead, extra) => keep({uid: uid(), me: ME, lead, at: Date.now(), text: '', ...extra}, T.saved);
  async function hide(n) {
    const now = n.nid ? null : await NoteQueue.get(n.uid);
    if (now) { await NoteQueue.edit(n.uid, {hidden: true, sent: false}); await marks(); await show(); toast(T.removed); return push(); }
    keep( {...n, me: ME, at: Date.now(), hidden: true}, T.removed);
  }

  window.openVoice = b => { openNotes(b.previousElementSibling.previousElementSibling, 'rec'); };
  window.openNotes = (b, mode = 'text') => {
    btn = b; box.dataset.mode = mode; box.querySelector('h2').textContent = b.dataset.name;
    try { area.value = localStorage.getItem(draftKey()) || ''; } catch (e) {}
    list.replaceChildren(); alarm.hidden = true; show(); box.showModal();
    const card = b.closest('[data-far]'); if (card) need(card, true).then(ok => { if (ok) marks(); if (btn === b && box.open) show(); });
    if (mode === 'text' && matchMedia('(hover:hover)').matches) area.focus(); else box.focus();      // на телефоне клавиатура не закрывает кнопку диктовки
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
  // Каждые 5 секунд кусочек записи ложится в память телефона, раз в полминуты уходит на сервер.
  const isFull = e => e && (e.name === 'QuotaExceededError' || /quota|disk|space/i.test(e.message || ''));
  const room = async () => { try { const e = await navigator.storage.estimate(); return e.quota ? e.quota - e.usage : Infinity; } catch (e) { return Infinity; } };
  const warn = text => { alarm.textContent = text; alarm.hidden = false; toast(text); };
  const stop = state => { if (recorder && recorder.state !== 'inactive') { recorder.why = recorder.why || state || ''; recorder.stop(); } };

  async function awake(r) {                       // экран не гаснет: иначе iPhone остановит микрофон
    try { r.lamp = await navigator.wakeLock.request('screen'); } catch (e) {}
  }

  async function dictate() {
    if (busyFile || recorder || idle.dataset.busy) return;
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) return toast(T.nomic);
    idle.dataset.busy = 1; alarm.hidden = true;
    let stream, r; const lead = btn.dataset.lead, id = uid();
    const drop = () => stream?.getTracks().forEach(t => t.stop());
    try {
      if (await room() < LOW) await NoteQueue.free();
      if (await room() < LOW) { drop(); return warn(T.full); }
      try { stream = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, noiseSuppression: true, echoCancellation: false}}); } catch (e) { drop(); return toast(T.denied); }
      if (!box.open) return drop();
      const mime = ['audio/mp4;codecs=mp4a.40.2', 'audio/mp4', 'audio/webm;codecs=opus', 'audio/ogg;codecs=opus'].find(m => MediaRecorder.isTypeSupported(m));
      r = window.noteRec = new MediaRecorder(stream, {...(mime && {mimeType: mime}), audioBitsPerSecond: 32000});
      await NoteQueue.put({uid: id, me: ME, lead, at: Date.now(), text: '', mime: (mime || 'audio/webm').split(';')[0], secs: 0, parts: 0, have: 0, rec: true});
    } catch (e) { drop(); return warn(isFull(e) ? T.full : T.failed); } finally { delete idle.dataset.busy; }

    const start = Date.now(), secs = () => Math.max(1, (Date.now() - start) / 1000);
    let count = 0, chain = Promise.resolve(), lost = false, release;
    if (navigator.locks) navigator.locks.request('lg-rec-' + id, () => new Promise(ok => { release = ok; }));   // «эта запись ещё идёт»
    const tick = setInterval(() => { clock.textContent = mmss(secs()); if (secs() >= MAX) stop('max'); }, 250);
    recorder = r; r.why = '';
    navigator.storage?.persist?.().catch(() => {});

    const save = async (data, at) => {
      if (lost) return;                           // дальше дыры в записи не будет: хвост отдельно не нужен
      for (let attempt = 0; ; attempt++) {
        try { await NoteQueue.addPart(id, count, data, at); count++; return; } catch (e) {
          if (attempt < 2) { try { if (navigator.onLine) await NoteQueue.sync(); await NoteQueue.free(); } catch (x) {} continue; }
          lost = true; r.why = isFull(e) ? 'full' : 'error'; stop(r.why); return;
        }
      }
    };
    r.ondataavailable = e => {
      if (!e.data.size) return;
      const at = secs();
      chain = chain.then(async () => {
        await save(await e.data.arrayBuffer(), at);
        if (count % 6 === 0) NoteQueue.sync().catch(() => {});
        if (count % 6 === 0 && await room() < LOW) { await NoteQueue.free().catch(() => {}); if (await room() < LOW) stop('full'); }
      }).catch(() => { stop('error'); });
    };
    r.onerror = () => stop('error');
    stream.getAudioTracks().forEach(t => {
      t.onended = () => stop('error');
      t.onmute = () => { rec.classList.add('muted'); toast(T.muted); };
      t.onunmute = () => rec.classList.remove('muted');
    });
    r.onstop = async () => {
      clearInterval(tick); drop(); r.lamp?.release().catch(() => {});
      await chain;
      const why = r.why, dropIt = why === 'cancel';
      try {
        if (!count) await NoteQueue.del(id);
        else { ends.set(id, {rec: false, state: dropIt || why === 'max' ? '' : why, hidden: dropIt}); await finish(); }
      } catch (e) {}                              // места нет даже на отметку — finish() повторит, а после перезапуска поможет recover()
      if (release) release();
      recorder = null; delete box.dataset.live; idle.hidden = false; rec.hidden = true; rec.classList.remove('muted');
      if (why === 'full') warn(T.fullrec.replace('{t}', mmss((await NoteQueue.get(id).catch(() => 0))?.secs || 0)));
      else if (why === 'error') warn(count ? T.errrec : T.failed);
      else if (why === 'max') warn(T.max);
      else if (!dropIt) toast(T.saved);
      marks(); show(); push();
    };
    clock.textContent = '0:00'; box.dataset.live = 1; idle.hidden = true; rec.hidden = false; r.start(CHUNK); awake(r);
  }

  const ends = new Map();                         // законченные записи, которым ещё не удалось поставить отметку «готово»
  async function finish() { for (const [id, change] of ends) { await NoteQueue.edit(id, change); ends.delete(id); } }

  async function recover() {                      // приложение закрылось посреди записи: сохраняем то, что успело записаться
    const open = (await mine()).filter(n => n.rec);
    if (!open.length) return;
    const held = navigator.locks ? (await navigator.locks.query()).held.map(l => l.name) : [];
    for (const n of open) {
      if (recorder || ends.has(n.uid) || held.includes('lg-rec-' + n.uid)) continue;
      if (n.parts) { await NoteQueue.edit(n.uid, {rec: false, state: 'cut'}); toast(T.errrec); } else await NoteQueue.del(n.uid);
    }
  }

  // ---------------------------------------------------------------- готовый файл: звонок, записанный самим телефоном
  const KINDS = {m4a: 'audio/mp4', mp4: 'audio/mp4', mp3: 'audio/mpeg', ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/ogg', wav: 'audio/wav', aac: 'audio/aac', amr: 'audio/amr', '3gp': 'audio/3gpp', webm: 'audio/webm'};
  const length = file => new Promise(ok => {
    const a = new Audio(), url = URL.createObjectURL(file), end = s => { URL.revokeObjectURL(url); ok(Number.isFinite(s) && s > 0 ? s : 1); };
    a.preload = 'metadata'; a.onloadedmetadata = () => end(a.duration); a.onerror = () => end(0); setTimeout(() => end(0), 4000); a.src = url;
  });
  async function addFile(file) {
    const mime = KINDS[file.name.split('.').pop().toLowerCase()] || Object.values(KINDS).find(m => m === file.type.split(';')[0]);
    if (!mime || !file.size || file.size > 60 * 1024 * 1024) return warn(T.badfile);
    const id = uid(), lead = btn.dataset.lead, STEP = 256 * 1024; let release;
    busyFile = true; alarm.hidden = true; toast(T.adding);
    if (navigator.locks) navigator.locks.request('lg-rec-' + id, () => new Promise(ok => { release = ok; }));
    try {
      if (await room() < file.size + LOW) await NoteQueue.free();
      const secs = await length(file);
      await NoteQueue.put({uid: id, me: ME, lead, at: Math.min(file.lastModified || Date.now(), Date.now()), text: '', mime, kind: 'call', secs, parts: 0, have: 0, rec: true});
      for (let i = 0; i * STEP < file.size; i++) await NoteQueue.addPart(id, i, await file.slice(i * STEP, (i + 1) * STEP).arrayBuffer(), secs);
      await NoteQueue.edit(id, {rec: false}); toast(T.saved);
    } catch (e) { await NoteQueue.del(id).catch(() => {}); warn(isFull(e) ? T.full : T.failed); }
    finally { busyFile = false; if (release) release(); }
    await marks(); await show(); push();
  }

  const close = () => recorder ? toast(T.stopfirst) : box.close();
  box.querySelector('.note-mic').onclick = box.querySelector('.kind-voice').onclick = () => dictate();
  box.querySelector('.call-file').onclick = () => input.click();
  input.onchange = () => { const f = input.files[0]; input.value = ''; if (f) addFile(f); };
  box.querySelector('.note-stop').onclick = () => stop();
  box.querySelector('.note-cancel').onclick = () => { if (!recorder || clock.textContent.length > 4 || clock.textContent >= '0:10' ? confirm(T.sure) : true) stop('cancel'); };
  box.querySelector('.note-x').onclick = close;
  box.addEventListener('click', e => { if (e.target === box) close(); });
  box.addEventListener('cancel', e => { if (recorder) { e.preventDefault(); toast(T.stopfirst); } });
  box.addEventListener('close', () => { if (recorder) return box.showModal(); urls.forEach(u => URL.revokeObjectURL(u)); urls = []; list.replaceChildren(); });
  const save5 = () => { if (recorder?.state === 'recording') recorder.requestData(); };
  addEventListener('beforeunload', e => { if (recorder) { save5(); e.preventDefault(); e.returnValue = ''; } });
  addEventListener('pagehide', save5);

  // ---------------------------------------------------------------- сеть
  const net = () => { bar.hidden = navigator.onLine; };
  addEventListener('online', () => { net(); push(); }); addEventListener('offline', net);
  document.addEventListener('visibilitychange', () => { if (document.hidden) return save5(); if (recorder) awake(recorder); recover().then(push); });
  setInterval(async () => { await finish().catch(() => {}); if ((await mine()).some(n => !n.sent && n.problem !== 'refused')) push(); }, 15000);
  net(); marks(); recover().catch(() => {}).then(push);
  navigator.serviceWorker?.ready.then(r => {     // обе вкладки держим готовыми к работе без сети
    let last = 0; try { last = +sessionStorage.getItem('warm') || 0; } catch (e) {}
    if (!navigator.onLine || Date.now() - last < 6e5) return;
    try { sessionStorage.setItem('warm', Date.now()); } catch (e) {}
    r.active?.postMessage({warm: ['/', '/leads'], files: [...document.querySelectorAll('link[rel=stylesheet],script[src]')].map(x => x.href || x.src)});
  });
})();
