const state = {
  page: 1,
  hours: 24,
  q: '',
  person: '', org: '', location: '', theme: '',
  domain: '', outlet: '', language: '',
  date_from: '', date_to: '',
  view: '',
  source: 'gal', // 'gal' | 'gkg' | 'all'
  match_types: ['legal'], // ['legal'] = Strict, ['legal','stripped'] = Broad
  order: 'importance', // 'importance' (default, event-ranked) | 'date'
  sort: 'newest', // date-direction when order==='date': 'newest' | 'oldest'
  en_only: true, // English-only by default; ?en_only=0 to include all languages
};

// Keep the SSR feed available instantly, while making the briefing the first
// reading surface for new visitors.
const SOURCE_DISCLOSURE_KEY = 'gdelt-source-articles-open';
let sourceDisclosureAutomatic = false;
function sourceArticles() { return document.getElementById('sourceArticles'); }
function updateSourceSummary(total) {
  const el = document.getElementById('sourceArticlesSummary');
  if (!el) return;
  const count = Number.isFinite(total) ? ` · ${total.toLocaleString()} articles` : '';
  el.textContent = `Explore source articles · ${_viewLabel()} · ${hoursLabel(parseInt(state.hours, 10))}${count}`;
}
function openSourceArticles() {
  const el = sourceArticles();
  if (el && !el.open) {
    sourceDisclosureAutomatic = true;
    el.open = true;
    setTimeout(() => { sourceDisclosureAutomatic = false; }, 0);
  }
}

function briefingSourceRows(sources) {
  return Array.isArray(sources)
    ? sources.map(s => s && typeof s === 'object' && !Array.isArray(s) ? s : {})
    : [];
}

function briefingSourceTitle(source, fallback = '') {
  return (typeof source.title === 'string' && source.title) ||
    (typeof source.link === 'string' && source.link) || fallback;
}

function renderBriefingSource(source, fallback) {
  const title = esc(briefingSourceTitle(source, fallback));
  if (typeof _safeCitationLink !== 'function' || typeof _mdAttr !== 'function' ||
      !_safeCitationLink(source.link)) return title;
  return `<a href="${_mdAttr(source.link)}" target="_blank" rel="noopener">${title}</a>`;
}

// A briefing is deliberately concise, but the reader should be able to inspect
// its editorial breadth without leaving the page.  Sources arrive with the
// briefing SSE payload; `chosen` is persisted by the editor pass.
function setBriefingCoverage(sources, quiet) {
  const host = document.getElementById('briefingCoverage');
  if (!host) return;
  const candidates = briefingSourceRows(sources);
  if (!candidates.length) { host.innerHTML = ''; return; }
  const selected = candidates.filter(s => s.chosen);
  const eventList = rows => rows.map(s => {
    const outlet = esc(typeof s.outlet === 'string' && s.outlet || 'source');
    const count = s.report_label || (s.n_sources > 1 ? `${s.n_sources} sources` : '');
    const sourcesLabel = count ? ` · ${esc(count)}` : '';
    const link = renderBriefingSource(s, 'Untitled event');
    const latest = Array.isArray(s.latest_coverage) ? s.latest_coverage : [];
    const evidence = latest.length
      ? `<details class="coverage-latest"><summary>Latest coverage (${latest.length})</summary><ul>` +
        latest.map(m => {
          const memberTitle = esc(m.title || m.url || 'Source article');
          const memberLink = m.url ? `<a href="${esc(m.url)}" target="_blank" rel="noopener">${memberTitle}</a>` : memberTitle;
          return `<li>${memberLink}<span>${esc(m.outlet || 'source')}</span></li>`;
        }).join('') + `</ul></details>`
      : '';
    return `<li>${link}<span>${outlet}${sourcesLabel}</span>${evidence}</li>`;
  }).join('');
  const selectedLabel = quiet
    ? (selected.length ? `${selected.length} ongoing context` : 'No ongoing context items')
    : (selected.length ? `${selected.length} selected` : 'editor selection unavailable');
  const selectedHeading = quiet ? 'Deterministic ongoing context' : 'Stories selected for this briefing';
  host.innerHTML =
    `<span class="coverage-label">Coverage:</span>` +
    `<details class="coverage-detail"><summary>${candidates.length} events considered</summary>` +
      `<div class="coverage-popover"><strong>Ranked distinct events considered</strong><ul>${eventList(candidates)}</ul></div>` +
    `</details>` +
    `<details class="coverage-detail"><summary>${selectedLabel}</summary>` +
      `<div class="coverage-popover"><strong>${selectedHeading}</strong><ul>${eventList(selected)}</ul>` +
      (quiet ? '' : `<button type="button" class="coverage-more" onclick="showBriefingInfo()">See editorial reasons</button>`) + `</div>` +
    `</details>`;
}
(function initSourceDisclosure() {
  const el = sourceArticles();
  if (!el) return;
  el.open = localStorage.getItem(SOURCE_DISCLOSURE_KEY) === '1';
  el.addEventListener('toggle', () => {
    if (sourceDisclosureAutomatic) return;
    localStorage.setItem(SOURCE_DISCLOSURE_KEY, el.open ? '1' : '0');
    if (el.open) beaconEvent('feed_expand');
  });
})();

// Unified feed — no source selection needed
state.source = 'all';

// Resolve initial match_types from URL, then localStorage, then default.
function readMatchTypes(p) {
  const urlMT = (p.get('match_types') || '').toLowerCase();
  const lsMT = (localStorage.getItem('dashMatchTypes') || '').toLowerCase();
  const raw = urlMT || lsMT || 'legal';
  const parts = raw.split(',').map(s => s.trim()).filter(Boolean);
  const valid = parts.filter(t => ['legal','stripped','contextual'].includes(t));
  state.match_types = valid.length ? valid : ['legal'];
}

// Restore more-filters drawer state from localStorage
(function initMoreFilters() {
  if (localStorage.getItem('moreFiltersOpen') === '1') {
    const drawer = document.getElementById('moreFiltersDrawer');
    const btn = document.getElementById('moreFiltersBtn');
    if (drawer) drawer.style.display = '';
    if (btn) btn.classList.add('active');
  }
})();

// The actual data window (populated from /api/stats)
const dataWindow = { earliest: null, latest: null };

// Loaded preset views, keyed by id
const viewsById = Object.create(null);

let debounceTimer = null;

// Fetch coordinator: ensures only one /api/articles request is "visible" at a
// time, aborts superseded ones, and caps each request at 45s so a slow backend
// shows a real error instead of a phantom-restart spinner.
let currentFetchController = null;
let currentFetchGen = 0;
let currentFetchTimer = null; // elapsed counter setInterval id

function syncFeedMode() {
  const filtered = requiresDateOrder(state);
  const order = filtered ? 'date' : state.order;
  const buttons = document.querySelectorAll('#feedMode button');
  buttons.forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.order === order));
    button.disabled = filtered && button.dataset.order === 'importance';
    button.title = button.disabled ? 'Clear search and article filters to rank stories' : '';
  });
  const direction = document.getElementById('sortSelect');
  direction.hidden = order !== 'date';
  direction.value = state.sort;
}

// Time pills
document.getElementById('timePills').addEventListener('click', (e) => {
  if (!e.target.classList.contains('time-pill')) return;
  document.querySelectorAll('.time-pill').forEach(p => p.classList.remove('active'));
  e.target.classList.add('active');
  state.hours = e.target.dataset.hours;
  state.page = 1;
  state.date_from = '';
  state.date_to = '';
  document.getElementById('dateFrom').value = '';
  document.getElementById('dateTo').value = '';
  window.scrollTo({ top: 0 }); // make the transition visible
  updateUrl();
  fetchArticles();
});

// Hover-prefetch: warm the snapshot for a time pill before the click lands
// (current view, hovered hours). ~200-400ms head start on a real click.
document.getElementById('timePills').addEventListener('pointerenter', (e) => {
  const el = e.target.closest && e.target.closest('.time-pill');
  if (el && el.dataset.hours) prefetchCombo(state.view, el.dataset.hours);
}, true);

// English-only toggle (default on)
const _enBtn = document.getElementById('enOnlyToggle');
function syncEnBtn() {
  _enBtn.classList.toggle('active', state.en_only);
  _enBtn.setAttribute('aria-pressed', String(state.en_only));
  _enBtn.textContent = state.en_only ? '🌐 English only' : '🌐 All languages';
}
syncEnBtn();
_enBtn.addEventListener('click', () => {
  state.en_only = !state.en_only;
  state.page = 1;
  syncEnBtn();
  updateUrl();
  fetchArticles();
});

// Fast, styled hover tooltip for view pills (shows the view's description).
// Hover-capable pointers only: on touch devices a tap fires emulated
// mouseover with no mouseout, leaving the tip stuck until the next tap.
const _pillTip = document.createElement('div');
_pillTip.className = 'pill-tip';
document.body.appendChild(_pillTip);
const _hoverCapable = window.matchMedia('(hover: hover) and (pointer: fine)').matches;
document.addEventListener('mouseover', (e) => {
  if (!_hoverCapable) return;
  const el = e.target.closest && e.target.closest('.view-pill[data-tip]');
  if (!el) return;
  _pillTip.textContent = el.dataset.tip;
  const r = el.getBoundingClientRect();
  _pillTip.style.left = Math.min(Math.max(8, r.left), window.innerWidth - 332) + 'px';
  _pillTip.style.top = (r.bottom + 6) + 'px';
  _pillTip.classList.add('show');
});
document.addEventListener('mouseout', (e) => {
  if (e.target.closest && e.target.closest('.view-pill[data-tip]')) _pillTip.classList.remove('show');
});
// Any click/tap dismisses the tip (covers hybrid touch+mouse devices too).
document.addEventListener('click', () => _pillTip.classList.remove('show'));

// Filter inputs. Map DOM id -> state field name.
const FILTER_INPUT_MAP = {
  searchInput: 'q',
  personInput: 'person',
  orgInput: 'org',
  locationInput: 'location',
  themeInput: 'theme',
  domainInput: 'domain',
  outletInput: 'outlet',
};
Object.entries(FILTER_INPUT_MAP).forEach(([id, field]) => {
  const el = document.getElementById(id);
  if (!el) return;
  el.addEventListener('input', (e) => {
    const val = e.target.value;
    openSourceArticles();
    state[field] = val;
    state.page = 1;
    updateMoreFiltersDot();
    clearTimeout(debounceTimer);
    syncFeedMode();
    // Free-text search hits an ILIKE scan server-side — a 1-2 char prefix is
    // never useful and just burns a ~2s query on every keystroke. Wait for a
    // real prefix (or a full clear) and give it a bit longer to settle.
    if (field === 'q' && val.trim().length > 0 && val.trim().length < 3) {
      debounceTimer = setTimeout(updateUrl, 450);
      return; // don't fetch yet — wait for >=3 chars or a clear
    }
    debounceTimer = setTimeout(() => {
      updateUrl();
      fetchArticles();
    }, field === 'q' ? 450 : 300);
  });
});
document.getElementById('languageSelect').addEventListener('change', (e) => {
  openSourceArticles();
  state.language = e.target.value;
  state.page = 1;
  updateUrl();
  fetchArticles();
});
document.getElementById('feedMode').addEventListener('click', (e) => {
  if (!e.target.dataset.order) return;
  state.order = e.target.dataset.order;
  if (state.order === 'importance') state.sort = 'newest';
  changeOrder();
});
document.getElementById('sortSelect').addEventListener('change', (e) => {
  state.order = 'date';
  state.sort = e.target.value;
  changeOrder();
});

function changeOrder() {
  openSourceArticles();
  state.page = 1;
  updateUrl();
  fetchArticles();
}

// Source tabs removed — unified feed

// switchSource removed — unified feed

function clearFields(stateKeys, domIds) {
  stateKeys.forEach(k => { state[k] = ''; });
  domIds.forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
}

// Load and history traversal use the same defaults. Never carry a filter
// forward just because the destination URL omits it.
function restoreFeedUrl() {
  clearTimeout(debounceTimer);
  window.__widenFrom = null;
  const p = new URLSearchParams(location.search);
  const view = (p.get('view') || '').trim();
  const initialView = document.getElementById('articleList').dataset.initialView;
  state.view = (viewsById[view] || view === initialView) ? view : '';
  syncTopicRss();
  state.page = 1;
  readMatchTypes(p);
  state.en_only = p.get('en_only') !== '0';
  const sort = p.get('sort');
  state.sort = sort === 'oldest' ? 'oldest' : 'newest';
  state.order = p.get('order') === 'date' || ['oldest', 'newest', 'recent'].includes(sort)
    ? 'date' : 'importance';
  for (const [id, field] of Object.entries(FILTER_INPUT_MAP)) {
    const value = p.get(field) || '';
    state[field] = /[\u0000-\u001f\ufffd]/.test(value) ? '' : value;
    document.getElementById(id).value = state[field];
  }
  state.language = p.get('language') || '';
  document.getElementById('languageSelect').value = state.language;
  for (const [id, field] of [['dateFrom', 'date_from'], ['dateTo', 'date_to']]) {
    const input = document.getElementById(id);
    const value = p.get(field) || '';
    const precise = exactUtc(value);
    input.value = precise ? value.slice(0, 10) : value;
    state[field] = precise ? value : input.value;
  }
  const hours = p.get('hours');
  state.hours = TIME_LADDER.some(h => String(h) === hours) ? hours : '24';
  if (state.date_from || state.date_to) state.hours = '';
  document.querySelectorAll('.time-pill').forEach(pill =>
    pill.classList.toggle('active', pill.dataset.hours === state.hours));
  document.querySelectorAll('.view-pill').forEach(pill =>
    pill.classList.toggle('active', pill.dataset.viewId === state.view));
  syncEnBtn();
  syncFeedMode();
  updateMoreFiltersDot();
  if (state.q || state.order === 'date') openSourceArticles();
}

function exactUtc(value) {
  return /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value) && Number.isFinite(Date.parse(value));
}

window.addEventListener('popstate', () => {
  const oldView = state.view;
  restoreFeedUrl();
  renderMatchProfile();
  if (oldView !== state.view) {
    resetDailyRecapDrawer();
    if (typeof fetchBriefing === 'function') fetchBriefing();
  }
  fetchArticles();
});

function updateUrl(replace = false) {
  syncTopicRss();
  if (!replace) window.__widenFrom = null;
  const url = new URL(location.href);
  const p = url.searchParams;
  p.delete('source');  // unified feed
  for (const key of ['view', 'hours', ...Object.values(FILTER_INPUT_MAP), 'language', 'date_from', 'date_to']) {
    if (state[key]) p.set(key, state[key]); else p.delete(key);
  }
  if (state.match_types && state.match_types.length && state.view) {
    p.set('match_types', state.match_types.join(','));
  } else {
    p.delete('match_types');
  }
  if (state.en_only) p.delete('en_only'); else p.set('en_only', '0');
  // Importance is the default → keep the URL clean; persist only explicit date order.
  if (state.order === 'date') {
    p.set('order', 'date');
    p.set('sort', state.sort);
  } else {
    p.delete('order'); p.delete('sort');
  }
  if (url.href === location.href) return;
  if (replace) history.replaceState(null, '', url);
  else history.pushState(null, '', url);
}

function syncTopicRss() {
  const link = document.querySelector('head link#topicRss');
  const view = viewsById[state.view];
  // Preserve the server-rendered deep link while /api/views is loading.
  if (state.view && !view && state.view === document.getElementById('articleList').dataset.initialView) return;
  if (!view || view.custom || state.view.startsWith('custom-')) {
    link?.remove();
    return;
  }
  const topic = link || document.createElement('link');
  topic.id = 'topicRss';
  topic.rel = 'alternate';
  topic.type = 'application/rss+xml';
  topic.href = `/rss/${encodeURIComponent(view.id)}.xml`;
  topic.title = `${view.name} — GDELT Monitor`;
  if (!link) document.head.appendChild(topic);
}

// Render the match-profile segmented control for the currently active
// view. Called from the view pill click handler and from init (via
// fetchViews). Data-driven: reads `available_match_types` off the view.
function renderMatchProfile() {
  // Show or hide the FDA Events panel: on FDA-company views (kind fda_match)
  // and on the FDA agency pill, where the panel complements regulatory news.
  const curView = state.view ? viewsById[state.view] : null;
  if (curView && (curView.kind === 'fda_match' || curView.id === 'fda-agency')) {
    if (!_fdaEventsLoaded) loadFdaEvents(state.hours || 168);
  } else {
    hideFdaPanel();
  }
  const el = document.getElementById('matchProfile');
  const v = state.view && viewsById[state.view];
  if (!v || !Array.isArray(v.available_match_types) || v.available_match_types.length === 0) {
    el.classList.remove('visible');
    el.querySelectorAll('.profile-seg').forEach(b => b.remove());
    return;
  }
  el.querySelectorAll('.profile-seg').forEach(b => b.remove());
  const currentSet = new Set(state.match_types);
  const isActive = (profMt) => {
    if (profMt.length !== currentSet.size) return false;
    return profMt.every(t => currentSet.has(t));
  };
  v.available_match_types.forEach(prof => {
    const btn = document.createElement('button');
    btn.className = 'profile-seg' + (isActive(prof.match_types) ? ' active' : '');
    btn.textContent = prof.label;
    btn.title = prof.description || '';
    btn.dataset.profileId = prof.id;
    btn.addEventListener('click', () => {
      state.match_types = [...prof.match_types];
      localStorage.setItem('dashMatchTypes', state.match_types.join(','));
      state.page = 1;
      el.querySelectorAll('.profile-seg').forEach(b => {
        b.classList.toggle('active', b.dataset.profileId === prof.id);
      });
      updateUrl();
      fetchArticles();
    });
    el.appendChild(btn);
  });
  el.classList.add('visible');
}

['dateFrom', 'dateTo'].forEach(id => {
  document.getElementById(id).addEventListener('change', () => {
    // Editing either calendar control returns both bounds to whole dates.
    state.date_from = document.getElementById('dateFrom').value;
    state.date_to = document.getElementById('dateTo').value;
    state.page = 1;
    // When picking a specific date range, clear the time pill so they don't conflict
    if (state.date_from || state.date_to) {
      state.hours = '';
      document.querySelectorAll('.time-pill').forEach(p => p.classList.remove('active'));
    } else {
      state.hours = '24';
      document.querySelector('.time-pill[data-hours="24"]').classList.add('active');
    }
    updateMoreFiltersDot();
    updateUrl();
    fetchArticles();
  });
});

function clearFilters() {
  clearTimeout(debounceTimer);
  if (!state.hours) {
    state.hours = '24';
    document.querySelector('.time-pill[data-hours="24"]').classList.add('active');
  }
  state.q = '';
  state.person = ''; state.org = ''; state.location = ''; state.theme = '';
  state.domain = ''; state.outlet = ''; state.language = '';
  state.date_from = ''; state.date_to = '';
  state.view = '';
  resetDailyRecapDrawer();
  state.page = 1;
  ['searchInput','personInput','orgInput',
   'locationInput','themeInput','domainInput','outletInput','dateFrom','dateTo'
  ].forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
  const ls = document.getElementById('languageSelect');
  if (ls) ls.value = '';
  document.querySelectorAll('.view-pill').forEach(p => p.classList.remove('active'));
  renderMatchProfile();
  if (typeof fetchBriefing === 'function') fetchBriefing();
  updateMoreFiltersDot();
  updateUrl();
  fetchArticles();
}

function toggleMoreFilters() {
  const drawer = document.getElementById('moreFiltersDrawer');
  const btn = document.getElementById('moreFiltersBtn');
  if (drawer.style.display === 'none') {
    drawer.style.display = '';
    btn.classList.add('active');
    localStorage.setItem('moreFiltersOpen', '1');
  } else {
    drawer.style.display = 'none';
    btn.classList.remove('active');
    localStorage.setItem('moreFiltersOpen', '0');
  }
}

function updateMoreFiltersDot() {
  const adv = ['person','org','location','theme','domain','outlet','date_from','date_to'];
  const active = adv.some(f => state[f]);
  const dot = document.getElementById('moreFiltersDot');
  const btn = document.getElementById('moreFiltersBtn');
  if (dot) dot.style.display = active ? '' : 'none';
  if (active) {
    const drawer = document.getElementById('moreFiltersDrawer');
    if (drawer && drawer.style.display === 'none') {
      drawer.style.display = '';
      if (btn) btn.classList.add('active');
    }
  }
}

function applyFilter(type, value) {
  const inputMap = {
    person: 'personInput', org: 'orgInput', organization: 'orgInput',
    location: 'locationInput', source: 'sourceInput', theme: 'themeInput'
  };
  const stateKey = type === 'organization' ? 'org' : type;
  const inputId = inputMap[type];
  if (inputId) {
    state[stateKey] = value;
    document.getElementById(inputId).value = value;
    state.page = 1;
    updateUrl();
    fetchArticles();
  }
}

function toneClass(tone) {
  if (!tone) return 'tone-neutral';
  if (tone.tone < -3) return 'tone-negative';
  if (tone.tone > 3) return 'tone-positive';
  return 'tone-neutral';
}

function toneLabel(tone) {
  if (!tone) return '';
  const v = tone.tone.toFixed(1);
  return v > 0 ? `+${v}` : v;
}

function renderActiveFilters() {
  const el = document.getElementById('activeFilters');
  const filters = [];
  const push = (label, field, inputId) => {
    filters.push({
      label,
      clear: () => {
        state[field] = '';
        const inp = inputId && document.getElementById(inputId);
        if (inp) inp.value = '';
      },
    });
  };
  if (state.q)           push(`search: ${state.q}`,           'q',           'searchInput');
  if (state.title)       push(`title: ${state.title}`,        'title',       'titleInput');
  if (state.description) push(`desc: ${state.description}`,   'description', 'descriptionInput');
  if (state.person)      push(`person: ${state.person}`,      'person',      'personInput');
  if (state.org)         push(`org: ${state.org}`,            'org',         'orgInput');
  if (state.location)    push(`place: ${state.location}`,     'location',    'locationInput');
  if (state.theme)       push(`theme: ${state.theme}`,        'theme',       'themeInput');
  if (state.domain)      push(`domain: ${state.domain}`,      'domain',      'domainInput');
  if (state.outlet)      push(`outlet: ${state.outlet}`,      'outlet',      'outletInput');
  if (state.language)    filters.push({
    label: `lang: ${state.language}`,
    clear: () => {
      state.language = '';
      const sel = document.getElementById('languageSelect');
      if (sel) sel.value = '';
    },
  });

  el.innerHTML = filters.map((f, i) =>
    `<span class="active-filter" data-idx="${i}">${esc(f.label)} &times;</span>`
  ).join('');

  el.querySelectorAll('.active-filter').forEach((tag, i) => {
    tag.addEventListener('click', () => {
      filters[i].clear();
      state.page = 1;
      updateUrl();
      fetchArticles();
    });
  });
}

function esc(s) {
  return (s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

// Time-window ladder for auto-widening an empty feed (3h is the floor).
const TIME_LADDER = [3, 6, 24, 72, 168, 720];
function hoursLabel(h) {
  return { 3:'3h', 6:'6h', 24:'24h', 72:'3 days', 168:'7 days', 720:'30 days' }[h] || (h + 'h');
}

function renderArticle(a, rank = 0) {
  const reason = esc(a.importance?.explanation);
  const rankHtml = reason ? `<details class="rank-why">
    <summary title="${reason}">Why this rank?</summary>${reason}
  </details>` : '';
  const title = a.title || a.url.replace(/https?:\/\//, '').substring(0, 80) + '...';

  const rawDesc = (a.description || '').trim();
  const descHtml = rawDesc ? `<div class="article-desc">${esc(rawDesc)}</div>` : '';

  const img = (a.image || '').trim();
  const thumbHtml = img
    ? `<div class="article-thumb"><img src="${esc(img)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.closest('.article-thumb').remove()"></div>`
    : '';

  let matchBadge = '';
  if (a.matched_name) {
    const firstSpec = (a.matched_specialty || '').split('|')[0].trim();
    const specSuffix = firstSpec ? ` <span class="match-spec">(${firstSpec})</span>` : '';
    const verifiedBadge = a.matched_type === 'contextual'
      ? ' <span class="match-verified" title="Device context confirmed in article description">&#10003; verified</span>'
      : '';
    matchBadge = `<span class="match-badge" title="Matched FDA-registered company: ${esc(a.matched_name)}${a.matched_specialty ? ' — medical specialty: ' + esc(a.matched_specialty) : ''}"><span class="match-label">FDA co.</span> ${esc(a.matched_name)}${specSuffix}${verifiedBadge}</span>`;
  }

  // Transparency: why this article is in the current pill (from article_tags).
  let whyBadge = '';
  if (a.inclusion && a.inclusion.via) {
    const via = a.inclusion.via;
    const detail = a.inclusion.detail || '';
    if (via === 'judge') {
      const [verdict, sim] = detail.split('|');
      whyBadge = `<span class="why-badge" title="An LLM judge (gpt-oss-120b) read this article and judged it ${esc(verdict || 'relevant')} to this topic${sim ? ' (semantic similarity ' + esc(sim) + ')' : ''}. See /methodology.">&#10003; AI-judged: ${esc(verdict || 'relevant')}</span>`;
    } else if (via === 'semantic') {
      whyBadge = `<span class="why-badge" title="Matched this pill's description by meaning (cosine similarity ${esc(detail)}). See /methodology.">semantic match ${esc(detail)}</span>`;
    } else {
      whyBadge = `<span class="why-badge" title="Matched via ${esc(via)}: '${esc(detail)}'. Newly-ingested articles are AI-judged within ~15 minutes; non-English articles keep keyword matching. See /methodology.">${esc(via)}: ${esc(detail)}</span>`;
    }
  }

  let rollupHtml = '';
  if (a.size > 1 && a.source_domains?.length && a.event_url) {
    const sources = a.source_count === 1 ? '1 source' : `${a.source_count} sources`;
    const label = a.report_label ? esc(a.report_label) : sources;
    const domains = a.source_domains.map(domain => `<li>${esc(domain)}</li>`).join('');
    rollupHtml = `
      <div class="rollup">
        <details>
          <summary>${a.coverage_partial ? 'At least ' : ''}${label}</summary>
          <ul>${domains}</ul>
        </details>
        <a href="${esc(a.event_url)}">View event &rarr;</a>
      </div>`;
  }

  return `<li class="article">
    <div class="article-row" data-rank="${rank}" data-timestamp="${esc(a.timestamp)}">
      ${thumbHtml}
      <div class="article-body">
        <div class="article-header">
          <span class="article-source">${esc(a.source)}</span>
          ${rankHtml}
        </div>
        <div class="article-title"><a href="${a.url}" target="_blank" rel="noopener">${esc(title)}</a></div>
        ${descHtml}
        ${matchBadge || whyBadge ? `<div class="match-line">${matchBadge}${whyBadge}</div>` : ''}
        ${rollupHtml}
      </div>
    </div>
  </li>`;
}

// Preserve the first occurrence of each group and the feed order within it.
// Include UTC offsets to distinguish the two local hours when clocks go back.
function groupedMarkup(cards, hours, timeZone) {
  const hourly = Number(hours) > 0 && Number(hours) <= 24;
  const formatter = new Intl.DateTimeFormat('en-GB', {
    timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', hourCycle: 'h23', timeZoneName: 'longOffset',
  });
  const groups = new Map();
  for (const card of cards) {
    const date = new Date(card.timestamp + 'Z');
    let label = 'Time unavailable';
    if (Number.isFinite(date.getTime())) {
      const parts = Object.fromEntries(formatter.formatToParts(date).map(p => [p.type, p.value]));
      label = `${parts.year}-${parts.month}-${parts.day}`;
      const offset = parts.timeZoneName.slice(3) || '+00:00';
      if (hourly) label += ` ${parts.hour}:00 UTC${offset}`;
    }
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(card.html);
  }
  return Array.from(groups, ([label, rows]) =>
    `<li class="feed-group"><h3 class="feed-time">${esc(label)}</h3>
      <ul class="article-list">${rows.join('')}</ul></li>`).join('');
}

function renderFeed(cards, hours, timeZone) {
  return groupedMarkup(cards.map((card, rank) => ({
    timestamp: card.timestamp, html: renderArticle(card, rank),
  })), hours, timeZone);
}

// The clock changes presentation only. Restore the original feed order before
// merging or splitting groups, even when the only available copy is offline.
function regroupFeed(list) {
  const rows = Array.from(list.querySelectorAll('.article-row[data-rank]'));
  if (!rows.length) return;
  rows.sort((a, b) => Number(a.dataset.rank) - Number(b.dataset.rank));
  const notice = list.querySelector('.feed-notice');
  const cards = rows.map(row => ({
    timestamp: row.dataset.timestamp, html: row.parentElement.outerHTML,
  }));
  list.innerHTML = (notice ? notice.outerHTML : '') + groupedMarkup(cards, state.hours, state.feedZone);
}

function renderPagination(data) {
  const el = document.getElementById('pagination');
  if (data.pages <= 1) { el.innerHTML = ''; return; }

  el.innerHTML = `
    <button ${data.page <= 1 ? 'disabled' : ''} onclick="goPage(${data.page - 1})">&larr; prev</button>
    <span class="page-info">${data.page} of ${data.pages}</span>
    <button ${data.page >= data.pages ? 'disabled' : ''} onclick="goPage(${data.page + 1})">next &rarr;</button>
  `;
}

function goPage(p) {
  state.page = p;
  fetchArticles();
  window.scrollTo(0, 0);
}

// Instant-paint: persist the feed and the Now briefing SEPARATELY.
//
// They are different products with different identities:
//   * feed    = view × hours × language × order  (what the reader is browsing)
//   * briefing = view × product                  (Now: one per view, 3h cadence)
//
// Changing the time window must not fetch, reload or invalidate the briefing, so
// a single combined snapshot (the old behaviour) is wrong by construction. The
// `snap2:` prefix also retires every old snapshot, which stored briefing HTML
// under the feed key and could paint another view's briefing during a switch.
const SNAP_PREFIX = 'snap2:';

function _feedSnapKey(overrides) {
  const view = (overrides && overrides.view !== undefined) ? overrides.view : state.view;
  const hours = (overrides && overrides.hours !== undefined) ? overrides.hours : state.hours;
  const hasFilters = state.q || state.title || state.description || state.language ||
    state.person || state.org || state.location ||
    state.theme || state.domain || state.outlet || state.date_from || state.date_to || state.page > 1;
  if (hasFilters) return null;
  const ord = state.order === 'date' ? 'everything-' + state.sort : 'importance';
  return `${SNAP_PREFIX}feed:${view}|${hours}|${state.en_only ? 1 : 0}|${ord}|coverage|groups`;
}

// Now is view-scoped and product-scoped. No hours, ever.
function _nowSnapKey(view) {
  return `${SNAP_PREFIX}now:${(view === undefined ? state.view : view) || '_all'}`;
}

let _lastBeacon = { key: '', ts: 0 };

function beaconPageview() {
  const key = (state.view || '_all') + '|' + (state.hours || 24);
  const now = Date.now();
  if (key === _lastBeacon.key && now - _lastBeacon.ts < 120000) return;
  _lastBeacon = { key, ts: now };
  const payload = {
    path: location.pathname + location.search,
    view_id: state.view || '',
    hours: parseInt(state.hours) || 0,
    briefing_key: 'now:' + (state.view || '_all'),
    screen_w: screen.width,
    referrer: document.referrer || '',
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || '',
  };
  navigator.sendBeacon('/api/pageview', JSON.stringify(payload));
}

function beaconEvent(event_type) {
  navigator.sendBeacon('/api/pageview', JSON.stringify({
    event_type,
    path: location.pathname + location.search,
    view_id: state.view || '',
    hours: parseInt(state.hours) || 0,
    briefing_key: 'now:' + (state.view || '_all'),
  }));
}

function saveFeedSnapshot() {
  const k = _feedSnapKey(); if (!k) return;
  try {
    localStorage.setItem(k, JSON.stringify({
      ts: Date.now(),
      feed: document.getElementById('articleList').innerHTML,
    }));
  } catch (e) {}
}

function restoreFeedSnapshot() {
  const k = _feedSnapKey(); if (!k) return false;
  try {
    const raw = localStorage.getItem(k); if (!raw) return false;
    const s = JSON.parse(raw);
    if (!s.feed || Date.now() - s.ts > 6 * 3600 * 1000) return false; // skip if stale (>6h)
    const list = document.getElementById('articleList');
    list.innerHTML = s.feed;
    regroupFeed(list);
    list.classList.remove('is-stale');
    list.dataset.snapKey = k;
    return true;
  } catch (e) { return false; }
}

function saveNowSnapshot() {
  const k = _nowSnapKey(); if (!k) return;
  const textEl = document.getElementById('briefingText');
  // Never file one view's HTML under another view's key during a switch.
  if (!textEl || textEl.dataset.key !== `${state.view || ''}|now`) return;
  try {
    const bp = document.getElementById('briefingPanel');
    localStorage.setItem(k, JSON.stringify({
      ts: Date.now(),
      briefing: (textEl || {}).innerHTML || '',
      briefingMeta: (document.getElementById('briefingMeta') || {}).textContent || '',
      briefingFreshness: (document.getElementById('briefingFreshness') || {}).innerHTML || '',
      briefingGeneratedAt: textEl ? (textEl.dataset.generatedAt || '') : '',
      briefingShown: bp ? bp.style.display !== 'none' : false,
    }));
  } catch (e) {}
}

function restoreNowSnapshot() {
  const k = _nowSnapKey(); if (!k) return false;
  try {
    const raw = localStorage.getItem(k); if (!raw) return false;
    const s = JSON.parse(raw);
    if (!s.briefing || Date.now() - s.ts > 6 * 3600 * 1000) return false;
    if (!s.briefingShown) return false;
    document.getElementById('briefingPanel').style.display = '';
    const bt = document.getElementById('briefingText');
    bt.innerHTML = s.briefing;
    bt.dataset.key = `${state.view || ''}|now`;
    bt.dataset.generatedAt = s.briefingGeneratedAt || '';
    document.getElementById('briefingMeta').textContent = s.briefingMeta || '';
    const fr = document.getElementById('briefingFreshness');
    if (fr && s.briefingFreshness) fr.innerHTML = s.briefingFreshness;
    return true;
  } catch (e) { return false; }
}

// Prefetch (view,hours) FEED combos into the snapshot store WITHOUT touching the
// DOM, so hovering a pill (or idling on page load) can make the eventual click
// instant-paint. Never overwrites an already-fresh (<6h) snapshot — a real
// visit's snapshot always wins over a prefetch. Never stores a briefing.
const _prefetchInFlight = new Set();
async function prefetchCombo(view, hours) {
  const zone = state.feedZone;
  const key = _feedSnapKey({ view, hours });
  if (!key || _prefetchInFlight.has(key)) return;
  try {
    const raw = localStorage.getItem(key);
    if (raw) {
      const s = JSON.parse(raw);
      if (s.feed && Date.now() - s.ts < 6 * 3600 * 1000) return; // already fresh
    }
  } catch (e) {}
  _prefetchInFlight.add(key);
  try {
    const params = buildArticleParams(Object.assign({}, state, { view, hours, page: 1 }));
    const resp = await fetch(`/api/articles?${params}`);
    if (!resp.ok) return;
    const data = await resp.json();
    if (!data.articles || !data.articles.length) return;
    localStorage.setItem(key, JSON.stringify({
      ts: Date.now(),
      feed: renderFeed(data.articles, hours, zone),
    }));
  } catch (e) {
    // best-effort background warm — a failure here is invisible to the user
  } finally {
    _prefetchInFlight.delete(key);
  }
}

// Daily Recap is a quiet, inline drawer below Now. Expansion performs only the
// two cache-read GETs; the dated page and archive remain shareable fallbacks.
const _dailyRecapCache = new Map();
let _dailyRecapRequest = null;
let _dailyRecapGeneration = 0;

function _dailyViewKey(view) { return view || '_all'; }
function _dailyArchiveHref(view) {
  return '/daily' + (view ? '?view=' + encodeURIComponent(view) : '');
}
function _previousUTCRecapDate() {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() - 1);
  return d.toISOString().slice(0, 10);
}
function _dailyLocalDateTime(stamp) {
  const d = (typeof _bfTime === 'function') ? _bfTime(stamp) : null;
  if (!d) return stamp ? stamp + ' UTC' : 'time unavailable';
  try {
    return d.toLocaleString(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short',
    });
  } catch (_) {
    return stamp + ' UTC';
  }
}
function _setDailyRecapExpanded(expanded) {
  const toggle = document.getElementById('dailyRecapToggle');
  const panel = document.getElementById('dailyRecapPanel');
  toggle.setAttribute('aria-expanded', String(expanded));
  panel.hidden = !expanded;
}
function _paintDailyRecap(view, entry) {
  if (_dailyViewKey(((typeof state !== 'undefined' && state.view) || '')) !== _dailyViewKey(view)) return;
  const latest = entry.latest;
  const data = entry.data;
  const count = Number(data.article_count == null ? (latest.article_count || 0) : data.article_count);
  const expected = _previousUTCRecapDate();
  const dayLabel = data.recap_date === expected ? 'Previous completed UTC day' : 'Latest available UTC recap';
  document.getElementById('dailyRecapTitle').textContent = `Daily Recap — ${data.recap_date}`;
  document.getElementById('dailyRecapSubtitle').textContent =
    `${dayLabel} · ${count} ${count === 1 ? 'story' : 'stories'}`;
  const full = document.getElementById('dailyRecapFullPage');
  full.href = latest.href;
  full.hidden = false;
  document.getElementById('dailyRecapArchive').href = _dailyArchiveHref(view);
  document.getElementById('dailyRecapPeriod').textContent = `Coverage: ${data.period}`;
  const generated = document.getElementById('dailyRecapGenerated');
  generated.textContent = `Generated ${_dailyLocalDateTime(data.generated_at)}`;
  generated.title = 'Generation time in your browser’s local time zone; coverage and recap date remain UTC';
  const panel = document.getElementById('dailyRecapPanel');
  panel.dataset.view = _dailyViewKey(view);
  document.getElementById('dailyRecapBody').innerHTML =
    linkifyCitations(renderMd(data.briefing), data.sources || []);
}
function updateDailyDrawer() {
  const view = (typeof state !== 'undefined' && state.view) ? state.view : '';
  document.getElementById('dailyRecapArchive').href = _dailyArchiveHref(view);
  const cached = _dailyRecapCache.get(_dailyViewKey(view));
  if (cached) {
    _paintDailyRecap(view, cached);
    return;
  }
  document.getElementById('dailyRecapTitle').textContent =
    `Daily Recap — ${_previousUTCRecapDate()}`;
  document.getElementById('dailyRecapSubtitle').textContent = 'Previous completed UTC day';
}
function resetDailyRecapDrawer() {
  _dailyRecapGeneration++;
  if (_dailyRecapRequest) {
    _dailyRecapRequest.controller.abort();
    _dailyRecapRequest = null;
  }
  _setDailyRecapExpanded(false);
  const panel = document.getElementById('dailyRecapPanel');
  panel.dataset.view = '';
  document.getElementById('dailyRecapFullPage').hidden = true;
  document.getElementById('dailyRecapPeriod').textContent = '';
  document.getElementById('dailyRecapGenerated').textContent = '';
  document.getElementById('dailyRecapBody').innerHTML = '';
  updateDailyDrawer();
}
async function toggleDailyRecap() {
  const toggle = document.getElementById('dailyRecapToggle');
  const expanded = toggle.getAttribute('aria-expanded') !== 'true';
  _setDailyRecapExpanded(expanded);
  if (!expanded) return;
  const view = (typeof state !== 'undefined' && state.view) ? state.view : '';
  const cached = _dailyRecapCache.get(_dailyViewKey(view));
  if (cached) {
    _paintDailyRecap(view, cached);
    return;
  }
  await _loadDailyRecap(view);
}
async function _loadDailyRecap(view) {
  const key = _dailyViewKey(view);
  if (_dailyRecapRequest && _dailyRecapRequest.key === key) return;
  if (_dailyRecapRequest) _dailyRecapRequest.controller.abort();
  const generation = _dailyRecapGeneration;
  const controller = new AbortController();
  _dailyRecapRequest = { key, controller };
  const current = () => generation === _dailyRecapGeneration &&
    _dailyViewKey(((typeof state !== 'undefined' && state.view) || '')) === key;
  const full = document.getElementById('dailyRecapFullPage');
  full.hidden = true;
  document.getElementById('dailyRecapPeriod').textContent = '';
  document.getElementById('dailyRecapGenerated').textContent = '';
  document.getElementById('dailyRecapBody').innerHTML =
    '<p class="daily-recap-status">Loading the latest canonical recap…</p>';
  try {
    const archiveResp = await fetch(
      '/api/daily_archive?limit=1' + (view ? '&view=' + encodeURIComponent(view) : ''),
      { signal: controller.signal });
    const archive = await archiveResp.json();
    if (!current()) return;
    if (!archiveResp.ok) throw new Error(archive.error || 'The Daily archive could not be loaded.');
    if (!archive.recaps || !archive.recaps.length) {
      document.getElementById('dailyRecapSubtitle').textContent =
        'Previous completed UTC day · no recap yet';
      document.getElementById('dailyRecapBody').innerHTML =
        '<p class="daily-recap-status">No canonical Daily Recap exists for this view yet. The archive remains available above.</p>';
      return;
    }
    const latest = archive.recaps[0];
    const params = new URLSearchParams({ date: latest.recap_date });
    if (view) params.set('view', view);
    const resp = await fetch('/api/daily?' + params, { signal: controller.signal });
    const data = await resp.json();
    if (!current()) return;
    if (!resp.ok || !data.briefing) {
      if (resp.status === 404) {
        document.getElementById('dailyRecapSubtitle').textContent =
          'Previous completed UTC day · no recap yet';
        document.getElementById('dailyRecapBody').innerHTML =
          '<p class="daily-recap-status">That recap is not available yet. Browse the archive for other completed UTC days.</p>';
        return;
      }
      throw new Error(data.error || 'Daily Recap is unavailable.');
    }
    const entry = { latest, data };
    _dailyRecapCache.set(key, entry);
    _paintDailyRecap(view, entry);
  } catch (err) {
    if (!current() || err.name === 'AbortError') return;
    full.hidden = true;
    document.getElementById('dailyRecapSubtitle').textContent =
      'Previous completed UTC day · unavailable';
    document.getElementById('dailyRecapBody').innerHTML =
      '<p class="daily-recap-status">Daily Recap could not be loaded. ' +
      esc(err.message || 'A read-only request failed.') +
      ' Collapse and reopen to retry, or use the Archive link above.</p>';
  } finally {
    if (_dailyRecapRequest && _dailyRecapRequest.controller === controller) {
      _dailyRecapRequest = null;
    }
  }
}
function initDailyRecapDrawer() {
  document.getElementById('dailyRecapToggle').addEventListener('click', toggleDailyRecap);
  updateDailyDrawer();
}

// --- Transparency: "how this was made" for the AI briefing -----------------
async function showBriefingInfo() {
  const params = new URLSearchParams();
  if (state.view) params.set('view', state.view);
  params.set('product', 'now');
  let data;
  try {
    const resp = await fetch(`/api/briefing_meta?${params}`);
    data = await resp.json();
    if (!resp.ok) throw new Error(data.error || 'no meta');
  } catch (err) {
    alert('No generation details available yet — open the briefing first. (' + err.message + ')');
    return;
  }
  const m = data.meta || {};
  const age = data.age_s != null ? (data.age_s < 90 ? `${data.age_s}s ago` : `${Math.round(data.age_s / 60)}m ago`) : '?';
  const sources = briefingSourceRows(data.sources);
  const srcRows = sources.map(s =>
    `<tr><td style="text-align:right;color:var(--text-tertiary);padding-right:.5rem;">${esc(String(s.n ?? ''))}</td>` +
    `<td style="padding-right:.5rem;white-space:nowrap;color:var(--accent-brand);">${esc(String(s.n_sources || 1))}&times;</td>` +
    `<td style="padding-right:.5rem;white-space:nowrap;color:var(--text-tertiary);">${esc(String(s.discovery || ''))}` +
    (s.new_coverage_count ? ` +${esc(String(s.new_coverage_count))}` : '') + `</td>` +
    `<td>${renderBriefingSource(s)}</td></tr>`
  ).join('');
  const cont = (m.continuity_titles || []).map(t => `<li>${esc(t)}</li>`).join('');
  const threads = (m.threads_used || []).map(t =>
    `<li><strong>${esc(t.title || '')}</strong> (since ${esc(t.first_seen || '?')}): ${esc(t.summary || '')}</li>`).join('');

  // Editorial selection: an LLM editor picks which candidates the briefing
  // covers, and says why. Showing what it passed over is the point — it is the
  // only place a reader can see the judgement rather than just its result.
  const ed = m.editor_selection || null;
  const titleOf = n => {
    const s = sources.find(x => x.n === n);
    return s ? briefingSourceTitle(s) : `#${n}`;
  };
  const vd = (ed && ed.verdicts) || [];
  const PICKED = ['new', 'material', 'continuing'];
  const SECTION_LABEL = {new: 'newly discovered', material: 'material development', continuing: 'continuing'};
  const chosenRows = vd.filter(v => PICKED.includes(v.verdict)).map(v =>
    `<li><strong>[${v.n}] ${esc(SECTION_LABEL[v.verdict] || v.verdict)}</strong> — ${esc(v.title || titleOf(v.n))}` +
    (v.reason ? `<br><span style="color:var(--text-tertiary);">${esc(v.reason)}</span>` : '') +
    `</li>`).join('');
  const rejectedByGate = ((ed && ed.rejected) || []).map(r =>
    `<li><strong>[${r.n}]</strong> ${esc(r.title || titleOf(r.n))}` +
    `<br><span style="color:var(--text-tertiary);">wanted ${esc(r.wanted)} — blocked: ${esc(r.why)}</span></li>`
  ).join('');
  const rejectedRows = vd.filter(v => v.verdict === 'not_news').map(v =>
    `<li><strong>[${v.n}]</strong> ${esc(v.title || titleOf(v.n))}` +
    (v.reason ? `<br><span style="color:var(--text-tertiary);">not a news article &mdash; ${esc(v.reason)}</span>` : '') +
    `</li>`).join('');
  const judgedNs = new Set(vd.map(v => v.n));
  const passed = sources.filter(s => !s.chosen && !judgedNs.has(s.n));
  const passedRows = passed.map(s =>
    `<li><strong>[${esc(String(s.n ?? ''))}]</strong> ${esc(briefingSourceTitle(s))}</li>`).join('');
  const editorBlock = !ed ? '' : (
    ed.fell_back
      ? `<p style="color:var(--text-tertiary);">The editor call failed, so only deterministically newly-discovered stories were used; no older story could enter “newly discovered” or “material developments”.</p>`
      : `<p><strong>Editorial selection:</strong> ${ed.n_candidates} candidates considered, ${ed.n_chosen} placed in a section.</p>` +
        (chosenRows ? `<details open><summary style="cursor:pointer;">Chosen, and which section (${vd.filter(v => PICKED.includes(v.verdict)).length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${chosenRows}</ul></details>` : '') +
        (rejectedByGate ? `<details><summary style="cursor:pointer;">Temporal gates blocked (${((ed && ed.rejected) || []).length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${rejectedByGate}</ul></details>` : '') +
        (rejectedRows ? `<details><summary style="cursor:pointer;">Rejected as not news (${vd.filter(v => v.verdict === 'not_news').length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${rejectedRows}</ul></details>` : '') +
        (passedRows ? `<details><summary style="cursor:pointer;">Considered but not selected (${passed.length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${passedRows}</ul></details>` : '')
  );

  const modal = document.createElement('div');
  modal.className = 'pill-modal';
  modal.innerHTML = `
    <div class="pill-modal-content" style="max-width:760px;max-height:85vh;overflow-y:auto;">
      <h3>How this briefing was made</h3>
      <div style="font-size:0.82rem;line-height:1.5;">
        <p><strong>Model:</strong> ${esc(m.model || 'unknown (generated before metadata capture)')} ·
           <strong>Generated:</strong> ${esc(data.generated_at || '?')} UTC (${age}) ·
           <strong>Cadence:</strong> ${m.cache_ttl_s ? Math.round(m.cache_ttl_s / 60) + ' min' : '3 h'}</p>
        <p>This is <strong>Now</strong>: one briefing per view, refreshed roughly every three hours. It is
           <strong>not</strong> a summary of the article feed's time window — the feed filter only changes the
           article list below. Candidates are up to ${m.candidate_lookback_h || 72} hours of coverage
           activity, ranked by the feed's Importance score (coverage 0.5 &middot; recency 0.3 &middot; velocity 0.2).
           Each story is assigned to a section by deterministic GDELT crawl times; an editor may only
           choose among the stories its section allows, and the writer's output is validated against
           that assignment before it is stored. ${m.delta_mode === 'since'
             ? `Delta since the previous update's candidate cut-off at ${esc(m.baseline_observed_at || m.baseline_generated_at || '?')} UTC${m.delta_comprehensive ? '' : ' (coverage gaps: not a complete change log)'}.`
             : `As-of view: no usable previous candidate cut-off (${esc(m.asof_reason || 'none')}), so no change is claimed.`}
           This update's candidates were read at ${esc(m.candidate_observed_at || '?')} UTC; that is the cut-off the next update compares against.
           — <a href="/methodology" target="_blank">full methodology</a>.</p>
        ${editorBlock}
        ${cont ? `<details><summary style="cursor:pointer;">Continuity: stories the previous briefing covered (${(m.continuity_titles || []).length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${cont}</ul></details>` : ''}
        ${threads ? `<details><summary style="cursor:pointer;">Ongoing story threads it was tracking (${(m.threads_used || []).length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${threads}</ul></details>` : ''}
        <details><summary style="cursor:pointer;">All ${sources.length} candidate events (citation numbering)</summary>
          <div style="max-height:220px;overflow-y:auto;margin:.4rem 0;"><table style="font-size:0.78rem;border-collapse:collapse;">${srcRows}</table></div>
        </details>
        ${m.prompt ? `<details><summary style="cursor:pointer;"><strong>The verbatim prompt</strong> (exactly what the model received)</summary>
          <pre style="white-space:pre-wrap;font-size:0.72rem;max-height:300px;overflow-y:auto;background:var(--bg,rgba(127,127,127,.08));padding:.6rem;border-radius:6px;">${esc(m.prompt)}</pre>
        </details>` : '<p style="color:var(--text-tertiary);">Prompt not stored for this briefing (generated before metadata capture) — refresh the briefing to capture it.</p>'}
      </div>
      <div class="pill-modal-actions">
        <button class="btn-cancel" onclick="this.closest('.pill-modal').remove()">Close</button>
      </div>
    </div>`;
  modal.addEventListener('click', (e) => { if (e.target === modal) modal.remove(); });
  document.body.appendChild(modal);
}

// Transparency: plain-words explanation of the Importance ordering.
function showSortInfo(ev) {
  ev.stopPropagation();
  const tip = document.createElement('div');
  tip.className = 'pill-modal';
  tip.innerHTML = `
    <div class="pill-modal-content" style="max-width:460px;">
      <h3>How Top stories works</h3>
      <div style="font-size:0.84rem;line-height:1.55;">
        <p>Events are scored relative to others in your view and time window.</p>
        <ul style="margin:0 0 .6rem 1.1rem;">
          <li><strong>Coverage (50%)</strong> — estimated original reports, or article count when unavailable</li>
          <li><strong>Recency (30%)</strong> — newer events score higher (12h decay)</li>
          <li><strong>Velocity (20%)</strong> — how fast coverage is growing</li>
        </ul>
        <p>Everything lists individual articles by crawl time. Search and article
           filters use this order.
           <a href="/methodology" target="_blank">Full methodology &rarr;</a></p>
      </div>
      <div class="pill-modal-actions">
        <button class="btn-cancel" onclick="this.closest('.pill-modal').remove()">Close</button>
      </div>
    </div>`;
  tip.addEventListener('click', (e) => { if (e.target === tip) tip.remove(); });
  document.body.appendChild(tip);
}

// Skeleton placeholder cards shown while a different view/window loads —
// honest "new content coming" instead of another view's stale articles.
function skeletonCards(n = 8) {
  const card =
    '<li class="skeleton-card" aria-hidden="true">' +
      '<div class="skel-block skel-thumb"></div>' +
      '<div class="skel-lines">' +
        '<div class="skel-block skel-line w85"></div>' +
        '<div class="skel-block skel-line w55"></div>' +
        '<div class="skel-block skel-line thin w95"></div>' +
        '<div class="skel-block skel-line thin w70"></div>' +
        '<div class="skel-block skel-line thin w35"></div>' +
      '</div>' +
    '</li>';
  return card.repeat(n);
}

// Build /api/articles query params from a state-like object. Shared by
// fetchArticles (full state) and prefetchCombo (a minimal {view,hours}
// override layered on the current state) so the two never drift apart.
function buildArticleParams(s) {
  const params = new URLSearchParams();
  if (s.hours) params.set('hours', s.hours);
  if (s.view) params.set('view', s.view);
  if (s.match_types && s.match_types.length) {
    params.set('match_types', s.match_types.join(','));
  }
  if (s.q) params.set('q', s.q);
  if (s.title) params.set('title', s.title);
  if (s.description) params.set('description', s.description);
  if (s.person) params.set('person', s.person);
  if (s.org) params.set('org', s.org);
  if (s.location) params.set('location', s.location);
  if (s.theme) params.set('theme', s.theme);
  if (s.domain) params.set('domain', s.domain);
  if (s.outlet) params.set('outlet', s.outlet);
  if (s.language) params.set('language', s.language);
  params.set('en_only', s.en_only ? '1' : '0');
  if (s.date_from) params.set('date_from', s.date_from);
  if (s.date_to) params.set('date_to', s.date_to);
  // Importance is the backend default → send nothing so the key matches the
  // pre-warmed feed. Only the explicit date order (and its direction) is sent.
  if (s.order === 'date' || requiresDateOrder(s)) {
    params.set('order', 'date');
    params.set('rollup', '0');
    if (s.sort && s.sort !== 'newest') params.set('sort', s.sort);
  }
  params.set('page', s.page || 1);
  params.set('per_page', 50);
  return params;
}

function requiresDateOrder(s) {
  // Mirrors the backend's _IMP_FALLBACK_FILTERS.
  return ['q', 'title', 'description', 'person', 'org', 'location', 'theme',
          'domain', 'outlet', 'language'].some(key => s[key]?.trim());
}

function _viewLabel() {
  return state.view && viewsById[state.view] ? viewsById[state.view].name : 'All topics';
}

async function fetchArticles() {
  if (onlyStarred && state.view && !starredTopics.has(state.view)) showTopics(false);
  refreshTopicActivity();
  document.getElementById('selectedRegion').textContent =
    exactUtc(state.date_from) && exactUtc(state.date_to) ? regionLabel(state.date_from, state.date_to) : '';
  syncFeedMode();
  renderActiveFilters();

  // --- Switch-aware loading state. Runs BEFORE the briefing kicks off so a
  // snapshot paint can restore the matching briefing too. Three cases:
  //   1. snapshot exists for the target combo  -> instant-paint, quiet refresh
  //   2. different combo, no snapshot          -> skeleton cards
  //   3. same combo (filters/auto-refresh)     -> keep content, dim as stale
  const list = document.getElementById('articleList');
  const snapKey = _feedSnapKey(); // non-null only for clean page-1 views
  const effKey = snapKey || `filtered:${state.view}|${state.hours}`;
  const prevKey = list.dataset.snapKey || '';
  let painted = false;
  if (snapKey && snapKey !== prevKey) painted = restoreFeedSnapshot();
  if (!painted) {
    if (effKey !== prevKey || !list.querySelector('li.article')) {
      list.classList.remove('is-stale');
      list.innerHTML = skeletonCards();
      list.classList.add('anim-next'); // animate the next real render in
    } else {
      list.classList.add('is-stale');
    }
  }
  list.dataset.snapKey = effKey;

  // The briefing is NOT re-fetched here: it is a view-scoped product, not a
  // function of the feed time window.

  const params = buildArticleParams(state);

  if (currentFetchController) {
    try { currentFetchController.abort(); } catch (_) {}
  }
  if (currentFetchTimer) {
    clearInterval(currentFetchTimer);
    currentFetchTimer = null;
  }

  const myGen = ++currentFetchGen;
  const controller = new AbortController();
  currentFetchController = controller;
  const hardTimeout = setTimeout(() => {
    try { controller.abort('client-timeout'); } catch (_) {}
  }, 45000);

  const fetchStart = performance.now();
  document.body.classList.add('fetching');
  document.getElementById('topProgress').classList.add('active');
  // Elapsed feedback lives in the results-meta line (works alongside skeletons
  // and kept-visible content alike).
  const resultsMetaEl = document.getElementById('resultsMeta');
  currentFetchTimer = setInterval(() => {
    if (myGen !== currentFetchGen) { clearInterval(currentFetchTimer); return; }
    const s = ((performance.now() - fetchStart) / 1000).toFixed(1);
    if (resultsMetaEl) resultsMetaEl.textContent = `Loading… ${s}s${s > 5 ? ' — still working' : ''}`;
  }, 100);
  const finishLoading = () => {
    if (myGen !== currentFetchGen) return; // superseded, leave UI alone
    if (currentFetchTimer) { clearInterval(currentFetchTimer); currentFetchTimer = null; }
    clearTimeout(hardTimeout);
    document.body.classList.remove('fetching');
    document.getElementById('topProgress').classList.remove('active');
    list.classList.remove('is-stale');
    if (resultsMetaEl && /^Loading…/.test(resultsMetaEl.textContent)) resultsMetaEl.textContent = '';
    if (currentFetchController === controller) currentFetchController = null;
  };

  try {
    const resp = await fetch(`/api/articles?${params}`, { signal: controller.signal });
    if (myGen !== currentFetchGen) return; // a newer fetch has started; drop
    if (!resp.ok) {
      const body = await resp.text();
      throw new Error(`server returned ${resp.status} (${body.slice(0, 80)})`);
    }
    const data = await resp.json();
    if (myGen !== currentFetchGen) return;

    const meta = document.getElementById('resultsMeta');

    if (data.error) {
      openSourceArticles();
      meta.textContent = '';
      list.innerHTML = `<li class="loading">${data.error}<br><small>The dashboard will populate once the backfill finishes. Refresh in a minute.</small></li>`;
      document.getElementById('pagination').innerHTML = '';
      finishLoading();
      return;
    }

    meta.textContent = `${_viewLabel()} \u00b7 ${data.total.toLocaleString()} articles`;
    updateSourceSummary(data.total);

    if (data.articles.length === 0) {
      openSourceArticles();
      // Only widen an implicit window. A shared or selected window is exact.
      const curH = parseInt(state.hours, 10);
      const li = TIME_LADDER.indexOf(curH);
      const implicitWindow = !new URLSearchParams(location.search).has('hours') || window.__widenFrom != null;
      if (implicitWindow && !requiresDateOrder(state) && data.total === 0 &&
          !state.date_from && !state.date_to && li > -1 && li < TIME_LADDER.length - 1) {
        if (window.__widenFrom == null) window.__widenFrom = curH;
        state.hours = String(TIME_LADDER[li + 1]);
        document.querySelectorAll('.time-pill').forEach(p => p.classList.toggle('active', p.dataset.hours === state.hours));
        updateUrl(true);
        finishLoading();
        fetchArticles();
        return;
      }
      window.__widenFrom = null;
      // Check if the date range is (partly) outside the data window
      let hint = '';
      if (dataWindow.earliest && dataWindow.latest) {
        const outsideBefore = state.date_from && state.date_from < dataWindow.earliest;
        const outsideAfter = state.date_to && state.date_to > dataWindow.latest;
        if (outsideBefore || outsideAfter) {
          hint = `<br><small>Your date range is outside the available data window (${dataWindow.earliest} to ${dataWindow.latest}). The pipeline keeps a rolling 60 days.</small>`;
        }
      }
      list.innerHTML = `<li class="loading">No articles match these filters.${hint}</li>`;
    } else {
      let noticeHtml = '';
      if (window.__widenFrom != null && String(window.__widenFrom) !== String(state.hours)) {
        noticeHtml = `<li class="feed-notice">No articles in the last ${hoursLabel(window.__widenFrom)} — showing the last ${hoursLabel(parseInt(state.hours, 10))}.</li>`;
      }
      window.__widenFrom = null;
      list.innerHTML = noticeHtml + renderFeed(data.articles, state.hours, state.feedZone);
      if (list.classList.contains('anim-next')) {
        list.classList.remove('anim-next');
        list.classList.add('anim-in'); // staggered card entrance (CSS)
        setTimeout(() => list.classList.remove('anim-in'), 700);
      }
      if (window.perfMark) {
        window.perfMark('feed_ms', performance.now() - fetchStart);
        if (!window.__ttaSent) { window.__ttaSent = true; window.perfMark('time_to_articles', performance.now()); }
      }
      saveFeedSnapshot();
    }

    renderPagination(data);
    beaconPageview();
  } catch (err) {
    if (myGen !== currentFetchGen) return; // a newer fetch superseded us
    // If content is already on screen (SSR first paint or a kept snapshot),
    // a failed refresh must not wipe it — keep it and report in the meta line.
    const hasContent = !!list.querySelector('li.article');
    if (err.name === 'AbortError') {
      // Either client-timeout or user action. If it was us hitting 45s, show
      // an actionable message; if user triggered another fetch, they'll see
      // the new spinner so we don't need to render anything here.
      if (currentFetchController === controller) {
        if (hasContent) {
          const meta = document.getElementById('resultsMeta');
          if (meta) meta.textContent = 'Refresh timed out — showing the last loaded articles.';
        } else {
          list.innerHTML = `<li class="loading">Request timed out after 45s — the backend is overloaded or the query is hung.<br><small>Try a narrower time window (1h or 6h), or wait a minute and retry.</small></li>`;
        }
      }
    } else if (hasContent) {
      const meta = document.getElementById('resultsMeta');
      if (meta) meta.textContent = 'Refresh failed — showing the last loaded articles.';
    } else {
      openSourceArticles();
      list.innerHTML = `<li class="loading">Error loading articles: ${err.message}<br><small>The backend may be restarting. Try again in a few seconds.</small></li>`;
    }
  } finally {
    finishLoading();
  }
}

function compact(n) {
  if (n == null) return '…';
  if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return n.toString();
}

async function fetchStats() {
  try {
    const resp = await fetch('/api/stats');
    const data = await resp.json();
    if (data.error) {
      document.getElementById('stats').innerHTML = `<span>backfill in progress — loading initial 60 days of data</span>`;
      return;
    }
    document.getElementById('stats').innerHTML =
      `<span>${data.total_articles.toLocaleString()} articles</span>` +
      `<span>${data.sources.toLocaleString()} sources</span>` +
      `<span>window: ${data.earliest_display} → ${data.latest_display}</span>` +
      `<span>latest: ${data.latest_ago}</span>`;

    // Source tab counts removed — unified feed

    // Constrain date pickers to the actual data window
    if (data.earliest_date && data.latest_date) {
      const df = document.getElementById('dateFrom');
      const dt = document.getElementById('dateTo');
      df.min = data.earliest_date;
      df.max = data.latest_date;
      dt.min = data.earliest_date;
      dt.max = data.latest_date;
      dataWindow.earliest = data.earliest_date;
      dataWindow.latest = data.latest_date;
    }
  } catch (err) {
    document.getElementById('stats').textContent = 'stats unavailable';
  }
}

async function fetchGalFacets() {
  try {
    const resp = await fetch('/api/gal_facets');
    const data = await resp.json();
    if (data.error) return;
    const sel = document.getElementById('languageSelect');
    if (!sel) return;
    const current = state.language;
    sel.innerHTML = '<option value="">any</option>' +
      (data.languages || []).map(l =>
        `<option value="${l.code}">${l.name} (${compact(l.count)})</option>`
      ).join('');
    if (current) sel.value = current;
  } catch (_) { /* non-fatal */ }
}

const STAR_KEY = 'gdelt-starred-topics';
function readStars() {
  try {
    const stored = JSON.parse(localStorage.getItem(STAR_KEY));
    if (Array.isArray(stored)) return new Set(stored.filter(id => typeof id === 'string'));
  } catch (_) { /* Storage may be disabled. */ }
  return new Set();
}
const starredTopics = readStars();
let onlyStarred = starredTopics.size > 0;

function showTopics(starred) {
  const choices = Array.from(document.querySelectorAll('.topic-choice'));
  const hasStars = choices.some(el => starredTopics.has(el.dataset.topic));
  onlyStarred = starred && hasStars;
  document.getElementById('myTopics').disabled = !hasStars;
  document.getElementById('myTopics').setAttribute('aria-pressed', String(onlyStarred));
  document.getElementById('allTopics').setAttribute('aria-pressed', String(!onlyStarred));
  for (const el of choices) {
    const saved = starredTopics.has(el.dataset.topic);
    el.hidden = onlyStarred && !saved;
    const star = el.querySelector('.topic-star');
    star.textContent = saved ? '★' : '☆';
    star.setAttribute('aria-pressed', String(saved));
  }
  for (const row of document.querySelectorAll('#viewsBar .topic-row')) {
    row.hidden = !row.querySelector('.topic-choice:not([hidden])');
  }
}

function topicChoice(view, button) {
  const choice = document.createElement('span');
  choice.className = 'topic-choice';
  choice.dataset.topic = view.id;
  const star = document.createElement('button');
  star.className = 'topic-star';
  star.title = 'Star ' + view.name;
  star.setAttribute('aria-label', star.title);
  star.addEventListener('click', () => {
    if (starredTopics.has(view.id)) starredTopics.delete(view.id);
    else starredTopics.add(view.id);
    try { localStorage.setItem(STAR_KEY, JSON.stringify([...starredTopics])); } catch (_) {}
    showTopics(onlyStarred);
  });
  const signal = document.createElement('span');
  signal.className = 'topic-signal';
  button.appendChild(signal);
  choice.appendChild(button);
  choice.appendChild(star);
  return choice;
}

document.getElementById('myTopics').addEventListener('click', () => showTopics(true));
document.getElementById('allTopics').addEventListener('click', () => showTopics(false));

function regionLabel(from, to) {
  const fmt = value => value.slice(0, 19).replace('T', ' ');
  return fmt(from) + ' – ' + fmt(to) + ' UTC';
}

function selectRegion(view, from, to) {
  const changed = state.view !== view;
  Object.assign(state, { view, hours: '', date_from: from, date_to: to, page: 1 });
  document.getElementById('dateFrom').value = from.slice(0, 10);
  document.getElementById('dateTo').value = to.slice(0, 10);
  document.querySelectorAll('.time-pill').forEach(pill => pill.classList.remove('active'));
  document.querySelectorAll('.view-pill').forEach(pill =>
    pill.classList.toggle('active', pill.dataset.viewId === view));
  updateMoreFiltersDot();
  updateUrl();
  if (changed) {
    renderMatchProfile();
    resetDailyRecapDrawer();
    if (typeof fetchBriefing === 'function') fetchBriefing();
  }
  fetchArticles();
  document.getElementById('timePills').scrollIntoView({ block: 'nearest' });
}

function drawTopicVolume(choice, start, hourly) {
  const view = choice.dataset.topic;
  const name = viewsById[view].name;
  let chart = choice.querySelector('.topic-sparkline');
  if (!chart) {
    chart = document.getElementById('topicSparkline').content.firstElementChild.cloneNode(true);
    chart.setAttribute('aria-label', name + ' articles per hour, past seven days');
    choice.appendChild(chart);
  }
  if (chart.dataset.start === start) return;
  chart.dataset.start = start;
  const canvas = chart.querySelector('canvas');
  const ctx = canvas.getContext('2d');
  const peak = Math.max(1, ...hourly);
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = getComputedStyle(chart).color;
  hourly.forEach((count, hour) => {
    const height = count ? Math.max(1, Math.round(count / peak * (canvas.height - 4))) : 0;
    ctx.fillRect(hour * 2, canvas.height - height, 2, height);
  });

  // Give each 24-hour region a native keyboard and pointer target.
  const iso = ms => new Date(ms).toISOString().replace('.000Z', 'Z');
  const buttons = chart.querySelectorAll('button');
  for (let day = 0; day < 7; day++) {
    const offset = Date.parse(start) + day * 86400000;
    const from = iso(offset);
    const to = iso(offset + 86400000 - 1000);
    const total = hourly.slice(day * 24, (day + 1) * 24).reduce((a, b) => a + b, 0);
    const button = buttons[day] || document.createElement('button');
    button.title = name + ' · ' + total + ' articles · ' + regionLabel(from, to);
    button.setAttribute('aria-label', button.title);
    button.onclick = () => selectRegion(view, from, to);
    if (!button.parentNode) chart.appendChild(button);
  }
}

let activityWindow = '';
async function refreshTopicActivity(force = false) {
  const choices = document.querySelectorAll('.topic-choice');
  if (!choices.length) return;
  const params = new URLSearchParams();
  for (const key of ['hours', 'date_from', 'date_to']) {
    if (state[key]) params.set(key, state[key]);
  }
  params.set('hourly', '1');
  const query = params.toString();
  if (!force && activityWindow === query) return;
  if (activityWindow !== query) {
    choices.forEach(el => { el.querySelector('.topic-signal').textContent = ''; });
  }
  activityWindow = query;
  try {
    const resp = await fetch('/api/topic_activity?' + query);
    if (!resp.ok) throw new Error('Activity unavailable');
    const data = await resp.json();
    if (activityWindow !== query) return;
    for (const el of choices) {
      const item = data.topics[el.dataset.topic];
      if (!item) continue;
      const signal = el.querySelector('.topic-signal');
      const trend = item.trend;
      const arrow = trend > 1 ? '↑' : trend < 1 ? '↓' : '→';
      const ratio = trend === null ? (item.recent ? 'new' : '—') : arrow + trend + '×';
      signal.textContent = item.count.toLocaleString() + ' ' + ratio;
      signal.title = 'Tagged articles in this window · Last 3h vs previous 24h average · ' +
        new Date(data.generated_at).toLocaleString();
      if (item.hourly) drawTopicVolume(el, data.hourly_start, item.hourly);
    }
  } catch (_) {
    if (activityWindow === query) activityWindow = '';
  }
}

async function fetchViews() {
  try {
    const resp = await fetch('/api/views');
    const data = await resp.json();
    const bar = document.getElementById('viewsBar');
    bar.innerHTML = '';
    const GROUP_ORDER = ["Technology & AI", "Security", "Health & Science", "World & Economy"];
    const groups = {};
    (data.views || []).forEach(v => {
      const g = v.group || 'Other';
      if (!groups[g]) groups[g] = [];
      groups[g].push(v);
      viewsById[v.id] = v;
    });
    const orderedGroups = [
      ...GROUP_ORDER.filter(g => groups[g]),
      ...Object.keys(groups).filter(g => !GROUP_ORDER.includes(g)),
    ];
    for (const group of orderedGroups) {
      const pills = groups[group];
      if (!pills || !pills.length) continue;
      const row = document.createElement('div');
      row.className = 'pill-row topic-row';
      const rowLabel = document.createElement('div');
      rowLabel.className = 'pill-row-label';
      rowLabel.textContent = group;
      row.appendChild(rowLabel);
      const rowPills = document.createElement('div');
      rowPills.className = 'pill-row-pills';
      for (const v of pills) {
      const btn = document.createElement('button');
      btn.className = 'view-pill' + (state.view === v.id ? ' active' : '');
      btn.textContent = v.name;
      if (v.description) btn.dataset.tip = v.description;
      btn.dataset.viewId = v.id;

      btn.addEventListener('pointerenter', () => {
        if (state.view === v.id) return;
        prefetchCombo(v.id, state.hours);
      });

      btn.addEventListener('click', () => {
        if (state.view === v.id) {
          state.view = '';
          state.match_types = ['legal'];
          hideFdaPanel();
        } else {
          state.view = v.id;
          if (Array.isArray(v.available_match_types) && v.available_match_types.length) {
            const currentSet = new Set(state.match_types);
            const matchesAny = v.available_match_types.some(p =>
              p.match_types.length === currentSet.size &&
              p.match_types.every(t => currentSet.has(t))
            );
            if (!matchesAny && Array.isArray(v.default_match_types)) {
              state.match_types = [...v.default_match_types];
            }
          }
        }
        state.page = 1;
        document.querySelectorAll('.view-pill').forEach(p => {
          p.classList.toggle('active', p.dataset.viewId === state.view);
        });
        renderMatchProfile();
        resetDailyRecapDrawer();
        updateUrl();
        window.scrollTo({ top: 0 });
        fetchArticles();
        if (typeof fetchBriefing === 'function') fetchBriefing();
      });
      if (v.custom) {
        const badge = document.createElement('span');
        badge.className = 'pill-badge-custom';
        badge.textContent = v.job_status === 'completed' ? 'custom' : v.job_status || 'building...';
        btn.appendChild(badge);

        const delBtn = document.createElement('button');
        delBtn.className = 'pill-delete-btn';
        delBtn.textContent = '\u00d7';
        delBtn.title = 'Delete this pill';
        delBtn.addEventListener('click', async (e) => {
          e.stopPropagation();
          if (!confirm(`Delete "${v.name}"? This removes all matched articles.`)) return;
          await fetch(`/api/pills/${v.pill_id}`, {
            method: 'DELETE',
            headers: {'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || ''},
          });
          fetchViews();
          if (state.view === v.id) {
            state.view = '';
            updateUrl();
            resetDailyRecapDrawer();
            fetchArticles();
            if (typeof fetchBriefing === 'function') fetchBriefing();
          }
        });
        btn.appendChild(delBtn);
      }
      rowPills.appendChild(topicChoice(v, btn));
      }
      row.appendChild(rowPills);
      bar.appendChild(row);
    }

    if (data.authenticated) {
      const newRow = document.createElement('div');
      newRow.className = 'pill-row';
      const nl = document.createElement('div');
      nl.className = 'pill-row-label';
      newRow.appendChild(nl);
      const nw = document.createElement('div');
      nw.className = 'pill-row-pills';
      const newBtn = document.createElement('button');
      newBtn.className = 'new-pill-btn';
      newBtn.textContent = '+ New';
      newBtn.title = 'Create a custom monitoring pill';
      newBtn.addEventListener('click', showNewPillModal);
      nw.appendChild(newBtn);
      newRow.appendChild(nw);
      bar.appendChild(newRow);
    }

    showTopics(onlyStarred && (!state.view || starredTopics.has(state.view)));
    refreshTopicActivity(true);

    // A cached shell may describe another URL. Resolve the requested pill
    // against the current reader's views as soon as they are available.
    const requested = (new URLSearchParams(location.search).get('view') || '').trim();
    if (!state.view && viewsById[requested]) {
      state.view = requested;
      document.querySelectorAll('.view-pill').forEach(pill =>
        pill.classList.toggle('active', pill.dataset.viewId === state.view));
      resetDailyRecapDrawer();
      fetchArticles();
      if (typeof fetchBriefing === 'function') fetchBriefing();
    }

    syncTopicRss();
    // After the pills are in the DOM, render the profile toggle for
    // whichever view is currently active (from URL/localStorage restore).
    renderMatchProfile();

    // Render auth nav links based on login state from /api/views response
    const navAuth = document.getElementById('navAuth');
    if (data.authenticated && data.user) {
      navAuth.innerHTML =
        `<a href="/portal" style="color:var(--text-secondary);text-decoration:none;">My Pills</a>` +
        ` <a href="/account" style="color:var(--text-secondary);text-decoration:none;">Account</a>` +
        (data.user.is_admin ? ` <a href="/admin/users" style="color:var(--text-secondary);text-decoration:none;">Admin</a>` : '') +
        '<form method="post" action="/logout" style="display:inline">' +
        '<input type="hidden" name="csrf_token"><button type="submit">Logout</button></form>';
      navAuth.querySelector('[name="csrf_token"]').value =
        document.querySelector('meta[name="csrf-token"]')?.content || '';
      navAuth.querySelector('button').textContent = `Logout (${data.user.display_name})`;
    } else {
      navAuth.innerHTML = '';
    }
  } catch (err) {
    document.getElementById('viewsBar').innerHTML = '';
  }
}

// --- Pill info modal ---
async function showPillInfo(viewId) {
  try {
    const resp = await fetch(`/api/pill_info/${viewId}`);
    const info = await resp.json();
    let html = `<button class="pill-info-close" onclick="this.closest('.pill-info-modal').remove()">&times;</button>`;
    html += `<h3>${info.name || viewId}</h3>`;
    html += `<p style="color:var(--text-secondary);font-size:0.78rem;">${info.description || ''}</p>`;
    if (info.judge_criteria) {
      html += `<strong>How articles get in:</strong>` +
        `<p style="font-size:0.76rem;color:var(--text-secondary);margin:0.3rem 0;">` +
        `Candidate articles (matched by the keywords below${info.candidate_source ? ', or by ' + esc(info.candidate_source) : ', or by semantic similarity'}) ` +
        `are each read by an AI judge (${esc(info.judge_model || 'LLM')}) and only included if they match this definition` +
        `${info.judge_strict ? ' <em>(strict — borderline matches are rejected)</em>' : ''}:</p>` +
        `<blockquote style="font-size:0.76rem;color:var(--text-secondary);border-left:2px solid var(--accent-brand);margin:0.3rem 0;padding-left:0.6rem;">${esc(info.judge_criteria)}</blockquote>`;
      if (info.neg_criteria) {
        html += `<p style="font-size:0.72rem;color:var(--text-tertiary);margin:0.3rem 0;">Explicitly excluded: ${esc(info.neg_criteria)}</p>`;
      }
    }
    if (info.keywords && info.keywords.length) {
      html += `<strong>Nomination keywords (${info.keywords.length}):</strong><div class="kw-list">`;
      html += info.keywords.map(k => `<span class="kw-tag">${k}</span>`).join('');
      html += `</div>`;
    }
    if (info.gkg_theme_prefixes && info.gkg_theme_prefixes.length) {
      html += `<strong>GKG Theme Prefixes:</strong><div class="kw-list">`;
      html += info.gkg_theme_prefixes.map(t => `<span class="kw-tag">${t}</span>`).join('');
      html += `</div>`;
    }
    if (info.sample_companies) {
      html += `<strong>Top Companies (${info.total_companies} total):</strong><div class="kw-list">`;
      html += info.sample_companies.map(c => `<span class="kw-tag">${c}</span>`).join('');
      html += `</div>`;
    }
    if (info.scan_description) {
      html += `<p style="font-size:0.72rem;color:var(--text-tertiary);margin-top:0.5rem;">Scans article title + description</p>`;
    }
    const modal = document.createElement('div');
    modal.className = 'pill-info-modal';
    modal.innerHTML = `<div class="pill-info-content">${html}</div>`;
    modal.addEventListener('click', (e) => { if (e.target === modal) modal.remove(); });
    document.body.appendChild(modal);
  } catch (err) {
    console.error('pill info error:', err);
  }
}

// --- New pill modal ---
function showNewPillModal() {
  const modal = document.createElement('div');
  modal.className = 'pill-modal';
  modal.innerHTML = `
    <div class="pill-modal-content">
      <h3>Create Custom Pill</h3>
      <div class="pill-mode-toggle" style="display:flex;gap:0.4rem;margin-bottom:0.7rem;">
        <button type="button" id="pillModeSem" class="profile-seg active" onclick="setPillMode('semantic')">Describe it</button>
        <button type="button" id="pillModeKw" class="profile-seg" onclick="setPillMode('keyword')">Keywords</button>
      </div>
      <label>Pill name</label>
      <input type="text" id="newPillName" placeholder="e.g. GLP-1 & Obesity Medicine" maxlength="100">

      <div id="pillSemFields">
        <label>Describe the topic</label>
        <textarea id="newPillDesc" maxlength="2000" placeholder="News about GLP-1 drugs, weight-loss medications, and obesity medicine — approvals, trials, insurance coverage, makers like Novo Nordisk and Eli Lilly."></textarea>
        <div class="hint">Articles are matched by meaning, not exact words. 1-3 sentences works best.</div>
        <label>Match strictness</label>
        <select id="newPillStrict">
          <option value="0.48">Broad — more articles, more noise</option>
          <option value="0.55" selected>Balanced</option>
          <option value="0.65">Strict — fewer, highly on-topic</option>
        </select>
        <button type="button" class="btn-cancel" style="margin-top:0.5rem;" onclick="previewPill()">Preview matches</button>
        <div id="pillPreview" style="max-height:180px;overflow-y:auto;font-size:0.78rem;margin-top:0.4rem;"></div>
      </div>

      <div id="pillKwFields" style="display:none;">
        <label>Keywords</label>
        <textarea id="newPillKeywords" placeholder="chip, semiconductor, TSMC, fab, wafer, silicon"></textarea>
        <div class="hint">Comma-separated. Min 2, max 200. Articles matching any keyword will be shown.</div>
        <label style="display:flex;align-items:center;gap:0.4rem;margin-top:0.6rem;text-transform:none;letter-spacing:0;">
          <input type="checkbox" id="newPillScanDesc" checked> Also scan article descriptions (recommended)
        </label>
      </div>

      <div class="pill-modal-actions">
        <button class="btn-cancel" onclick="this.closest('.pill-modal').remove()">Cancel</button>
        <button class="btn-create" onclick="createPill()">Create</button>
      </div>
      <div id="newPillError" style="color:var(--tone-neg);font-size:0.78rem;margin-top:0.5rem;"></div>
    </div>
  `;
  modal.addEventListener('click', (e) => { if (e.target === modal) modal.remove(); });
  document.body.appendChild(modal);
}

function setPillMode(mode) {
  window.__pillMode = mode;
  document.getElementById('pillSemFields').style.display = mode === 'semantic' ? '' : 'none';
  document.getElementById('pillKwFields').style.display = mode === 'keyword' ? '' : 'none';
  document.getElementById('pillModeSem').classList.toggle('active', mode === 'semantic');
  document.getElementById('pillModeKw').classList.toggle('active', mode === 'keyword');
}

// Live preview via the existing semantic-search endpoint — shows what the
// description would match BEFORE creating the pill.
async function previewPill() {
  const desc = document.getElementById('newPillDesc').value.trim();
  const box = document.getElementById('pillPreview');
  if (desc.length < 10) { box.textContent = 'Describe the topic first (10+ chars).'; return; }
  box.textContent = 'Searching…';
  try {
    const resp = await fetch(`/api/semantic_search?q=${encodeURIComponent(desc)}&per_page=10&hours=168`);
    const data = await resp.json();
    const arts = data.articles || [];
    if (!arts.length) { box.textContent = 'No matches in the last week — try a broader description.'; return; }
    box.innerHTML = arts.map(a =>
      `<div style="padding:0.25rem 0;border-top:1px solid var(--border);">${esc(a.title || a.url)}</div>`
    ).join('');
  } catch (err) {
    box.textContent = 'Preview failed: ' + err.message;
  }
}

async function createPill() {
  const name = document.getElementById('newPillName').value.trim();
  const errEl = document.getElementById('newPillError');
  if (!name) { errEl.textContent = 'Name required.'; return; }

  const mode = window.__pillMode || 'semantic';
  let body;
  if (mode === 'semantic') {
    const description = document.getElementById('newPillDesc').value.trim();
    if (description.length < 10) { errEl.textContent = 'Description required (10+ chars).'; return; }
    body = {
      name, pill_type: 'semantic', description,
      similarity_threshold: parseFloat(document.getElementById('newPillStrict').value),
    };
  } else {
    const keywords = document.getElementById('newPillKeywords').value.trim();
    if (!keywords) { errEl.textContent = 'Keywords required.'; return; }
    body = { name, keywords, scan_description: document.getElementById('newPillScanDesc').checked };
  }

  try {
    const resp = await fetch('/api/pills', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '',
      },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok) { errEl.textContent = data.error || 'Failed'; return; }
    document.querySelector('.pill-modal').remove();
    fetchViews();
  } catch (err) {
    errEl.textContent = 'Network error: ' + err.message;
  }
}

// --- Sticky slim toolbar: appears once the filter stack scrolls away -------
(function initStickyBar() {
  const bar = document.getElementById('stickyBar');
  if (!bar) return;
  const chips = bar.querySelectorAll('#stickyChips button');
  const topicBtn = document.getElementById('stickyTopic');
  const metaEl = document.getElementById('stickyMeta');

  function sync() {
    chips.forEach(c => c.classList.toggle('active', c.dataset.hours === String(state.hours)));
    const v = state.view && viewsById[state.view];
    topicBtn.textContent = '↑ ' + (v ? v.name : 'All topics');
    const meta = document.getElementById('resultsMeta');
    metaEl.textContent = meta && /articles/.test(meta.textContent) ? meta.textContent : '';
  }

  // Sticky chips drive the real time pills so every side effect stays in one place.
  function exactUtc(value) {
  return /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value) && Number.isFinite(Date.parse(value));
}

window.addEventListener('popstate', sync);
  chips.forEach(c => c.addEventListener('click', () => {
    const real = document.querySelector(`.time-pill[data-hours="${c.dataset.hours}"]`);
    if (real) real.click();
    sync();
  }));

  let shown = false, ticking = false;
  const threshold = () => {
    const el = document.getElementById('mainFilters');
    return el ? el.offsetTop + el.offsetHeight : 600;
  };
  addEventListener('scroll', () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      ticking = false;
      const want = window.scrollY > threshold();
      if (want !== shown) {
        shown = want;
        bar.classList.toggle('visible', shown);
        bar.setAttribute('aria-hidden', shown ? 'false' : 'true');
        if (shown) sync();
      } else if (shown) {
        sync();
      }
    });
  }, { passive: true });
})();

// --- Clock widget ---
(function initClock() {
  const tzSel = document.getElementById('clockTz');
  const clockEl = document.getElementById('clockTime');
  const saved = localStorage.getItem('dashClockTz');
  if (saved && Array.from(tzSel.options).some(option => option.value === saved)) {
    tzSel.value = saved;
  }
  function syncZone() {
    state.feedZone = tzSel.value;
    document.cookie = `dashClockTz=${tzSel.value}; Path=/; Max-Age=31536000; SameSite=Lax`;
  }
  if (saved) syncZone();
  else state.feedZone = tzSel.value;
  function tick() {
    const tz = tzSel.value;
    const now = new Date();
    clockEl.textContent = now.toLocaleString('en-US', {
      timeZone: tz,
      weekday: 'short',
      month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
      hour12: false,
    });
  }
  tick();
  setInterval(tick, 1000);
  tzSel.addEventListener('change', () => {
    localStorage.setItem('dashClockTz', tzSel.value);
    syncZone();
    regroupFeed(document.getElementById('articleList'));
    tick();
  });
})();

// Source tabs removed — unified feed

// Init — paint the last snapshot instantly (if any), then fetch fresh data.
// When the server already rendered the feed (data-ssr, issue #6), keep that —
// it comes from the 15-min feed cache, always fresher than a <=6h-old local
// snapshot. fetchArticles sees the matching data-snap-key and treats it as
// current content: no skeletons, replaced in place when live data lands.
restoreFeedUrl();
if (document.getElementById('articleList').dataset.ssr !== '1') {
  restoreFeedSnapshot();
} else if (document.getElementById('articleList').dataset.zone !== state.feedZone) {
  regroupFeed(document.getElementById('articleList'));
}
initDailyRecapDrawer();
// renderMatchProfile uses the FDA helpers from the next classic script.
document.addEventListener('DOMContentLoaded', fetchViews);
fetchStats();
fetchGalFacets();
fetchArticles().catch(e => console.error("fetchArticles:", e));

// When the app/tab is reopened, refresh in the background (content stays visible).
let _lastRefresh = Date.now();
addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  if (Date.now() - _lastRefresh < 20000) return; // debounce rapid focus changes
  _lastRefresh = Date.now();
  fetchStats();
  refreshTopicActivity(true);
  if (!currentFetchController && state.page === 1) fetchArticles();
});

// Auto-refresh. Only refresh stats unconditionally; only auto-refresh
// articles when (a) tab is visible, (b) no fetch is in flight, (c) we're on
// page 1, and (d) no view pill is active — active views are a deliberate
// user choice and yanking them mid-read produces the "loading forever" feel.
setInterval(() => {
  if (document.hidden) return;
  fetchStats();
  refreshTopicActivity(true);
  if (!currentFetchController && state.page === 1 && !state.view && !state.q) {
    fetchArticles();
  }
}, 60000);

// Auto-refresh briefing every 15 min (matches cache TTL)
setInterval(() => {
  if (document.hidden) return;
  if (state.q) return;  // briefing is hidden during search; don't refetch
  _briefingView = null;  // force re-fetch
  fetchBriefing();
}, 900000);
function toggleDarkMode() {
  const dark = document.body.classList.toggle('dark');
  localStorage.setItem('gdelt-dark', dark ? '1' : '0');
  document.getElementById('themeBtn').textContent = dark ? 'dark' : 'light';
}
