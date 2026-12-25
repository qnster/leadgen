// Списки лидов «Новые» и «В работе»: свёрнутые карточки, блоки, порции строк. Содержимое карточки берём с сервера, когда её открыли.
const LOST = document.currentScript.dataset.lost;           // «Не загрузилось…» на языке страницы

// Карточка из длинного списка приходит пустой (data-far). Содержимое, меню и заметки загружаем один раз
function need(card, quiet) {
  if (!card || !('far' in card.dataset)) return Promise.resolve(true);
  if (card.job) return card.job;
  card.classList.add('loading');
  return card.job = fetch(`/leads/${card.id.slice(5)}/card`).then(r => { if (!r.ok || r.redirected) throw 0; return r.text(); }).then(html => {
    const box = document.createElement('template'); box.innerHTML = html;
    const f = box.content;
    card.querySelector('.head-side .menu-box').replaceWith(f.querySelector('.menu-box'));
    card.querySelector('.note-btn + template').replaceWith(f.querySelector('template.notes'));
    comeBack(f, card.id);
    card.append(...f.children);
    delete card.dataset.far;
    return true;
  }).catch(() => { card.job = null; if (!quiet) toast(LOST); return false; }).finally(() => card.classList.remove('loading'));
}
// После сохранения формы возвращаемся на эту же страницу к этой же карточке
const comeBack = (root, id) => root.querySelectorAll('[name=next]').forEach(i => { i.value = location.pathname + location.search + '#' + id; });

function foldCard(card, open) {
  card.classList.toggle('mini', !open);
  card.querySelector('.lead-name').setAttribute('aria-expanded', open);
  if (open) need(card).then(ok => { if (!ok) foldCard(card, false); });
  else card.querySelectorAll('.card-more').forEach(p => { p.hidden = true; });
  try { open ? sessionStorage.setItem('openLead', card.id) : sessionStorage.removeItem('openLead'); } catch (e) {}
}
document.addEventListener('click', e => {
  const head = e.target.closest('.can-fold > .lead-head'); if (!head) return;
  const name = e.target.closest('.lead-name');
  if (name && (e.ctrlKey || e.metaKey || e.shiftKey)) return;
  const ctl = e.target.closest('a,button,input,select,label,summary,details,form,dialog');
  if (!name && ((ctl && head.contains(ctl)) || String(getSelection()))) return;
  e.preventDefault(); foldCard(head.parentNode, head.parentNode.classList.contains('mini'));
});
document.addEventListener('pointerdown', e => {              // загрузка начинается с нажатия, а не с отпускания
  const at = e.target.closest('.lead-name, .strength, .head-side .more-btn'); if (at) need(at.closest('.can-fold'), true);
});
document.addEventListener('toggle', e => { if (e.target.matches?.('.head-side details.menu') && e.target.open) need(e.target.closest('.camp-card')); }, true);
document.addEventListener('keydown', e => { if (e.key === ' ' && e.target.matches('.can-fold .lead-name')) { e.preventDefault(); e.target.click(); } });

// Следующая порция строк
async function moreRows(btn) {
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    const r = await fetch(btn.dataset.src); if (!r.ok || r.redirected) throw 0;
    const box = document.createElement('template'); box.innerHTML = await r.text();
    const have = new Set([...btn.parentNode.querySelectorAll('.camp-card')].map(c => c.id));
    box.content.querySelectorAll('.camp-card').forEach(c => { if (have.has(c.id)) c.remove(); else comeBack(c, c.id); });
    btn.replaceWith(box.content);
    document.dispatchEvent(new Event('rows')); window.noteMarks?.(); arrive();
  } catch (e) { btn.disabled = false; toast(LOST); }
}

// Блоки кампаний и очередей: помним, что открыто, до закрытия вкладки. Блоки, открытые самой страницей, не запоминаем
const blocks = [...document.querySelectorAll('details.block')];
const firstRows = b => { const btn = b.open && b.querySelector(':scope > .rows > .more-rows:first-child'); if (btn) moreRows(btn); };
let opened = []; try { opened = JSON.parse(sessionStorage.getItem('openBlocks')) || []; } catch (e) {}
blocks.forEach(b => { if (opened.includes(b.id)) b.open = true; b.addEventListener('toggle', () => firstRows(b)); });

let waiting = location.hash.startsWith('#lead-') && location.hash.slice(1);
function arrive() {                                          // вернулись к карточке: показать её и оставить открытой, если была открыта
  const card = waiting && document.getElementById(waiting); if (!card) return;
  waiting = '';
  for (let b = card.closest('details.block'); b; b = b.parentElement.closest('details.block')) b.open = true;
  card.scrollIntoView();
  try { if (sessionStorage.getItem('openLead') === card.id && card.matches('.can-fold')) foldCard(card, true); } catch (e) {}
}
arrive(); blocks.forEach(firstRows);
blocks.forEach(b => b.querySelector('summary').addEventListener('click', () => setTimeout(() => {
  opened = opened.filter(x => x !== b.id); if (b.open) opened.push(b.id);
  try { sessionStorage.setItem('openBlocks', JSON.stringify(opened)); } catch (e) {}
})));
