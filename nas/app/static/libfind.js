// Library search (v5.15.10): one box above the tabs filters every tab at once by model name or owner
// (the first column: model, file path, or the paths of a duplicate). Each tab's count shows how many
// rows match, so you can see where a model is without opening every tab. Works with the "Fits on"
// filter (rows it hides stay hidden) and with the phone card layout (whole cards are hidden).
(function () {
  const f = document.getElementById('lfilter');
  if (!f) return;
  const note = document.getElementById('lcount'), key = 'library-filter';
  const flat = s => s.toLowerCase().replace(/[\s_\-./:]+/g, '');
  const panes = [...document.querySelectorAll('.tabpane')].map(p => {
    const items = [...p.querySelectorAll('tbody tr, .hgroup')].map(el => {
      const src = el.classList.contains('hgroup') ? el.querySelector('.hhead b') : el.cells && el.cells[0];
      const t = (src || el).textContent.toLowerCase();
      return { el, t, flat: flat(t), quiet: !!el.closest('details.findopen') };
    });
    const link = document.querySelector(`.tabs a[data-tab="${p.id}"]`);
    let badge = link && link.querySelector('.muted');
    if (link && !badge) { badge = document.createElement('span'); badge.className = 'muted'; badge.hidden = true; link.appendChild(badge); }
    const none = document.createElement('p');
    none.className = 'muted findnone'; none.hidden = true;
    (p.querySelector('.card') || p).appendChild(none);
    return { p, items, link, badge, orig: badge ? badge.textContent : '', origHidden: badge ? badge.hidden : true, none };
  });
  // "Queue all" on Missing files always queues every model, not just the ones the search shows
  const qall = document.querySelector('#complete button[name="id"][value="all"]');
  const qnote = qall && document.createElement('span');
  if (qnote) { qnote.className = 'muted'; qnote.style.fontSize = '12px'; qnote.hidden = true;
    qnote.textContent = 'every model, not just the search results'; qall.after(' ', qnote); }
  // a folded list (Duplicates > Already shared) opens while the search matches a row in it
  const folds = [...document.querySelectorAll('details.findopen')].map(el => ({ el, was: null }));
  const match = (it, words) => words.every(w => it.t.includes(w) || (flat(w) && it.flat.includes(flat(w))));
  function run() {
    const q = f.value.trim(), words = q.toLowerCase().split(/\s+/).filter(Boolean);
    let total = 0, tabs = 0, quiet = 0;
    for (const pn of panes) {
      let shown = 0, aside = 0;        // aside: matches in a folded list, which the tab doesn't count
      for (const it of pn.items) {
        const ok = !words.length || match(it, words);
        it.el.classList.toggle('findhide', !ok);
        if (ok && !it.el.classList.contains('fithide')) { if (it.quiet) aside++; else shown++; }
      }
      const has = pn.items.length > 0;
      if (pn.badge) {
        if (words.length && pn.items.some(it => !it.quiet)) { pn.badge.textContent = shown; pn.badge.hidden = false; }
        else { pn.badge.textContent = pn.orig; pn.badge.hidden = pn.origHidden; }
      }
      if (pn.link) pn.link.classList.toggle('nomatch', !!words.length && has && !shown && !aside);
      pn.none.hidden = !(words.length && has && !shown && !aside);
      if (!pn.none.hidden) pn.none.textContent = `Nothing here matches "${q}".`;
      if (words.length && shown) { total += shown; tabs++; }
      if (words.length) quiet += aside;
    }
    for (const fd of folds) {
      const hit = words.length && fd.el.querySelector('tbody tr:not(.findhide)');
      if (hit && fd.was === null) { fd.was = fd.el.open; fd.el.open = true; }
      else if (!hit && fd.was !== null) { if (fd.el.open) fd.el.open = fd.was; fd.was = null; }   // folded by hand: stays folded
    }
    const also = quiet ? `${quiet} in Already shared on the Duplicates tab` : '';
    note.textContent = !words.length ? '' : total ? `${total} match${total === 1 ? '' : 'es'} in ${tabs} tab${tabs === 1 ? '' : 's'} (counts on the tabs)${also && ', and ' + also}` : also || 'Nothing in the Library matches.';
    if (qnote) qnote.hidden = !words.length;
    try { sessionStorage.setItem(key, f.value); } catch (e) {}
  }
  const fromTop = new URLSearchParams(location.search).get('find');     // a pick in the top bar's search
  try { f.value = fromTop !== null ? fromTop : (sessionStorage.getItem(key) || ''); } catch (e) {}
  f.addEventListener('input', run);
  f.addEventListener('keydown', e => { if (e.key === 'Escape') { f.value = ''; run(); } });
  document.addEventListener('keydown', e => {
    const a = document.activeElement;
    if (e.key === '/' && !(a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)))) { e.preventDefault(); f.focus(); }
  });
  // the Fits on filter changes which rows count as shown
  ['fitserver', 'fitlevel'].forEach(id => document.getElementById(id)?.addEventListener('change', () => setTimeout(run)));
  run();
})();
