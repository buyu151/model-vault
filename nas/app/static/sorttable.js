// Click a column header in a table.sortable to sort by it; click again to reverse.
// A cell's data-sort value is used when present (e.g. bytes for sizes), else its text.
// Headers that are empty or have class "nosort" are left alone.
// Tables whose rows are rebuilt by script call SortTable.apply(table) after each rebuild.
(function () {
  const coll = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
  function key(td) {
    if (!td) return '';
    const v = td.dataset.sort !== undefined ? td.dataset.sort : td.textContent.trim();
    return v;
  }
  function apply(table) {
    const st = table._sort; if (!st) return;
    const body = table.tBodies[0]; if (!body) return;
    const rows = [...body.rows].filter(r => r.cells.length > st.col);
    if (rows.length < 2) return;
    const keys = new Map(rows.map(r => [r, key(r.cells[st.col])]));
    const numeric = rows.every(r => { const k = keys.get(r); return k !== '' && !isNaN(k); });
    rows.sort((a, b) => {
      const x = keys.get(a), y = keys.get(b);
      const c = numeric ? (+x) - (+y) : coll.compare(x, y);
      return st.dir * c;
    });
    rows.forEach(r => body.appendChild(r));
    [...table.tHead.rows[0].cells].forEach((th, i) => {
      th.classList.toggle('asc', i === st.col && st.dir === 1);
      th.classList.toggle('desc', i === st.col && st.dir === -1);
      if (th.classList.contains('sortable-th')) th.setAttribute('aria-sort', i === st.col ? (st.dir === 1 ? 'ascending' : 'descending') : 'none');
    });
  }
  function init(table) {
    if (!table.tHead || table._sortInit) return;
    table._sortInit = true;
    [...table.tHead.rows[0].cells].forEach((th, i) => {
      if (!th.textContent.trim() || th.classList.contains('nosort')) return;
      th.classList.add('sortable-th');
      th.tabIndex = 0;
      th.title = 'Sort by ' + th.textContent.trim();
      const go = () => {
        const st = table._sort;
        // Sizes and counts start largest first; text starts A to Z.
        const first = th.classList.contains('num') ? -1 : 1;
        table._sort = { col: i, dir: st && st.col === i ? -st.dir : first };
        apply(table);
      };
      th.addEventListener('click', go);
      th.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } });
    });
  }
  window.SortTable = { apply, init };
  document.querySelectorAll('table.sortable').forEach(init);
})();
