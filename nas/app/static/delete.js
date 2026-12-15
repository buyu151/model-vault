// "Delete" buttons that remove something from the NAS for good. The server makes a one-time code and puts it
// in the question; the person types it back, so a stray click (or someone passing by) can't delete anything.
document.addEventListener('click', async e => {
  const b = e.target.closest('button.delgood');
  if (!b) return;
  e.preventDefault();
  let p;
  try { p = await (await fetch(b.dataset.preview, {headers: {'X-Requested-With': 'fetch'}})).json(); }
  catch (_) { window.alert('Could not reach the app. Nothing was deleted.'); return; }
  if (!p.ok) { window.alert(p.message); return; }
  const code = window.prompt(p.message, '');
  if (code === null || !code.trim()) return;
  const f = document.createElement('form');
  f.method = 'post';
  f.action = b.dataset.action;
  const add = (k, v) => { const i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i); };
  add('csrf', b.dataset.csrf);
  add('code', code.trim());
  for (const [k, v] of Object.entries(JSON.parse(b.dataset.fields))) add(k, v);
  document.body.appendChild(f);
  f.submit();
});
