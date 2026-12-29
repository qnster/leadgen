// Программа на компьютере: состояние обмена с сервером, новая версия и ссылки наружу
(() => {
  const el = document.getElementById('desk-sync'), say = el.querySelector('span'), words = [...document.querySelectorAll('#desk-words b')].map(b => b.textContent);
  const RU = ['Компьютер отключён от сервера', 'Нет сети', 'Ждут отправки', 'Отправляю на сервер…', 'Есть новое. Обновить', 'Всё на сервере', 'Новая версия. Обновить', 'Обновляю…'], t = s => words[RU.indexOf(s)] || s;   // переводит сервер вместе со страницей
  let rev = null, ver = null, last = null, swapping = false, used = 0;
  const born = Date.now();
  ['pointerdown', 'keydown', 'wheel'].forEach(n => addEventListener(n, () => used = Date.now(), {passive: true, capture: true}));
  // Человек пишет, диктует или открыл окошко: страницу не трогаем
  const busy = () => document.querySelector('dialog[open]') || ['recording', 'paused'].includes(window.noteRec?.state)
    || [...document.querySelectorAll('video, audio')].some(m => !m.paused)
    || [...document.querySelectorAll('textarea, input:not([type=hidden]):not([type=checkbox]):not([type=radio])')].some(i => i.value !== i.defaultValue)
    || document.querySelector('input[name=ids]:checked');
  const show = s => {
    last = s;
    if (rev === null) { rev = s.rev; ver = s.ver; el.title = s.ver; }
    if (s.ver !== ver) return location.reload();
    const fresh = s.rev !== rev, away = document.hidden || Date.now() - (used || born) > 60000;
    if (s.update && away && !busy()) return swap();
    if (fresh && !used && !busy()) return location.reload();
    el.dataset.s = s.linked === false ? 'bad' : s.online === false ? 'off' : s.wait || s.online === null ? 'go' : 'ok';
    say.textContent = s.linked === false ? t('Компьютер отключён от сервера')
      : s.online === false ? t('Нет сети') + (s.wait ? `. ${t('Ждут отправки')}: ${s.wait}` : '')
      : s.update ? t('Новая версия. Обновить')
      : s.wait || s.online === null ? t('Отправляю на сервер…') : fresh ? t('Есть новое. Обновить') : t('Всё на сервере');
    el.classList.toggle('fresh', fresh || s.update);
  };
  const look = async () => { if (swapping) return; try { show(await (await fetch('/desktop/state')).json()); } catch (e) {} };
  // Программа перезапускается пару секунд. Нажатия на это время придерживаем, чтобы ни одно не пропало
  async function swap() {
    if (swapping) return;
    swapping = true;
    try {
      if (!(await (await fetch('/desktop/update', {method: 'POST'})).json()).ok) return;
      say.textContent = t('Обновляю…'); document.body.inert = true;
      for (const end = Date.now() + 90000; Date.now() < end;) {
        await new Promise(r => setTimeout(r, 300));
        try { const s = await (await fetch('/desktop/state')).json(); if (s.ver !== ver) return location.reload(); } catch (e) {}
      }
    } catch (e) {} finally { swapping = false; document.body.inert = false; }
  }
  window.deskSync = async () => {
    if (last?.update) return swap();
    if (el.classList.contains('fresh')) return location.reload();
    await fetch('/desktop/sync', {method: 'POST'}); setTimeout(look, 900);
  };
  look(); setInterval(look, 4000);
  const out = u => { let x; try { x = new URL(u, location.href); } catch (e) { return false; }
    if (x.origin === location.origin || !/^(https?|mailto|tel):$/.test(x.protocol)) return false;
    fetch('/desktop/open', {method: 'POST', body: encodeURIComponent(x.href)}); return true; };
  // Обработчики самих ссылок (копирование текста, ?text= для WhatsApp) срабатывают раньше, поэтому слушаем на window
  addEventListener('click', e => { const a = e.target.closest?.('a[href]'); if (a && !e.defaultPrevented && out(a.href)) e.preventDefault(); });
  const open = window.open; window.open = (u, ...r) => out(u) ? null : open.call(window, u, ...r);
})();
