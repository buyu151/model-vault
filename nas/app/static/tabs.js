// Tabs: links in .tabs with data-tab="<pane id>", panes are .tabpane. The open tab is kept in the
// address (#id), so a reload, or a form that sends you back to #id, opens the same tab.
(() => {
  const links = [...document.querySelectorAll('.tabs a[data-tab]')], panes = [...document.querySelectorAll('.tabpane')];
  if (!links.length || !panes.length) return;
  function show(id) {
    if (!panes.some(p => p.id === id)) id = panes[0].id;
    panes.forEach(p => p.hidden = p.id !== id);
    links.forEach(a => a.classList.toggle('on', a.dataset.tab === id));
  }
  links.forEach(a => a.addEventListener('click', e => {
    e.preventDefault(); history.replaceState(null, '', '#' + a.dataset.tab); show(a.dataset.tab);
  }));
  window.addEventListener('hashchange', () => show(location.hash.slice(1)));
  show(location.hash.slice(1));
})();
