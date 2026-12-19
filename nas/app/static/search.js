// Search-as-you-type for Hugging Face models (through the NAS app, so the token stays on the NAS).
(() => {
  const input = document.getElementById('repo'), box = document.getElementById('results'),
        gguf = document.getElementById('ggufonly'), form = document.getElementById('browseform');
  if (!input) return;
  let timer = null, seq = 0, items = [], active = -1;
  const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const num = n => n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e3 ? (n / 1e3).toFixed(1) + 'k' : String(n);
  const looksExact = v => /^https?:\/\//.test(v) || /^[\w.-]+\/[\w.-]+$/.test(v);
  function render(msg) {
    if (msg) { box.innerHTML = `<div class="muted sr">${esc(msg)}</div>`; box.hidden = false; return; }
    if (!items.length) { box.hidden = true; return; }
    box.innerHTML = items.map((m, i) => `<div class="sr${i === active ? ' on' : ''}" data-i="${i}">
      <span class="mono">${esc(m.id)}</span>
      ${m.gguf ? '<span class="tag">GGUF</span>' : ''}${m.gated ? '<span class="tag gated">gated</span>' : ''}
      <span class="muted meta">↓ ${num(m.downloads)} · ♥ ${num(m.likes)}${m.updated ? ' · ' + esc(m.updated) : ''}${m.task ? ' · ' + esc(m.task) : ''}</span></div>`).join('');
    box.hidden = false;
  }
  function pick(i) { const m = items[i]; if (!m) return; input.value = m.id; box.hidden = true; form.submit(); }
  async function run() {
    const q = input.value.trim();
    if (q.length < 2 || /^https?:\/\//.test(q)) { items = []; render(); return; }
    const my = ++seq;
    render('Searching…');
    try {
      const r = await fetch(`/api/search?q=${encodeURIComponent(q)}&gguf=${gguf.checked ? 1 : 0}`);
      const d = await r.json();
      if (my !== seq) return;
      items = d.results || []; active = -1;
      if (d.error) render(d.error); else if (!items.length) render(looksExact(q) ? '' : 'No models found.'); else render();
    } catch (e) { if (my === seq) render('Search failed.'); }
  }
  input.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(run, 300); });
  if (input.value.trim()) { input.focus(); run(); }      // came from the top bar's search (/downloads?q=...)
  gguf.addEventListener('change', run);
  input.addEventListener('keydown', e => {
    if (box.hidden || !items.length) return;
    if (e.key === 'ArrowDown') { active = Math.min(items.length - 1, active + 1); render(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { active = Math.max(0, active - 1); render(); e.preventDefault(); }
    else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); pick(active); }
    else if (e.key === 'Escape') { box.hidden = true; }
  });
  box.addEventListener('mousedown', e => { const el = e.target.closest('.sr[data-i]'); if (el) { e.preventDefault(); pick(+el.dataset.i); } });
  document.addEventListener('click', e => { if (!box.contains(e.target) && e.target !== input) box.hidden = true; });
})();
