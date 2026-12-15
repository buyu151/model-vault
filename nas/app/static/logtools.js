// "Copy log" buttons: copy the diagnostic text from /log.txt. Plain http has no clipboard API,
// so fall back to a hidden textarea and execCommand('copy').
document.querySelectorAll('button.copylog').forEach(b => b.addEventListener('click', async () => {
  const old = b.textContent;
  try {
    const t = await (await fetch(b.dataset.src)).text();
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(t);
    } else {
      const ta = document.createElement('textarea');
      ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
    }
    b.textContent = 'Copied ✓';
  } catch (e) { b.textContent = 'Copy failed'; }
  setTimeout(() => b.textContent = old, 2000);
}));
