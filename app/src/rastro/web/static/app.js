document.documentElement.classList.replace('no-js', 'js');

/* ── 12.2 Envío con carga ──────────────────────────────── */
const resetLoading = (form) => {
  form.removeAttribute('aria-busy');
  for (const field of form.querySelectorAll('.input')) {
    field.readOnly = false;
  }
  for (const button of form.querySelectorAll('.is-loading')) {
    button.classList.remove('is-loading');
    button.disabled = false;
    if (button.dataset.originalHtml !== undefined) {
      button.innerHTML = button.dataset.originalHtml;
      delete button.dataset.originalHtml;
    }
  }
};

document.addEventListener('submit', (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) {
    return;
  }
  const submitter = event.submitter;
  const button = submitter
    ? (submitter.matches?.('[data-loading-label]') ? submitter : null)
    : form.querySelector('button[data-loading-label]');
  if (!button) {
    return;
  }
  form.setAttribute('aria-busy', 'true');
  button.dataset.originalHtml = button.innerHTML;
  button.classList.add('is-loading');
  button.textContent = button.dataset.loadingLabel;
  for (const field of form.querySelectorAll('.input')) {
    field.readOnly = true;
  }
  setTimeout(() => { button.disabled = true; }, 0);
});

window.addEventListener('pageshow', (event) => {
  if (!event.persisted) {
    return;
  }
  for (const form of document.querySelectorAll('form[aria-busy]')) {
    resetLoading(form);
  }
});

/* ── 12.3 Cerrar mensajes ──────────────────────────────── */
document.addEventListener('click', (event) => {
  const close = event.target.closest('.flash__close');
  if (!close) {
    return;
  }
  const flash = close.closest('.flash');
  if (flash) {
    flash.remove();
  }
});

/* ── 12.4 Confirmación de borrado ──────────────────────── */
document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') {
    return;
  }
  const open = document.querySelector('.confirm[open]');
  if (open) {
    open.open = false;
    open.querySelector('summary')?.focus();
  }
});

document.addEventListener('click', (event) => {
  const open = document.querySelector('.confirm[open]');
  if (open && !open.contains(event.target)) {
    open.open = false;
  }
});

/* ── 12.5 Mostrar contraseña ───────────────────────────── */
document.addEventListener('click', (event) => {
  const toggle = event.target.closest('.affix__toggle');
  if (!toggle) {
    return;
  }
  const input = document.getElementById(toggle.getAttribute('aria-controls'));
  if (!input) {
    return;
  }
  const showing = input.type === 'password';
  input.type = showing ? 'text' : 'password';
  toggle.setAttribute('aria-pressed', String(showing));
  toggle.textContent = showing ? 'Ocultar' : 'Mostrar';
});

/* ── 12.6 Contraseñas iguales ──────────────────────────── */
const validatePasswordMatch = (field) => {
  const otherId = field.dataset.match;
  if (!otherId) {
    return;
  }
  const other = document.getElementById(otherId);
  if (!other) {
    return;
  }
  field.setCustomValidity(field.value === other.value ? '' : 'Las contraseñas no coinciden.');
};

document.addEventListener('input', (event) => {
  const field = event.target;
  if (!(field instanceof HTMLInputElement)) {
    return;
  }
  validatePasswordMatch(field);
  if (!field.id) {
    return;
  }
  for (const other of document.querySelectorAll('input[data-match]')) {
    if (other.dataset.match === field.id) {
      validatePasswordMatch(other);
    }
  }
});

/* ── 12.7 Atajo «/» ────────────────────────────────────── */
document.addEventListener('keydown', (event) => {
  if (event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey) {
    return;
  }
  const active = document.activeElement;
  const editable = active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' ||
    active.tagName === 'SELECT' || active.isContentEditable);
  if (editable) {
    return;
  }
  const input = document.getElementById('f-url') || document.getElementById('f-query');
  if (!input) {
    return;
  }
  event.preventDefault();
  input.focus();
});

/* ── 12.7b Ajustes rápidos de /searches (autoguardado) ─── */
const QUICK_FADE_MS = 2000;
const QUICK_DEBOUNCE_MS = 400;
const QUICK_SAVING = 'Guardando…';
const quickTimers = new WeakMap();
const quickPending = new Map();

const quickStatus = (box, text, failed) => {
  const status = box.querySelector('.quick__status');
  if (!status) {
    return;
  }
  clearTimeout(quickTimers.get(status));
  status.textContent = text;
  status.classList.toggle('is-error', failed);
  if (text && !failed && text !== QUICK_SAVING) {
    quickTimers.set(status, setTimeout(() => { status.textContent = ''; }, QUICK_FADE_MS));
  }
};

const quickValue = (field) => (field.type === 'checkbox' ? (field.checked ? '1' : '0') : field.value);

const quickCommit = (field) => {
  if (field.type === 'checkbox') {
    field.defaultChecked = field.checked;
  } else {
    field.defaultValue = field.value;
  }
};

const quickRevert = (field) => {
  if (field.type === 'checkbox') {
    field.checked = field.defaultChecked;
  } else {
    field.value = field.defaultValue;
  }
};

/* La casilla de la cabecera marca «todas» solo si lo están todas las filas. */
const quickSyncHead = (store) => {
  const head = store?.querySelector('[data-quick="source_suppress_relists"]');
  if (!head) {
    return;
  }
  const rows = store.querySelectorAll('.search [data-quick="suppress_relists"]');
  head.checked = Array.from(rows).every((row) => row.checked);
  head.defaultChecked = head.checked;
};

const quickApplied = (field, store) => {
  quickCommit(field);
  if (field.dataset.quick === 'source_suppress_relists') {
    for (const row of store.querySelectorAll('.search [data-quick="suppress_relists"]')) {
      row.checked = field.checked;
      row.defaultChecked = field.checked;
    }
  } else if (field.dataset.quick === 'suppress_relists') {
    quickSyncHead(store);
  }
};

const quickSeq = new WeakMap();
const quickDebounce = new WeakMap();

const quickRange = (field) => `Escribe un número entero de horas entre ${field.min} y ${field.max}.`;

const quickValid = (field) => {
  if (field.dataset.quick !== 'refresh_hours') {
    return true;
  }
  if (field.validity.badInput) {
    return false;
  }
  if (field.value === '') {
    return true;
  }
  return field.checkValidity();
};

/* Tras «Activa» el servidor devuelve la fila repintada (estado e insignia incluidos). */
const quickReplaceRow = (field, html) => {
  const row = field.closest('.search');
  const holder = document.createElement('template');
  holder.innerHTML = html.trim();
  const fresh = holder.content.firstElementChild;
  if (!row || !fresh) {
    return field.closest('.quick');
  }
  row.replaceWith(fresh);
  fresh.querySelector('[data-quick="active"]')?.focus();
  return fresh.querySelector('.quick');
};

const quickSend = async (field, box, keepalive = false) => {
  const seq = (quickSeq.get(field) ?? 0) + 1;
  quickSeq.set(field, seq);
  const isSource = field.dataset.quick === 'source_suppress_relists';
  const body = new URLSearchParams({ value: quickValue(field) });
  if (isSource) {
    body.set('source_id', box.dataset.quickSource);
  } else {
    body.set('field', field.dataset.quick);
  }
  quickStatus(box, QUICK_SAVING, false);
  let response;
  try {
    response = await fetch(box.dataset.quickUrl, {
      method: 'POST',
      body,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
      keepalive,
    });
  } catch {
    if (quickSeq.get(field) === seq) {
      quickRevert(field);
      quickStatus(box, 'No se pudo guardar. Revisa la conexión.', true);
    }
    return;
  }
  let result = null;
  try {
    result = await response.json();
  } catch {
    result = null;
  }
  if (quickSeq.get(field) !== seq) {
    return;
  }
  if (!result || !result.ok) {
    quickRevert(field);
    const detail = result?.error ?? `Error ${response.status} al guardar`;
    quickStatus(box, detail, true);
    return;
  }
  quickApplied(field, field.closest('.store'));
  const target = result.row_html ? quickReplaceRow(field, result.row_html) : box;
  quickStatus(target, result.message || 'Guardado', false);
};

document.addEventListener('change', (event) => {
  const field = event.target;
  const box = field instanceof HTMLInputElement ? field.closest('.quick') : null;
  if (!box || !field.dataset.quick) {
    return;
  }
  if (!quickValid(field)) {
    clearTimeout(quickDebounce.get(field));
    quickPending.delete(field);
    quickSeq.set(field, (quickSeq.get(field) ?? 0) + 1);
    quickRevert(field);
    quickStatus(box, quickRange(field), true);
    return;
  }
  if (field.type !== 'number') {
    quickSend(field, box);
    return;
  }
  clearTimeout(quickDebounce.get(field));
  quickPending.set(field, box);
  quickDebounce.set(field, setTimeout(() => {
    quickPending.delete(field);
    quickSend(field, box);
  }, QUICK_DEBOUNCE_MS));
});

/* ── 12.7c Reordenar arrastrando (playlist) ────────────── */
const REORDER_SAVING = 'Guardando…';
const REORDER_FADE_MS = 2000;
const REORDER_DEBOUNCE_MS = 400;
const reorderStatusTimers = new WeakMap();
const reorderDebounce = new WeakMap();
const reorderPending = new Map();
const reorderPrevious = new WeakMap();
const reorderSeq = new WeakMap();
let reorderDragging = false;
let suppressRowClick = false;

const reorderStatusBox = (list) =>
  list.closest('section')?.querySelector('[data-reorder-status]') ?? null;

const reorderShowStatus = (list, text, failed) => {
  const status = reorderStatusBox(list);
  if (!status) {
    return;
  }
  clearTimeout(reorderStatusTimers.get(status));
  status.textContent = text;
  status.classList.toggle('is-error', Boolean(failed));
  if (text && !failed && text !== REORDER_SAVING) {
    reorderStatusTimers.set(status, setTimeout(() => { status.textContent = ''; }, REORDER_FADE_MS));
  }
};

const reorderRestore = (list, nodes, row) => {
  for (const node of nodes) {
    list.appendChild(node);
  }
  row?.querySelector('.grip')?.focus();
};

const reorderApplyPeers = (list, ids) => {
  const url = list.dataset.reorderUrl;
  const store = list.dataset.reorderStore;
  for (const other of document.querySelectorAll('ul[data-reorder-url]')) {
    if (other === list || other.dataset.reorderUrl !== url || other.dataset.reorderStore !== store) {
      continue;
    }
    const byId = new Map(Array.from(other.children).map((node) => [node.dataset.id, node]));
    for (const id of ids) {
      const node = byId.get(id);
      if (node) {
        other.appendChild(node);
      }
    }
  }
};

const reorderSend = async (list, previous, seq, row, keepalive = false) => {
  reorderShowStatus(list, REORDER_SAVING, false);
  const body = new URLSearchParams();
  body.set(list.dataset.reorderKey, list.dataset.reorderStore || '');
  const ids = Array.from(list.children).map((row) => row.dataset.id);
  body.set('ids', ids.join(','));
  let response;
  try {
    response = await fetch(list.dataset.reorderUrl, {
      method: 'POST',
      body,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
      keepalive,
    });
  } catch {
    if (reorderSeq.get(list) === seq) {
      reorderRestore(list, previous, row);
      reorderShowStatus(list, 'No se pudo guardar. Revisa la conexión.', true);
    }
    return;
  }
  let result = null;
  try {
    result = await response.json();
  } catch {
    result = null;
  }
  if (reorderSeq.get(list) !== seq) {
    return;
  }
  if (!result || !result.ok) {
    reorderRestore(list, previous, row);
    reorderShowStatus(list, result?.error ?? `Error ${response.status} al guardar`, true);
    return;
  }
  reorderApplyPeers(list, ids);
  reorderShowStatus(list, result.message || 'Orden guardado', false);
};

const reorderCommit = (list, previous, row, keepalive = false) => {
  const seq = (reorderSeq.get(list) ?? 0) + 1;
  reorderSeq.set(list, seq);
  reorderSend(list, previous, seq, row, keepalive);
};

const reorderMove = (list, row, direction) => {
  const rows = Array.from(list.children);
  const index = rows.indexOf(row);
  const target = index + direction;
  if (target < 0 || target >= rows.length) {
    return false;
  }
  const previous = reorderPrevious.get(list) ?? rows.slice();
  reorderPrevious.set(list, previous);
  if (direction < 0) {
    list.insertBefore(row, rows[target]);
  } else {
    list.insertBefore(row, rows[target].nextSibling);
  }
  row.querySelector('.grip')?.focus();
  clearTimeout(reorderDebounce.get(list));
  reorderPending.set(list, { previous, row });
  reorderDebounce.set(list, setTimeout(() => {
    reorderPending.delete(list);
    reorderPrevious.delete(list);
    reorderCommit(list, previous, row);
  }, REORDER_DEBOUNCE_MS));
  return true;
};

window.addEventListener('pagehide', () => {
  const pendingQuick = Array.from(quickPending);
  quickPending.clear();
  for (const [field, box] of pendingQuick) {
    clearTimeout(quickDebounce.get(field));
    quickDebounce.delete(field);
    quickSend(field, box, true);
  }
  const pendingReorder = Array.from(reorderPending);
  reorderPending.clear();
  for (const [list, pending] of pendingReorder) {
    clearTimeout(reorderDebounce.get(list));
    reorderDebounce.delete(list);
    reorderPrevious.delete(list);
    reorderCommit(list, pending.previous, pending.row, true);
  }
});

document.addEventListener('keydown', (event) => {
  if (reorderDragging) {
    return;
  }
  const grip = event.target instanceof Element ? event.target.closest('.grip') : null;
  if (!grip || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) {
    return;
  }
  const row = grip.closest('[data-id]');
  const list = grip.closest('ul[data-reorder-url]');
  if (!row || !list) {
    return;
  }
  event.preventDefault();
  reorderMove(list, row, event.key === 'ArrowUp' ? -1 : 1);
});

const reorderScroller = (element) => {
  let node = element.parentElement;
  while (node && node !== document.body && node !== document.documentElement) {
    const style = window.getComputedStyle(node);
    if ((style.overflowY === 'auto' || style.overflowY === 'scroll') &&
        node.scrollHeight > node.clientHeight) {
      return node;
    }
    node = node.parentElement;
  }
  return window;
};

const startReorderDrag = (event, grip, row, list) => {
  const scroller = reorderScroller(list);
  const isWindow = scroller === window;
  const currentScrollTop = () => (isWindow ? window.scrollY : scroller.scrollTop);
  const rows = Array.from(list.children);
  const fromIndex = rows.indexOf(row);
  const others = rows.filter((item) => item !== row);
  const startY = event.clientY;
  const startScrollY = currentScrollTop();
  const height = row.offsetHeight;
  const startCenter = row.getBoundingClientRect().top + startScrollY + height / 2;
  const centers = others.map((item) => {
    const rect = item.getBoundingClientRect();
    return rect.top + startScrollY + rect.height / 2;
  });
  let target = fromIndex;
  let lastY = event.clientY;
  let frame = null;
  let finished = false;

  grip.setPointerCapture(event.pointerId);
  grip.classList.add('is-dragging');
  row.classList.add('reorder-dragging');
  list.classList.add('is-reordering');
  reorderDragging = true;

  const update = (clientY) => {
    const dy = clientY - startY + (currentScrollTop() - startScrollY);
    row.style.transform = `translateY(${dy}px)`;
    const center = startCenter + dy;
    let next = 0;
    for (const otherCenter of centers) {
      if (otherCenter < center) {
        next += 1;
      }
    }
    if (next === target) {
      return;
    }
    target = next;
    const order = others.slice();
    order.splice(target, 0, row);
    for (const other of others) {
      const oldIndex = rows.indexOf(other);
      const newIndex = order.indexOf(other);
      const shift = newIndex > oldIndex ? height : (newIndex < oldIndex ? -height : 0);
      other.style.transform = shift ? `translateY(${shift}px)` : '';
    }
  };

  const tick = () => {
    if (finished) {
      return;
    }
    const edge = 64;
    const bounds = isWindow
      ? { top: 0, bottom: window.innerHeight }
      : scroller.getBoundingClientRect();
    let delta = 0;
    if (lastY < bounds.top + edge) {
      delta = -(bounds.top + edge - lastY) / 3;
    } else if (lastY > bounds.bottom - edge) {
      delta = (lastY - (bounds.bottom - edge)) / 3;
    }
    if (delta) {
      if (isWindow) {
        window.scrollBy(0, delta);
      } else {
        scroller.scrollBy(0, delta);
      }
      update(lastY);
    }
    frame = requestAnimationFrame(tick);
  };

  const cleanup = (cancelled) => {
    if (finished) {
      return;
    }
    finished = true;
    if (frame !== null) {
      cancelAnimationFrame(frame);
    }
    grip.removeEventListener('pointermove', onMove);
    grip.removeEventListener('pointerup', onUp);
    grip.removeEventListener('pointercancel', onCancel);
    document.removeEventListener('keydown', onKey);
    if (grip.hasPointerCapture(event.pointerId)) {
      grip.releasePointerCapture(event.pointerId);
    }
    grip.classList.remove('is-dragging');
    row.classList.remove('reorder-dragging');
    list.classList.remove('is-reordering');
    reorderDragging = false;
    for (const item of rows) {
      item.style.transform = '';
    }
    if (cancelled) {
      return;
    }
    if (target !== fromIndex) {
      const previous = rows.slice();
      list.insertBefore(row, others[target] ?? null);
      // Solo el clic que el navegador lanza al soltar; el siguiente ya es del usuario.
      suppressRowClick = true;
      setTimeout(() => { suppressRowClick = false; }, 0);
      reorderCommit(list, previous, row);
    }
    grip.focus();
  };

  const onMove = (moveEvent) => {
    lastY = moveEvent.clientY;
    update(lastY);
  };
  const onUp = () => cleanup(false);
  const onCancel = () => cleanup(true);
  const onKey = (keyEvent) => {
    if (keyEvent.key === 'Escape') {
      keyEvent.preventDefault();
      cleanup(true);
    }
  };

  grip.addEventListener('pointermove', onMove);
  grip.addEventListener('pointerup', onUp);
  grip.addEventListener('pointercancel', onCancel);
  document.addEventListener('keydown', onKey);
  frame = requestAnimationFrame(tick);
};

document.addEventListener('pointerdown', (event) => {
  const grip = event.target instanceof Element ? event.target.closest('.grip') : null;
  if (!grip || (event.pointerType === 'mouse' && event.button !== 0)) {
    return;
  }
  const row = grip.closest('[data-id]');
  const list = grip.closest('ul[data-reorder-url]');
  if (!row || !list) {
    return;
  }
  event.preventDefault();
  grip.focus();
  startReorderDrag(event, grip, row, list);
});

/* ── 12.7d Elegir anuncio, contadores y volver ─────────── */
let adSeq = 0;
let listScrollY = null;
let suppressScrollTo = false;
let suppressScrollTimer = null;
// Margen para que llegue el `scroll` que provoca el propio programa.
const SUPPRESS_SCROLL_MS = 150;

const isNarrow = () => window.innerWidth < 1181;

const clearScrollSuppression = () => {
  suppressScrollTo = false;
  clearTimeout(suppressScrollTimer);
  suppressScrollTimer = null;
};

const scrollWindowTo = (x, y) => {
  suppressScrollTo = true;
  clearTimeout(suppressScrollTimer);
  suppressScrollTimer = setTimeout(() => { suppressScrollTo = false; }, SUPPRESS_SCROLL_MS);
  window.scrollTo(x, y);
};

const adjustCounter = (selector, delta) => {
  for (const node of document.querySelectorAll(selector)) {
    const current = parseInt(node.textContent, 10) || 0;
    const next = Math.max(0, current + delta);
    node.textContent = String(next);
    if (next === 0) {
      node.hidden = true;
    }
  }
};

const markRowSeen = (row) => {
  if (!row.classList.contains('new')) {
    return false;
  }
  row.classList.remove('new');
  row.classList.add('read');
  for (const hidden of row.querySelectorAll('.row__title .vh')) {
    hidden.remove();
  }
  if (row.dataset.search) {
    adjustCounter(`[data-unseen-search="${CSS.escape(row.dataset.search)}"]`, -1);
  }
  adjustCounter('[data-unseen-total]', -1);
  adjustCounter('[data-unseen]', -1);
  if (document.querySelector('[data-unseen]')?.textContent === '0') {
    document.querySelectorAll('[data-unseen-some]').forEach((node) => { node.hidden = true; });
    document.querySelectorAll('[data-unseen-none]').forEach((node) => { node.hidden = false; });
  }
  return true;
};

const applyPane = (html, row, href, push) => {
  const pane = document.getElementById('pane');
  if (!pane) {
    return;
  }
  if (isNarrow() && listScrollY === null) {
    listScrollY = window.scrollY;
  }
  closeZoom();
  pane.innerHTML = html;
  pane.scrollTop = 0;
  for (const current of document.querySelectorAll('a.row[aria-current="true"]')) {
    current.removeAttribute('aria-current');
  }
  if (row) {
    row.setAttribute('aria-current', 'true');
    markRowSeen(row);
  }
  document.querySelector('.app')?.classList.add('open');
  if (push) {
    history.pushState({}, '', href);
    shownLocation = locationKey();
  }
  if (isNarrow()) {
    scrollWindowTo(0, 0);
    pane.focus();
  }
  prepareZoom(pane);
};

const loadAd = async (row, { push = true } = {}) => {
  const href = row.getAttribute('href');
  const fragment = row.dataset.fragment;
  const seq = ++adSeq;
  let response;
  try {
    response = await fetch(fragment, {
      credentials: 'same-origin',
      headers: { Accept: 'text/html' },
    });
  } catch {
    if (seq === adSeq) {
      window.location.href = href;
    }
    return;
  }
  if (seq !== adSeq) {
    return;
  }
  if (response.status !== 200) {
    window.location.href = href;
    return;
  }
  let html;
  try {
    html = await response.text();
  } catch {
    if (seq === adSeq) {
      window.location.href = href;
    }
    return;
  }
  if (seq !== adSeq) {
    return;
  }
  applyPane(html, row, href, push);
};

const closePane = () => {
  adSeq += 1; // Descarta la ficha que aún se esté pidiendo.
  document.querySelector('.app')?.classList.remove('open');
  if (listScrollY !== null) {
    scrollWindowTo(0, listScrollY);
    listScrollY = null;
  }
};

const locationKey = () => window.location.pathname + window.location.search;
let shownLocation = locationKey();

const syncFromLocation = () => {
  // Un ancla (#main) también lanza popstate, pero no cambia lo que se enseña.
  if (locationKey() === shownLocation) {
    return;
  }
  shownLocation = locationKey();
  if (!document.querySelector('a.row[data-fragment]')) {
    return;
  }
  const params = new URL(window.location.href).searchParams;
  const ad = params.get('ad');
  if (!ad) {
    if (isNarrow()) {
      closePane();
    } else {
      window.location.reload();
    }
    return;
  }
  const row = document.querySelector(`a.row[data-ad="${CSS.escape(ad)}"]`);
  if (!row) {
    window.location.reload();
    return;
  }
  loadAd(row, { push: false });
};

document.addEventListener('click', (event) => {
  if (suppressRowClick) {
    suppressRowClick = false;
    event.preventDefault();
    event.stopPropagation();
    return;
  }
  const row = event.target instanceof Element ? event.target.closest('a.row[data-fragment]') : null;
  if (!row) {
    return;
  }
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
    return;
  }
  event.preventDefault();
  loadAd(row);
}, true);

document.addEventListener('click', (event) => {
  const close = event.target instanceof Element ? event.target.closest('[data-close-pane]') : null;
  if (!close) {
    return;
  }
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
    return;
  }
  const href = close.getAttribute('href');
  if (!href) {
    return;
  }
  event.preventDefault();
  history.pushState({}, '', href);
  syncFromLocation();
});

window.addEventListener('popstate', syncFromLocation);

/* ── 12.7e Flechas entre filas ─────────────────────────── */
document.addEventListener('keydown', (event) => {
  if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') {
    return;
  }
  const active = document.activeElement;
  if (!(active instanceof Element) || !active.matches('a.row')) {
    return;
  }
  const list = active.closest('.list') || document;
  const rows = Array.from(list.querySelectorAll('a.row'));
  const index = rows.indexOf(active);
  if (index < 0) {
    return;
  }
  const target = rows[index + (event.key === 'ArrowDown' ? 1 : -1)];
  if (!target) {
    return;
  }
  event.preventDefault();
  target.focus();
});

/* ── 12.7f Fotos rotas ─────────────────────────────────── */
const replaceBrokenPhoto = (img) => {
  if (!img.matches('img[data-photo]')) {
    return;
  }
  const span = document.createElement('span');
  span.className = ['nophoto', ...img.classList].join(' ');
  span.textContent = 'Sin foto';
  img.replaceWith(span);
};

document.addEventListener('error', (event) => {
  if (event.target instanceof HTMLImageElement && event.target.matches('img[data-photo]')) {
    replaceBrokenPhoto(event.target);
  }
}, true);

for (const img of document.querySelectorAll('img[data-photo]')) {
  if (img.complete && img.naturalWidth === 0) {
    replaceBrokenPhoto(img);
  }
}

/* ── 12.7h Foto en grande ──────────────────────────────── */
const zoomSources = new WeakMap();
const zoomPending = new WeakSet();
let zoomDialog = null;
let zoomDialogImage = null;

const zoomImageLoaded = (img) => img.complete &&
  img.naturalWidth > 0 && img.naturalHeight > 0;

const waitForZoomImage = (img) => new Promise((resolve) => {
  if (img.complete) {
    resolve(zoomImageLoaded(img) ? img : null);
    return;
  }
  const onLoad = () => {
    img.removeEventListener('load', onLoad);
    img.removeEventListener('error', onError);
    resolve(zoomImageLoaded(img) ? img : null);
  };
  const onError = () => {
    img.removeEventListener('load', onLoad);
    img.removeEventListener('error', onError);
    resolve(null);
  };
  img.addEventListener('load', onLoad);
  img.addEventListener('error', onError);
});

const loadZoomCandidate = (url) => new Promise((resolve) => {
  const probe = new Image();
  probe.referrerPolicy = 'no-referrer';
  const finish = (ok) => {
    probe.onload = null;
    probe.onerror = null;
    resolve(ok && probe.naturalWidth > 0 && probe.naturalHeight > 0 ? probe : null);
  };
  probe.onload = () => finish(true);
  probe.onerror = () => finish(false);
  probe.src = url;
});

const prepareZoomImage = async (img) => {
  if (zoomPending.has(img)) {
    return;
  }
  zoomPending.add(img);
  try {
    let candidateUrl = null;
    const loadCandidate = async () => {
      const large = img.dataset.large;
      if (large) {
        const loaded = await loadZoomCandidate(large);
        if (loaded) {
          candidateUrl = large;
          return loaded;
        }
      }
      const fallback = img.currentSrc || img.src;
      if (!fallback) {
        return null;
      }
      const loaded = await loadZoomCandidate(fallback);
      if (loaded) {
        candidateUrl = fallback;
      }
      return loaded;
    };
    const [visible, candidate] = await Promise.all([
      waitForZoomImage(img),
      loadCandidate(),
    ]);
    if (!img.isConnected || !visible || !candidate) {
      return;
    }
    const box = img.getBoundingClientRect();
    if (box.width <= 0 || box.height <= 0) {
      return;
    }
    const aspect = visible.naturalWidth / visible.naturalHeight;
    const shownWidth = Math.min(box.width, box.height * aspect);
    if (candidate.naturalWidth <= shownWidth) {
      return;
    }
    zoomSources.set(img, candidateUrl);
    img.classList.add('is-zoomable');
    img.setAttribute('role', 'button');
    img.setAttribute('tabindex', '0');
    img.setAttribute('aria-label', 'Ver la foto en grande');
  } finally {
    zoomPending.delete(img);
  }
};

const prepareZoom = (root) => {
  for (const img of root.querySelectorAll('img[data-zoom]')) {
    prepareZoomImage(img);
  }
};

const ensureZoomDialog = () => {
  if (zoomDialog) {
    return zoomDialog;
  }
  zoomDialog = document.createElement('dialog');
  zoomDialog.className = 'zoom';
  zoomDialog.setAttribute('aria-label', 'Foto ampliada');
  zoomDialogImage = document.createElement('img');
  zoomDialogImage.alt = '';
  zoomDialogImage.referrerPolicy = 'no-referrer';
  zoomDialog.append(zoomDialogImage);
  zoomDialog.addEventListener('click', closeZoom);
  document.body.append(zoomDialog);
  return zoomDialog;
};

const openZoom = (img) => {
  const src = zoomSources.get(img);
  if (!src) {
    return;
  }
  const dialog = ensureZoomDialog();
  zoomDialogImage.src = src;
  if (!dialog.open) {
    dialog.showModal();
  }
};

const closeZoom = () => {
  if (zoomDialog?.open) {
    zoomDialog.close();
  }
};

document.addEventListener('click', (event) => {
  if (zoomDialog?.open || event.button !== 0) {
    return;
  }
  const img = event.target instanceof Element
    ? event.target.closest('img.is-zoomable[data-zoom]')
    : null;
  if (!img) {
    return;
  }
  openZoom(img);
});

document.addEventListener('keydown', (event) => {
  const activationKey = event.key === 'Enter' || event.key === ' ';
  if (zoomDialog?.open) {
    if (activationKey) {
      event.preventDefault();
      if (!event.repeat) { // La tecla que la abrió, mantenida, no la cierra.
        closeZoom();
      }
    }
    return;
  }
  if (!activationKey || event.repeat) {
    return;
  }
  const target = event.target;
  if (!(target instanceof HTMLImageElement) ||
      !target.matches('img.is-zoomable[data-zoom]')) {
    return;
  }
  event.preventDefault();
  openZoom(target);
});

window.addEventListener('popstate', closeZoom);
prepareZoom(document);

/* ── 12.7g Visto al desplazar la lista ─────────────────── */
const VISIBLE_TOLERANCE_PX = 1;
const TOUCH_THRESHOLD_PX = 10;
const SEEN_ADS_URL = '/seen/ads';
const SEEN_MAX_BATCH = 500;
const SEEN_RETRY_MS = 5000;

const adList = document.getElementById('main');
const hasAdList = () => !!(adList && adList.classList.contains('list') && adList.querySelector('a.row[data-ad]'));

if (hasAdList()) {
  const list = adList;
  const listHidden = () => list.getClientRects().length === 0 || window.getComputedStyle(list).display === 'none';

  const scrollsItself = () => {
    const { overflowY } = window.getComputedStyle(list);
    return overflowY === 'auto' || overflowY === 'scroll';
  };
  const scrollPosition = () => (scrollsItself() ? list.scrollTop : window.scrollY);

  const visibleZone = () => {
    if (listHidden()) {
      return null;
    }
    let top;
    let bottom;
    if (scrollsItself()) {
      const rect = list.getBoundingClientRect();
      top = rect.top;
      bottom = rect.bottom;
    } else {
      top = 0;
      bottom = window.innerHeight;
      const tabs = document.querySelector('.tabs');
      if (tabs) {
        const tabsRect = tabs.getBoundingClientRect();
        if (window.getComputedStyle(tabs).display !== 'none' && tabsRect.height > 0) {
          bottom = Math.min(bottom, tabsRect.top);
        }
      }
    }
    const head = list.querySelector('.head');
    if (head && window.getComputedStyle(head).position === 'sticky') {
      top = Math.max(top, head.getBoundingClientRect().bottom);
    }
    return { top, bottom };
  };

  // `shift`: píxeles que ha avanzado la lista desde la posición que se quiere mirar.
  const visibleNewRows = (shift = 0) => {
    const zone = visibleZone();
    if (!zone) {
      return [];
    }
    const rows = [];
    for (const row of list.querySelectorAll('a.row.new[data-ad]')) {
      const rect = row.getBoundingClientRect();
      if (rect.top + shift >= zone.top - VISIBLE_TOLERANCE_PX &&
          rect.bottom + shift <= zone.bottom + VISIBLE_TOLERANCE_PX) {
        rows.push(row);
      }
    }
    return rows;
  };

  let seenQueue = [];
  let seenSending = false;
  let seenNewDuringFlight = false;
  let seenRetryTimer = null;

  const clearSeenRetry = () => {
    if (seenRetryTimer !== null) {
      clearTimeout(seenRetryTimer);
      seenRetryTimer = null;
    }
  };

  const seenFetch = (ids) => fetch(SEEN_ADS_URL, {
    method: 'POST',
    credentials: 'same-origin',
    keepalive: true,
    redirect: 'manual',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
    body: new URLSearchParams({ ids: ids.join(',') }),
  });

  const sendSeenBatch = async (ids) => {
    let response;
    try {
      response = await seenFetch(ids);
    } catch {
      return 'failed';
    }
    if (response.status === 401) {
      window.location.reload();
      return 'unauthorized';
    }
    if (response.ok) {
      return 'ok';
    }
    if (response.status >= 500) {
      return 'failed';
    }
    console.error(`No se pudieron marcar como vistos (${response.status}): ${ids.join(', ')}`);
    return 'discarded';
  };

  const pumpSeenQueue = () => {
    if (seenSending || seenQueue.length === 0) {
      return;
    }
    clearSeenRetry();
    const batch = seenQueue.splice(0, SEEN_MAX_BATCH);
    seenSending = true;
    seenNewDuringFlight = false;
    sendSeenBatch(batch).then((outcome) => {
      seenSending = false;
      if (outcome === 'unauthorized') {
        return;
      }
      if (outcome === 'failed') {
        seenQueue.unshift(...batch);
        if (seenNewDuringFlight) {
          seenNewDuringFlight = false;
          pumpSeenQueue();
        } else {
          seenRetryTimer = setTimeout(() => {
            seenRetryTimer = null;
            pumpSeenQueue();
          }, SEEN_RETRY_MS);
        }
        return;
      }
      seenNewDuringFlight = false;
      if (seenQueue.length > 0) {
        pumpSeenQueue();
      }
    });
  };

  const queueSeenIds = (ids) => {
    if (ids.length === 0) {
      return;
    }
    if (seenSending) {
      seenNewDuringFlight = true;
    }
    seenQueue.push(...ids);
    pumpSeenQueue();
  };

  const markRows = (rows) => {
    const ids = [];
    for (const row of rows) {
      if (markRowSeen(row)) {
        ids.push(row.dataset.ad);
      }
    }
    queueSeenIds(ids);
  };

  let touched = false;
  let gesture = false;
  // Dónde estaba la lista antes de tocarla: el navegador puede moverla antes de avisar.
  let restPosition = scrollPosition();
  let pendingFrame = null;

  const touchScroll = () => {
    if (!touched) {
      touched = true;
      markRows(visibleNewRows(scrollPosition() - restPosition));
    }
    markRows(visibleNewRows());
  };

  const scheduleVisibleCheck = () => {
    if (pendingFrame !== null) {
      return;
    }
    pendingFrame = requestAnimationFrame(() => {
      pendingFrame = null;
      touchScroll();
    });
  };

  // En captura: antes de que las flechas muevan el foco y, con él, la lista.
  const noteGesture = () => { gesture = !listHidden(); };
  document.addEventListener('pointerdown', noteGesture, true);
  document.addEventListener('keydown', noteGesture, true);

  const handleScroll = () => {
    if (listHidden()) {
      return;
    }
    if (suppressScrollTo) {
      clearScrollSuppression();
      restPosition = scrollPosition();
      return;
    }
    if (!touched && !gesture) {
      restPosition = scrollPosition();
      return;
    }
    scheduleVisibleCheck();
  };

  list.addEventListener('scroll', handleScroll, { passive: true });
  window.addEventListener('scroll', handleScroll, { passive: true });

  list.addEventListener('wheel', (event) => {
    if (event.ctrlKey || event.deltaY === 0) {
      return;
    }
    touchScroll();
  }, { passive: true });

  let touchStartY = null;
  list.addEventListener('touchstart', (event) => {
    if (event.touches.length === 0) {
      touchStartY = null;
      return;
    }
    touchStartY = event.touches[0].clientY;
  }, { passive: true });

  list.addEventListener('touchmove', (event) => {
    if (touchStartY === null || event.touches.length === 0) {
      return;
    }
    if (Math.abs(event.touches[0].clientY - touchStartY) > TOUCH_THRESHOLD_PX) {
      touchScroll();
    }
  }, { passive: true });

  const endTouch = () => { touchStartY = null; };
  list.addEventListener('touchend', endTouch, { passive: true });
  list.addEventListener('touchcancel', endTouch, { passive: true });

  window.addEventListener('pagehide', () => {
    clearSeenRetry();
    const pending = seenQueue.splice(0, seenQueue.length);
    for (let i = 0; i < pending.length; i += SEEN_MAX_BATCH) {
      seenFetch(pending.slice(i, i + SEEN_MAX_BATCH)).catch((error) => {
        console.error('No se pudieron marcar como vistos al salir', error);
      });
    }
  });

  window.addEventListener('pageshow', (event) => {
    if (event.persisted) {
      window.location.reload();
    }
  });
}

/* ── 12.8 Gráfica (10.5) ───────────────────────────────── */
const initChart = (plot) => {
  const hits = Array.from(plot.querySelectorAll('rect[data-price]'));
  if (hits.length === 0) {
    return;
  }
  const live = plot.querySelector('[data-chart-live]');
  const tipPrice = plot.querySelector('.chart__tip-price');
  const tipDate = plot.querySelector('.chart__tip-date');
  let index = -1;

  const show = (i) => {
    const rect = hits[i];
    if (!rect) {
      return;
    }
    index = i;
    const x = parseFloat(rect.dataset.x);
    const y = parseFloat(rect.dataset.y);
    plot.style.setProperty('--x', rect.dataset.x);
    plot.style.setProperty('--y', rect.dataset.y);
    plot.style.setProperty('--tx', x < 12 ? '-8px' : (x > 88 ? 'calc(-100% + 8px)' : '-50%'));
    plot.style.setProperty('--ty', y < 25 ? '12px' : 'calc(-100% - 12px)');
    if (tipPrice) {
      tipPrice.textContent = rect.dataset.price;
    }
    if (tipDate) {
      tipDate.textContent = rect.dataset.at;
    }
    plot.classList.add('is-active');
    if (live) {
      live.textContent = `${rect.dataset.price}, ${rect.dataset.at}`;
    }
  };

  const hide = () => { plot.classList.remove('is-active'); };

  const hitFromEvent = (event) => event.target.closest?.('rect[data-price]') ?? null;

  plot.addEventListener('pointermove', (event) => {
    const rect = hitFromEvent(event);
    if (rect) {
      show(hits.indexOf(rect));
    }
  });
  plot.addEventListener('pointerdown', (event) => {
    const rect = hitFromEvent(event);
    if (rect) {
      show(hits.indexOf(rect));
    }
  });
  plot.addEventListener('pointerleave', () => {
    if (plot !== document.activeElement) {
      hide();
    }
  });
  plot.addEventListener('focus', () => {
    if (!plot.classList.contains('is-active')) {
      show(hits.length - 1);
    }
  });
  plot.addEventListener('blur', hide);
  plot.addEventListener('keydown', (event) => {
    const handled = ['ArrowLeft', 'ArrowRight', 'Home', 'End', 'Escape'];
    if (!handled.includes(event.key)) {
      return;
    }
    event.preventDefault();
    if (event.key === 'Escape') {
      hide();
    } else if (event.key === 'Home') {
      show(0);
    } else if (event.key === 'End') {
      show(hits.length - 1);
    } else if (event.key === 'ArrowLeft') {
      show(Math.max(0, index - 1));
    } else if (event.key === 'ArrowRight') {
      show(Math.min(hits.length - 1, index + 1));
    }
  });
};

for (const plot of document.querySelectorAll('[data-chart]')) {
  initChart(plot);
}
