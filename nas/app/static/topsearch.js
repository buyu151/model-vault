// Top bar search (v5.20): as you type, models already in the Library that match (from its last listing),
// and a last row that searches Hugging Face for the same words on Downloads. Enter with nothing picked
// searches Hugging Face, like before.
(() => {
  const form = document.getElementById('tsearch'), input = document.getElementById('tq'), box = document.getElementById('tresults');
  if (!form || !input || !box) return;
  let timer = null, seq = 0, rows = [], active = -1;
  const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function render() {
    const q = input.value.trim();
    if (!q) { box.hidden = true; return; }
    box.innerHTML = rows.map((r, i) => `<a class="sr${i === active ? ' on' : ''}" href="${esc(r.href)}">${r.html}</a>`).join('');
    box.hidden = !rows.length;
  }
  function build(d, q) {
    rows = (d.results || []).map(m => ({ href: `/library?find=${encodeURIComponent(m.name)}#tab-${m.tab}`,
      html: `<span class="mono">${esc(m.name)}</span><span class="tag">${esc(m.app)}</span><span class="muted meta">${esc(m.size)}</span>` }));
    if (d.more) rows.push({ href: `/library?find=${encodeURIComponent(q)}`, html: `<span class="muted">${d.more} more in the Library…</span>` });
    rows.push({ href: `/downloads?q=${encodeURIComponent(q)}`, html: `<span>Search Hugging Face for “${esc(q)}”</span>` });
    active = -1; render();
  }
  async function run() {
    const q = input.value.trim(), my = ++seq;
    if (!q) { rows = []; render(); return; }
    try {
      const d = await (await fetch(`/api/find?q=${encodeURIComponent(q)}`)).json();
      if (my === seq) build(d, q);
    } catch (e) { if (my === seq) build({}, q); }
  }
  input.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(run, 200); });
  input.addEventListener('focus', () => { if (rows.length) render(); });
  input.addEventListener('keydown', e => {
    if (e.key === 'Escape') { box.hidden = true; return; }
    if (box.hidden || !rows.length) return;
    if (e.key === 'ArrowDown') { active = Math.min(rows.length - 1, active + 1); render(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { active = Math.max(0, active - 1); render(); e.preventDefault(); }
    else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); location.href = rows[active].href; }
  });
  document.addEventListener('click', e => { if (!form.contains(e.target)) box.hidden = true; });
})();
