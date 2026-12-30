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
function articleLanguageLabel() {
  if (state.en_only) return 'English only';
  if (!state.language) return 'All languages';
  try {
    return new Intl.DisplayNames('en', { type: 'language' }).of(state.language);
  } catch {
    // Shared URLs may contain an unrecognized language code.
    return state.language.toUpperCase();
  }
}
function updateSourceSummary(total) {
  const el = document.getElementById('sourceArticlesSummary');
  if (!el) return;
  const grouped = state.order === 'importance' && !requiresDateOrder(state);
  const unit = grouped ? (total === 1 ? 'story' : 'stories') : (total === 1 ? 'article' : 'articles');
  const count = Number.isFinite(total) ? `${total.toLocaleString()} ${unit}` : 'Explore articles';
  el.textContent = `${count} · ${articleWindowLabel()} · ${articleLanguageLabel()}`;
}
function openSourceArticles() {
  const el = sourceArticles();
  if (el && !el.open) {
    sourceDisclosureAutomatic = true;
    el.open = true;
    setTimeout(() => { sourceDisclosureAutomatic = false; }, 0);
  }
}

function jumpToArticles() {
  openSourceArticles();
  const heading = document.getElementById('articleHeading');
  heading.focus({ preventScroll: true });
  heading.scrollIntoView({ block: 'start' });
}

document.getElementById('jumpToArticles').addEventListener('click', jumpToArticles);
document.getElementById('skipArticles').addEventListener('click', openSourceArticles);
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
    const count = s.report_label || (s.n_sources > 1 ? `${s.n_sources} articles` : '');
    const sourcesLabel = count ? ` · ${esc(count)}` : '';
    const link = renderBriefingSource(s, 'Untitled event');
    const latest = Array.isArray(s.latest_coverage) ? s.latest_coverage : [];
    const evidence = latest.length
      ? `<details class="coverage-latest"><summary>Latest coverage (${latest.length})</summary><ul>` +
        latest.map(m => {
          const memberTitle = esc(m.title || m.url || 'Source article');
          // The report that supports this story's stated change.
          const supports = Boolean(s.change_url) && m.url === s.change_url;
          let memberLink = memberTitle;
          if (supports) {
            if (typeof _safeCitationLink === 'function' && typeof _mdAttr === 'function' && _safeCitationLink(m.url)) {
              memberLink = `<a href="${_mdAttr(m.url)}" target="_blank" rel="noopener">${memberTitle}</a>`;
            }
            memberLink = `<strong>Update source:</strong> ${memberLink}`;
          } else if (m.url) {
            memberLink = `<a href="${esc(m.url)}" target="_blank" rel="noopener">${memberTitle}</a>`;
          }
          return `<li>${memberLink}<span>${esc(m.outlet || 'source')}</span></li>`;
        }).join('') + `</ul></details>`
      : '';
    return `<li>${link}<span>${outlet}${sourcesLabel}</span>${evidence}</li>`;
  }).join('');
  const selectedLabel = selected.length ? `${selected.length} selected`
    : (quiet ? 'No stories selected' : 'editor selection unavailable');
  const selectedHeading = quiet ? 'Earlier coverage' : 'Stories selected for this briefing';
  host.innerHTML =
    `<span class="coverage-label">Coverage:</span>` +
    `<details class="coverage-detail"><summary>${candidates.length} events considered</summary>` +
      `<div class="coverage-list"><strong>Ranked distinct events considered</strong><ul>${eventList(candidates)}</ul></div>` +
    `</details>` +
    `<details class="coverage-detail"><summary>${selectedLabel}</summary>` +
      `<div class="coverage-list"><strong>${selectedHeading}</strong><ul>${eventList(selected)}</ul>` +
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
  setMoreFiltersOpen(localStorage.getItem('moreFiltersOpen') === '1');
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
  state.hours = e.target.dataset.hours;
  state.page = 1;
  state.date_from = '';
  state.date_to = '';
  document.getElementById('dateFrom').value = '';
  document.getElementById('dateTo').value = '';
  updateUrl();
  fetchArticles();
  openSourceArticles();
});

// Hover-prefetch: warm the snapshot for a time pill before the click lands
// (current view, hovered hours). ~200-400ms head start on a real click.
document.getElementById('timePills').addEventListener('pointerenter', (e) => {
  const el = e.target.closest && e.target.closest('.time-pill');
  if (el && el.dataset.hours) prefetchCombo(state.view, el.dataset.hours);
}, true);

// English-only toggle (default on)
const _enBtn = document.getElementById('enOnlyToggle');
function englishSelected() {
  return state.en_only || state.language === 'en';
}
function syncLanguageControls() {
  const english = englishSelected();
  _enBtn.classList.toggle('active', english);
  _enBtn.setAttribute('aria-pressed', String(english));
  const select = document.getElementById('languageSelect');
  select.value = english ? 'en' : state.language;
  // A shared URL can use a language outside the top 30 returned by gal_facets.
  if (state.language && !select.value) {
    select.add(new Option(articleLanguageLabel(), state.language, false, true));
  }
}
_enBtn.addEventListener('click', () => {
  state.en_only = !englishSelected();
  state.language = '';
  state.page = 1;
  syncLanguageControls();
  updateUrl();
  fetchArticles();
  openSourceArticles();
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
  _pillTip.style.left = Math.max(8, Math.min(r.left, window.innerWidth - _pillTip.offsetWidth - 8)) + 'px';
  const top = r.bottom + 6 + _pillTip.offsetHeight > window.innerHeight
    ? r.top - _pillTip.offsetHeight - 6 : r.bottom + 6;
  _pillTip.style.top = Math.max(8, top) + 'px';
  _pillTip.classList.add('show');
});
document.addEventListener('mouseout', (e) => {
  if (e.target.closest && e.target.closest('.view-pill[data-tip]')) _pillTip.classList.remove('show');
});
// Any click/tap dismisses the tip (covers hybrid touch+mouse devices too).
document.addEventListener('click', () => _pillTip.classList.remove('show'));
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') _pillTip.classList.remove('show');
});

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
  // The API's English-only flag takes precedence over a language filter.
  state.en_only = e.target.value === 'en';
  state.language = state.en_only ? '' : e.target.value;
  syncLanguageControls();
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
  state.en_only = !p.get('language') && p.get('en_only') !== '0';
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
  syncLanguageControls();
  syncFeedMode();
  if (exactUtc(state.date_from) || exactUtc(state.date_to)) setMoreFiltersOpen(false);
  else if (hasMoreFilters()) setMoreFiltersOpen(true);
  if (requiresDateOrder(state) || state.order === 'date' || state.date_from || state.date_to) openSourceArticles();
}

function exactUtc(value) {
  return /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value) && Number.isFinite(Date.parse(value));
}

window.addEventListener('popstate', () => {
  const oldView = state.view;
  restoreFeedUrl();
  if (typeof restoreBriefingTab === 'function') restoreBriefingTab();
  renderMatchProfile();
  if (oldView !== state.view) {
    resetDailyRecap();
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
  if (typeof _activeBriefingTab !== 'undefined' && _activeBriefingTab === 'radar'
      && typeof radarPilotViews === 'function' && radarPilotViews().includes(state.view || '')) {
    p.set('tab', 'radar');
  } else {
    p.delete('tab');
  }
  if (url.href === location.href) return;
  if (replace) history.replaceState(history.state, '', url);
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
    btn.setAttribute('aria-pressed', String(isActive(prof.match_types)));
    btn.textContent = prof.label;
    btn.title = prof.description || '';
    btn.dataset.profileId = prof.id;
    btn.addEventListener('click', () => {
      state.match_types = [...prof.match_types];
      localStorage.setItem('dashMatchTypes', state.match_types.join(','));
      state.page = 1;
      el.querySelectorAll('.profile-seg').forEach(b => {
        b.classList.toggle('active', b.dataset.profileId === prof.id);
        b.setAttribute('aria-pressed', String(b.dataset.profileId === prof.id));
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
    state.hours = state.date_from || state.date_to ? '' : '24';
    updateUrl();
    fetchArticles();
  });
});

function clearFilters() {
  clearTimeout(debounceTimer);
  if (!state.hours) state.hours = '24';
  state.q = '';
  state.person = ''; state.org = ''; state.location = ''; state.theme = '';
  state.domain = ''; state.outlet = ''; state.language = '';
  state.date_from = ''; state.date_to = '';
  state.view = '';
  resetDailyRecap();
  state.page = 1;
  ['searchInput','personInput','orgInput',
   'locationInput','themeInput','domainInput','outletInput','dateFrom','dateTo'
  ].forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
  syncLanguageControls();
  renderMatchProfile();
  if (typeof fetchBriefing === 'function') fetchBriefing();
  updateUrl();
  fetchArticles();
}

function setMoreFiltersOpen(open) {
  document.getElementById('moreFiltersDrawer').style.display = open ? '' : 'none';
  const btn = document.getElementById('moreFiltersBtn');
  btn.classList.toggle('active', open);
  btn.setAttribute('aria-expanded', String(open));
}

function toggleMoreFilters() {
  const open = document.getElementById('moreFiltersDrawer').style.display === 'none';
  setMoreFiltersOpen(open);
  localStorage.setItem('moreFiltersOpen', open ? '1' : '0');
}

function hasMoreFilters() {
  return ['language', 'person', 'org', 'location', 'theme', 'domain', 'outlet', 'date_from', 'date_to']
    .some(key => state[key]);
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
    label: articleLanguageLabel(),
    clear: () => {
      state.language = '';
      syncLanguageControls();
    },
  });

  el.innerHTML = filters.map((f, i) =>
    `<button class="active-filter" data-idx="${i}" aria-label="Remove ${esc(f.label)}">${esc(f.label)} &times;</button>`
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
    ? `<div class="article-thumb"><img alt="" src="${esc(img)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.closest('.article-thumb').remove()"></div>`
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
      whyBadge = `<span class="why-badge" title="An AI judge assessed the headline and available description for relevance to this topic${sim ? ' (semantic similarity ' + esc(sim) + ')' : ''}.">&#10003; AI-judged: ${esc(verdict || 'relevant')}</span>`;
    } else if (via === 'semantic') {
      whyBadge = `<span class="why-badge" title="Matched this pill's description by meaning (cosine similarity ${esc(detail)}). See /methodology.">semantic match ${esc(detail)}</span>`;
    } else {
      whyBadge = `<span class="why-badge" title="Matched via ${esc(via)}: '${esc(detail)}'. Matches can appear before AI review or without it.">${esc(via)}: ${esc(detail)}</span>`;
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
// The reader's selected zone, set by initClock. Every visible time of day uses it.
function dashboardZone() {
  return (typeof state !== 'undefined' && state.feedZone) || 'America/New_York';
}
function dashboardStamp(date, options = {}) {
  return new Intl.DateTimeFormat('en-US', {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    hourCycle: 'h23', timeZoneName: 'short', ...options, timeZone: dashboardZone(),
  }).format(date);
}
// With the year only when it is not the current one in that zone.
function zonedStamp(date) {
  const year = d => new Intl.DateTimeFormat('en-US', { year: 'numeric', timeZone: dashboardZone() }).format(d);
  return dashboardStamp(date, year(date) === year(new Date()) ? {} : { year: 'numeric' });
}
// A server 'YYYY-MM-DD HH:MM:SS' UTC stamp as the reader reads it.
function serverStamp(stamp) {
  const text = String(stamp).replace(' ', 'T');
  const date = new Date(text.endsWith('Z') ? text : text + 'Z');
  return isNaN(date) ? String(stamp) : zonedStamp(date);
}
function repaintZonedTimes() {
  if (!document.querySelectorAll) return;
  document.querySelectorAll('time.zoned-time').forEach(node => {
    const date = new Date(node.getAttribute('datetime'));
    if (!isNaN(date)) node.textContent = zonedStamp(date);
  });
  document.querySelectorAll('[data-tip-seen]').forEach(node => {
    const tip = `Still in focus. Last coverage ${zonedStamp(new Date(node.getAttribute('data-tip-seen')))}.`;
    node.setAttribute('data-tip', tip);
    node.setAttribute('aria-label', `${node.textContent || 'ONGOING'} — ${tip}`);
  });
}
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
  jumpToArticles();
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
    if (typeof repaintZonedTimes === 'function') repaintZonedTimes();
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
    // A saved server copy is not worth keeping as if it were current.
    if (!data.articles || !data.articles.length || Number.isFinite(data.snapshot_age_s)) return;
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

// Daily Recap loads the latest stored day on demand. Selecting Latest reveals
// the same Now panel, even if the read-only recap request is still in flight.
const _dailyRecapCache = new Map();
const _dailyTabDateCache = new Map();
let _dailyTabDateView = null;
let _dailyTabDateSeq = 0;
let _dailyRecapRequest = null;
let _dailyRecapGeneration = 0;

function _fmtRecapTabDate(isoDate) {
  if (!isoDate || !/^\d{4}-\d{2}-\d{2}$/.test(isoDate)) return '';
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const mo = parseInt(isoDate.slice(5, 7), 10) - 1;
  const dy = parseInt(isoDate.slice(8, 10), 10);
  return (mo >= 0 && mo < 12 && dy >= 1) ? `${months[mo]} ${dy}` : isoDate;
}
function _setDailyTabDate(isoDate) {
  const el = document.getElementById('dailyRecapTabDate');
  const tab = document.getElementById('dailyRecapTab');
  if (!el) return;
  const label = _fmtRecapTabDate(isoDate);
  if (label) {
    el.textContent = label;
    el.hidden = false;
    if (tab) tab.title = `Latest completed UTC Daily Recap (${isoDate})`;
  } else {
    el.textContent = '';
    el.hidden = true;
    if (tab) tab.title = 'Daily Recap (completed UTC day)';
  }
}
async function refreshDailyTabDate(view) {
  const key = _dailyViewKey(view);
  if (_dailyTabDateView === key && _dailyTabDateCache.has(key)) {
    _setDailyTabDate(_dailyTabDateCache.get(key));
    return;
  }
  _dailyTabDateView = key;
  const cachedRecap = _dailyRecapCache.get(key);
  if (cachedRecap && cachedRecap.data && cachedRecap.data.recap_date) {
    _dailyTabDateCache.set(key, cachedRecap.data.recap_date);
    _setDailyTabDate(cachedRecap.data.recap_date);
    return;
  }
  if (_dailyTabDateCache.has(key)) {
    _setDailyTabDate(_dailyTabDateCache.get(key));
    return;
  }
  const seq = ++_dailyTabDateSeq;
  try {
    const resp = await fetch('/api/daily_archive?limit=1&view=' + encodeURIComponent(view || ''));
    if (!resp.ok) return;
    const archive = await resp.json();
    if (seq !== _dailyTabDateSeq) return;
    const latest = archive.recaps?.find(recap => recap.view === (view || ''));
    const iso = latest ? latest.recap_date : '';
    _dailyTabDateCache.set(key, iso);
    if (_dailyViewKey(((typeof state !== 'undefined' && state.view) || '')) === key) {
      _setDailyTabDate(iso);
    }
  } catch (_) {}
}

function _dailyViewKey(view) { return view || '_all'; }
function _dailyArchiveHref(view) {
  return '/daily?view=' + encodeURIComponent(view || '');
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
    if (typeof dashboardStamp === 'function') {
      return dashboardStamp(d, { year: 'numeric', timeZoneName: 'short' });
    }
    return d.toLocaleString(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short',
    });
  } catch (_) {
    return stamp + ' UTC';
  }
}
let _activeBriefingTab = 'latest'; // 'latest' | 'radar' | 'daily'
function selectBriefingTab(modeOrDaily) {
  const mode = (modeOrDaily === true) ? 'daily' : (modeOrDaily === false ? 'latest' : (modeOrDaily || 'latest'));
  _activeBriefingTab = mode;
  const latestTab = document.getElementById('latestTab');
  const radarTab = document.getElementById('radarTab');
  const dailyTab = document.getElementById('dailyRecapTab');
  const latestPanel = document.getElementById('briefingPanel');
  const radarPanel = document.getElementById('radarPanel');
  const dailyPanel = document.getElementById('dailyRecapPanel');
  if (latestTab) { latestTab.setAttribute('aria-selected', String(mode === 'latest')); latestTab.tabIndex = mode === 'latest' ? 0 : -1; }
  if (radarTab) { radarTab.setAttribute('aria-selected', String(mode === 'radar')); radarTab.tabIndex = mode === 'radar' ? 0 : -1; }
  if (dailyTab) { dailyTab.setAttribute('aria-selected', String(mode === 'daily')); dailyTab.tabIndex = mode === 'daily' ? 0 : -1; }
  if (latestPanel) latestPanel.hidden = mode !== 'latest';
  if (radarPanel) radarPanel.hidden = mode !== 'radar';
  if (dailyPanel) dailyPanel.hidden = mode !== 'daily';
  syncPageTitle();
}

function _setDailyRecapNotice(text) {
  const el = document.getElementById('dailyRecapNotice');
  if (!el) return;
  el.textContent = text || '';
  el.hidden = !text;
}
function _paintDailyRecap(view, entry) {
  if (_dailyViewKey(((typeof state !== 'undefined' && state.view) || '')) !== _dailyViewKey(view)) return;
  const latest = entry.latest;
  const data = entry.data;
  const count = Number(data.article_count == null ? (latest.article_count || 0) : data.article_count);
  const expected = _previousUTCRecapDate();
  const recapDate = data.recap_date || latest.recap_date;
  const dayLabel = recapDate === expected ? 'Previous completed UTC day' : 'Latest available UTC recap';
  document.getElementById('dailyRecapSubtitle').textContent =
    `${dayLabel} · ${count} ${count === 1 ? 'story' : 'stories'}`;
  if (recapDate && recapDate !== expected) {
    const when = data.next_prewarm_at
      ? ` around ${_dailyLocalDateTime(data.next_prewarm_at)}` : '';
    _setDailyRecapNotice(`The ${expected} recap is still pending. It will retry automatically at the next scheduled update${when}.`);
  } else {
    _setDailyRecapNotice('');
  }
  const full = document.getElementById('dailyRecapFullPage');
  full.href = latest.href;
  full.hidden = false;
  document.getElementById('dailyRecapArchive').href = _dailyArchiveHref(view);
  document.getElementById('dailyRecapPeriod').textContent = `Coverage: ${data.period}`;
  const generated = document.getElementById('dailyRecapGenerated');
  generated.textContent = `Generated ${_dailyLocalDateTime(data.generated_at)}`;
  generated.title = 'Generation time in your selected time zone; coverage and recap date remain UTC';
  const panel = document.getElementById('dailyRecapPanel');
  panel.dataset.view = _dailyViewKey(view);
  document.getElementById('dailyRecapBody').innerHTML =
    linkifyCitations(renderMd(data.briefing), data.sources || []);
}
function resetDailyRecap() {
  _dailyRecapGeneration++;
  if (_dailyRecapRequest) {
    _dailyRecapRequest.controller.abort();
    _dailyRecapRequest = null;
  }
  if (_activeBriefingTab === 'daily') selectBriefingTab('latest');
  const panel = document.getElementById('dailyRecapPanel');
  panel.dataset.view = '';
  document.getElementById('dailyRecapFullPage').hidden = true;
  document.getElementById('dailyRecapPeriod').textContent = '';
  document.getElementById('dailyRecapGenerated').textContent = '';
  document.getElementById('dailyRecapBody').innerHTML = '';
  document.getElementById('dailyRecapSubtitle').textContent = '';
  _setDailyRecapNotice('');
  document.getElementById('dailyRecapArchive').href = _dailyArchiveHref(state.view);
}
async function showDailyRecap() {
  selectBriefingTab(true);
  const view = state.view;
  const cached = _dailyRecapCache.get(_dailyViewKey(view));
  if (cached && (cached.data.recap_date === _previousUTCRecapDate() ||
      Date.now() - cached.readAt < 15 * 60 * 1000)) {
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
  const stopRecapLoad = window.gdeltLoading ? window.gdeltLoading.start('Loading recap…', { delayMs: 180 }) : null;
  const current = () => generation === _dailyRecapGeneration &&
    _dailyViewKey(((typeof state !== 'undefined' && state.view) || '')) === key;
  const full = document.getElementById('dailyRecapFullPage');
  full.hidden = true;
  document.getElementById('dailyRecapPeriod').textContent = '';
  document.getElementById('dailyRecapGenerated').textContent = '';
  document.getElementById('dailyRecapSubtitle').textContent = '';
  _setDailyRecapNotice('');
  document.getElementById('dailyRecapBody').innerHTML =
    '<p class="daily-recap-status">Loading the latest recap…</p>';
  try {
    const archiveResp = await fetch(
      '/api/daily_archive?limit=1&view=' + encodeURIComponent(view || ''),
      { signal: controller.signal });
    const archive = await archiveResp.json();
    if (!current()) return;
    if (!archiveResp.ok) throw new Error(archive.error || 'The Daily archive could not be loaded.');
    const latest = archive.recaps?.find(recap => recap.view === (view || ''));
    if (!latest) {
      document.getElementById('dailyRecapSubtitle').textContent =
        'Previous completed UTC day · no recap yet';
      _setDailyRecapNotice('The recap for the previous completed UTC day is still pending. It will retry automatically at the next scheduled update.');
      document.getElementById('dailyRecapBody').innerHTML =
        '<p class="daily-recap-status">There is no Daily Recap for this topic yet. Read Latest or browse the archive below.</p>';
      return;
    }
    const params = new URLSearchParams({ date: latest.recap_date });
    if (view) params.set('view', view);
    const resp = await fetch('/api/daily?' + params, { signal: controller.signal });
    const data = await resp.json();
    if (!current()) return;
    if (!resp.ok || !data.briefing) {
      if (resp.status === 404) {
        document.getElementById('dailyRecapSubtitle').textContent =
          'Previous completed UTC day · no recap yet';
        _setDailyRecapNotice('That recap is still pending. It will retry automatically at the next scheduled update.');
        document.getElementById('dailyRecapBody').innerHTML =
          '<p class="daily-recap-status">That recap is not available yet. Browse the archive for other completed UTC days.</p>';
        return;
      }
      throw new Error(data.error || 'Daily Recap is unavailable.');
    }
    const entry = { latest, data, readAt: Date.now() };
    _dailyRecapCache.set(key, entry);
    _dailyTabDateCache.set(key, data.recap_date || '');
    _setDailyTabDate(data.recap_date || '');
    _paintDailyRecap(view, entry);
  } catch (err) {
    if (!current() || err.name === 'AbortError') return;
    full.hidden = true;
    _setDailyRecapNotice('');
    document.getElementById('dailyRecapSubtitle').textContent =
      'Previous completed UTC day · unavailable';
    document.getElementById('dailyRecapBody').innerHTML =
      '<p class="daily-recap-status">Daily Recap could not be loaded. ' +
      esc(err.message || 'A read-only request failed.') +
      ' Select Daily Recap again to retry or browse the archive below.</p>';
  } finally {
    if (stopRecapLoad) stopRecapLoad();
    if (_dailyRecapRequest && _dailyRecapRequest.controller === controller) {
      _dailyRecapRequest = null;
    }
  }
}
function _scrollBriefingIntoView() {
  if (typeof window === 'undefined' || !(window.scrollY > 40) || typeof window.scrollTo !== 'function') return;
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  window.scrollTo({ top: 0, behavior: reduced ? 'auto' : 'smooth' });
}
function syncTabUrl(tab) {
  if (typeof location === 'undefined' || typeof history === 'undefined' || typeof URL !== 'function') return;
  const url = new URL(location.href);
  const view = (typeof state !== 'undefined' && state.view) || '';
  const radarAllowed = typeof radarPilotViews === 'function' && radarPilotViews().includes(view);
  if (tab === 'radar' && radarAllowed) {
    url.searchParams.set('tab', 'radar');
  } else {
    url.searchParams.delete('tab');
  }
  if (url.href !== location.href) {
    history.replaceState(history.state, '', url);
  }
}
function restoreBriefingTab() {
  if (typeof location === 'undefined') return;
  const p = new URLSearchParams(location.search);
  const hasTab = p.has('tab');
  const rawTab = (p.get('tab') || '').trim().toLowerCase();
  const requestedView = (p.get('view') || '').trim();
  const currentView = (typeof state !== 'undefined' && state.view) || '';
  const radarAllowed = typeof radarPilotViews === 'function'
    && (!requestedView || requestedView === currentView)
    && radarPilotViews().includes(currentView);
  if (rawTab === 'radar' && radarAllowed) {
    selectBriefingTab('radar');
    return;
  }
  selectBriefingTab('latest');
  if (hasTab) syncTabUrl('latest');
}
function showRadarTab() {
  selectBriefingTab('radar');
  const view = (typeof state !== 'undefined' && state.view) || '';
  if (lastRadarView !== view) {
    lastRadarView = view;
    renderRadar(view, { showLoader: true });
  }
}
function initBriefingTabs() {
  const latest = document.getElementById('latestTab');
  const radar = document.getElementById('radarTab');
  const daily = document.getElementById('dailyRecapTab');
  const teaser = document.getElementById('radarTeaser');
  latest.addEventListener('click', () => { selectBriefingTab('latest'); syncTabUrl('latest'); _scrollBriefingIntoView(); });
  if (radar) radar.addEventListener('click', () => { showRadarTab(); syncTabUrl('radar'); _scrollBriefingIntoView(); });
  daily.addEventListener('click', () => { const p = showDailyRecap(); syncTabUrl('daily'); _scrollBriefingIntoView(); return p; });
  if (teaser) teaser.addEventListener('click', () => { showRadarTab(); syncTabUrl('radar'); _scrollBriefingIntoView(); });
  // Manual activation keeps arrow navigation free of network requests.
  document.getElementById('briefingTabs').addEventListener('keydown', event => {
    const visibleTabs = [latest, radar, daily].filter(t => t && !t.hidden);
    if (!visibleTabs.length) return;
    const idx = visibleTabs.indexOf(event.target);
    let target;
    switch (event.key) {
      case 'ArrowLeft':
        target = visibleTabs[(idx - 1 + visibleTabs.length) % visibleTabs.length];
        break;
      case 'ArrowRight':
        target = visibleTabs[(idx + 1) % visibleTabs.length];
        break;
      case 'Home': target = visibleTabs[0]; break;
      case 'End': target = visibleTabs[visibleTabs.length - 1]; break;
      default: return;
    }
    event.preventDefault();
    target.focus();
  });
  document.getElementById('dailyRecapArchive').href = _dailyArchiveHref(state.view);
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
    alert('Briefing details are currently unavailable.');
    return;
  }
  const m = data.meta || {};
  const model = typeof m.model === 'string' ? m.model.split('/').pop() : '';
  const schedule = m.cache_ttl_s > 0 ? `Scheduled every ${m.cache_ttl_s / 3600} hours` : '';
  const details = [
    data.generated_at && `Generated ${esc(serverStamp(data.generated_at))}`,
    schedule,
    model && `Requested model ${esc(model)}`,
  ].filter(Boolean).join(' · ');
  const baseline = m.baseline_generated_at || m.baseline_observed_at;
  let comparison = '';
  if (m.delta_mode === 'since' && m.baseline_kind === 'headlines') {
    comparison = `The writer compared this coverage with headlines from the previous update${baseline ? ' generated ' + esc(serverStamp(baseline)) : ''}. This comparison can miss changes.`;
  } else if (m.delta_mode === 'since' && baseline) {
    comparison = `This update compares coverage with an earlier snapshot from ${esc(serverStamp(m.baseline_observed_at || baseline))}.`;
  } else if (m.delta_mode === 'asof') {
    comparison = 'Without a recent comparison, this briefing describes the situation at the time of writing.';
  }
  const sources = briefingSourceRows(data.sources);
  const srcRows = sources.map(s =>
    `<tr><td style="text-align:right;color:var(--text-tertiary);padding-right:.5rem;">${esc(String(s.n ?? ''))}</td>` +
    `<td style="padding-right:.5rem;color:var(--accent-brand);">${esc(s.report_label || (s.n_sources ? s.n_sources + (s.n_sources === 1 ? ' article' : ' articles') : ''))}</td>` +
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
  const SECTION_LABEL = {new: 'New', material: 'Material update', continuing: 'Ongoing'};
  const chosenRows = vd.filter(v => PICKED.includes(v.verdict)).map(v =>
    `<li><strong>[${v.n}] ${esc(SECTION_LABEL[v.verdict] || v.verdict)}</strong> — ${esc(v.title || titleOf(v.n))}` +
    (v.reason ? `<br><span style="color:var(--text-tertiary);">${esc(v.reason)}</span>` : '') +
    `</li>`).join('');
  const rejectedByGate = ((ed && ed.rejected) || []).map(r =>
    `<li><strong>[${r.n}]</strong> ${esc(r.title || titleOf(r.n))}` +
    `<br><span style="color:var(--text-secondary);">${esc(r.why)}</span></li>`
  ).join('');
  const rejectedRows = vd.filter(v => v.verdict === 'not_news').map(v =>
    `<li><strong>[${v.n}]</strong> ${esc(v.title || titleOf(v.n))}` +
    (v.reason ? `<br><span style="color:var(--text-secondary);">${esc(v.reason)}</span>` : '') +
    `</li>`).join('');
  const judgedNs = new Set([...vd, ...(ed?.rejected || [])].map(v => v.n));
  const passed = sources.filter(s => !s.chosen && !judgedNs.has(s.n));
  const passedRows = passed.map(s =>
    `<li><strong>[${esc(String(s.n ?? ''))}]</strong> ${esc(briefingSourceTitle(s))}</li>`).join('');
  const editorBlock = !ed ? '' : (
    ed.fell_back
      ? '<p>The automated editor was unavailable. The system used its fallback selection rules.</p>'
      : `<p><strong>Editorial selection</strong> · ${ed.n_chosen} of ${ed.n_candidates} candidate events selected.</p>` +
        (chosenRows ? `<details open><summary style="cursor:pointer;">Selected stories and reasons</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${chosenRows}</ul></details>` : '') +
        (rejectedByGate ? `<details><summary style="cursor:pointer;">Removed after further checks (${ed.rejected.length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${rejectedByGate}</ul></details>` : '') +
        (rejectedRows ? `<details><summary style="cursor:pointer;">Passed over by the editor (${vd.filter(v => v.verdict === 'not_news').length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${rejectedRows}</ul></details>` : '') +
        (passedRows ? `<details><summary style="cursor:pointer;">Considered but not selected (${passed.length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${passedRows}</ul></details>` : '')
  );

  showReaderDialog('How this briefing was made', `
        ${details ? `<p>${details}</p>` : ''}
        <p>${m.window_hours > 0 ? `This update draws on ${Number(m.window_hours)} hours of coverage${m.widened ? ' because the usual window had no matching stories' : ''}.` : ''}
           The article filters below apply only to the feed. ${comparison}</p>
        <p>We rank events by coverage, recency and velocity. An AI editor selects stories for the writer to summarize.
           <a href="/methodology#briefings" target="_blank" rel="noopener">Full methodology</a></p>
        ${editorBlock}
        ${cont ? `<details><summary style="cursor:pointer;">Sample of earlier headlines (${m.continuity_titles.length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${cont}</ul></details>` : ''}
        ${threads ? `<details><summary style="cursor:pointer;">Ongoing story threads it was tracking (${(m.threads_used || []).length})</summary><ul style="margin:.4rem 0 .4rem 1.1rem;">${threads}</ul></details>` : ''}
        <details><summary style="cursor:pointer;">Candidate events by citation number (${sources.length})</summary>
          <div style="max-height:220px;overflow-y:auto;margin:.4rem 0;"><table style="font-size:0.9rem;border-collapse:collapse;">${srcRows}</table></div>
        </details>
        ${m.prompt ? `<details><summary style="cursor:pointer;"><strong>Writer prompt</strong></summary>
          <pre style="white-space:pre-wrap;font-size:0.875rem;max-height:300px;overflow-y:auto;background:var(--bg);padding:.6rem;border-radius:6px;">${esc(m.prompt)}</pre>
        </details>` : (m.fulltext ? '<p>We omit the prompt to protect publisher text.</p>' : '<p>The writer prompt is unavailable for this briefing.</p>')}
  `);
}

function showReaderDialog(title, body) {
  const dialog = document.createElement('dialog');
  dialog.className = 'reader-dialog';
  dialog.setAttribute('aria-label', title);
  dialog.innerHTML = `
    <div>
      <form method="dialog">
        <h2>${esc(title)}</h2>
        <button autofocus>Close</button>
      </form>
      ${body}
    </div>`;
  dialog.addEventListener('click', e => { if (e.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => dialog.remove());
  document.body.appendChild(dialog);
  dialog.showModal();
}

// Transparency: plain-words explanation of the Importance ordering.
function showSortInfo(ev) {
  ev.stopPropagation();
  showReaderDialog('How Top stories works', `
        <p>Events are scored relative to others in your view and time window.</p>
        <ul style="margin:0 0 .6rem 1.1rem;">
          <li><strong>Coverage (50%)</strong> — estimated original reports, or article count when unavailable</li>
          <li><strong>Recency (30%)</strong> — stories with more recent coverage score higher</li>
          <li><strong>Velocity (20%)</strong> — how fast coverage is growing</li>
        </ul>
        <p>Everything lists articles by crawl time. Searching or filtering by
           entity, source or a specific language switches to this order.
           <a href="/methodology" target="_blank">Full methodology &rarr;</a></p>
  `);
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

function syncPageTitle() {
  // Preserve the server-rendered topic while the view list is loading.
  const topic = viewsById[state.view]?.name;
  if (state.view && !topic) return;
  const daily = !document.getElementById('dailyRecapPanel').hidden;
  const radarEl = document.getElementById('radarPanel');
  const radar = !!(radarEl && !radarEl.hidden);
  const title = daily
    ? ['Daily Recap', topic].filter(Boolean).join(' · ')
    : (radar ? ['Under the Radar', topic].filter(Boolean).join(' · ') : topic || 'World news');
  document.title = title + ' — GDELT Monitor';
}

function radarPilotViews() {
  return JSON.parse(document.getElementById('radarPilot')?.dataset.views || '[]');
}

let lastRadarView = null;
let radarReqSeq = 0;
let radarAbort = null;

function _setRadarIndicators(count) {
  const badge = document.getElementById('radarTabCount');
  const teaser = document.getElementById('radarTeaser');
  if (badge) {
    if (typeof count === 'number') {
      badge.textContent = String(count);
      badge.classList.toggle('is-empty', count === 0);
      badge.hidden = false;
    } else {
      badge.textContent = '';
      badge.hidden = true;
    }
  }
  if (teaser) {
    if (typeof count === 'number' && count > 0) {
      const noun = count === 1 ? 'niche development' : 'niche developments';
      teaser.innerHTML =
        `<span><strong>${count} ${noun}</strong> Main Stories may have missed</span>` +
        `<span class="radar-teaser-cta">Under the Radar →</span>`;
      teaser.hidden = false;
    } else {
      teaser.innerHTML = '';
      teaser.hidden = true;
    }
  }
}

function initRadarPane() {
  // Under the Radar now lives in the sticky briefing tab bar (#radarTab / #radarPanel).
}

function radarItemUrl(link) {
  if (typeof link !== 'string' || !link || /[\x00-\x20\x7f-\x9f"'<>\\]/.test(link)) return '#';
  if (link.startsWith('/') && !link.startsWith('//')) return link;
  if (/^https?:\/\//i.test(link)) return link;
  return '#';
}

function _radarAgeLabel(stamp) {
  if (!stamp) return '';
  const iso = String(stamp).replace(' ', 'T');
  const dt = new Date(iso.endsWith('Z') ? iso : iso + 'Z');
  if (isNaN(dt.getTime())) return '';
  const secs = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 1000));
  if (secs < 60) return 'just now';
  if (secs < 3600) return Math.floor(secs / 60) + 'm ago';
  if (secs < 86400) return Math.floor(secs / 3600) + 'h ago';
  return Math.floor(secs / 86400) + 'd ago';
}

async function renderRadar(view, optsArg) {
  const list = document.getElementById('radarList');
  const empty = document.getElementById('radarEmpty');
  const foot = document.getElementById('radarFoot');
  const ageEl = document.getElementById('radarAge');
  const topicEl = document.getElementById('radarTopicName');
  if (!list) return;
  const reqId = ++radarReqSeq;
  if (radarAbort) {
    try { radarAbort.abort(); } catch (_) {}
  }
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  radarAbort = controller;
  const stopLoad = (optsArg && optsArg.showLoader && typeof window !== 'undefined' && window.gdeltLoading)
    ? window.gdeltLoading.start('Loading Under the Radar…', { delayMs: 180 })
    : null;
  if (topicEl) {
    if (typeof currentViewName === 'function') {
      topicEl.textContent = currentViewName() || 'Global News';
    } else if (!view) {
      topicEl.textContent = 'Global News';
    } else if (typeof viewsById !== 'undefined' && viewsById[view]) {
      topicEl.textContent = viewsById[view].name;
    }
  }
  if (ageEl) ageEl.textContent = '';
  list.innerHTML = '';
  empty.className = 'radar-loading';
  empty.textContent = 'Loading niche developments…';
  empty.hidden = false;
  foot.textContent = '';
  let data;
  try {
    const opts = controller ? { signal: controller.signal } : undefined;
    const resp = await fetch('/api/radar?view=' + encodeURIComponent(view || ''), opts);
    if (!resp.ok) throw new Error('radar unavailable');
    data = await resp.json();
  } catch (err) {
    if (stopLoad) stopLoad();
    if (err && err.name === 'AbortError') return;
    if (reqId !== radarReqSeq) return;
    lastRadarView = null;
    _setRadarIndicators(null);
    empty.className = 'radar-empty';
    empty.textContent = 'Under the Radar is unavailable right now.';
    empty.hidden = false;
    return;
  }
  if (stopLoad) stopLoad();
  if (reqId !== radarReqSeq) return;
  empty.className = 'radar-empty';
  const picks = (data && data.picks) || [];
  const age = data && data.mode === 'editorial' ? _radarAgeLabel(data.generated_at) : '';
  if (ageEl) ageEl.textContent = age ? 'Updated ' + age : '';
  _setRadarIndicators(picks.length);
  if (!picks.length) {
    empty.textContent = 'No niche stories cleared the bar this window.';
    empty.hidden = false;
    foot.textContent = data && data.mode === 'editorial'
      ? 'Under the Radar · Editorial' + (age ? ' · ' + age : '')
      : 'Under the Radar · Discovery';
    return;
  }
  empty.hidden = true;
  for (const p of picks) {
    const li = document.createElement('li');
    const a = document.createElement('a');
    a.className = 'radar-item-title';
    const href = radarItemUrl(p.url || p.link);
    a.href = href;
    if (/^https?:\/\//i.test(href)) {
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
    }
    a.textContent = p.title;
    li.appendChild(a);
    if (p.why) {
      const why = document.createElement('div');
      why.className = 'radar-item-why';
      why.textContent = p.why;
      li.appendChild(why);
    }
    const meta = document.createElement('div');
    meta.className = 'radar-item-meta';
    const parts = [p.outlet];
    if (p.estimated_original_reports != null) {
      parts.push(p.estimated_original_reports + ' report' + (p.estimated_original_reports === 1 ? '' : 's'));
    }
    meta.textContent = parts.filter(Boolean).join(' · ');
    li.appendChild(meta);
    list.appendChild(li);
  }
  if (data && data.mode === 'editorial') {
    foot.textContent = 'Under the Radar · Editorial' + (age ? ' · ' + age : '');
  } else {
    foot.textContent = 'Under the Radar · Discovery';
  }
}

function syncFeedControls() {
  const radarPilot = document.getElementById('radarPilot');
  const radarTab = document.getElementById('radarTab');
  const inRadar = radarPilotViews().includes(state.view || '');
  if (radarPilot) radarPilot.hidden = true;
  if (radarTab) {
    radarTab.hidden = !inRadar;
    if (!inRadar) {
      if (_activeBriefingTab === 'radar') selectBriefingTab('latest');
      syncTabUrl(_activeBriefingTab);
      _setRadarIndicators(null);
      if (radarAbort) {
        try { radarAbort.abort(); } catch (_) {}
        radarAbort = null;
      }
      lastRadarView = null;
    } else if (lastRadarView !== (state.view || '')) {
      lastRadarView = state.view || '';
      renderRadar(state.view || '', { showLoader: _activeBriefingTab === 'radar' });
    }
  }
  const radarTopicEl = document.getElementById('radarTopicName');
  if (radarTopicEl && (!state.view || viewsById[state.view])) {
    radarTopicEl.textContent = state.view ? viewsById[state.view].name : 'Global News';
  }
  const topicBtn = document.getElementById('topicMenu');
  if (topicBtn) {
    const vName = state.view && viewsById[state.view] ? viewsById[state.view].name : '';
    topicBtn.textContent = (state.view && vName) ? `Topics · ${vName}` : 'Topics';
  }
  if (typeof refreshDailyTabDate === 'function') refreshDailyTabDate(state.view || '');
  syncPageTitle();
  document.getElementById('moreFiltersDot').hidden = !hasMoreFilters();
  for (const button of document.querySelectorAll('.time-pill, .view-pill')) {
    const active = button.dataset.hours
      ? button.dataset.hours === String(state.hours)
      : button.dataset.viewId === state.view;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  }
  // Keep the server-rendered topic name until /api/views resolves a shared URL.
  if (!state.view || viewsById[state.view]) {
    document.getElementById('currentTopic').textContent = state.view ? _viewLabel() : 'Global news';
  }
  const clearTopic = document.getElementById('clearTopic');
  clearTopic.hidden = !state.view;
  clearTopic.textContent = `Clear topic · ${_viewLabel()} ×`;
  document.getElementById('countWindow').textContent = state.hours
    ? 'Articles in ' + hoursLabel(state.hours) : 'Articles in range';
  document.getElementById('selectedRegion').textContent = state.hours ? '' :
    'Dates apply to source articles only.';
}

async function fetchArticles() {
  if (topicTab === 'following' && state.view && !starredTopics.has(state.view)) showTopics('all');
  refreshTopicActivity();
  syncFeedControls();
  syncFeedMode();
  renderActiveFilters();

  // --- Switch-aware loading state. Runs BEFORE the briefing kicks off so a
  // snapshot paint can restore the matching briefing too. Three cases:
  //   1. snapshot exists for the target combo  -> instant-paint, quiet refresh
  //   2. different combo, no snapshot          -> skeleton cards
  //   3. same combo (filters/auto-refresh)     -> keep content, dim as stale
  const list = document.getElementById('articleList');
  const snapKey = _feedSnapKey(); // non-null only for clean page-1 views
  const effKey = snapKey || `filtered:${state.view}|${state.hours}|${state.date_from}|${state.date_to}|${state.en_only}|${state.language}`;
  const prevKey = list.dataset.snapKey || '';
  if (effKey !== prevKey) updateSourceSummary();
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
  // Show viewport-centered spinner only on user-initiated fetches (myGen > 1)
  // that take >220ms — never during silent initial SSR hydration.
  const stopArticleLoad = (myGen > 1 && window.gdeltLoading)
    ? window.gdeltLoading.start('Loading stories…', { delayMs: 220 })
    : null;
  // Elapsed feedback lives in the results-meta line (works alongside skeletons
  // and kept-visible content alike).
  const resultsMetaEl = document.getElementById('resultsMeta');
  currentFetchTimer = setInterval(() => {
    if (myGen !== currentFetchGen) { clearInterval(currentFetchTimer); return; }
    const s = ((performance.now() - fetchStart) / 1000).toFixed(1);
    if (resultsMetaEl) resultsMetaEl.textContent = `Loading… ${s}s${s > 5 ? ' — still working' : ''}`;
  }, 100);
  const finishLoading = () => {
    if (stopArticleLoad) stopArticleLoad();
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

    meta.textContent = '';
    updateSourceSummary(data.total);
    document.getElementById('snapshotNotice')?.remove();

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
        updateUrl(true);
        finishLoading();
        fetchArticles();
        return;
      }
      window.__widenFrom = null;
      // Check if the date range is (partly) outside the data window
      let hint = '';
      if (dataWindow.earliest && dataWindow.latest) {
        const outsideBefore = state.date_from && state.date_from.slice(0, 10) < dataWindow.earliest;
        const outsideAfter = state.date_to && state.date_to.slice(0, 10) > dataWindow.latest;
        if (outsideBefore || outsideAfter) {
          hint = `<br><small>Available articles span ${dataWindow.earliest} to ${dataWindow.latest} UTC.</small>`;
        }
      }
      list.innerHTML = `<li class="loading">No articles match these filters.${hint}</li>`;
    } else {
      let noticeHtml = '';
      if (window.__widenFrom != null && String(window.__widenFrom) !== String(state.hours)) {
        noticeHtml = `<li class="feed-notice">No articles in the last ${hoursLabel(window.__widenFrom)} — showing the last ${hoursLabel(parseInt(state.hours, 10))}.</li>`;
      }
      window.__widenFrom = null;
      if (Number.isFinite(data.snapshot_age_s)) {
        const mins = Math.max(1, Math.floor(data.snapshot_age_s / 60));
        noticeHtml += `<li class="feed-notice" role="status">Showing saved articles from ${mins} minute${mins === 1 ? '' : 's'} ago.</li>`;
      }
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
      if (!Number.isFinite(data.snapshot_age_s)) saveFeedSnapshot();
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
    if (!resp.ok || data.error || !data.gal_earliest_date || !data.gal_latest_date) {
      document.getElementById('stats').textContent = 'Article statistics unavailable';
      return;
    }
    dataWindow.earliest = data.gal_earliest_date;
    dataWindow.latest = data.gal_latest_date;
    document.getElementById('stats').innerHTML =
      `<span>${data.gal_articles.toLocaleString()} articles</span>` +
      `<span>${data.gal_sources.toLocaleString()} source domains</span>` +
      `<span>Latest crawl ${esc(data.gal_latest_ago)}</span>` +
      `<span>${esc(dataWindow.earliest)} – ${esc(dataWindow.latest)} UTC</span>`;
    for (const id of ['dateFrom', 'dateTo']) {
      const picker = document.getElementById(id);
      picker.min = dataWindow.earliest;
      picker.max = dataWindow.latest;
    }
  } catch (err) {
    document.getElementById('stats').textContent = 'Article statistics unavailable';
  }
}

async function fetchGalFacets() {
  try {
    const resp = await fetch('/api/gal_facets');
    const data = await resp.json();
    if (data.error) return;
    const sel = document.getElementById('languageSelect');
    if (!sel) return;
    const existing = new Set(Array.from(sel.options, option => option.value));
    for (const language of data.languages || []) {
      if (!existing.has(language.code)) {
        sel.add(new Option(`${language.name} (${compact(language.count)})`, language.code));
      }
    }
    syncLanguageControls();
  } catch (_) { /* non-fatal */ }
}

const topicMenu = document.getElementById('topicMenu');
const siteMenu = document.getElementById('siteMenu');
const siteHeader = document.querySelector('header');
const coverageNav = document.querySelector('.coverage-nav');
const topicsAside = document.getElementById('topics');
function syncStickyHeaderOffset() {
  if (!siteHeader) return;
  const root = document.documentElement;
  const headerH = Math.ceil(siteHeader.offsetHeight);
  const bottom = Math.ceil(siteHeader.getBoundingClientRect().bottom);
  if (headerH > 0) root.style.setProperty('--header-h', headerH + 'px');
  if (bottom > 0) root.style.setProperty('--sticky-header-h', (bottom + 6) + 'px');
  const navH = coverageNav ? Math.ceil(coverageNav.offsetHeight) : 0;
  if (headerH > 0) root.style.setProperty('--sticky-bar-h', (headerH + navH) + 'px');
}
syncStickyHeaderOffset();
if (typeof ResizeObserver === 'function' && siteHeader) {
  const ro = new ResizeObserver(syncStickyHeaderOffset);
  ro.observe(siteHeader);
  if (coverageNav) ro.observe(coverageNav);
}
window.addEventListener('resize', syncStickyHeaderOffset, { passive: true });
const compactTopics = window.matchMedia('(max-width: 60rem)');
const topicSearch = document.getElementById('topicSearch');
topicSearch.addEventListener('input', () => {
  showTopics(topicTab);
  (compactTopics.matches ? topicsAside : document.getElementById('topicScroll')).scrollTop = 0;
});
document.getElementById('topicClose').addEventListener('click', () => {
  setTopicMenu(false);
  topicMenu.focus({ preventScroll: true });
});
function setTopicMenu(open) {
  if (open) {
    siteMenu.setAttribute('aria-expanded', 'false');
    syncStickyHeaderOffset();
  } else if (compactTopics.matches && topicSearch.value) {
    topicSearch.value = '';
    showTopics(topicTab);
  }
  topicMenu.setAttribute('aria-expanded', String(open));
  if (open && compactTopics.matches) topicsAside.scrollTop = 0;
}
compactTopics.addEventListener('change', () => setTopicMenu(false));
document.addEventListener('keydown', event => {
  if (!(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey || event.key.toLowerCase() !== 'k') return;
  if (event.target.closest('input, textarea, select, [contenteditable]')) return;
  if (document.querySelector('dialog[open], .pill-modal, .pill-info-modal')) return;
  event.preventDefault();
  if (compactTopics.matches) setTopicMenu(true);
  else setTopicsCollapsed(false, false);
  topicSearch.focus();
  topicSearch.select();
});
topicMenu.addEventListener('click', () => {
  const open = topicMenu.getAttribute('aria-expanded') !== 'true';
  setTopicMenu(open);
  if (open) document.getElementById('allTopics').focus({ preventScroll: true });
});
siteMenu.addEventListener('click', () => {
  setTopicMenu(false);
  siteMenu.setAttribute('aria-expanded', String(siteMenu.getAttribute('aria-expanded') !== 'true'));
});
// Dismiss the floating Topics sheet on outside click when in compact mode.
document.addEventListener('click', (event) => {
  if (!topicMenu.offsetWidth || topicMenu.getAttribute('aria-expanded') !== 'true') return;
  if (event.composedPath().includes(topicsAside)) return;
  if (topicMenu.contains(event.target)) return;
  if (event.target.closest('#skipTopics, #backToTopics')) return;
  setTopicMenu(false);
});
// Keyboard focus must not move behind the open sheet.
document.addEventListener('focusin', (event) => {
  if (!topicMenu.offsetWidth || topicMenu.getAttribute('aria-expanded') !== 'true') return;
  if (topicsAside.contains(event.target) || event.target === topicMenu) return;
  setTopicMenu(false);
});
window.addEventListener('resize', () => {
  if (topicMenu.getAttribute('aria-expanded') === 'true') syncStickyHeaderOffset();
}, { passive: true });
// Keep server-rendered navigation links visible until both buttons work.
topicMenu.hidden = false;
siteMenu.hidden = false;
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !topicMenu.offsetWidth || document.querySelector('dialog[open]')) return;
  for (const button of [topicMenu, siteMenu]) {
    if (button.getAttribute('aria-expanded') !== 'true') continue;
    if (button === topicMenu) setTopicMenu(false);
    else button.setAttribute('aria-expanded', 'false');
    button.focus();
  }
});
for (const id of ['skipTopics', 'backToTopics']) {
  document.getElementById(id).addEventListener('click', () => {
    setTopicMenu(true);
    setTopicsCollapsed(false, false);
  });
}
document.getElementById('clearTopic').addEventListener('click', () => selectTopic(null));

// --- Topics layout: collapse, resize, persisted width ------------------------
const topicsLayout = document.querySelector('.dashboard-layout');
const topicsResizer = document.getElementById('topicsResizer');
const topicsCollapse = document.getElementById('topicsCollapse');
const topicsReveal = document.getElementById('topicsReveal');
const TOPICS_WIDTH_KEY = 'gdelt-topics-width';
const TOPICS_COLLAPSED_KEY = 'gdelt-topics-collapsed';
const TOPICS_MIN_WIDTH = 17 * 16;
const TOPICS_SNAP_COLLAPSE_WIDTH = 13.5 * 16;
const TOPICS_DEFAULT_WIDTH = 23 * 16;
const TOPICS_MAX_WIDTH = 34 * 16;
let setTopicsCollapsed = () => {};
if (topicsLayout && topicsResizer && topicsCollapse && topicsReveal) {
  let topicsPreferredWidth = TOPICS_DEFAULT_WIDTH;
  let topicsAppliedWidth = TOPICS_DEFAULT_WIDTH;
  const topicsMaxWidth = () => {
    const available = topicsLayout.clientWidth - 28 * 16;
    return Math.max(TOPICS_MIN_WIDTH, Math.min(TOPICS_MAX_WIDTH, available));
  };
  const applyTopicsWidth = (px, persist) => {
    topicsPreferredWidth = Math.max(TOPICS_MIN_WIDTH, Math.min(TOPICS_MAX_WIDTH, Math.round(px)));
    topicsAppliedWidth = Math.min(topicsPreferredWidth, topicsMaxWidth());
    topicsLayout.style.setProperty('--topics-width', topicsAppliedWidth + 'px');
    topicsResizer.setAttribute('aria-valuenow', String(topicsAppliedWidth));
    topicsResizer.setAttribute('aria-valuemin', String(TOPICS_MIN_WIDTH));
    topicsResizer.setAttribute('aria-valuemax', String(topicsMaxWidth()));
    topicsResizer.setAttribute('aria-valuetext', `${(topicsAppliedWidth / 16).toFixed(1)}rem`);
    if (persist) {
      try { localStorage.setItem(TOPICS_WIDTH_KEY, String(topicsPreferredWidth)); } catch (_) {}
    }
  };
  setTopicsCollapsed = (collapsed, moveFocus) => {
    topicsLayout.classList.toggle('topics-collapsed', collapsed);
    topicsCollapse.setAttribute('aria-expanded', String(!collapsed));
    topicsReveal.setAttribute('aria-expanded', String(!collapsed));
    try { localStorage.setItem(TOPICS_COLLAPSED_KEY, collapsed ? '1' : '0'); } catch (_) {}
    if (moveFocus) (collapsed ? topicsReveal : topicsCollapse).focus();
  };
  let storedWidth = null;
  let storedCollapsed = false;
  try {
    storedWidth = Number.parseInt(localStorage.getItem(TOPICS_WIDTH_KEY) || '', 10);
    storedCollapsed = localStorage.getItem(TOPICS_COLLAPSED_KEY) === '1';
  } catch (_) {}
  applyTopicsWidth(Number.isFinite(storedWidth) ? storedWidth : TOPICS_DEFAULT_WIDTH, false);
  setTopicsCollapsed(storedCollapsed, false);

  topicsCollapse.addEventListener('click', () => setTopicsCollapsed(true, true));
  topicsReveal.addEventListener('click', () => setTopicsCollapsed(false, true));
  topicsResizer.addEventListener('keydown', event => {
    const step = event.shiftKey ? 64 : 16;
    if (event.key === 'ArrowLeft') applyTopicsWidth(topicsAppliedWidth + step, true);
    else if (event.key === 'ArrowRight') applyTopicsWidth(topicsAppliedWidth - step, true);
    else if (event.key === 'Home') applyTopicsWidth(TOPICS_MIN_WIDTH, true);
    else if (event.key === 'End') applyTopicsWidth(topicsMaxWidth(), true);
    else return;
    event.preventDefault();
  });
  topicsResizer.addEventListener('dblclick', () => applyTopicsWidth(TOPICS_DEFAULT_WIDTH, true));

  let topicsDrag = null;
  topicsResizer.addEventListener('pointerdown', event => {
    if (event.button !== undefined && event.button !== 0) return;
    topicsDrag = { id: event.pointerId, startX: event.clientX, startWidth: topicsAppliedWidth };
    topicsResizer.classList.add('is-dragging');
    topicsLayout.classList.add('is-resizing');
    if (topicsResizer.setPointerCapture) topicsResizer.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  topicsResizer.addEventListener('pointermove', event => {
    if (!topicsDrag || event.pointerId !== topicsDrag.id) return;
    const raw = topicsDrag.startWidth - (event.clientX - topicsDrag.startX);
    if (raw < TOPICS_SNAP_COLLAPSE_WIDTH) {
      topicsDrag.snappedCollapse = true;
      setTopicsCollapsed(true, false);
      endTopicsDrag(event);
      return;
    }
    applyTopicsWidth(raw, false);
  });
  const endTopicsDrag = event => {
    if (!topicsDrag || (event && event.pointerId !== topicsDrag.id)) return;
    const didSnap = Boolean(topicsDrag.snappedCollapse);
    topicsDrag = null;
    topicsResizer.classList.remove('is-dragging');
    topicsLayout.classList.remove('is-resizing');
    if (!didSnap) {
      try { localStorage.setItem(TOPICS_WIDTH_KEY, String(topicsPreferredWidth)); } catch (_) {}
    }
    if (topicsResizer.releasePointerCapture && event) {
      try { topicsResizer.releasePointerCapture(event.pointerId); } catch (_) {}
    }
  };
  topicsResizer.addEventListener('pointerup', endTopicsDrag);
  topicsResizer.addEventListener('pointercancel', endTopicsDrag);
  window.addEventListener('resize', () => applyTopicsWidth(topicsPreferredWidth, false));
}

let showCharts = false;
const chartToggle = document.getElementById('chartToggle');
chartToggle.addEventListener('click', () => {
  showCharts = !showCharts;
  chartToggle.setAttribute('aria-pressed', String(showCharts));
  document.getElementById('viewsBar').classList.toggle('show-charts', showCharts);
  document.getElementById('chartHelp').hidden = !showCharts;
  renderActivity();
  refreshTopicActivity();
});

const STAR_KEY = 'gdelt-starred-topics';
function readStars() {
  try {
    const stored = JSON.parse(localStorage.getItem(STAR_KEY));
    if (Array.isArray(stored)) return new Set(stored.filter(id => typeof id === 'string'));
  } catch (_) { /* Storage may be disabled. */ }
  return new Set();
}
const starredTopics = readStars();
let topicTab = starredTopics.size > 0 ? 'following' : 'all';

const RISING_RATIO = 1.5;
const RISING_MIN_RECENT = 10;
const ACTIVITY_STALE_MS = 90 * 60000;
const RISING_MIN_TITLES = 10;
// Volume alone can be one report syndicated many times, so different headlines must rise too.
const isRising = item => Number.isFinite(item?.trend) && item.trend >= RISING_RATIO && item.recent >= RISING_MIN_RECENT &&
  item.recent_titles >= RISING_MIN_TITLES && Number.isFinite(item.title_trend) && item.title_trend >= RISING_RATIO;
// Rows in their grouped order, each remembering the list it returns to.
let topicRows = [];
let activity = { topics: {}, generated_at: '', stale: false, failed: false };
let previews = {};
let previewsAt = 0;
const collapsedGroups = new Set();

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function topicName(id) {
  return viewsById[id]?.name || id;
}

function liveItem(id) {
  return activity.stale ? undefined : activity.topics[id];
}

function risingTopics() {
  return topicRows.map(row => row.choice.dataset.topic).filter(id => isRising(liveItem(id)))
    .sort((a, b) => liveItem(b).trend - liveItem(a).trend ||
      liveItem(b).recent - liveItem(a).recent || topicName(a).localeCompare(topicName(b)));
}

function matchingHeadline(id, query) {
  return previews[id]?.stories.find(story => story.title.toLowerCase().includes(query))?.title || '';
}

function placeRows(order) {
  const list = document.getElementById('trendingList');
  if (!list) return;
  const focused = document.activeElement;
  const move = (parent, choices) => {
    const current = Array.from(parent.children);
    if (current.length === choices.length && choices.every((choice, i) => current[i] === choice)) return;
    for (const choice of choices) parent.appendChild(choice);
  };
  if (order) {
    move(list, order.map(id => topicRows.find(row => row.choice.dataset.topic === id).choice));
  }
  for (const home of new Set(topicRows.map(row => row.home))) {
    move(home, topicRows.filter(row => row.home === home &&
      !order?.includes(row.choice.dataset.topic)).map(row => row.choice));
  }
  if (focused && focused !== document.activeElement && focused.isConnected) {
    focused.focus({ preventScroll: true });
  }
}

function showTopics(tab) {
  topicTab = tab;
  const choices = Array.from(document.querySelectorAll('.topic-choice'));
  const hasStars = choices.some(choice => starredTopics.has(choice.dataset.topic));
  for (const [id, name] of [['allTopics', 'all'], ['myTopics', 'following'], ['trendingTopics', 'trending']]) {
    document.getElementById(id).setAttribute('aria-pressed', String(tab === name));
  }
  const query = topicSearch.value.trim().toLowerCase();
  const rising = tab === 'trending' ? risingTopics() : null;
  placeRows(rising);
  let visible = 0;
  for (const choice of choices) {
    const id = choice.dataset.topic;
    const saved = starredTopics.has(id);
    const named = choice.querySelector('.view-pill-name').textContent.toLowerCase().includes(query);
    const headline = query && !named ? matchingHeadline(id, query) : '';
    choice.hidden = (tab === 'following' && !saved) || (rising && !rising.includes(id)) ||
      !(named || headline);
    if (!choice.hidden) visible++;
    const match = choice.querySelector('.topic-match');
    match.textContent = headline;
    match.hidden = !headline;
    const star = choice.querySelector('.topic-star');
    star.textContent = saved ? '★' : '☆';
    star.setAttribute('aria-pressed', String(saved));
  }
  for (const row of document.querySelectorAll('#viewsBar .topic-row')) {
    const list = row.querySelector('.pill-row-pills');
    const count = Array.from(list.children).filter(choice => !choice.hidden).length;
    row.hidden = !count;
    const collapsed = !query && collapsedGroups.has(row.dataset.group);
    list.hidden = collapsed;
    row.querySelector('.topic-group-toggle').setAttribute('aria-expanded', String(!collapsed));
    row.querySelector('.topic-group-count').textContent = String(count);
  }
  let message = '';
  if (choices.length && !visible) {
    if (tab === 'following' && !hasStars) message = 'Star a topic to follow it.';
    else if (query) {
      // From All, three characters also search stories and names below.
      if (tab !== 'all') {
        const scope = tab === 'following' ? 'Following' : 'Trending';
        message = `No matching topics or selected Now headlines in ${scope}. Choose All to search stories and names.`;
      } else if (query.length < 3) message = 'No matching topics or selected Now headlines.';
    } else if (tab !== 'trending') message = 'No matching topics.';
    else if (activity.failed || !activity.generated_at) message = 'Trending needs current activity data.';
    else if (activity.stale) message = 'Trending is paused while the activity snapshot is stale.';
    else message = 'Nothing is breaking out right now.';
  }
  const empty = document.getElementById('topicEmpty');
  empty.textContent = message;
  empty.hidden = !message;
  renderBreakout();
  if (typeof updateDiscovery === 'function') updateDiscovery();
}

function sparkline(hourly, rising) {
  const ns = 'http://www.w3.org/2000/svg';
  const values = hourly.slice(-24);
  const peak = Math.max(1, ...values);
  const points = values.map((value, i) =>
    `${(i * 96 / Math.max(1, values.length - 1)).toFixed(1)},${(23 - value / peak * 21).toFixed(1)}`);
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('class', 'topic-spark' + (rising ? ' is-rising' : ''));
  svg.setAttribute('viewBox', '0 0 96 24');
  svg.setAttribute('preserveAspectRatio', 'none');
  svg.setAttribute('aria-hidden', 'true');
  const title = document.createElementNS(ns, 'title');
  title.textContent = `Articles per hour over 24h, oldest to newest. Peak: ${Math.max(...values).toLocaleString()}/h. Each chart has its own scale.`;
  svg.appendChild(title);
  for (const [tag, className, d] of [
    ['path', 'spark-area', `M0,23 L${points.join(' L')} L96,23 Z`],
    ['path', 'spark-line', `M${points.join(' L')}`],
  ]) {
    const path = document.createElementNS(ns, tag);
    path.setAttribute('class', className);
    path.setAttribute('d', d);
    svg.appendChild(path);
  }
  return svg;
}

function ratioLabel(item) {
  if (item.trend === null) return item.recent ? 'new' : '—';
  return (item.trend > 1 ? '↑' : item.trend < 1 ? '↓' : '→') + item.trend + '×';
}

function renderActivity() {
  for (const { choice } of topicRows) {
    const item = liveItem(choice.dataset.topic);
    const button = choice.querySelector('.view-pill');
    const signal = choice.querySelector('.topic-signal');
    button.querySelector('.topic-spark')?.remove();
    signal.textContent = '';
    // Dated 7-day charts stay honest even when the snapshot is stale.
    const hourly = activity.topics[choice.dataset.topic]?.hourly;
    if (showCharts && hourly) drawTopicVolume(choice, activity.hourly_start, hourly);
    if (!item) continue;
    signal.textContent = item.count.toLocaleString();
    const change = el('span', isRising(item) ? 'is-rising' : '', ratioLabel(item));
    signal.appendChild(change);
    signal.title = 'Tagged articles in this window · Raw article volume, last 3h vs previous 24h average';
    if (item.hourly) {
      button.appendChild(sparkline(item.hourly, isRising(item)));
    }
  }
  document.getElementById('topicLegend').hidden = !document.querySelector('.view-pill .topic-spark');
}

function agoLabel(minutes) {
  return minutes < 60 ? `${Math.max(0, Math.floor(minutes))}m` : `${Math.floor(minutes / 60)}h`;
}

function briefingAgeLabel(preview) {
  return `Now briefing ${agoLabel(preview.age_minutes + (Date.now() - previewsAt) / 60000)} old`;
}

function renderBreakout() {
  const section = document.getElementById('topicBreakout');
  const list = document.getElementById('breakoutList');
  const top = topicTab === 'all' && !topicSearch.value.trim() ? risingTopics().slice(0, 2) : [];
  section.hidden = !top.length;
  const signature = JSON.stringify(top.map(id => [id, liveItem(id)]));
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  const focused = document.activeElement?.dataset?.breakout;
  list.textContent = '';
  for (const id of top) {
    const item = liveItem(id);
    const card = el('button', 'breakout-item');
    card.type = 'button';
    card.dataset.breakout = id;
    const head = el('span', 'breakout-head');
    head.appendChild(el('span', 'breakout-name', topicName(id)));
    const ratio = el('span', 'breakout-ratio', ratioLabel(item));
    ratio.title = 'Raw article volume, not a count of events';
    head.appendChild(ratio);
    card.appendChild(head);
    if (item.hourly) card.appendChild(sparkline(item.hourly, true));
    card.appendChild(el('span', 'breakout-meta',
      `${item.recent.toLocaleString()} tagged articles · ${item.recent_titles.toLocaleString()} distinct headlines`));
    card.addEventListener('click', () => selectTopic(viewsById[id]));
    list.appendChild(card);
    if (focused === id) card.focus({ preventScroll: true });
  }
}

function relatedTopics(id) {
  const clusters = new Set(previews[id]?.stories.map(story => story.cluster).filter(Boolean));
  return topicRows.map(row => row.choice.dataset.topic)
    .filter(other => other !== id && previews[other])
    .map(other => ({ id: other, shared: new Set(previews[other].stories
      .map(story => story.cluster).filter(cluster => clusters.has(cluster))).size }))
    .filter(entry => entry.shared)
    .sort((a, b) => b.shared - a.shared || topicName(a.id).localeCompare(topicName(b.id)))
    .slice(0, 3);
}

function renderPreview(choice) {
  const box = choice.querySelector('.topic-preview');
  if (box.hidden) return;
  const id = choice.dataset.topic;
  const preview = previews[id];
  box.textContent = '';
  if (!preview) {
    box.appendChild(el('p', 'preview-description',
      viewsById[id]?.description || 'No current briefing headlines for this topic.'));
    return;
  }
  box.appendChild(el('p', 'preview-age', briefingAgeLabel(preview)));
  const list = el('ul');
  for (const story of preview.stories.slice(0, 3)) {
    const row = el('li');
    const status = { NEW: 'New', ONGOING: 'Developing' }[story.section];
    if (status) row.appendChild(el('span', 'preview-status', status));
    row.appendChild(el('span', 'preview-title', story.title));
    list.appendChild(row);
  }
  box.appendChild(list);
  const related = relatedTopics(id);
  if (!related.length) return;
  const links = el('div', 'preview-related');
  links.appendChild(el('span', '', 'Shares stories with'));
  for (const entry of related) {
    const link = el('button', '', topicName(entry.id));
    link.type = 'button';
    link.addEventListener('click', () => selectTopic(viewsById[entry.id]));
    links.appendChild(link);
  }
  box.appendChild(links);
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
    showTopics(topicTab);
  });
  const signal = document.createElement('span');
  signal.className = 'topic-signal';
  button.appendChild(signal);
  const preview = document.createElement('div');
  preview.className = 'topic-preview';
  preview.id = 'preview-' + view.id;
  preview.hidden = true;
  const expand = document.createElement('button');
  expand.className = 'topic-expand';
  expand.textContent = '⌄';
  expand.setAttribute('aria-label', 'Preview ' + view.name);
  expand.setAttribute('aria-expanded', 'false');
  expand.setAttribute('aria-controls', preview.id);
  expand.addEventListener('click', () => {
    preview.hidden = !preview.hidden;
    expand.setAttribute('aria-expanded', String(!preview.hidden));
    renderPreview(choice);
  });
  const match = document.createElement('span');
  match.className = 'topic-match';
  match.hidden = true;
  choice.appendChild(button);
  choice.appendChild(star);
  choice.appendChild(expand);
  choice.appendChild(match);
  choice.appendChild(preview);
  return choice;
}

function topicGroup(group, index) {
  const row = document.createElement('div');
  row.className = 'pill-row topic-row';
  row.dataset.group = group;
  const list = document.createElement('div');
  list.className = 'pill-row-pills';
  list.id = 'topicGroup' + index;
  const label = el('h2', 'pill-row-label');
  const toggle = el('button', 'topic-group-toggle');
  toggle.type = 'button';
  toggle.setAttribute('aria-controls', list.id);
  toggle.appendChild(el('span', '', group));
  toggle.appendChild(el('span', 'topic-group-count'));
  toggle.addEventListener('click', () => {
    if (collapsedGroups.has(group)) collapsedGroups.delete(group);
    else collapsedGroups.add(group);
    showTopics(topicTab);
  });
  label.appendChild(toggle);
  row.appendChild(label);
  row.appendChild(list);
  return { row, list };
}

async function refreshTopicPreviews() {
  try {
    const resp = await fetch('/api/topic_previews');
    if (!resp.ok) throw new Error('Previews unavailable');
    previews = (await resp.json()).topics;
    previewsAt = Date.now();
  } catch (_) {
    previews = {};
  }
  showTopics(topicTab);
  for (const { choice } of topicRows) renderPreview(choice);
}

document.getElementById('myTopics').addEventListener('click', () => showTopics('following'));
document.getElementById('allTopics').addEventListener('click', () => showTopics('all'));
document.getElementById('trendingTopics').addEventListener('click', () => showTopics('trending'));
document.getElementById('activityRetry').addEventListener('click', () => refreshTopicActivity(true));

function setTopic(view) {
  state.view = view ? view.id : '';
  state.page = 1;
  if (!view) {
    state.match_types = ['legal'];
    return;
  }
  if (!view.available_match_types?.length) return;
  const current = new Set(state.match_types);
  const valid = view.available_match_types.some(profile =>
    profile.match_types.length === current.size && profile.match_types.every(t => current.has(t)));
  if (!valid && Array.isArray(view.default_match_types)) state.match_types = [...view.default_match_types];
}

function selectTopic(view) {
  setTopicMenu(false);
  setTopic(view);
  renderMatchProfile();
  resetDailyRecap();
  updateUrl();
  fetchArticles();
  if (typeof fetchBriefing === 'function') fetchBriefing();
  document.getElementById('coverage').focus({ preventScroll: true });
  window.scrollTo({ top: 0 });
}

function regionLabel(from, to) {
  const fmt = value => value.slice(0, 19).replace('T', ' ');
  if (!from) return 'Through ' + fmt(to) + ' UTC';
  if (!to) return 'From ' + fmt(from) + ' UTC';
  return fmt(from) + ' – ' + fmt(to) + ' UTC';
}

function articleWindowLabel() {
  if (state.date_from || state.date_to) return regionLabel(state.date_from, state.date_to);
  return hoursLabel(state.hours);
}

function selectRegion(view, from, to) {
  const changed = state.view !== view;
  setTopicMenu(false);
  setTopic(viewsById[view]);
  Object.assign(state, { hours: '', date_from: from, date_to: to });
  document.getElementById('dateFrom').value = from.slice(0, 10);
  document.getElementById('dateTo').value = to.slice(0, 10);
  // Keep results in view without changing the reader's saved drawer preference.
  setMoreFiltersOpen(false);
  updateUrl();
  if (changed) {
    renderMatchProfile();
    resetDailyRecap();
    if (typeof fetchBriefing === 'function') fetchBriefing();
  }
  fetchArticles();
  jumpToArticles();
}

// One Tab stop per chart. Arrow keys move focus without changing the feed.
function moveChartFocus(event) {
  const buttons = Array.from(event.currentTarget.querySelectorAll('button'));
  const index = buttons.indexOf(event.target);
  const last = buttons.length - 1;
  const next = {
    ArrowLeft: index === 0 ? last : index - 1,
    ArrowRight: index === last ? 0 : index + 1,
    Home: 0,
    End: last,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  event.target.tabIndex = -1;
  buttons[next].tabIndex = 0;
  buttons[next].focus();
}

function drawTopicVolume(choice, start, hourly) {
  const view = choice.dataset.topic;
  const name = viewsById[view].name;
  let chart = choice.querySelector('.topic-sparkline');
  if (!chart) {
    chart = document.getElementById('topicSparkline').content.firstElementChild.cloneNode(true);
    chart.setAttribute('aria-label', name + ' articles per hour, past seven days');
    chart.onkeydown = moveChartFocus;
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

  // The rolling day starts at the snapshot's UTC time, not at midnight.
  const iso = ms => new Date(ms).toISOString().replace('.000Z', 'Z');
  const dayLabel = new Intl.DateTimeFormat('en', { month: 'short', day: 'numeric', timeZone: 'UTC' });
  const buttons = chart.querySelectorAll('button');
  for (let day = 0; day < 7; day++) {
    const offset = Date.parse(start) + day * 86400000;
    const from = iso(offset);
    const to = iso(offset + 86400000 - 1000);
    const total = hourly.slice(day * 24, (day + 1) * 24).reduce((a, b) => a + b, 0);
    const button = buttons[day] || document.createElement('button');
    button.textContent = dayLabel.format(offset);
    button.title = name + ' · ' + total.toLocaleString() + ' articles · ' + regionLabel(from, to);
    button.setAttribute('aria-label', button.title);
    button.onclick = () => selectRegion(view, from, to);
    if (!button.parentNode) {
      button.tabIndex = day === 6 ? 0 : -1;
      chart.appendChild(button);
    }
  }
}

let activityWindow = '';
function showActivityNotice(message) {
  document.getElementById('activityErrorText').textContent = message;
  document.getElementById('activityError').hidden = !message;
}

function activityTimeLabel(stamp, frozen) {
  const date = new Date(stamp);
  if (frozen) return ' · Preview snapshot · ' + dashboardStamp(date, { year: 'numeric' });
  const day = d => d.toLocaleDateString('en-US', { timeZone: dashboardZone() });
  const today = day(date) === day(new Date());
  return ' · as of ' + dashboardStamp(date, today ? { month: undefined, day: undefined } : {});
}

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
    activity = { ...data, failed: false,
      stale: data.frozen_preview !== true &&
        !(Date.now() - Date.parse(data.generated_at) <= ACTIVITY_STALE_MS) };
    document.getElementById('activityTime').textContent =
      activityTimeLabel(data.generated_at, data.frozen_preview === true);
    showActivityNotice(activity.stale
      ? 'Activity snapshot is stale, so counts and trends are hidden.' : '');
  } catch (_) {
    if (activityWindow !== query) return;
    activityWindow = '';
    activity = { topics: {}, generated_at: '', stale: false, failed: true };
    document.getElementById('activityTime').textContent = '';
    showActivityNotice('Topic activity is unavailable. You can still browse topics.');
    choices.forEach(el => el.querySelector('.topic-sparkline')?.remove());
  }
  renderActivity();
  showTopics(topicTab);
}

async function fetchViews() {
  try {
    const resp = await fetch('/api/views');
    const data = await resp.json();
    const bar = document.getElementById('viewsBar');
    bar.innerHTML = '';
    topicRows = [];
    const trendingList = document.createElement('div');
    trendingList.id = 'trendingList';
    bar.appendChild(trendingList);
    const GROUP_ORDER = ["Technology & AI", "Security", "Health & Science", "World & Economy"];
    const pilotViews = new Set(radarPilotViews());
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
      const { row, list: rowPills } = topicGroup(group, orderedGroups.indexOf(group));
      for (const v of pills) {
        const btn = document.createElement('button');
        btn.className = 'view-pill' + (state.view === v.id ? ' active' : '');
        const labelSpan = document.createElement('span');
        labelSpan.className = 'view-pill-name';
        labelSpan.textContent = v.name;
        btn.appendChild(labelSpan);
        if (v.description) btn.dataset.tip = v.description;
        btn.dataset.viewId = v.id;

        btn.addEventListener('pointerenter', () => {
          if (state.view === v.id) return;
          prefetchCombo(v.id, state.hours);
        });

        btn.addEventListener('click', () => selectTopic(state.view === v.id ? null : v));
        const choice = topicChoice(v, btn);
        if (v.custom) {
          const badge = document.createElement('span');
          badge.className = 'pill-badge-custom';
          badge.textContent = v.job_status === 'completed' ? 'custom' : v.job_status || 'building...';
          btn.appendChild(badge);

          const delBtn = document.createElement('button');
          delBtn.className = 'pill-delete-btn';
          delBtn.textContent = '\u00d7';
          delBtn.title = 'Delete ' + v.name;
          delBtn.setAttribute('aria-label', delBtn.title);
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
              resetDailyRecap();
              fetchArticles();
              if (typeof fetchBriefing === 'function') fetchBriefing();
            }
          });
          choice.insertBefore(delBtn, choice.querySelector('.topic-match'));
        }
        rowPills.appendChild(choice);
        topicRows.push({ choice, home: rowPills });
      }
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

    const followable = topicRows.some(row => starredTopics.has(row.choice.dataset.topic)) &&
      (!state.view || starredTopics.has(state.view));
    renderActivity();
    showTopics(topicTab === 'following' && !followable ? 'all' : topicTab);
    refreshTopicActivity(true);
    refreshTopicPreviews();

    // A cached shell may describe another URL. Resolve the requested pill
    // against the current reader's views as soon as they are available.
    const requested = (new URLSearchParams(location.search).get('view') || '').trim();
    if (!state.view && viewsById[requested]) {
      state.view = requested;
      resetDailyRecap();
      fetchArticles();
      if (typeof fetchBriefing === 'function') fetchBriefing();
    }

    syncFeedControls();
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
    document.getElementById('viewsBar').textContent = 'Topics unavailable. Reload to try again.';
  }
}

// --- Discovery: stories and names beyond the topic list ---------------------
let discoveryKey = '';
let discoveryGeneration = 0;
let discoveryTimer = null;
let discoveryController = null;

function discoveryDate(stamp, options) {
  return new Date(stamp).toLocaleString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC', ...options });
}

function discoveryBlock(title, note) {
  const block = el('div', 'discovery-block');
  block.appendChild(el('h3', '', title));
  if (note) block.appendChild(el('p', 'discovery-note', note));
  document.getElementById('discoveryResults').appendChild(block);
  return block;
}

function discoveryButton(parent, label, detail, action) {
  const button = el(action ? 'button' : 'span', 'discovery-chip');
  if (action) button.type = 'button';
  button.appendChild(el('span', '', label));
  if (detail) button.appendChild(el('small', '', detail));
  if (action) button.addEventListener('click', action);
  parent.appendChild(button);
}

function noteUnverified(block, entries) {
  if (!entries.some(entry => entry.kind === 'Unverified name')) return;
  block.appendChild(el('p', 'discovery-note',
    'GDELT tagged this as a person, but the name overlaps a company or organization.'));
}

function nameKind(kind) {
  return kind === 'Person' ? 'Person (automated label)' : kind;
}

function searchFor(name) {
  topicSearch.value = name;
  // The clicked button is about to go. Don't raise a touch keyboard for it.
  (_hoverCapable ? topicSearch : topicsAside).focus({ preventScroll: true });
  topicSearch.dispatchEvent(new Event('input', { bubbles: true }));
}

function storyHref(story) {
  if (story.cluster) {
    return /^[A-Za-z0-9_-]{1,64}$/.test(story.cluster) ? '/event/' + story.cluster : '';
  }
  return /^https?:\/\/[^\s<>"'\\]+$/i.test(story.url) ? story.url : '';
}

function renderDiscovery(query, data) {
  const needle = query.toLowerCase();
  const topics = data.topics.filter(topic => viewsById[topic.id]);
  const stories = data.stories.filter(storyHref);
  const firm = data.registry.find(name => name.toLowerCase() === needle);
  const companies = data.companies || [];
  const related = data.related || [];
  const found = companies.length || stories.length || topics.length ||
    data.entities.length || data.registry.length;
  const status = document.getElementById('discoveryStatus');
  if (!found) status.textContent = `No stories or names match “${query}” in this window.`;
  else if (!data.matched) status.textContent = 'No article titles or summaries match. Names are listed below.';
  else if (data.truncated) status.textContent = `Newest ${data.matched} matching articles; topic counts are within those.`;
  else status.textContent = `${data.matched.toLocaleString()} matching ${data.matched === 1 ? 'article' : 'articles'}.`;
  const [from, to] = [discoveryDate(data.start), discoveryDate(data.end)];
  // "Dec 22–25", or both months when the window crosses one.
  const range = from === to ? from : `${from}–${to.startsWith(from.slice(0, 4)) ? to.slice(4) : to}`;
  const scope = el('p', 'discovery-scope', `${range} · All languages · titles & summaries`);
  document.getElementById('discoveryResults').appendChild(scope);
  if (Date.now() - Date.parse(data.end) > 90 * 60000) {
    const older = new Date(data.end).getUTCFullYear() !== new Date().getUTCFullYear();
    const through = dashboardStamp(new Date(data.end), older ? { year: 'numeric' } : {});
    document.getElementById('discoveryResults').appendChild(
      el('p', 'discovery-note discovery-stale', `Index through ${through} · snapshot`));
  }

  if (companies.length) {
    const possible = companies.some(company => company.via === 'Possible name · starts with');
    const block = possible
      ? discoveryBlock('Possible companies', `These registry names start with “${query}”. They may be unrelated.`)
      : discoveryBlock('Company matches', `Registry suggestions only. Article counts still match “${query}”.`);
    for (const company of companies) {
      discoveryButton(block, company.name, [
        company.symbol, company.exchange, company.via, company.as_of && `Registry ${company.as_of}`,
      ].filter(Boolean).join(' · '), null);
      const term = company.lookup || '';
      if (term.length < 3 || term.length > 80 || term.toLowerCase() === needle) continue;
      // The registry's lookup form is normalised; borrow the company's capitals.
      const lookup = company.name.toLowerCase().startsWith(term.toLowerCase())
        ? company.name.slice(0, term.length) : term;
      discoveryButton(block, `Search “${lookup}”`, '', () => searchFor(lookup));
    }
  }
  if (topics.length) {
    const block = discoveryBlock('Related topics', 'Tags on matching articles. Opens the full topic.');
    for (const topic of topics) {
      discoveryButton(block, topicName(topic.id), `${topic.count} ${topic.count === 1 ? 'article' : 'articles'}`,
        () => selectTopic(viewsById[topic.id]));
    }
  }
  if (firm) {
    const block = discoveryBlock('FDA device registry · not article counts', `“${firm}” appears in the device registry.`);
    for (const id of ['medical-devices', 'fda-agency']) {
      if (viewsById[id]) discoveryButton(block, topicName(id), '', () => selectTopic(viewsById[id]));
    }
  } else if (data.registry.length) {
    const block = discoveryBlock('FDA device registry · not article counts', 'Firm names starting this way.');
    for (const name of data.registry) {
      discoveryButton(block, name, '', name.length > 80 ? null : () => searchFor(name));
    }
  }
  if (data.entities.length) {
    const block = discoveryBlock('Companies, people & places',
      'GDELT name mentions · document counts are independent of article matches.');
    for (const entity of data.entities) {
      discoveryButton(block, entity.name,
        `${nameKind(entity.kind)} · ${entity.documents.toLocaleString()} ${entity.documents === 1 ? 'document' : 'documents'}`,
        // Already searched, or longer than a query may be.
        entity.name.toLowerCase() === needle || entity.name.length > 80 ? null : () => searchFor(entity.name));
    }
    noteUnverified(block, data.entities);
  }
  if (stories.length) renderDiscoveryStories(stories);
  if (related.length) {
    const block = discoveryBlock('Also mentioned',
      'GDELT names in matching coverage from multiple outlets. Not verified relationships.');
    for (const entry of related) {
      discoveryButton(block, entry.name, `${nameKind(entry.kind)} · ${entry.stories} matching reports`,
        entry.name.length > 80 ? null : () => searchFor(entry.name));
    }
    noteUnverified(block, related);
  }
}

function renderDiscoveryStories(stories) {
  const block = discoveryBlock('Recent coverage');
  const list = el('ol');
  for (const story of stories) {
    const item = el('li');
    const link = el('a', '', story.title);
    link.href = storyHref(story);
    if (!story.cluster) {
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
    }
    item.appendChild(link);
    const meta = el('p', 'discovery-meta');
    const when = el('time', 'zoned-time', zonedStamp(new Date(story.stamp)));
    when.setAttribute('datetime', story.stamp);
    meta.appendChild(when);
    meta.appendChild(el('span', '', [
      '', story.outlet, story.cluster ? 'Event' : 'Article',
      story.matched_in === 'title' ? '' : 'Title or summary match',
    ].filter((part, i) => i === 0 || part).join(' · ')));
    item.appendChild(meta);
    if (story.excerpt) item.appendChild(el('p', 'discovery-excerpt', story.excerpt));
    list.appendChild(item);
  }
  block.appendChild(list);
}

// Safe to call on every re-render: only a new query or tab does any work.
function updateDiscovery() {
  const query = topicSearch.value.trim();
  const key = `${topicTab}\n${query}`;
  if (key === discoveryKey) return;
  discoveryKey = key;
  const generation = ++discoveryGeneration;
  clearTimeout(discoveryTimer);
  discoveryController?.abort();
  const status = document.getElementById('discoveryStatus');
  document.getElementById('discovery').hidden = !query;
  document.getElementById('discoveryResults').textContent = '';
  status.textContent = '';
  if (!query) return;
  if (topicTab !== 'all') {
    status.textContent = `Showing ${topicTab === 'following' ? 'Following' : 'Trending'} only. Choose All to search stories and names.`;
    return;
  }
  if (query.length < 3 || !/[\p{L}\p{N}]/u.test(query)) {
    status.textContent = 'Type at least 3 characters to search stories and names.';
    return;
  }
  status.textContent = 'Searching stories and names…';
  discoveryTimer = setTimeout(async () => {
    discoveryController = new AbortController();
    try {
      const resp = await fetch('/api/discovery?q=' + encodeURIComponent(query),
        { signal: discoveryController.signal });
      if (!resp.ok) throw new Error('Search unavailable');
      const data = await resp.json();
      if (generation === discoveryGeneration) renderDiscovery(query, data);
    } catch (_) {
      if (generation !== discoveryGeneration) return;
      document.getElementById('discoveryResults').textContent = '';
      status.textContent = 'Story and name search is unavailable. Topic filtering still works.';
    }
  }, 250);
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
      const candidates = info.candidate_source || 'keywords or similarity to the topic description';
      html += `<strong>How articles get in</strong>
        <p>We find candidates through ${esc(candidates)}. An AI judge${info.judge_model ? ' (' + esc(info.judge_model) + ')' : ''} reviews eligible matches.
        ${info.judge_strict ? 'This topic requires a relevant verdict.' : 'This topic accepts relevant and borderline verdicts.'}
        Keyword matches can appear before review or when review is unavailable.</p>
        <blockquote style="border-left:2px solid var(--accent-brand);margin:0.3rem 0;padding-left:0.6rem;">${esc(info.judge_criteria)}</blockquote>`;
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

// Repaint what is already on the page; nothing is fetched or generated.
function repaintZone() {
  repaintZonedTimes();
  if (typeof updateFreshnessBar === 'function') updateFreshnessBar();
  if (activity && activity.generated_at) {
    document.getElementById('activityTime').textContent =
      activityTimeLabel(activity.generated_at, activity.frozen_preview === true);
  }
  const recap = _dailyRecapCache.get(_dailyViewKey(state.view));
  if (recap && document.getElementById('dailyRecapPanel')?.dataset?.view === _dailyViewKey(state.view)) {
    _paintDailyRecap(state.view, recap);
  }
  if (typeof renderOfficialNotices === 'function') renderOfficialNotices();
}

// --- Clock widget (footer + prominent sticky header dateline) ---
(function initClock() {
  const tzSel = document.getElementById('clockTz');
  const clockEl = document.getElementById('clockTime');
  const hdrBtn = document.getElementById('headerClock');
  const hdrTime = document.getElementById('headerClockTime');
  const hdrAlt = document.getElementById('headerClockAlt');
  const aaSel = document.getElementById('readingZone');
  const stored = key => { try { return localStorage.getItem(key); } catch (_) { return null; } };
  const store = (key, value) => { try { localStorage.setItem(key, value); } catch (_) {} };
  const valid = zone => Boolean(zone) && (!tzSel?.options
    || Array.from(tzSel.options).some(option => option.value === zone));
  let cookie = null;
  try { cookie = (document.cookie || '').match(/(?:^|; )dashClockTz=([^;]*)/)?.[1] || null; } catch (_) {}
  const saved = [stored('dashClockTz'), cookie].find(valid);
  let headerUtcPrimary = stored('dashHeaderClockUtc') === '1';

  function syncZone(zone) {
    if (!tzSel) return;
    state.feedZone = zone;
    tzSel.value = zone;
    if (aaSel) aaSel.value = zone;
  }
  function remember() {
    store('dashClockTz', state.feedZone);
    try {
      document.cookie = `dashClockTz=${state.feedZone}; Path=/; Max-Age=31536000; SameSite=Lax`;
    } catch (_) {}
  }
  if (tzSel) {
    syncZone(saved || tzSel.value);
    if (saved) remember();
  }

  function fmtHeaderDateTime(now, tz) {
    try {
      const dateStr = now.toLocaleDateString('en-US', {
        timeZone: tz, weekday: 'short', month: 'short', day: 'numeric', year: 'numeric',
      });
      const timeStr = now.toLocaleTimeString('en-US', {
        timeZone: tz, hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short',
      });
      return `${dateStr} · ${timeStr}`;
    } catch (_) {
      return now.toUTCString().replace(':00 GMT', ' UTC');
    }
  }
  function fmtShortTime(now, tz) {
    try {
      return now.toLocaleTimeString('en-US', {
        timeZone: tz, hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short',
      });
    } catch (_) {
      return '';
    }
  }

  function tick() {
    const tz = tzSel ? tzSel.value : 'UTC';
    const now = new Date();
    if (clockEl) {
      clockEl.textContent = now.toLocaleString('en-US', {
        timeZone: tz,
        weekday: 'short',
        month: 'short', day: 'numeric',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
        hour12: false,
      });
    }
    if (hdrTime && typeof hdrTime.setAttribute === 'function') {
      const primaryTz = headerUtcPrimary ? 'UTC' : tz;
      const altTz = headerUtcPrimary ? tz : 'UTC';
      hdrTime.setAttribute('datetime', now.toISOString());
      hdrTime.textContent = fmtHeaderDateTime(now, primaryTz);
      if (hdrAlt) {
        hdrAlt.textContent = (primaryTz !== altTz) ? fmtShortTime(now, altTz) : '';
      }
      if (hdrBtn && typeof hdrBtn.setAttribute === 'function') {
        const action = headerUtcPrimary ? 'Showing UTC. Click to show your selected time zone.'
          : 'Showing your selected time zone. Click to show UTC.';
        hdrBtn.setAttribute('aria-label', `Current time: ${hdrTime.textContent}. ${action}`);
        hdrBtn.setAttribute('title', action);
      }
    }
  }
  tick();
  setInterval(tick, 1000);
  if (hdrBtn && typeof hdrBtn.addEventListener === 'function') {
    hdrBtn.addEventListener('click', () => {
      headerUtcPrimary = !headerUtcPrimary;
      store('dashHeaderClockUtc', headerUtcPrimary ? '1' : '0');
      tick();
    });
  }
  function choose(zone) {
    if (!valid(zone)) return;
    syncZone(zone);
    remember();
    headerUtcPrimary = false;
    store('dashHeaderClockUtc', '0');
    regroupFeed(document.getElementById('articleList'));
    tick();
    if (typeof repaintZone === 'function') repaintZone();
  }
  for (const select of [tzSel, aaSel]) {
    if (select && typeof select.addEventListener === 'function') {
      select.addEventListener('change', () => choose(select.value));
    }
  }
  if (typeof repaintZonedTimes === 'function') repaintZonedTimes();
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
initBriefingTabs();
initRadarPane();
restoreBriefingTab();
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
  if (Date.now() - previewsAt >= 900000) refreshTopicPreviews();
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

// Recheck the current briefing every 15 minutes.
setInterval(() => {
  if (document.hidden) return;
  _briefingView = null;  // force re-fetch
  fetchBriefing();
  refreshTopicPreviews();
}, 900000);
