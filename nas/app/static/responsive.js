// Phones (v5.15.7): label each table cell with its column name so style.css can show every row
// as a card ("Size: 4.0 GB"), and give sortable tables a "Sort by" box because the column
// headers are hidden on narrow screens. Tables rebuilt by script are relabelled automatically.
(function () {
  function heads(table) {
    const h = table.tHead && table.tHead.rows[0];
    return h ? [...h.cells].map(th => th.textContent.replace(/[\u2191\u2193\u2195]/g, '').trim()) : null;
  }
  function label(table) {
    const names = heads(table); if (!names) return;
    [...table.tBodies].forEach(b => [...b.rows].forEach(tr => {
      let col = 0;
      [...tr.cells].forEach(td => {
        const span = td.colSpan || 1;
        if (span === 1 && names[col] && !td.hasAttribute('data-label')) td.setAttribute('data-label', names[col]);
        col += span;
      });
    }));
  }
  function sortBox(table) {
    if (!table.classList.contains('sortable') || table._sortPick) return;
    const ths = [...table.tHead.rows[0].cells];
    const opts = ths.map((th, i) => [i, th.textContent.trim()]).filter(([i, t]) => t && !ths[i].classList.contains('nosort'));
    if (opts.length < 2) return;
    table._sortPick = true;
    const box = document.createElement('label');
    box.className = 'sortpick muted';
    box.textContent = 'Sort by ';
    const sel = document.createElement('select');
    sel.setAttribute('aria-label', 'Sort the list by');
    // two choices per column, so the order can be reversed without the (hidden) header
    const esc = t => t.replace(/&/g, '&amp;').replace(/</g, '&lt;');
    sel.innerHTML = '<option value="">pick a column</option>' + opts.map(([i, t]) => {
      const num = ths[i].classList.contains('num');
      const [a, b] = num ? ['largest first', 'smallest first'] : ['A to Z', 'Z to A'];
      const first = num ? -1 : 1;
      return `<option value="${i}:${first}">${esc(t)}, ${a}</option><option value="${i}:${-first}">${esc(t)}, ${b}</option>`;
    }).join('');
    sel.addEventListener('change', () => {
      if (sel.value === '') return;
      const [col, dir] = sel.value.split(':').map(Number);
      table._sort = { col, dir };
      SortTable.apply(table);
    });
    box.appendChild(sel);
    // inside the scroll box, so it hides with it (e.g. the Queue / Finished tabs)
    const sb = table.closest('.scrollbox');
    if (sb) sb.insertBefore(box, sb.firstChild); else table.parentNode.insertBefore(box, table);
  }
  function setup(table) {
    if (!table.tHead) return;
    label(table); sortBox(table);
    if (table._labelObs) return;
    table._labelObs = new MutationObserver(() => label(table));
    table._labelObs.observe(table, { childList: true, subtree: true });
  }
  function all() { document.querySelectorAll('main table').forEach(setup); }
  all();
  // tables added later (search results, tabs filled by script)
  new MutationObserver(muts => { if (muts.some(m => [...m.addedNodes].some(n => n.nodeType === 1 && (n.tagName === 'TABLE' || n.querySelector && n.querySelector('table'))))) all(); })
    .observe(document.querySelector('main') || document.body, { childList: true, subtree: true });
})();
