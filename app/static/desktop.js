// Программа на компьютере: состояние обмена с сервером и ссылки наружу
(() => {
  const el = document.getElementById('desk-sync'), say = el.querySelector('span'), words = [...document.querySelectorAll('#desk-words b')].map(b => b.textContent);
  const RU = ['Компьютер отключён от сервера', 'Нет сети', 'Ждут отправки', 'Отправляю на сервер…', 'Есть новое. Обновить', 'Всё на сервере'], t = s => words[RU.indexOf(s)] || s;   // переводит сервер вместе со страницей
  let rev = null;
  const show = s => {
    if (rev === null) rev = s.rev;
    const fresh = s.rev !== rev;
    el.dataset.s = s.linked === false ? 'bad' : s.online === false ? 'off' : s.wait || s.online === null ? 'go' : 'ok';
    say.textContent = s.linked === false ? t('Компьютер отключён от сервера')
      : s.online === false ? t('Нет сети') + (s.wait ? `. ${t('Ждут отправки')}: ${s.wait}` : '')
      : s.wait || s.online === null ? t('Отправляю на сервер…') : fresh ? t('Есть новое. Обновить') : t('Всё на сервере');
    el.classList.toggle('fresh', fresh);
  };
  const look = async () => { try { show(await (await fetch('/desktop/state')).json()); } catch (e) {} };
  window.deskSync = async () => { if (el.classList.contains('fresh')) return location.reload(); await fetch('/desktop/sync', {method: 'POST'}); setTimeout(look, 900); };
  look(); setInterval(look, 4000);
  const out = u => { let x; try { x = new URL(u, location.href); } catch (e) { return false; }
    if (x.origin === location.origin || !/^(https?|mailto|tel):$/.test(x.protocol)) return false;
    fetch('/desktop/open', {method: 'POST', body: encodeURIComponent(x.href)}); return true; };
  // Обработчики самих ссылок (копирование текста, ?text= для WhatsApp) срабатывают раньше, поэтому слушаем на window
  addEventListener('click', e => { const a = e.target.closest?.('a[href]'); if (a && !e.defaultPrevented && out(a.href)) e.preventDefault(); });
  const open = window.open; window.open = (u, ...r) => out(u) ? null : open.call(window, u, ...r);
})();
