'use strict';
/* GameStore — клиентская часть (SPA на чистом JavaScript, без библиотек).
   Маршрутизация по location.hash, данные — через JSON REST API (/api/...). */

const CMP_MAX = 4;
function loadCmp() {   // список сравнения живёт в sessionStorage (в приватном режиме хранилище может не работать — тогда просто в памяти)
  try { return JSON.parse(sessionStorage.getItem('cmp') || '[]').filter(Number.isInteger).slice(0, CMP_MAX); } catch { return []; }
}
const saveCmp = () => { try { sessionStorage.setItem('cmp', JSON.stringify(state.compare)); } catch { /* не страшно */ } };
const state = { user: null, cart: { items: [], total: 0, count: 0 }, categories: [], tags: [], priceBounds: null,
  qvProduct: null, favs: new Set(), profile: null, compare: loadCmp(), notif: { unread: 0, items: [] } };
const $app = document.getElementById('app');
const $menu = document.getElementById('menu');

/* ---------- шаблоны с автоматическим экранированием (защита от XSS) ---------- */
class Raw { constructor(s) { this.s = s; } }
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = v => v instanceof Raw ? v.s : Array.isArray(v) ? v.map(fmt).join('') : (v === false || v == null) ? '' : esc(v);
const html = (strs, ...vals) => new Raw(strs.reduce((out, s, i) => out + s + (i < vals.length ? fmt(vals[i]) : ''), ''));
const render = tpl => { $app.innerHTML = fmt(tpl); };

const money = n => Number(n).toLocaleString('ru-RU') + ' ₸';
const STATUS = {
  paid: ['Оплачен', 'info'], processing: ['Собирается', 'warn'], shipped: ['Отправлен', 'info'],
  delivered: ['Доставлен', 'ok'], cancelled: ['Отменён', 'bad'],
};
const NEXT = { paid: ['processing', 'cancelled'], processing: ['shipped', 'cancelled'], shipped: ['delivered'], delivered: [], cancelled: [] };
const GRADS = {
  gpu: '#131926,#0d111b', cpu: '#131926,#0d111b', motherboard: '#131926,#0d111b', memory: '#131926,#0d111b',
  console: '#131926,#0d111b', monitor: '#131926,#0d111b', gear: '#131926,#0d111b', software: '#131926,#0d111b',
};
// пиксельные иллюстрации категорий (static/art/*.svg); память делится на ОЗУ и накопители по названию
const ART = new Set(['gpu', 'cpu', 'motherboard', 'ram', 'ssd', 'psu', 'case', 'monitor', 'gear', 'console']);
const artKey = p => p.category_slug === 'memory' ? (/DDR/i.test(p.name) ? 'ram' : 'ssd') : p.category_slug;
const thumb = (p, extra = '') => {
  const key = artKey(p);
  if (p.image) return html`<div class="thumb photo">${extra}<img src="${p.image}" alt="${p.name}" loading="lazy"></div>`;   // фото, загруженное админом
  return ART.has(key)
    ? html`<div class="thumb art">${extra}<img src="/static/art/${key}.svg" alt="" loading="lazy"></div>`
    : html`<div class="thumb" style="background:linear-gradient(135deg,${GRADS[p.category_slug] || '#222,#111'})">
        ${extra}<span aria-hidden="true">${p.category_icon}</span></div>`;
};
const stars = r => '★'.repeat(Math.round(r)) + '☆'.repeat(5 - Math.round(r));
const plural = n => (n % 10 === 1 && n % 100 !== 11) ? 'отзыв' : ([2, 3, 4].includes(n % 10) && ![12, 13, 14].includes(n % 100)) ? 'отзыва' : 'отзывов';
const ratingLine = p => p.rating != null
  ? html`<div class="rate"><span class="stars">${stars(p.rating)}</span> <b>${p.rating}</b> <span class="muted">(${p.reviews_count})</span></div>` : '';
const theme = () => document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
const statusTag = s => html`<span class="tag ${STATUS[s][1]}">${STATUS[s][0]}</span>`;
const stockTag = p => p.stock === 0 ? html`<span class="tag bad">Нет в наличии</span>`
  : p.stock <= 5 ? html`<span class="tag warn">Осталось ${p.stock} шт.</span>` : html`<span class="tag ok">В наличии</span>`;

/* ---------- сеть ---------- */
async function api(path, { method = 'GET', body } = {}) {
  const res = await fetch('/api' + path, {
    method, credentials: 'same-origin',
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* пустой ответ */ }
  if (!res.ok) {
    const err = new Error((data && data.error) || 'Не удалось выполнить запрос');
    err.status = res.status; err.code = data && data.code;
    throw err;
  }
  return data;
}

async function uploadPhoto(id, file) {   // отправка файла (multipart), поэтому не через api()
  const fd = new FormData(); fd.append('image', file);
  const res = await fetch(`/api/admin/products/${id}/image`, { method: 'POST', credentials: 'same-origin', body: fd });
  const data = await res.json().catch(() => null);
  if (!res.ok) { const e = new Error((data && data.error) || 'Не удалось загрузить фото'); e.status = res.status; throw e; }
  return data;
}

function toast(msg, kind = 'ok') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind; el.textContent = msg;
  document.getElementById('toasts').appendChild(el);
  setTimeout(() => el.remove(), 3800);
}
function fail(err) {
  if (err.status === 401) { go('/login?next=' + encodeURIComponent(location.hash.slice(1) || '/')); toast('Войдите в аккаунт, чтобы продолжить', 'err'); return; }
  toast(err.message, 'err');
}
const go = path => { location.hash = '#' + path; };
// переход, который гарантированно перерисует страницу ровно один раз
const navigate = path => (location.hash === '#' + path || (path === '/' && !location.hash)) ? route() : go(path);

/* ---------- меню и сессия ---------- */
function renderMenu() {
  const u = state.user;
  $menu.innerHTML = fmt(html`
    <a href="#/">Каталог</a>
    <a href="#/builder">🛠️ Сборка ПК</a>
    <a href="#/compare" title="Сравнение товаров">⚖️${state.compare.length > 0 && html`<span class="badge">${state.compare.length}</span>`}</a>
    ${u && html`<a href="#/favorites" title="Избранное">❤️${state.favs.size > 0 && html`<span class="badge">${state.favs.size}</span>`}</a>`}
    <a href="#/cart" title="Корзина">🛒${state.cart.count > 0 && html`<span class="badge">${state.cart.count}</span>`}</a>
    ${u && html`<a href="#/notifications" title="Уведомления">🔔${state.notif.unread > 0 && html`<span class="badge alert">${state.notif.unread}</span>`}</a>`}
    ${u && html`<a href="#/orders">Заказы</a>`}
    ${u && html`<a href="#/profile" title="Профиль, ранг и колесо удачи">${state.profile ? state.profile.rank.icon : '👤'} ${u.name.split(' ')[0]}</a>`}
    ${u && u.role === 'admin' && html`<a href="#/admin">⚙️ Админ</a>`}
    ${u ? html`<button class="link" data-action="logout" title="${u.email}">Выйти</button>`
        : html`<a href="#/login">Войти</a>`}
    <button class="link" data-action="theme" title="Светлая / тёмная тема" aria-label="Сменить тему">${theme() === 'light' ? '🌙' : '☀️'}</button>`);
}

/* ---------- панель сравнения (внизу экрана) ---------- */
function renderCmpBar() {
  const bar = document.getElementById('cmp-bar'), n = state.compare.length;
  bar.hidden = n === 0;
  bar.innerHTML = fmt(html`<span>⚖️ К сравнению: <b>${n}</b> из ${CMP_MAX}</span>
    <a class="btn small" href="#/compare">Сравнить${n < 2 ? ' (нужно минимум 2)' : ''}</a>
    <button class="btn ghost small" data-action="cmpClear">Очистить</button>`);
}

/* ---------- уведомления: колокольчик обновляется сам раз в 15 секунд ---------- */
async function pollNotifications(quiet) {
  if (!state.user) return;
  try {
    const n = await api('/notifications');
    if (!quiet && n.unread > state.notif.unread && n.items[0]) toast('🔔 ' + n.items[0].text);
    state.notif = n; renderMenu();
  } catch { /* нет сети или сессия закончилась — пропускаем */ }
}
setInterval(() => { if (state.user && document.visibilityState === 'visible') pollNotifications(false); }, 15000);
async function refreshSession() {
  state.user = (await api('/me')).user;
  if (state.user) {
    [state.cart, state.profile, state.favs] = await Promise.all(
      [api('/cart'), api('/profile'), api('/favorites').then(r => new Set(r.ids))]);
  } else {
    state.cart = { items: [], total: 0, count: 0 }; state.profile = null; state.favs = new Set(); state.notif = { unread: 0, items: [] };
  }
  renderMenu(); renderCmpBar();
  await pollNotifications(true);
}

/* ---------- маршрутизация ---------- */
function parseHash() {
  const [path, qs] = (location.hash.replace(/^#/, '') || '/').split('?');
  return { parts: path.split('/').filter(Boolean), params: new URLSearchParams(qs || '') };
}
async function route() {
  const { parts, params } = parseHash();
  const [a, b] = parts;
  try {
    if (!a) await viewCatalog(params);
    else if (a === 'product') await viewProduct(Number(b));
    else if (a === 'cart') await viewCart();
    else if (a === 'checkout') await viewCheckout();
    else if (a === 'favorites') await viewFavorites();
    else if (a === 'builder') await viewBuilder(params);
    else if (a === 'profile') await viewProfile();
    else if (a === 'compare') await viewCompare(params);
    else if (a === 'notifications') await viewNotifications();
    else if (['about', 'delivery', 'contacts'].includes(a)) viewInfo(a);
    else if (a === 'orders') await viewOrders(params);
    else if (a === 'login') viewAuth(params);
    else if (a === 'admin') await viewAdmin(b || 'stats', params);
    else render(html`<div class="empty"><div class="big">🕹️</div><h2>Страница не найдена</h2><a class="btn" href="#/">В каталог</a></div>`);
  } catch (err) {
    if (err.status === 401) return fail(err);
    render(html`<div class="empty"><div class="big">⚠️</div><h2>Что-то пошло не так</h2><p>${err.message}</p><a class="btn" href="#/">В каталог</a></div>`);
  }
  window.scrollTo(0, 0);
}

/* ---------- каталог ---------- */
const catalogHref = (params, over) => {
  const p = new URLSearchParams(params);
  Object.entries(over).forEach(([k, v]) => (v === '' || v == null) ? p.delete(k) : p.set(k, v));
  const s = p.toString();
  return '#/' + (s ? '?' + s : '');
};

const CATALOG_API_MAP = { cat: 'category', q: 'q', sort: 'sort', min: 'min_price', max: 'max_price', stock: 'in_stock', tag: 'tag' };
const catalogQuery = params => {
  const q = new URLSearchParams();
  for (const [k, apiKey] of Object.entries(CATALOG_API_MAP)) if (params.get(k)) q.set(apiKey, params.get(k));
  return q;
};
const catalogSectionTpl = (products, params) => {
  const activeTag = state.tags.find(t => t.slug === params.get('tag'));
  const cat = state.categories.find(c => c.slug === params.get('cat'));
  const sort = params.get('sort') || '';
  return html`
    <div class="tagbar"><a class="chip filter ${!activeTag && 'active'}" href="${catalogHref(params, { tag: '' })}">Все</a>
      ${state.tags.map(t => html`<a class="chip filter chip-${t.slug} ${activeTag && activeTag.slug === t.slug && 'active'}"
        href="${catalogHref(params, { tag: t.slug })}">${t.icon} ${t.name} <span class="cnt">${t.count}</span></a>`)}</div>
    <div class="toolbar">
      <div><h1 style="margin:0">${cat ? cat.name : activeTag ? `${activeTag.icon} ${activeTag.name}` : params.get('q') ? 'Результаты поиска' : 'Все товары'}</h1>
        <span class="muted">Найдено: ${products.length}${params.get('q') ? ` по запросу «${params.get('q')}»` : ''}</span></div>
      <select data-change="sort" aria-label="Сортировка">
        ${[['', 'Сначала по порядку'], ['price_asc', 'Сначала дешёвые'], ['price_desc', 'Сначала дорогие'], ['name', 'По названию'], ['new', 'Новинки'], ['rating', 'Лучшие по рейтингу']]
          .map(([v, t]) => html`<option value="${v}" ${v === sort && 'selected'}>${t}</option>`)}
      </select>
    </div>
    ${products.length ? html`<div class="grid">${products.map(productCard)}</div>`
      : html`<div class="empty panel"><div class="big">🔎</div><h2>Ничего не найдено</h2><p>Измените фильтры или поисковый запрос.</p></div>`}`;
};

let filterTimer = null;
let catalogSeq = 0;

function filterParamsFromForm(f) {
  const p = new URLSearchParams(parseHash().params);
  const min = f.min.value.replace(/\D/g, ''), max = f.max.value.replace(/\D/g, '');
  const stock = f.stock.checked ? '1' : '';
  for (const [k, v] of [['min', min], ['max', max], ['stock', stock]]) v ? p.set(k, v) : p.delete(k);
  return { p, min, max };
}

function syncSidebarLinks(params, hasPrice) {
  const reset = document.querySelector('[data-action="resetPrice"]');
  if (reset) reset.hidden = !hasPrice;
  document.querySelectorAll('.cats a[data-cat]').forEach(a => {
    a.setAttribute('href', catalogHref(params, { cat: a.dataset.cat }));
  });
}

async function applyCatalogFilters(f) {
  clearTimeout(filterTimer);
  const { p, min, max } = filterParamsFromForm(f);
  history.replaceState(null, '', catalogHref(p, {}));
  syncSidebarLinks(p, Boolean(min || max));
  const seq = ++catalogSeq;
  const products = await api('/products?' + catalogQuery(p));
  if (seq !== catalogSeq) return;
  const section = document.getElementById('catalog-section');
  if (section) section.innerHTML = fmt(catalogSectionTpl(products, p));
}

async function viewCatalog(params) {
  const q = catalogQuery(params);
  const home = !params.toString();
  const [products, cats, tags, hits, allForBounds] = await Promise.all([
    api('/products?' + q), api('/categories'), api('/tags'),
    home ? api('/products?tag=hit&in_stock=1&sort=price_desc') : [],
    (!home && !state.priceBounds) ? api('/products') : null,
  ]);
  state.categories = cats;
  state.tags = tags;
  const boundSource = home ? products : allForBounds;
  if (boundSource && boundSource.length) {
    const prices = boundSource.map(p => p.price);
    state.priceBounds = { min: Math.min(...prices), max: Math.max(...prices) };
  }
  const bounds = state.priceBounds;
  const cat = cats.find(c => c.slug === params.get('cat'));
  const hasPrice = Boolean(params.get('min') || params.get('max'));
  render(html`
    ${home && html`<section class="hero"><div class="hero-box"><h1>Играй на максимум 🎮</h1>
      <p class="muted">Видеокарты, процессоры, консоли, мониторы и периферия. Доставка по Казахстану.</p>
      <div class="chips" style="margin-top:14px">${tags.map(t => html`<a class="chip filter chip-${t.slug}" href="#/?tag=${t.slug}">${t.icon} ${t.name}</a>`)}
        <a class="chip filter" href="#/builder">🛠️ Собрать свой ПК</a></div></div></section>
    <section style="margin-bottom:26px"><h2>🔥 Хиты продаж</h2>
      <div class="strip">${hits.slice(0, 8).map(productCard)}</div></section>`}
    <div class="layout">
      <aside class="sidebar panel">
        <h2>Категории</h2>
        <div class="cats">
          <a href="${catalogHref(params, { cat: '' })}" data-cat="" class="${!cat && 'active'}"><span>Все товары</span></a>
          ${cats.map(c => html`<a href="${catalogHref(params, { cat: c.slug })}" data-cat="${c.slug}" class="${cat && cat.slug === c.slug && 'active'}">
            <span>${c.name}</span><span class="muted">${c.count}</span></a>`)}
        </div>
        <form data-form="filters" class="price-box">
          <div class="price-head">
            <h2>Цена, ₸</h2>
            <button type="button" class="link-btn price-reset" data-action="resetPrice" ${!hasPrice && 'hidden'}>Сбросить</button>
          </div>
          <div class="price-inputs">
            <input name="min" type="number" min="0" inputmode="numeric" placeholder="${bounds ? 'от ' + bounds.min.toLocaleString('ru-RU') : 'от'}" value="${params.get('min') || ''}" aria-label="Цена от">
            <span class="price-sep">—</span>
            <input name="max" type="number" min="0" inputmode="numeric" placeholder="${bounds ? 'до ' + bounds.max.toLocaleString('ru-RU') : 'до'}" value="${params.get('max') || ''}" aria-label="Цена до">
          </div>
          <label class="stock-check">
            <input type="checkbox" name="stock" ${params.get('stock') ? 'checked' : ''}> Только в наличии</label>
          <a class="btn ghost wide" style="margin-top:12px" href="#/">Сбросить всё</a>
        </form>
      </aside>
      <section id="catalog-section">${catalogSectionTpl(products, params)}</section>
    </div>`);
  const search = document.querySelector('.search input');
  search.value = params.get('q') || '';
}

const chip = t => html`<span class="chip chip-${t.slug}" title="${t.name}">${t.icon} ${t.name}</span>`;

const heart = id => html`<button class="heart ${state.favs.has(id) && 'on'}" data-action="fav" data-id="${id}"
  aria-label="Избранное" title="В избранное">${state.favs.has(id) ? '❤️' : '🤍'}</button>`;

const cmpBtn = id => html`<button class="cmp-btn ${state.compare.includes(id) && 'on'}" data-action="cmp" data-id="${id}"
  aria-label="Сравнить" title="Добавить к сравнению">⚖️</button>`;

const hasDiscount = p => p.old_price != null && p.old_price > p.price;
const thumbBadges = (p, includeStock = true) => (p.discount_percent > 0 || (includeStock && p.stock === 0))
  ? html`<div class="thumb-badges">${p.discount_percent > 0 && html`<span class="discount-badge">-${p.discount_percent}%</span>`}${includeStock && p.stock === 0 && html`<span class="tag bad">Нет в наличии</span>`}</div>`
  : '';
const priceBlock = p => html`<div class="price-wrap">${hasDiscount(p) && html`<span class="old-price">${money(p.old_price)}</span>`}<span class="price">${money(p.price)}</span></div>`;

const productCard = (p, directNav = false) => {
  const linkAttrs = directNav ? '' : html` data-action="quickView" data-id="${p.id}"`;
  return html`
    <article class="card">
      ${heart(p.id)}${cmpBtn(p.id)}
      <a href="#/product/${p.id}"${linkAttrs}>${thumb(p, thumbBadges(p))}</a>
      <div class="info">
        <span class="brand">${p.brand}</span>
        <a class="name" href="#/product/${p.id}"${linkAttrs}>${p.name}</a>
        ${ratingLine(p)}
        <div class="chips">${p.tags.slice(0, 3).map(chip)}</div>
        <div class="foot">
          ${priceBlock(p)}
          <button class="btn small" data-action="add" data-id="${p.id}" ${p.stock === 0 && 'disabled'}>В корзину</button>
        </div>
      </div>
    </article>`;
};

/* ---------- быстрый просмотр товара (модальное окно) ---------- */
const $modal = document.getElementById('modal-root');

function qvCartTpl(p) {
  const inCart = state.cart.items.find(i => i.product_id === p.id);
  if (inCart) {
    return html`<div class="qv-qty">
      <button type="button" data-action="qvQty" data-id="${p.id}" data-qty="${inCart.qty - 1}" aria-label="Уменьшить количество">−</button>
      <span>В корзине: <b>${inCart.qty}</b></span>
      <button type="button" data-action="qvQty" data-id="${p.id}" data-qty="${inCart.qty + 1}" ${inCart.qty >= p.stock && 'disabled'} aria-label="Увеличить количество">+</button>
    </div>`;
  }
  return html`<button type="button" class="btn qv-add" data-action="qvAdd" data-id="${p.id}" ${p.stock === 0 && 'disabled'}>
    ${p.stock === 0 ? 'Нет в наличии' : '🛒 В корзину'}
  </button>`;
}

function closeQuickView() {
  if (!$modal || $modal.hidden) return;
  $modal.hidden = true;
  $modal.innerHTML = '';
  state.qvProduct = null;
  document.body.classList.remove('modal-open');
}

function renderQuickView(p) {
  state.qvProduct = p;
  const specEntries = Object.entries(p.specs || {});
  const rows = specEntries.length ? specEntries : [
    ['Категория', p.category_name || '—'],
    ['Бренд', p.brand || '—'],
    ['Артикул / ID', '#' + p.id],
    ['Наличие', p.stock > 0 ? `${p.stock} шт.` : 'Нет в наличии'],
  ];
  const desc = p.description || `${p.category_name || 'Товар'}${p.brand ? ' · ' + p.brand : ''}, артикул #${p.id}.`;
  $modal.innerHTML = fmt(html`<div class="modal">
    <button type="button" class="modal-close" data-action="closeQuickView" aria-label="Закрыть">✕</button>
    <div class="qv-grid">
      <div class="qv-media">${thumb(p, thumbBadges(p, false))}</div>
      <div class="qv-body">
        <div class="qv-meta">
          ${p.brand && html`<span class="brand muted">${p.brand}</span>`}
          ${stockTag(p)}
          ${ratingLine(p)}
        </div>
        <h2 class="qv-title" id="qv-title">${p.name}</h2>
        ${p.tags && p.tags.length > 0 && html`<div class="chips">${p.tags.map(chip)}</div>`}
        <div class="qv-price-row">
          ${priceBlock(p)}
          ${p.discount_percent > 0 && html`<span class="discount-badge">-${p.discount_percent}%</span>`}
        </div>
        <p class="qv-desc">${desc}</p>
        <div class="qv-specs-wrap">
          <table class="specs qv-specs">${rows.map(([k, v]) => html`<tr><td>${k}</td><td>${v}</td></tr>`)}</table>
        </div>
        <div class="qv-actions">
          <div id="qv-cart-slot" class="qv-cart-slot">${qvCartTpl(p)}</div>
          <button type="button" class="btn ghost qv-fav ${state.favs.has(p.id) && 'on'}" data-action="fav" data-id="${p.id}">
            ${state.favs.has(p.id) ? '❤️ В избранном' : '🤍 В избранное'}
          </button>
        </div>
        <div class="qv-foot"><a class="link-btn qv-full" href="#/product/${p.id}" data-action="closeQuickView">Открыть полную страницу →</a></div>
      </div>
    </div>
  </div>`);
  $modal.hidden = false;
  document.body.classList.add('modal-open');
}

/* ---------- страница товара ---------- */
function pickSimilar(p, items, limit = 5) {
  const myTags = new Set((p.tags || []).map(t => t.slug));
  const sharedCount = x => (x.tags || []).filter(t => myTags.has(t.slug)).length;
  const priceGap = x => Math.abs(x.price - p.price) / Math.max(1, p.price);
  return items
    .filter(x => x.id !== p.id)
    .sort((a, b) => priceGap(a) - priceGap(b)
      || sharedCount(b) - sharedCount(a)
      || (b.stock > 0) - (a.stock > 0))
    .slice(0, limit);
}

const similarBlock = items => items.length > 0 && html`
  <section class="similar">
    <h2>Похожие товары</h2>
    <div class="grid similar-grid">${items.map(x => productCard(x, true))}</div>
  </section>`;

const reviewsBlock = (p, rv) => {
  const mine = rv.items.find(i => i.mine);
  const toggleBtn = state.user
    ? html`<button type="button" class="btn ghost small" data-action="toggleReview" aria-expanded="false">${mine ? '✏️ Изменить отзыв' : '+ Написать отзыв'}</button>`
    : html`<a class="btn ghost small" href="#/login?next=${encodeURIComponent('/product/' + p.id)}">+ Написать отзыв</a>`;
  const formBlock = state.user && html`<form class="panel rv-form" id="review-form" data-form="review" data-id="${p.id}" hidden>
    <h3 style="margin-top:0">${mine ? 'Ваш отзыв' : 'Оставить отзыв'}</h3>
    <div class="star-input" role="radiogroup" aria-label="Оценка">${[5, 4, 3, 2, 1].map(n =>
      html`<input type="radio" id="st${n}" name="rating" value="${n}" ${mine && mine.rating === n && 'checked'}><label for="st${n}" title="${n} из 5">★</label>`)}</div>
    <textarea name="text" rows="3" maxlength="1000" placeholder="Что понравилось, а что нет? (необязательно)">${mine ? mine.text : ''}</textarea>
    <div class="rv-form-actions">
      <button class="btn" type="submit">${mine ? 'Обновить отзыв' : 'Отправить отзыв'}</button>
      <button type="button" class="btn ghost small" data-action="toggleReview">Отмена</button>
    </div>
  </form>`;

  return html`<section class="reviews" id="reviews">
    <div class="rv-topbar">
      <h2>Отзывы${rv.count > 0 && html` <span class="muted">· ${rv.count}</span>`}</h2>
      ${toggleBtn}
    </div>
    ${rv.count === 0 ? html`
      <div class="panel rv-empty">
        <p class="muted" style="margin:0">Отзывов пока нет. Станьте первым!</p>
      </div>
      ${formBlock}`
    : html`
      ${formBlock}
      <div class="rv-grid">
        <div class="panel rv-sum">
          <div class="big-rate"><b>${rv.average}</b><span class="stars">${stars(rv.average)}</span>
            <span class="muted">${rv.count} ${plural(rv.count)}</span></div>
          ${[5, 4, 3, 2, 1].map(n => html`<div class="dist"><span>${n}★</span>
            <div class="bar"><div style="width:${rv.distribution[n] * 100 / rv.count}%"></div></div><span class="muted">${rv.distribution[n]}</span></div>`)}
        </div>
        <div>
          ${rv.items.map(i => html`<div class="panel review">
            <div class="rv-head"><b>${i.user_name}</b>${i.verified && html`<span class="tag ok">✅ Покупатель</span>`}
              <span class="stars">${stars(i.rating)}</span><span class="muted">${i.created_at.slice(0, 10)}</span>
              ${(i.mine || (state.user && state.user.role === 'admin')) && html`<button class="btn danger small" style="margin-left:auto" data-action="delReview" data-id="${i.id}">Удалить</button>`}</div>
            ${i.text && html`<p style="margin:8px 0 0">${i.text}</p>`}</div>`)}
        </div>
      </div>`}
  </section>`;
};

async function viewProduct(id) {
  const [p, rv] = await Promise.all([api('/products/' + id), api(`/products/${id}/reviews`)]);
  const sameCat = await api('/products?category=' + encodeURIComponent(p.category_slug));
  const similar = pickSimilar(p, sameCat, 5);
  render(html`
    <div class="crumbs"><a href="#/">Каталог</a> / <a href="#/?cat=${p.category_slug}">${p.category_name}</a> / ${p.name}</div>
    <div class="product">
      ${thumb(p, thumbBadges(p, false))}
      <div>
        <span class="brand muted">${p.brand}</span>
        <h1>${p.name}</h1>
        ${p.rating != null && html`<a href="#/product/${p.id}" data-action="toReviews" class="rate" style="display:inline-block;margin-right:8px">
          <span class="stars">${stars(p.rating)}</span> <b>${p.rating}</b> <span class="muted">· ${p.reviews_count} ${plural(p.reviews_count)}</span></a>`}
        ${stockTag(p)}
        <span class="chips" style="display:inline-flex;margin-left:8px">${p.tags.map(chip)}</span>
        <div class="buy">
          ${priceBlock(p)}
          <button class="btn" data-action="add" data-id="${p.id}" ${p.stock === 0 && 'disabled'}>🛒 Добавить в корзину</button>
          <button class="btn ghost" data-action="fav" data-id="${p.id}">${state.favs.has(p.id) ? '❤️ В избранном' : '🤍 В избранное'}</button>
          <button class="btn ghost cmp-wide ${state.compare.includes(p.id) && 'on'}" data-action="cmp" data-id="${p.id}">${state.compare.includes(p.id) ? '⚖️ В сравнении' : '⚖️ Сравнить'}</button>
        </div>
        ${p.is_digital && html`<p class="tag info" style="white-space:normal">🔑 Цифровой товар: ключ появится в разделе «Мои заказы» сразу после оплаты.</p>`}
        <p>${p.description}</p>
        <h2>Характеристики</h2>
        <table class="specs">${Object.entries(p.specs).map(([k, v]) => html`<tr><td>${k}</td><td>${v}</td></tr>`)}</table>
      </div>
    </div>
    ${similarBlock(similar)}
    ${reviewsBlock(p, rv)}`);
}

/* ---------- корзина ---------- */
async function viewCart() {
  if (!state.user) return go('/login?next=%2Fcart');
  state.cart = await api('/cart'); renderMenu();
  const c = state.cart;
  if (!c.items.length) {
    return render(html`<div class="empty panel"><div class="big">🛒</div><h2>Корзина пуста</h2>
      <p>Добавьте что-нибудь из каталога.</p><a class="btn" href="#/">Перейти в каталог</a></div>`);
  }
  render(html`<h1>Корзина</h1>
    <div class="two">
      <div class="panel">
        ${c.items.map(i => html`<div class="line">
          <div class="mini">${i.category_icon}</div>
          <div><a href="#/product/${i.product_id}"><b>${i.name}</b></a><div class="muted">${i.brand} · ${money(i.price)}</div></div>
          <div class="qty">
            <button data-action="qty" data-id="${i.product_id}" data-qty="${i.qty - 1}" ${i.qty <= 1 && 'disabled'} aria-label="Меньше">−</button>
            <span>${i.qty}</span>
            <button data-action="qty" data-id="${i.product_id}" data-qty="${i.qty + 1}" ${i.qty >= i.stock && 'disabled'} aria-label="Больше">+</button>
          </div>
          <div class="price sub">${money(i.subtotal)}</div>
          <button class="btn danger small rm" data-action="remove" data-id="${i.product_id}">Убрать</button>
        </div>`)}
      </div>
      <aside class="panel">
        <h2>Ваш заказ</h2>
        <div class="sum-row"><span>Товаров</span><span>${c.count} шт.</span></div>
        <div class="sum-row"><span>Доставка</span><span class="tag ok">Бесплатно</span></div>
        <div class="sum-row total"><span>Итого</span><span>${money(c.total)}</span></div>
        <a class="btn wide" style="margin-top:14px" href="#/checkout">Оформить заказ</a>
      </aside>
    </div>`);
}

/* ---------- оформление заказа и «оплата» ---------- */
async function viewCheckout() {
  if (!state.user) return go('/login?next=%2Fcheckout');
  state.cart = await api('/cart'); renderMenu();
  const c = state.cart;
  if (!c.items.length) return go('/cart');
  render(html`<h1>Оформление заказа</h1>
    <form class="two" data-form="checkout" novalidate>
      <div class="panel">
        <h2>Доставка</h2>
        <label>ФИО</label><input name="full_name" value="${state.user.name}" required>
        <div class="row"><div><label>Телефон</label><input name="phone" placeholder="+7 701 123 45 67" required></div></div>
        <label>Адрес доставки</label><input name="address" placeholder="Город, улица, дом, квартира" required>
        <h2 style="margin-top:22px">Оплата картой (имитация)</h2>
        <label>Номер карты</label><input name="card_number" inputmode="numeric" placeholder="0000 0000 0000 0000" maxlength="19" autocomplete="off" required>
        <div class="row">
          <div><label>Срок действия</label><input name="card_exp" placeholder="ММ/ГГ" maxlength="5" autocomplete="off" required></div>
          <div><label>CVV</label><input name="card_cvv" type="text" inputmode="numeric" placeholder="•••" maxlength="3" autocomplete="off" required></div>
        </div>
        <p class="hint">Реальные платежи не проводятся. Успешная оплата: <code>4242 4242 4242 4242</code> ·
          отказ банка: <code>4000 0000 0000 0002</code>. Любой срок и CVV.</p>
        <div id="form-error" class="tag bad" style="display:none;margin-top:10px"></div>
      </div>
      <aside class="panel">
        <h2>Ваш заказ</h2>
        ${c.items.map(i => html`<div class="sum-row"><span>${i.name} × ${i.qty}</span><span>${money(i.subtotal)}</span></div>`)}
        <label>Промокод</label>
        <div class="row" style="gap:8px">
          <input name="promo_code" id="promo" placeholder="например, WELCOME10" autocomplete="off">
          <button type="button" class="btn ghost small" style="flex:0 0 auto" data-action="applyPromo">Применить</button>
        </div>
        <div id="promo-msg" class="hint"></div>
        <div class="sum-row" id="discount-row" style="display:none"><span>Скидка</span><b id="discount-val" style="color:var(--ok)"></b></div>
        <div class="sum-row total"><span>К оплате</span><span id="pay-total">${money(c.total)}</span></div>
        <button class="btn wide" style="margin-top:14px" type="submit" id="pay-btn">Оплатить ${money(c.total)}</button>
      </aside>
    </form>`);
}

/* ---------- мои заказы ---------- */
async function viewOrders(params) {
  if (!state.user) return go('/login?next=%2Forders');
  const orders = await api('/orders');
  const fresh = Number(params.get('new'));
  render(html`<h1>Мои заказы</h1>
    ${!orders.length ? html`<div class="empty panel"><div class="big">📦</div><h2>Заказов пока нет</h2><a class="btn" href="#/">Перейти в каталог</a></div>`
      : orders.map(o => html`<div class="panel order" ${o.id === fresh && 'style="border-color:var(--ok)"'}>
        <div class="head">
          <div><b>Заказ №${o.id}</b> <span class="muted">· ${o.created_at} (UTC)</span></div>
          <div>${statusTag(o.status)} <b style="margin-left:10px">${money(o.total)}</b></div>
        </div>
        <div class="muted" style="margin-top:6px">Доставка: ${o.address} · карта •••• ${o.payment_last4}
          ${o.discount > 0 && html`<br>🎟️ Промокод ${o.promo_code}: скидка ${money(o.discount)}`}</div>
        <ul>${o.items.map(i => html`<li><div class="oi-row"><span>${i.is_digital && '🔑 '}${i.name} × ${i.qty}</span><span>${money(i.price * i.qty)}</span></div>
          ${i.keys.length > 0 && html`<div class="keys">${i.keys.map(k => html`<div class="key"><code>${k}</code>
            <button class="btn ghost small" data-action="copy" data-code="${k}">Копировать</button></div>`)}</div>`}
          ${i.is_digital && o.status === 'cancelled' && html`<div class="hint">Заказ отменён — ключи аннулированы.</div>`}</li>`)}</ul>
        ${o.status === 'paid' && html`<button class="btn danger small" style="margin-top:12px" data-action="cancel" data-id="${o.id}">Отменить заказ</button>`}
      </div>`)}`);
}

/* ---------- вход / регистрация ---------- */
function viewAuth(params) {
  const reg = params.get('mode') === 'register';
  render(html`<div class="auth panel">
    <h1>${reg ? 'Регистрация' : 'Вход'}</h1>
    <form data-form="${reg ? 'register' : 'login'}" data-next="${params.get('next') || '/'}">
      ${reg && html`<label>Имя</label><input name="name" required>`}
      <label>Email</label><input name="email" type="email" required>
      <label>Пароль</label><input name="password" type="password" minlength="6" required>
      <button class="btn wide" style="margin-top:18px" type="submit">${reg ? 'Создать аккаунт' : 'Войти'}</button>
    </form>
    <p class="muted" style="text-align:center">${reg ? html`Уже есть аккаунт? <a href="#/login?next=${params.get('next') || '/'}"><u>Войти</u></a>`
      : html`Нет аккаунта? <a href="#/login?mode=register&next=${params.get('next') || '/'}"><u>Зарегистрироваться</u></a>`}</p>
    ${!reg && html`<p class="hint">Демо-доступ: покупатель <code>user@gamestore.kz</code> / <code>user123</code>,
      администратор <code>admin@gamestore.kz</code> / <code>admin123</code></p>`}
  </div>`);
}

/* ---------- админ-панель ---------- */
async function viewAdmin(tab, params) {
  if (!state.user) return go('/login?next=%2Fadmin');
  if (state.user.role !== 'admin') {
    return render(html`<div class="empty panel"><div class="big">⛔</div><h2>Доступ запрещён</h2><p>Раздел только для администраторов.</p></div>`);
  }
  const tabs = [['stats', 'Статистика'], ['orders', 'Заказы'], ['products', 'Товары']];
  const head = html`<h1>Админ-панель</h1><div class="tabs">${tabs.map(([k, t]) =>
    html`<a href="#/admin/${k}" class="${k === tab && 'active'}">${t}</a>`)}</div>`;

  if (tab === 'orders') {
    const orders = await api('/admin/orders');
    return render(html`${head}
      <div style="margin-bottom:12px"><a class="btn ghost" href="/api/admin/orders/export.xlsx" download>📥 Скачать заказы в Excel</a></div>
      <div class="panel table-scroll"><table class="tbl">
      <tr><th>№</th><th>Клиент</th><th>Состав</th><th>Сумма</th><th>Статус</th><th>Действия</th></tr>
      ${orders.map(o => html`<tr>
        <td>${o.id}</td>
        <td>${o.full_name}<div class="muted">${o.user_email}<br>${o.phone}</div></td>
        <td>${o.items.map(i => html`<div>${i.name} × ${i.qty}</div>`)}<div class="muted">${o.address}</div></td>
        <td class="price">${money(o.total)}</td>
        <td>${statusTag(o.status)}</td>
        <td>${NEXT[o.status].map(s => html`<button class="btn small ${s === 'cancelled' ? 'danger' : 'ghost'}" style="margin:2px"
            data-action="status" data-id="${o.id}" data-status="${s}">→ ${STATUS[s][0]}</button>`)}</td>
      </tr>`)}</table>${!orders.length && html`<p class="empty">Заказов пока нет</p>`}</div>`);
  }

  if (tab === 'products') {
    const [products, cats, tags] = await Promise.all([api('/admin/products'), api('/categories'), api('/tags')]);
    const edit = products.find(p => p.id === Number(params.get('edit')));
    const e = edit || { name: '', brand: '', price: '', old_price: '', stock: '', description: '', specs: {}, tags: [], category_id: cats[0].id };
    return render(html`${head}
      <form class="panel" data-form="product" data-id="${edit ? edit.id : ''}" style="margin-bottom:20px">
        <h2>${edit ? `Редактирование: ${edit.name}` : 'Новый товар'}</h2>
        <div class="row"><div><label>Название</label><input name="name" value="${e.name}" required></div>
          <div><label>Бренд</label><input name="brand" value="${e.brand}"></div>
          <div><label>Категория</label><select name="category_id">${cats.map(c =>
            html`<option value="${c.id}" ${c.id === e.category_id && 'selected'}>${c.name}</option>`)}</select></div></div>
        <div class="row"><div><label>Цена, ₸</label><input name="price" type="number" min="1" value="${e.price}" required></div>
          <div><label>Старая цена, ₸ (необязательно)</label><input name="old_price" type="number" min="1" value="${e.old_price ?? ''}" placeholder="Без скидки"></div>
          <div><label>Остаток, шт.</label><input name="stock" type="number" min="0" value="${e.stock}" required></div></div>
        <label>Описание</label><textarea name="description" rows="2">${e.description}</textarea>
        <label>Фото товара (PNG, JPG или WEBP, до 2 МБ). Без фото показывается картинка категории</label>
        <div class="photo-row">${edit && edit.image && html`<img class="photo-prev" src="${edit.image}" alt="">
          <button type="button" class="btn danger small" data-action="delPhoto" data-id="${edit.id}">Удалить фото</button>`}
          <input type="file" name="image" accept="image/png,image/jpeg,image/webp"></div>
        <label>Характеристики (по одной в строке: «Название: значение»)</label>
        <textarea name="specs" rows="3">${Object.entries(e.specs).map(([k, v]) => `${k}: ${v}`).join('\n')}</textarea>
        <label>Теги</label>
        <div class="chips-edit">${tags.map(t => html`<label class="chip-check"><input type="checkbox" name="tag" value="${t.slug}"
          ${e.tags.some(x => x.slug === t.slug) && 'checked'}> ${t.icon} ${t.name}</label>`)}</div>
        <div style="margin-top:14px;display:flex;gap:10px">
          <button class="btn" type="submit">${edit ? 'Сохранить' : 'Добавить товар'}</button>
          ${edit && html`<a class="btn ghost" href="#/admin/products">Отмена</a>`}
        </div>
      </form>
      <div class="panel table-scroll"><table class="tbl">
        <tr><th>ID</th><th>Товар</th><th>Категория</th><th>Цена</th><th>Остаток</th><th></th></tr>
        ${products.map(p => html`<tr style="${!p.is_active && 'opacity:.5'}">
          <td>${p.id}</td><td>${p.name}<div class="muted">${p.brand}</div><div class="chips">${p.tags.map(chip)}</div></td><td>${p.category_name}</td>
          <td>${money(p.price)}${hasDiscount(p) && html`<div class="old-price">${money(p.old_price)} (−${p.discount_percent}%)</div>`}</td>
          <td>${p.stock === 0 ? html`<span class="tag bad">0</span>` : p.stock <= 5 ? html`<span class="tag warn">${p.stock}</span>` : p.stock}</td>
          <td style="white-space:nowrap">${p.is_active
            ? html`<a class="btn small ghost" href="#/admin/products?edit=${p.id}">Изменить</a>
                   <button class="btn small danger" data-action="archive" data-id="${p.id}">В архив</button>`
            : html`<span class="tag">в архиве</span> <button class="btn small ghost" data-action="restore" data-id="${p.id}">Вернуть</button>`}</td>
        </tr>`)}</table></div>`);
  }

  const days = ['7', '30', '90'].includes(params.get('days')) ? params.get('days') : '30';
  const [s, sales] = await Promise.all([api('/admin/stats'), api('/admin/sales?days=' + days)]);
  render(html`${head}
    <div class="stats">
      <div class="panel stat"><div class="muted">Выручка</div><div class="v">${money(s.revenue)}</div></div>
      <div class="panel stat"><div class="muted">Заказов</div><div class="v">${s.orders_total}</div></div>
      <div class="panel stat"><div class="muted">Покупателей</div><div class="v">${s.users}</div></div>
      <div class="panel stat"><div class="muted">Товаров в каталоге</div><div class="v">${s.products}</div></div>
    </div>
    <div class="panel" style="margin-bottom:20px">
      <div class="chart-head"><h2 style="margin:0">📈 Выручка по дням</h2>
        <div class="tabs" style="margin:0">${['7', '30', '90'].map(d => html`<a href="#/admin/stats?days=${d}" class="${d === days && 'active'}">${d} дн.</a>`)}</div></div>
      <div class="muted" style="margin:6px 0 10px">За период: <b style="color:var(--text)">${money(sales.total_revenue)}</b> · заказов: <b style="color:var(--text)">${sales.total_orders}</b>
        (отменённые не считаются)</div>
      ${salesChart(sales)}
      ${sales.total_orders === 0 && html`<p class="hint">За выбранный период оплаченных заказов нет — график заполнится после первых покупок.</p>`}
      ${sales.by_category.length > 0 && html`<h3>Выручка по категориям</h3>
        ${sales.by_category.map(c => html`<div class="catbar"><span>${c.icon} ${c.name}</span>
          <div class="bar"><div style="width:${c.revenue * 100 / sales.by_category[0].revenue}%"></div></div><b>${money(c.revenue)}</b></div>`)}`}
    </div>
    <div class="row" style="align-items:flex-start;flex-wrap:wrap">
      <div class="panel"><h2>Заказы по статусам</h2>
        ${Object.keys(STATUS).map(k => html`<div class="sum-row"><span>${statusTag(k)}</span><b>${s.by_status[k] || 0}</b></div>`)}</div>
      <div class="panel"><h2>Топ продаж</h2>
        ${s.top_products.length ? s.top_products.map(t => html`<div class="sum-row"><span>${t.name}</span><b>${t.sold} шт.</b></div>`)
          : html`<p class="muted">Продаж пока нет</p>`}</div>
      <div class="panel"><h2>Заканчивается на складе</h2>
        ${s.low_stock.length ? s.low_stock.map(t => html`<div class="sum-row"><span>${t.name}</span>
          <span class="tag ${t.stock === 0 ? 'bad' : 'warn'}">${t.stock} шт.</span></div>`) : html`<p class="muted">Всё в наличии</p>`}</div>
    </div>`);
}

/* ---------- график выручки (чистый SVG, без библиотек) ---------- */
function salesChart(s) {
  const W = 760, H = 230, L = 58, R = 10, T = 14, B = 30, n = s.series.length;
  const max = Math.max(1, ...s.series.map(d => d.revenue));
  const mag = Math.pow(10, Math.floor(Math.log10(max))), top = [1, 2, 5, 10].map(k => k * mag).find(v => v >= max);   // «круглый» верх оси
  const short = v => v >= 1e6 ? (v / 1e6).toFixed(1).replace('.0', '') + ' млн' : v >= 1e3 ? Math.round(v / 1e3) + ' тыс' : String(v);
  const bw = (W - L - R) / n, ih = H - T - B;
  const grid = [0, 1, 2, 3, 4].map(i => { const y = T + ih - ih * i / 4;
    return `<line x1="${L}" x2="${W - R}" y1="${y}" y2="${y}" class="grid"/><text x="${L - 8}" y="${y + 4}" text-anchor="end" class="axis">${esc(short(top * i / 4))}</text>`; }).join('');
  const bars = s.series.map((d, i) => { const h = Math.max(d.revenue ? 2 : 0, ih * d.revenue / top);
    return `<rect x="${(L + i * bw + bw * .15).toFixed(1)}" y="${(T + ih - h).toFixed(1)}" width="${(bw * .7).toFixed(1)}" height="${h.toFixed(1)}" rx="2" class="bar-col">`
      + `<title>${esc(d.date)}: ${esc(money(d.revenue))}, заказов: ${d.orders}</title></rect>`; }).join('');
  const step = Math.ceil(n / 8);
  const labels = s.series.map((d, i) => (n - 1 - i) % step === 0
    ? `<text x="${(L + i * bw + bw / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle" class="axis">${esc(d.date.slice(8, 10) + '.' + d.date.slice(5, 7))}</text>` : '').join('');
  return new Raw(`<svg viewBox="0 0 ${W} ${H}" class="chart" role="img" aria-label="Выручка по дням">${grid}${bars}${labels}</svg>`);
}

/* ---------- сравнение товаров ---------- */
async function viewCompare(params) {
  const fromUrl = (params.get('ids') || '').split(',').map(Number).filter(n => Number.isInteger(n) && n > 0);
  const ids = (fromUrl.length ? fromUrl : state.compare).slice(0, CMP_MAX);
  const emptyView = html`<h1>Сравнение товаров ⚖️</h1><div class="empty panel"><div class="big">⚖️</div>
    <h2>Выберите минимум два товара</h2><p>Нажимайте ⚖️ на карточках товаров (до ${CMP_MAX} штук), затем возвращайтесь сюда.
    ${ids.length === 1 ? 'Сейчас выбран один товар.' : ''}</p><a class="btn" href="#/">В каталог</a></div>`;
  if (ids.length < 2) return render(emptyView);
  let r;
  try { r = await api('/compare?ids=' + ids.join(',')); }
  catch (e) {
    if (e.status !== 404) throw e;
    state.compare = []; saveCmp(); renderMenu(); renderCmpBar();     // один из товаров убран из каталога
    return render(emptyView);
  }
  const prices = r.products.map(p => p.price), cheapest = Math.min(...prices);
  render(html`<h1>Сравнение товаров ⚖️</h1>
    <div class="cmp-tools">
      <button class="btn ghost small" data-action="cmpDiff">Только различия</button>
      <button class="btn ghost small" data-action="cmpLink">🔗 Ссылка на сравнение</button>
      <button class="btn ghost small" data-action="cmpClear">Очистить</button>
      ${!r.same_category && html`<span class="tag warn">Товары из разных категорий — общих характеристик меньше</span>`}</div>
    <div class="panel table-scroll"><table class="cmp" id="cmp-table">
      <tr><th></th>${r.products.map(p => html`<th class="cmp-head">${thumb(p)}
        <a href="#/product/${p.id}"><b>${p.name}</b></a><div class="muted">${p.brand}</div>
        <button class="link-btn" data-action="cmp" data-id="${p.id}">✕ убрать</button></th>`)}</tr>
      <tr><td>Цена</td>${r.products.map(p => html`<td class="price ${prices.length > 1 && p.price === cheapest && new Set(prices).size > 1 && 'best'}">${money(p.price)}
        ${p.price === cheapest && new Set(prices).size > 1 && html`<div class="hint">дешевле всех</div>`}</td>`)}</tr>
      <tr><td>Рейтинг</td>${r.products.map(p => html`<td>${p.rating != null ? html`<span class="stars">${stars(p.rating)}</span> <b>${p.rating}</b> <span class="muted">(${p.reviews_count})</span>` : html`<span class="muted">нет отзывов</span>`}</td>`)}</tr>
      <tr><td>Наличие</td>${r.products.map(p => html`<td>${stockTag(p)}</td>`)}</tr>
      <tr><td></td>${r.products.map(p => html`<td><button class="btn small" data-action="add" data-id="${p.id}" ${p.stock === 0 && 'disabled'}>🛒 В корзину</button></td>`)}</tr>
      ${r.rows.map(x => html`<tr class="${x.same && 'same'}"><td>${x.key}</td>${x.values.map(v => html`<td>${v}</td>`)}</tr>`)}
    </table></div>`);
}

/* ---------- уведомления ---------- */
async function viewNotifications() {
  if (!state.user) return go('/login?next=%2Fnotifications');
  const n = await api('/notifications');
  render(html`<h1>Уведомления 🔔</h1>
    ${n.items.length ? html`<div class="panel">${n.items.map(i => html`<a class="notif ${!i.is_read && 'new'}" href="${i.link || '#/orders'}">
      <span>${!i.is_read && html`<span class="dot"></span>`}${i.text}</span><span class="muted">${i.created_at.slice(0, 16)} (UTC)</span></a>`)}</div>`
      : html`<div class="empty panel"><div class="big">🔕</div><h2>Пока тихо</h2><p>Здесь появятся сообщения о ваших заказах и выигранных скидках.</p></div>`}`);
  if (n.unread > 0) { await api('/notifications/read', { method: 'POST' }); state.notif = { ...n, unread: 0 }; renderMenu(); }
}

/* ---------- информационные страницы ---------- */
function viewInfo(kind) {
  const pages = {
    about: html`<h1>О магазине</h1>
      <div class="panel info-page">
        <p><b>GameStore</b> — учебный интернет-магазин игровых комплектующих, приставок и цифровых подписок. Проект создан группой студентов
          в рамках дисциплины «Методы и технологии разработки цифровых систем» (тема: цифровая платформа электронной коммерции).</p>
        <h2>Что умеет сайт</h2>
        <ul><li>каталог из 175 товаров в 10 категориях с поиском, фильтрами, тегами и сортировкой;</li>
          <li>корзина, оформление заказа и имитация онлайн-оплаты картой;</li>
          <li>конструктор ПК с проверкой совместимости и автоподбором под бюджет;</li>
          <li>отзывы и рейтинг, сравнение товаров, избранное и уведомления о заказах;</li>
          <li>цифровые товары: ключ выдаётся сразу после оплаты;</li>
          <li>промокоды, колесо удачи и ранги покупателя;</li>
          <li>админ-панель: заказы, товары, фото, график продаж и выгрузка в Excel.</li></ul>
        <h2>Как это устроено</h2>
        <p>Серверная часть — Python (Flask) и база данных SQLite, клиентская — чистый JavaScript без библиотек. Данные передаются в формате JSON
          через REST API, а правила (совместимость комплектующих, оплата, статусы заказов) проверяются на сервере и покрыты автотестами.</p>
        <p class="hint">Цены, характеристики и остатки на складе демонстрационные. Реальные платежи не проводятся.</p>
      </div>`,
    delivery: html`<h1>Доставка и оплата</h1>
      <div class="info-grid">
        <div class="panel info-page"><h2>🚚 Доставка</h2>
          <p>Доставка по Казахстану в рамках проекта <b>бесплатная</b>. Ориентировочные сроки (демонстрационные):</p>
          <table class="tbl"><tr><th>Куда</th><th>Срок</th></tr>
            <tr><td>Уральск</td><td>1–2 дня</td></tr><tr><td>Астана, Алматы, Шымкент</td><td>3–5 дней</td></tr>
            <tr><td>Остальные города и посёлки</td><td>5–10 дней</td></tr></table>
          <p class="hint">Цифровые товары (Windows, подписки, коды Steam) доставки не требуют — ключ виден в разделе «Мои заказы» сразу после оплаты.</p></div>
        <div class="panel info-page"><h2>💳 Оплата</h2>
          <p>Оплата банковской картой на сайте. Это <b>имитация</b>: деньги не списываются, номер карты целиком не сохраняется (только последние 4 цифры).</p>
          <ul><li>Успешная оплата: <code>4242 4242 4242 4242</code></li><li>Отказ банка: <code>4000 0000 0000 0002</code></li></ul>
          <p>Любой срок действия вида ММ/ГГ и любой CVV из 3 цифр. Скидку даёт промокод: общий <code>WELCOME10</code> или персональный из колеса удачи.</p></div>
        <div class="panel info-page"><h2>📦 Статусы заказа</h2>
          <ol><li><b>Оплачен</b> — заказ принят, его ещё можно отменить;</li><li><b>Собирается</b> — товар комплектуется на складе;</li>
            <li><b>Отправлен</b> — заказ передан в доставку;</li><li><b>Доставлен</b> — заказ получен.</li></ol>
          <p>О каждом изменении статуса приходит уведомление 🔔.</p></div>
        <div class="panel info-page"><h2>↩️ Отмена и возврат</h2>
          <p>Заказ можно отменить самостоятельно в разделе «Мои заказы», пока он не передан в сборку. Товары вернутся на склад, а ключи цифровых товаров аннулируются.
            После передачи в сборку обратитесь в поддержку.</p></div>
      </div>
      <h2 style="margin-top:22px">Частые вопросы</h2>
      <div class="panel faq">
        <details><summary>Можно ли вернуть товар после доставки?</summary><p>В учебном проекте возврат после получения не реализован — это описано как возможное развитие.</p></details>
        <details><summary>Как узнать, что комплектующие совместимы?</summary><p>Воспользуйтесь конструктором ПК: он сам проверяет сокет, тип памяти и мощность блока питания.</p></details>
        <details><summary>Почему не получается добавить товар в корзину?</summary><p>Войдите в аккаунт и проверьте остаток: нельзя взять больше, чем есть на складе.</p></details>
      </div>`,
    contacts: html`<h1>Контакты</h1>
      <div class="info-grid">
        <div class="panel info-page"><h2>📞 Связаться с нами</h2>
          <p class="hint" style="margin-top:0">Контактные данные демонстрационные — это учебный проект, реального магазина нет.</p>
          <table class="tbl"><tr><td class="muted">Телефон</td><td>+7 (000) 000-00-00</td></tr>
            <tr><td class="muted">Email</td><td>support@gamestore.example</td></tr>
            <tr><td class="muted">Адрес</td><td>г. Уральск, ул. Примерная, 1 (демо)</td></tr>
            <tr><td class="muted">Режим работы</td><td>ежедневно, 10:00–20:00</td></tr></table></div>
        <div class="panel info-page"><h2>🛠️ Поддержка</h2>
          <p>Вопросы по заказу, оплате и сборке ПК. Укажите номер заказа из раздела «Мои заказы» — так ответ придёт быстрее.</p>
          <p><a class="btn" href="mailto:support@gamestore.example">Написать на email</a></p></div>
      </div>`,
  };
  render(pages[kind]);
}

/* ---------- избранное ---------- */
async function viewFavorites() {
  if (!state.user) return go('/login?next=%2Ffavorites');
  const { products, ids } = await api('/favorites');
  state.favs = new Set(ids); renderMenu();
  render(html`<h1>Избранное ❤️</h1>
    ${products.length ? html`<div class="grid">${products.map(productCard)}</div>`
      : html`<div class="empty panel"><div class="big">💔</div><h2>Пока пусто</h2>
          <p>Нажмите на сердечко у понравившегося товара.</p><a class="btn" href="#/">В каталог</a></div>`}`);
}

/* ---------- конструктор сборки ПК (пошаговый мастер) ---------- */
const build = { cpu: '', motherboard: '', ram: '', gpu: '', storage: '', psu: '' };     // выбранные детали (id)
const builder = { slots: [], parts: {}, presets: [], tags: [], step: 0, tag: '', result: null, budget: 800000 };
const chosenIds = () => Object.fromEntries(Object.entries(build).filter(([, v]) => v));
const $b = id => document.getElementById(id);

async function viewBuilder(params) {
  const [data, presets, tags] = await Promise.all([api('/builder/parts'), api('/builder/presets'), api('/tags')]);
  Object.assign(builder, { slots: data.slots, parts: data.parts, presets, tags });
  if (builder.slots.some(s => params.get(s.slot))) builder.slots.forEach(s => { build[s.slot] = params.get(s.slot) || ''; });   // ссылка на сборку
  if (params.get('step')) builder.step = Math.max(0, Math.min(builder.slots.length - 1, Number(params.get('step')) || 0));
  render(html`<h1>Конструктор сборки ПК 🛠️</h1>
    <p class="muted" style="margin-top:-8px">Выбирайте детали по шагам: сайт сам затемняет несовместимые и считает мощность блока питания.</p>
    <div class="panel auto">
      <div><h2>🤖 Автоподбор под бюджет</h2>
        <p class="hint" style="margin-top:0">Укажите сумму — получите самую мощную совместимую сборку из того, что есть в наличии.</p></div>
      <div class="presets">${presets.map(pr => html`<button class="preset" data-action="preset" data-budget="${pr.budget}">
        <b>${pr.icon} ${pr.name}</b><span>${money(pr.budget)}</span><small>${pr.description}</small></button>`)}</div>
      <div class="budget-row"><input id="b-budget" inputmode="numeric" value="${builder.budget}" aria-label="Бюджет, ₸">
        <button class="btn" data-action="autoBuild">Подобрать</button>
        <button class="btn ghost" data-action="randomBuild">🎲 Случайная</button></div>
    </div>
    <div class="builder">
      <div><div class="stepper" id="b-stepper"></div><div class="panel" id="b-step"></div></div>
      <aside class="panel" id="b-summary"></aside>
    </div>`);
  await refreshBuild();
}

async function refreshBuild() {
  builder.result = await api('/builder/check', { method: 'POST', body: chosenIds() });
  drawBuilder(); syncBuildUrl();
}
function syncBuildUrl() {   // ссылка в адресной строке всегда описывает текущую сборку
  history.replaceState(null, '', '#/builder?' + new URLSearchParams({ ...chosenIds(), step: builder.step }));
}
function drawBuilder() { drawStepper(); drawStep(); drawSummary(); }

function drawStepper() {
  $b('b-stepper').innerHTML = fmt(builder.slots.map((sl, i) => html`<button class="step ${i === builder.step && 'active'} ${build[sl.slot] && 'done'}"
    data-action="stepTo" data-i="${i}"><span class="n">${build[sl.slot] ? '✓' : i + 1}</span><span>${sl.label}</span></button>`));
}

const specLine = p => Object.entries(p.specs).filter(([k]) => k !== 'TDP').slice(0, 3).map(([k, v]) => `${k}: ${v}`);
function partCard(slot, p, why) {
  const sel = String(build[slot]) === String(p.id), out = p.stock === 0, locked = !sel && (why || out);
  return html`<button type="button" class="part ${sel && 'selected'} ${locked && 'locked'}" data-action="pick" data-slot="${slot}" data-id="${p.id}"
      ${locked && 'disabled'}>
    <div class="part-top"><span class="brand">${p.brand}</span><span class="chips">${p.tags.slice(0, 2).map(chip)}</span></div>
    <div class="part-name">${p.name}</div>
    <ul class="part-specs">${specLine(p).map(t => html`<li>${t}</li>`)}</ul>
    <div class="part-foot"><b>${money(p.price)}</b>
      ${sel ? html`<span class="tag ok">✓ Выбрано</span>` : out ? html`<span class="tag bad">Нет в наличии</span>`
        : p.stock <= 5 ? html`<span class="tag warn">Осталось ${p.stock}</span>` : ''}</div>
    ${why && !sel && html`<div class="part-why">⛔ ${why}</div>`}
  </button>`;
}

function drawStep() {
  const sl = builder.slots[builder.step], bad = builder.result.incompatible[sl.slot] || {};
  let items = builder.parts[sl.slot] || [];
  if (builder.tag) items = items.filter(p => p.tags.some(t => t.slug === builder.tag));
  $b('b-step').innerHTML = fmt(html`
    <div class="step-head"><h2 style="margin:0">${sl.icon} ${sl.label} ${!sl.required && html`<span class="tag">необязательно</span>`}</h2>
      <div class="chips"><button class="chip filter ${!builder.tag && 'active'}" data-action="bTag" data-tag="">Все</button>
        ${builder.tags.map(t => html`<button class="chip filter chip-${t.slug} ${builder.tag === t.slug && 'active'}" data-action="bTag" data-tag="${t.slug}">${t.icon} ${t.name}</button>`)}</div></div>
    <div class="parts">${items.length ? items.map(p => partCard(sl.slot, p, bad[p.id])) : html`<p class="muted">Нет деталей с таким тегом.</p>`}</div>
    <div class="step-nav">
      <button class="btn ghost" data-action="stepGo" data-d="-1" ${builder.step === 0 && 'disabled'}>← Назад</button>
      <button class="btn" data-action="stepGo" data-d="1" ${builder.step === builder.slots.length - 1 && 'disabled'}>Далее →</button></div>`);
}

function drawSummary() {
  const r = builder.result, pw = r.power;
  const cap = pw && (pw.psu || pw.recommended), pct = pw ? Math.min(100, Math.round(pw.estimate * 100 / cap)) : 0;
  $b('b-summary').innerHTML = fmt(html`<h2>Ваша сборка</h2>
    ${r.parts.length === 0 && html`<p class="muted">Пока пусто. Выберите детали по шагам или нажмите «Подобрать».</p>`}
    ${r.parts.map(pt => html`<button class="sum-link" data-action="stepTo" data-i="${builder.slots.findIndex(sl => sl.slot === pt.slot)}">
      <span>${pt.icon} ${pt.name}</span><b>${money(pt.price)}</b></button>`)}
    <div class="sum-row total"><span>Итого</span><span>${money(r.total)}</span></div>
    ${r.total > 0 && html`<div class="saving">💡 Условно: готовый ПК с такой же начинкой стоил бы около <b>${money(r.total + r.savings)}</b>
      (наценка за сборку принята ${r.markup_pct}% — это допущение). Вы экономите ≈ <b>${money(r.savings)}</b>.</div>`}
    ${pw && html`<div class="power"><div class="muted">⚡ Потребление ≈ <b>${pw.estimate} Вт</b>${pw.psu ? html`, блок питания <b>${pw.psu} Вт</b>` : ''}</div>
      <div class="gauge"><div class="gauge-fill ${pw.psu ? (pw.psu >= pw.recommended ? 'ok' : 'bad') : ''}" style="width:${pct}%"></div></div>
      <div class="hint">Рекомендуем блок питания от ${pw.recommended} Вт (запас 30%).</div></div>`}
    ${r.issues.map(t => html`<div class="tag bad note">⛔ ${t}</div>`)}
    ${r.warnings.map(t => html`<div class="tag warn note">⚠️ ${t}</div>`)}
    ${r.missing.length > 0 && html`<div class="tag info note">Осталось выбрать: ${r.missing.join(', ')}</div>`}
    ${r.ok && html`<div class="tag ok note">✅ Всё совместимо — можно собирать!</div>`}
    <button class="btn wide" style="margin-top:14px" data-action="buyBuild" ${!r.ok && 'disabled'}>🛒 Добавить сборку в корзину</button>
    <div style="display:flex;gap:8px;margin-top:8px"><button class="btn ghost small" style="flex:1" data-action="copyBuild">🔗 Ссылка на сборку</button>
      <button class="btn ghost small" style="flex:1" data-action="clearBuild">Очистить</button></div>`);
}

async function runAuto(budget) {
  const res = await api('/builder/auto', { method: 'POST', body: { budget } });
  Object.keys(build).forEach(k => build[k] = res.ids[k] || '');
  builder.step = 0; builder.tag = '';
  await refreshBuild(); confetti(70);
  toast(`Собрано на ${money(res.total)} из ${money(res.budget)}. Осталось ${money(res.left)}`);
}

/* ---------- профиль: ранг, промокоды, колесо удачи ---------- */
const WHEEL_SEGS = [0, 5, 10, 5, 0, 15, 10, 20];   // сектора колеса (скидка в %, 0 = не повезло)
const WHEEL_COLORS = { 0: '#2a2f45', 5: '#3b2a7a', 10: '#0f6a73', 15: '#8a3df0', 20: '#d99a00' };
const wheelGradient = () => 'conic-gradient(' + WHEEL_SEGS.map((p, i) => `${WHEEL_COLORS[p]} ${i * 45}deg ${(i + 1) * 45}deg`).join(',') + ')';

async function viewProfile() {
  if (!state.user) return go('/login?next=%2Fprofile');
  const p = state.profile = await api('/profile'); renderMenu();
  const r = p.rank;
  render(html`<h1>Профиль</h1>
    <div class="two">
      <div>
        <div class="panel" style="margin-bottom:18px">
          <div class="rank"><div class="rank-icon">${r.icon}</div>
            <div><div class="muted">Ваш ранг</div><h2 style="margin:0">${r.name}</h2><div class="muted">${p.user.name} · ${p.user.email}</div></div></div>
          <div class="progress"><div style="width:${r.progress}%"></div></div>
          <div class="hint">${r.next_name ? `До ранга «${r.next_name}» осталось купить на ${money(r.next_at - p.spent)}` : 'Максимальный ранг достигнут 👑'}</div>
          <div class="stats" style="margin:16px 0 0">
            <div class="stat"><div class="muted">Потрачено</div><div class="v" style="font-size:20px">${money(p.spent)}</div></div>
            <div class="stat"><div class="muted">Заказов</div><div class="v" style="font-size:20px">${p.orders}</div></div>
            <div class="stat"><div class="muted">В избранном</div><div class="v" style="font-size:20px">${p.favorites}</div></div>
          </div>
        </div>
        <div class="panel"><h2>Мои промокоды</h2>
          ${p.promos.length ? p.promos.map(c => html`<div class="sum-row"><span><b>${c.code}</b> · −${c.percent}%</span>
            <span class="muted">до ${(c.expires_at || '').slice(0, 10)} <button class="btn ghost small" data-action="copy" data-code="${c.code}">Копировать</button></span></div>`)
            : html`<p class="muted">Персональных промокодов пока нет. Крутите колесо!</p>`}
          <p class="hint">Общий код для всех: <code>WELCOME10</code> (−10%). Говорят, есть ещё секретный — попробуйте код Konami 😉</p>
        </div>
      </div>
      <aside class="panel wheel-box">
        <h2>🎡 Колесо удачи</h2>
        <p class="hint" style="margin-top:0">Одно вращение в день. Выигрыш — персональный промокод на 7 дней.</p>
        <div class="wheel-wrap"><div class="pointer">▼</div>
          <div class="wheel" id="wheel" style="background:${wheelGradient()}">
            ${WHEEL_SEGS.map((v, i) => html`<span style="transform:translate(-50%,-50%) rotate(${i * 45 + 22.5}deg) translateY(-92px)">${v ? v + '%' : '✖'}</span>`)}
          </div></div>
        <button class="btn wide" id="spin-btn" data-action="spin" ${!p.can_spin && 'disabled'}>${p.can_spin ? 'Крутить!' : 'Сегодня уже крутили'}</button>
        <div id="wheel-result" style="margin-top:12px;text-align:center">${p.last_spin && (p.last_spin.percent
          ? html`Сегодня выпало <b>−${p.last_spin.percent}%</b>. Код: <code>${p.last_spin.code}</code>` : 'Сегодня не повезло. Завтра повезёт! 🍀')}</div>
      </aside>
    </div>`);
}

/* ---------- конфетти ---------- */
function confetti(n = 140) {
  if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const cv = document.createElement('canvas'); cv.className = 'confetti';
  cv.width = innerWidth; cv.height = innerHeight; document.body.appendChild(cv);
  const ctx = cv.getContext('2d'), colors = ['#7c5cff', '#19d3c5', '#ffb84d', '#ff5d6c', '#2fd685'];
  const ps = Array.from({ length: n }, () => ({
    x: Math.random() * cv.width, y: -20 - Math.random() * cv.height * .5, vx: (Math.random() - .5) * 4, vy: 2 + Math.random() * 5,
    s: 5 + Math.random() * 7, r: Math.random() * 6, vr: (Math.random() - .5) * .3, c: colors[Math.floor(Math.random() * colors.length)] }));
  let frames = 0;
  (function tick() {
    ctx.clearRect(0, 0, cv.width, cv.height);
    ps.forEach(q => { q.x += q.vx; q.y += q.vy; q.r += q.vr; ctx.save(); ctx.translate(q.x, q.y); ctx.rotate(q.r);
      ctx.fillStyle = q.c; ctx.fillRect(-q.s / 2, -q.s / 2, q.s, q.s * .6); ctx.restore(); });
    if (++frames < 160) requestAnimationFrame(tick); else cv.remove();
  })();
}

/* ---------- обработчики действий ---------- */
const actions = {
  async add({ id }) {
    if (!state.user) { toast('Сначала войдите в аккаунт', 'err'); return go('/login?next=' + encodeURIComponent(location.hash.slice(1) || '/')); }
    state.cart = await api('/cart', { method: 'POST', body: { product_id: Number(id), qty: 1 } });
    renderMenu(); toast('Товар добавлен в корзину');
  },
  async fav({ id }) {
    if (!state.user) { toast('Сначала войдите в аккаунт', 'err'); return go('/login?next=' + encodeURIComponent(location.hash.slice(1) || '/')); }
    const on = state.favs.has(Number(id));
    const r = await api(on ? '/favorites/' + id : '/favorites', on ? { method: 'DELETE' } : { method: 'POST', body: { product_id: Number(id) } });
    state.favs = new Set(r.ids); renderMenu();
    document.querySelectorAll(`[data-action="fav"][data-id="${id}"]`).forEach(b => {
      b.classList.toggle('on', !on);
      b.textContent = b.classList.contains('heart') ? (on ? '🤍' : '❤️') : (on ? '🤍 В избранное' : '❤️ В избранном');
    });
    toast(on ? 'Убрано из избранного' : 'Добавлено в избранное ❤️');
    if (parseHash().parts[0] === 'favorites') await route();
  },
  async applyPromo() {
    const code = document.getElementById('promo').value.trim(), msg = document.getElementById('promo-msg');
    const show = r => {
      const total = r ? r.total : state.cart.total;
      document.getElementById('discount-row').style.display = r ? 'flex' : 'none';
      if (r) document.getElementById('discount-val').textContent = '−' + money(r.discount);
      document.getElementById('pay-total').textContent = money(total);
      document.getElementById('pay-btn').textContent = 'Оплатить ' + money(total);
    };
    msg.style.color = '';
    if (!code) { msg.textContent = ''; return show(null); }
    try {
      const r = await api('/promo/check', { method: 'POST', body: { code } });
      show(r); msg.textContent = `Промокод применён: −${r.percent}%`; msg.style.color = 'var(--ok)'; confetti(50);
    } catch (e) { show(null); msg.textContent = e.message; msg.style.color = 'var(--bad)'; }
  },
  async pick({ slot, id }) {
    build[slot] = String(build[slot]) === String(id) ? '' : id;
    await refreshBuild();
    const last = builder.slots.length - 1;
    if (build[slot] && builder.step < last && builder.slots[builder.step].slot === slot) { builder.step++; builder.tag = ''; drawBuilder(); syncBuildUrl(); }
  },
  stepTo({ i }) { builder.step = Number(i); drawBuilder(); syncBuildUrl(); },
  stepGo({ d }) { builder.step = Math.max(0, Math.min(builder.slots.length - 1, builder.step + Number(d))); drawBuilder(); syncBuildUrl(); },
  bTag({ tag }) { builder.tag = tag; drawStep(); },
  async preset({ budget }) { $b('b-budget').value = budget; builder.budget = Number(budget); await runAuto(Number(budget)); },
  async autoBuild() {
    const budget = Number($b('b-budget').value.replace(/\D/g, ''));
    if (!budget) return toast('Введите бюджет в тенге', 'err');
    builder.budget = budget; await runAuto(budget);
  },
  async randomBuild() {
    const budget = (33 + Math.floor(Math.random() * 168)) * 10000;     // от 330 000 до 2 000 000 ₸
    $b('b-budget').value = budget; builder.budget = budget; await runAuto(budget);
  },
  async clearBuild() { Object.keys(build).forEach(k => build[k] = ''); builder.step = 0; await refreshBuild(); },
  async buyBuild() {
    for (const part of builder.result.parts) await api('/cart', { method: 'POST', body: { product_id: part.id, qty: 1 } });
    await refreshSession(); toast('Сборка добавлена в корзину 🛒'); go('/cart');
  },
  async copyBuild() {
    try { await navigator.clipboard.writeText(location.href); toast('Ссылка на сборку скопирована'); } catch { toast('Скопируйте ссылку из адресной строки'); }
  },
  async spin() {
    const btn = document.getElementById('spin-btn'); btn.disabled = true;
    let r;
    try { r = await api('/wheel/spin', { method: 'POST' }); } catch (e) { btn.disabled = false; throw e; }
    const options = WHEEL_SEGS.map((v, i) => v === r.percent ? i : -1).filter(i => i >= 0);
    const i = options[Math.floor(Math.random() * options.length)];
    document.getElementById('wheel').style.transform = `rotate(${360 * 6 + 360 - (i * 45 + 22.5)}deg)`;
    setTimeout(async () => {
      if (r.percent) { confetti(220); toast(`Вы выиграли −${r.percent}%! Код: ${r.code}`); } else toast('В этот раз не повезло 🍀', 'err');
      await new Promise(res => setTimeout(res, 1400));
      if (parseHash().parts[0] === 'profile') await viewProfile();
    }, 4700);
  },
  async copy({ code }) {
    try { await navigator.clipboard.writeText(code); toast('Скопировано'); } catch { toast(code); }
  },
  theme() {
    const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('theme', next); } catch { /* приватный режим — тема просто не запомнится */ }
    renderMenu();
  },
  async cmp({ id }) {
    id = Number(id);
    const i = state.compare.indexOf(id);
    if (i >= 0) state.compare.splice(i, 1);
    else if (state.compare.length >= CMP_MAX) return toast(`Можно сравнивать не больше ${CMP_MAX} товаров`, 'err');
    else state.compare.push(id);
    saveCmp(); renderMenu(); renderCmpBar();
    if (parseHash().parts[0] === 'compare') return go('/compare');
    const on = state.compare.includes(id);
    document.querySelectorAll(`[data-action="cmp"][data-id="${id}"]`).forEach(b => {
      b.classList.toggle('on', on);
      if (b.classList.contains('cmp-wide')) b.textContent = on ? '⚖️ В сравнении' : '⚖️ Сравнить';
    });
    toast(on ? 'Добавлено к сравнению ⚖️' : 'Убрано из сравнения');
  },
  cmpClear() { state.compare = []; saveCmp(); renderMenu(); renderCmpBar(); if (parseHash().parts[0] === 'compare') go('/compare'); else route(); },
  cmpDiff() { document.getElementById('cmp-table').classList.toggle('diff-only'); },
  async cmpLink() {
    const url = `${location.origin}${location.pathname}#/compare?ids=${state.compare.join(',')}`;
    try { await navigator.clipboard.writeText(url); toast('Ссылка на сравнение скопирована'); } catch { toast('Скопируйте ссылку из адресной строки'); }
  },
  toReviews(_, ev) { ev && ev.preventDefault(); const el = document.getElementById('reviews'); if (el) el.scrollIntoView({ behavior: 'smooth' }); },
  toggleReview() {
    const form = document.getElementById('review-form');
    if (!form) return;
    form.hidden = !form.hidden;
    const btn = document.querySelector('.rv-topbar [data-action="toggleReview"]');
    if (btn) btn.setAttribute('aria-expanded', String(!form.hidden));
    if (!form.hidden) {
      const ta = form.querySelector('textarea');
      if (ta) ta.focus();
    }
  },
  async delReview({ id }) {
    if (!confirm('Удалить отзыв?')) return;
    await api('/reviews/' + id, { method: 'DELETE' }); toast('Отзыв удалён'); await route();
  },
  async delPhoto({ id }) {
    if (!confirm('Удалить фото товара? Вернётся картинка категории.')) return;
    await api(`/admin/products/${id}/image`, { method: 'DELETE' }); toast('Фото удалено'); await route();
  },
  async qty({ id, qty }) { state.cart = await api('/cart/' + id, { method: 'PATCH', body: { qty: Number(qty) } }); await viewCart(); },
  async remove({ id }) { state.cart = await api('/cart/' + id, { method: 'DELETE' }); await viewCart(); },
  async logout() { await api('/logout', { method: 'POST' }); await refreshSession(); toast('Вы вышли из аккаунта'); navigate('/'); },
  async cancel({ id }) {
    if (!confirm('Отменить заказ №' + id + '? Деньги будут возвращены на карту.')) return;
    await api(`/orders/${id}/cancel`, { method: 'POST' }); toast('Заказ отменён'); await pollNotifications(true); await route();
  },
  async status({ id, status }) { await api('/admin/orders/' + id, { method: 'PATCH', body: { status } }); toast('Статус обновлён'); await route(); },
  async archive({ id }) {
    if (!confirm('Убрать товар из каталога? История заказов сохранится.')) return;
    await api('/admin/products/' + id, { method: 'DELETE' }); toast('Товар перенесён в архив'); await route();
  },
  async restore({ id }) { await api(`/admin/products/${id}/restore`, { method: 'POST' }); toast('Товар возвращён в каталог'); await route(); },
  async quickView({ id }, ev) {
    if (ev && (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey || ev.button !== 0)) return;
    if (ev) ev.preventDefault();
    const p = await api('/products/' + Number(id));
    renderQuickView(p);
  },
  closeQuickView() { closeQuickView(); },
  async qvAdd({ id }) {
    if (!state.user) {
      closeQuickView();
      toast('Сначала войдите в аккаунт', 'err');
      return go('/login?next=' + encodeURIComponent(location.hash.slice(1) || '/'));
    }
    state.cart = await api('/cart', { method: 'POST', body: { product_id: Number(id), qty: 1 } });
    renderMenu();
    toast('Товар добавлен в корзину');
    const slot = document.getElementById('qv-cart-slot');
    if (slot && state.qvProduct && state.qvProduct.id === Number(id)) slot.innerHTML = fmt(qvCartTpl(state.qvProduct));
  },
  async qvQty({ id, qty }) {
    const pid = Number(id), next = Number(qty);
    state.cart = next <= 0
      ? await api('/cart/' + pid, { method: 'DELETE' })
      : await api('/cart/' + pid, { method: 'PATCH', body: { qty: next } });
    renderMenu();
    const slot = document.getElementById('qv-cart-slot');
    if (slot && state.qvProduct && state.qvProduct.id === pid) slot.innerHTML = fmt(qvCartTpl(state.qvProduct));
  },
  async resetPrice() {
    const f = document.querySelector('form[data-form="filters"]');
    if (!f) return;
    f.min.value = '';
    f.max.value = '';
    await applyCatalogFilters(f);
  },
};

const forms = {
  search(f) { go('/?q=' + encodeURIComponent(f.q.value.trim())); },
  async filters(f) { await applyCatalogFilters(f); },
  async login(f) {
    await api('/login', { method: 'POST', body: { email: f.email.value, password: f.password.value } });
    await refreshSession(); toast('Добро пожаловать, ' + state.user.name + '!'); go(f.dataset.next || '/');
  },
  async register(f) {
    await api('/register', { method: 'POST', body: { name: f.name.value, email: f.email.value, password: f.password.value } });
    await refreshSession(); toast('Аккаунт создан'); go(f.dataset.next || '/');
  },
  async checkout(f) {
    const err = document.getElementById('form-error'); err.style.display = 'none';
    const cvvInput = f.elements.namedItem('card_cvv');
    const cvv = cvvInput ? cvvInput.value.trim() : '';
    if (!/^\d{3}$/.test(cvv)) {
      err.textContent = 'CVV должен состоять из 3 цифр'; err.style.display = 'inline-block';
      if (cvvInput) cvvInput.focus();
      return;
    }
    cvvInput.value = cvv;
    const btn = f.querySelector('button[type=submit]'); btn.disabled = true;
    try {
      const order = await api('/orders', { method: 'POST', body: Object.fromEntries(new FormData(f)) });
      const before = state.profile ? state.profile.rank.level : 1;
      await refreshSession(); toast('Оплата прошла успешно! Заказ №' + order.id); confetti(200);
      if (state.profile.rank.level > before) setTimeout(() => toast(`Новый ранг: ${state.profile.rank.icon} ${state.profile.rank.name}!`), 900);
      go('/orders?new=' + order.id);
    } catch (e) {
      err.textContent = e.message; err.style.display = 'inline-block'; btn.disabled = false; throw e;
    }
  },
  async product(f) {
    const specs = {};
    f.specs.value.split('\n').forEach(line => { const i = line.indexOf(':'); if (i > 0 && line.slice(i + 1).trim()) specs[line.slice(0, i).trim()] = line.slice(i + 1).trim(); });
    const oldRaw = f.old_price ? f.old_price.value.trim() : '';
    const body = { name: f.name.value, brand: f.brand.value, category_id: Number(f.category_id.value),
      price: Number(f.price.value), old_price: oldRaw ? Number(oldRaw) : null,
      stock: Number(f.stock.value), description: f.description.value, specs,
      tags: [...f.querySelectorAll('[name=tag]:checked')].map(i => i.value) };
    const file = f.image && f.image.files[0];
    if (file && file.size > 2 * 1024 * 1024) return toast('Фото больше 2 МБ — выберите файл поменьше', 'err');
    const id = f.dataset.id;
    const saved = await api(id ? '/admin/products/' + id : '/admin/products', { method: id ? 'PUT' : 'POST', body });
    let photoError = '';
    if (file) { try { await uploadPhoto(saved.id || id, file); } catch (e) { photoError = e.message; } }   // товар уже сохранён, фото — отдельный шаг
    if (photoError) toast('Товар сохранён, но фото не загружено: ' + photoError, 'err');
    else toast(id ? 'Товар сохранён' : 'Товар добавлен');
    navigate('/admin/products');
  },
  async review(f) {
    const rating = f.querySelector('[name=rating]:checked');
    if (!rating) return toast('Поставьте оценку от 1 до 5 звёзд', 'err');
    await api(`/products/${f.dataset.id}/reviews`, { method: 'POST', body: { rating: Number(rating.value), text: f.text.value } });
    toast('Спасибо за отзыв! ⭐'); await route();
    const el = document.getElementById('reviews'); if (el) el.scrollIntoView();
  },
};

document.addEventListener('click', async e => {
  if ($modal && e.target === $modal) return closeQuickView();
  const el = e.target.closest('[data-action]');
  if (!el || el.disabled) return;
  if (el.closest('.card') && el.dataset.action !== 'quickView') e.stopPropagation();
  try { await actions[el.dataset.action](el.dataset, e); } catch (err) { fail(err); }
});
document.addEventListener('submit', async e => {
  const f = e.target.closest('[data-form]');
  if (!f) return;
  e.preventDefault();
  try { await forms[f.dataset.form](f); } catch (err) { if (f.dataset.form !== 'checkout') fail(err); else toast(err.message, 'err'); }
});
document.addEventListener('change', async e => {
  if (e.target.dataset.change === 'sort') go(catalogHref(parseHash().params, { sort: e.target.value }).slice(1));
  const f = e.target.closest('form[data-form="filters"]');
  if (f && e.target.name === 'stock') try { await applyCatalogFilters(f); } catch (err) { fail(err); }
});
document.addEventListener('input', e => {   // автоформат номера карты и срока + мгновенный фильтр по цене
  if (e.target.name === 'card_number') e.target.value = e.target.value.replace(/\D/g, '').slice(0, 16).replace(/(.{4})/g, '$1 ').trim();
  if (e.target.name === 'card_exp') {
    let v = e.target.value.replace(/\D/g, '').slice(0, 4);
    e.target.value = v.length > 2 ? v.slice(0, 2) + '/' + v.slice(2) : v;
  }
  const f = e.target.closest('form[data-form="filters"]');
  if (f && (e.target.name === 'min' || e.target.name === 'max')) {
    syncSidebarLinks(filterParamsFromForm(f).p, Boolean(f.min.value.trim() || f.max.value.trim()));
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => { applyCatalogFilters(f).catch(fail); }, 250);
  }
});

const KONAMI = ['ArrowUp', 'ArrowUp', 'ArrowDown', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'ArrowLeft', 'ArrowRight', 'b', 'a'];
let konamiPos = 0;
document.addEventListener('keydown', e => {   // закрытие модального окна по Escape + пасхалка: ↑↑↓↓←→←→ B A
  if (e.key === 'Escape' && $modal && !$modal.hidden) return closeQuickView();
  if (/INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
  const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  konamiPos = k === KONAMI[konamiPos] ? konamiPos + 1 : (k === KONAMI[0] ? 1 : 0);
  if (konamiPos === KONAMI.length) { konamiPos = 0; confetti(260); toast('🎮 Секретный код! Промокод KONAMI даёт −7%'); }
});

window.addEventListener('hashchange', () => { closeQuickView(); route(); });
refreshSession().catch(() => {}).finally(route);
