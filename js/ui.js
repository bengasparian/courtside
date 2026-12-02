// Shared UI pieces: drop-down menus, text size, focus mode and remembered tab choices.

/** Drop-down menu markup. Open/close is handled globally below. */
export function dd(label, menu, { cls = '', align = 'left', title = '', id = '' } = {}) {
  return `<div class="dd ${cls}"${id ? ` id="${id}"` : ''}><button type="button" class="dd-b" data-dd aria-haspopup="true" aria-expanded="false"${title ? ` title="${title}"` : ''}>${label}<span class="caret" aria-hidden="true">▾</span></button><div class="dd-m${align === 'right' ? ' r' : ''}" role="menu">${menu}</div></div>`;
}

function place(d) {
  // menus use fixed positioning so they are never clipped by a scrolling tab strip
  const b = d.querySelector('.dd-b'), m = d.querySelector('.dd-m');
  if (!b || !m) return;
  const r = b.getBoundingClientRect();
  m.style.top = `${Math.round(r.bottom + 4)}px`;
  m.style.maxHeight = `${Math.max(160, window.innerHeight - r.bottom - 16)}px`;
  if (m.classList.contains('r')) { m.style.left = 'auto'; m.style.right = `${Math.max(6, Math.round(window.innerWidth - r.right))}px`; } else {
    m.style.right = 'auto';
    m.style.left = `${Math.max(6, Math.min(Math.round(r.left), window.innerWidth - Math.max(m.offsetWidth, 220) - 6))}px`;
  }
}
export function closeMenus(except) {
  document.querySelectorAll('.dd.open').forEach(x => { if (x !== except) { x.classList.remove('open'); x.querySelector('.dd-b')?.setAttribute('aria-expanded', 'false'); } });
}
document.addEventListener('click', e => {
  const b = e.target.closest('[data-dd]');
  if (b) {
    const d = b.parentElement;
    const was = d.classList.contains('open');
    closeMenus(d);
    d.classList.toggle('open', !was);
    b.setAttribute('aria-expanded', String(!was));
    if (!was) { d.dispatchEvent(new CustomEvent('ddopen', { bubbles: true })); place(d); }
    return;
  }
  if (e.target.closest('.dd-m [data-keep], .dd-m input, .dd-m select, .dd-m label')) return;
  if (e.target.closest('.dd-m a, .dd-m button')) { closeMenus(); return; }
  if (!e.target.closest('.dd-m')) closeMenus();
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMenus(); });
window.addEventListener('resize', () => closeMenus());
window.addEventListener('scroll', () => document.querySelectorAll('.dd.open').forEach(place), { passive: true });

// ---------- small persistent preferences
export const pref = {
  get(k, d) { try { return localStorage.getItem('cs-ui-' + k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem('cs-ui-' + k, v); } catch { /* ignore */ } },
};

// ---------- text size (zooms the page content, not the header)
const ZOOMS = [0.8, 0.9, 1, 1.1, 1.2, 1.35, 1.5];
export function zoom(dir) {
  let i = ZOOMS.indexOf(+pref.get('zoom', 1));
  if (i < 0) i = 2;
  if (dir) i = Math.max(0, Math.min(ZOOMS.length - 1, i + dir));
  else if (dir === 0) i = 2;
  pref.set('zoom', ZOOMS[i]);
  applyZoom();
  return ZOOMS[i];
}
export function applyZoom() {
  const z = +pref.get('zoom', 1) || 1;
  const app = document.getElementById('app');
  if (app) app.style.zoom = z === 1 ? '' : String(z);
  document.documentElement.style.setProperty('--z', String(z));
  window.__csTopH?.();
  document.querySelectorAll('[data-zoomlabel]').forEach(el => { el.textContent = `${Math.round(z * 100)}%`; });
}

// ---------- focus mode: hides the site header and big team banners so the game notes get the whole screen
export function focusMode(on) {
  const next = on ?? !document.documentElement.classList.contains('focus');
  document.documentElement.classList.toggle('focus', next);
  pref.set('focus', next ? '1' : '0');
  document.querySelectorAll('[data-focuslabel]').forEach(el => { el.textContent = next ? 'On' : 'Off'; });
  window.dispatchEvent(new Event('resize'));
  return next;
}

// ---------- tabs inside a card: one remembered choice per kind ('card', 'quick', ...), shared by every player
export function tabStrip(kind, tabs, cur) {
  return `<div class="ptabs" role="tablist" data-kind="${kind}">${tabs.map(([k, l]) => `<button type="button" role="tab" data-pt="${k}" class="${k === cur ? 'on' : ''}" aria-selected="${k === cur}">${l}</button>`).join('')}</div>`;
}
export function curTab(kind, tabs, d) {
  const v = pref.get('tab-' + kind, d);
  return tabs.some(([k]) => k === v) ? v : d;
}
export const paneAttrs = (k, cur) => `data-pane="${k}"${k === cur || cur === 'all' ? '' : ' hidden'}`;
document.addEventListener('click', e => {
  const b = e.target.closest('.ptabs [data-pt]');
  if (!b) return;
  e.stopPropagation();
  const strip = b.parentElement;
  const k = b.dataset.pt;
  pref.set('tab-' + strip.dataset.kind, k);
  // every strip of the same kind follows (so all player cards switch together)
  document.querySelectorAll(`.ptabs[data-kind="${strip.dataset.kind}"]`).forEach(st => {
    if (!st.querySelector(`[data-pt="${k}"]`)) return;
    st.querySelectorAll('[data-pt]').forEach(x => { x.classList.toggle('on', x.dataset.pt === k); x.setAttribute('aria-selected', String(x.dataset.pt === k)); });
    st.parentElement.querySelectorAll(':scope > [data-pane]').forEach(p => { p.hidden = !(k === 'all' || p.dataset.pane === k); });
  });
  strip.dispatchEvent(new CustomEvent('ptab', { bubbles: true, detail: k }));
}, true);
