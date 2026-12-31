/* sec.js — Progressive enhancement for /sec-analysis (#109).
 * Zero dependencies. Page remains 100% functional without JS.
 * Features:
 *   1. FTS5 live typeahead combobox (/api/sec/suggest) with keyboard nav
 *   2. localStorage recently-viewed tickers chips
 *   3. Non-blocking async news hydration (/api/sec/news) with accessible skeleton toggle
 */
(() => {
  'use strict';

  const RECENT_KEY = 'gdelt_sec_recent_v1';
  const MAX_RECENT = 6;

  // Topbar theme toggle (replaces floating button on Financials pages)
  const themeBtn = document.getElementById('themeBtn');
  if (themeBtn) {
    const syncThemeBtn = () => {
      const dark = document.body.classList.contains('dark');
      themeBtn.textContent = dark ? 'Light' : 'Dark';
      themeBtn.setAttribute('aria-pressed', dark ? 'true' : 'false');
    };
    syncThemeBtn();
    themeBtn.addEventListener('click', () => {
      const dark = document.body.classList.toggle('dark');
      try { localStorage.setItem('gdelt-dark', dark ? '1' : '0'); } catch { /* noop */ }
      syncThemeBtn();
    });
  }

  function loadRecent() {
    try {
      const raw = localStorage.getItem(RECENT_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter((x) => x && x.ticker) : [];
    } catch {
      return [];
    }
  }

  function saveRecent(ticker, name) {
    if (!ticker) return;
    try {
      const cur = loadRecent().filter((x) => x.ticker.toUpperCase() !== ticker.toUpperCase());
      cur.unshift({ ticker: ticker.toUpperCase(), name: name || ticker.toUpperCase() });
      localStorage.setItem(RECENT_KEY, JSON.stringify(cur.slice(0, MAX_RECENT)));
    } catch {
      /* private mode / quota */
    }
  }

  // Record current company view & render Recent chips on landing
  const wrap = document.querySelector('.sec-wrap');
  if (wrap) {
    const curTicker = (wrap.dataset.currentTicker || '').trim();
    const curName = (wrap.dataset.currentName || '').trim();
    if (curTicker) saveRecent(curTicker, curName);
  }

  const recentRow = document.getElementById('sec-recent-row');
  const recentHost = document.getElementById('sec-recent-chips');
  if (recentRow && recentHost) {
    const items = loadRecent();
    if (items.length) {
      for (const item of items) {
        const a = document.createElement('a');
        a.className = 'sec-chip';
        a.href = `/sec-analysis?ticker=${encodeURIComponent(item.ticker)}`;
        const sp = document.createElement('span');
        sp.textContent = item.name.length > 26 ? `${item.name.slice(0, 25)}…` : item.name;
        const em = document.createElement('em');
        em.textContent = item.ticker;
        a.append(sp, em);
        recentHost.appendChild(a);
      }
      recentRow.hidden = false;
    }
  }

  // 1. Live FTS5 typeahead comboboxes
  document.querySelectorAll('.sec-search-input').forEach((input) => {
    const listId = input.getAttribute('aria-controls');
    const list = listId ? document.getElementById(listId) : null;
    if (!list) return;

    let timer = null;
    let ctrl = null;
    let items = [];
    let activeIdx = -1;

    function closeList() {
      list.hidden = true;
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
      activeIdx = -1;
    }

    function selectItem(it) {
      const form = input.closest('form');
      const modeEl = form ? form.querySelector('input[name="mode"]') : null;
      const mode = modeEl ? modeEl.value : 'overview';
      const target = it.ticker || it.name;
      window.location.href = `/sec-analysis?ticker=${encodeURIComponent(target)}&mode=${encodeURIComponent(mode)}`;
    }

    function renderList(results) {
      items = results;
      activeIdx = -1;
      list.textContent = '';
      if (!results.length) {
        const empty = document.createElement('li');
        empty.className = 'sec-suggest-empty';
        empty.setAttribute('role', 'status');
        empty.textContent = 'No matching SEC filers';
        list.appendChild(empty);
        list.hidden = false;
        input.setAttribute('aria-expanded', 'true');
        return;
      }
      results.forEach((r, idx) => {
        const li = document.createElement('li');
        li.id = `${listId}-opt-${idx}`;
        li.role = 'option';
        li.className = 'sec-suggest-opt';
        li.setAttribute('aria-selected', 'false');

        const left = document.createElement('span');
        left.className = 'sec-suggest-name';
        left.textContent = r.name;

        const right = document.createElement('span');
        right.className = 'sec-suggest-meta';
        if (r.ticker) {
          const tk = document.createElement('strong');
          tk.textContent = r.ticker;
          right.appendChild(tk);
        }
        if (r.filer_class) {
          const cls = document.createElement('span');
          cls.textContent = r.filer_class;
          right.appendChild(cls);
        }

        li.append(left, right);
        li.addEventListener('mousedown', (e) => {
          e.preventDefault();
          selectItem(r);
        });
        list.appendChild(li);
      });
      list.hidden = false;
      input.setAttribute('aria-expanded', 'true');
    }

    function setActive(idx) {
      const opts = list.querySelectorAll('[role="option"]');
      if (!opts.length) return;
      activeIdx = ((idx % opts.length) + opts.length) % opts.length;
      opts.forEach((el, i) => el.setAttribute('aria-selected', i === activeIdx ? 'true' : 'false'));
      input.setAttribute('aria-activedescendant', opts[activeIdx].id);
      opts[activeIdx].scrollIntoView({ block: 'nearest' });
    }

    input.addEventListener('input', () => {
      const q = input.value.trim();
      if (timer) clearTimeout(timer);
      if (q.length < 1) {
        closeList();
        return;
      }
      timer = setTimeout(async () => {
        if (ctrl) ctrl.abort();
        ctrl = new AbortController();
        try {
          const res = await fetch(`/api/sec/suggest?q=${encodeURIComponent(q)}&limit=8`, {
            signal: ctrl.signal,
            headers: { Accept: 'application/json' },
          });
          if (!res.ok) return;
          const data = await res.json();
          renderList(data.results || []);
        } catch {
          /* aborted or offline */
        }
      }, 140);
    });

    input.addEventListener('keydown', (e) => {
      if (list.hidden || !items.length) {
        if (e.key === 'Escape' && !list.hidden) closeList();
        return;
      }
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        setActive(activeIdx + 1);
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        setActive(activeIdx <= 0 ? items.length - 1 : activeIdx - 1);
      } else if (e.key === 'Home') {
        e.preventDefault();
        setActive(0);
      } else if (e.key === 'End') {
        e.preventDefault();
        setActive(items.length - 1);
      } else if (e.key === 'Enter' && activeIdx >= 0) {
        e.preventDefault();
        selectItem(items[activeIdx]);
      } else if (e.key === 'Escape') {
        closeList();
      }
    });

    input.addEventListener('blur', () => setTimeout(closeList, 150));
  });

  // 2. Non-blocking async news hydration (Modern Web Guidance skeleton pattern)
  const newsBody = document.getElementById('sec-news-body');
  const newsStatus = document.getElementById('sec-news-status');
  if (newsBody && newsBody.dataset.newsUrl) {
    if (newsStatus) newsStatus.textContent = 'Loading recent company news';
    fetch(newsBody.dataset.newsUrl, { headers: { Accept: 'application/json' } })
      .then((res) => (res.ok ? res.json() : null))
      .then((payload) => {
        newsBody.textContent = '';
        if (!payload || payload.available === false) {
          const p = document.createElement('p');
          p.className = 'sec-news-empty';
          p.textContent = 'Recent coverage is temporarily unavailable.';
          newsBody.appendChild(p);
        } else if (!payload.articles || !payload.articles.length) {
          const p = document.createElement('p');
          p.className = 'sec-news-empty';
          p.textContent = 'No recent articles matched this company.';
          newsBody.appendChild(p);
        } else {
          const ul = document.createElement('ul');
          ul.className = 'sec-news-list';
          for (const art of payload.articles) {
            const li = document.createElement('li');
            li.className = 'sec-news-item';

            const meta = document.createElement('div');
            meta.className = 'sec-news-meta';
            const src = document.createElement('span');
            src.className = 'sec-news-source';
            src.textContent = art.source || '';
            meta.appendChild(src);
            if (art.timestamp) {
              const dt = document.createElement('span');
              dt.className = 'sec-news-date';
              dt.textContent = String(art.timestamp).slice(0, 10);
              meta.appendChild(dt);
            }
            if (art.event_url) {
              const ev = document.createElement('a');
              ev.className = 'sec-news-event';
              ev.href = art.event_url;
              ev.textContent = (art.n_sources && art.n_sources > 1)
                ? `Event timeline (${art.n_sources}) →`
                : 'Event timeline →';
              meta.appendChild(ev);
            }

            const title = document.createElement('a');
            title.className = 'sec-news-title';
            title.href = art.url || '#';
            title.target = '_blank';
            title.rel = 'noopener';
            title.textContent = art.title || '';

            li.append(meta, title);
            ul.appendChild(li);
          }
          newsBody.appendChild(ul);
        }
      })
      .catch(() => {
        newsBody.textContent = '';
        const p = document.createElement('p');
        p.className = 'sec-news-empty';
        p.textContent = 'Recent coverage is temporarily unavailable.';
        newsBody.appendChild(p);
      })
      .finally(() => {
        newsBody.classList.remove('skeleton');
        newsBody.removeAttribute('aria-busy');
        newsBody.removeAttribute('inert');
        newsBody.removeAttribute('aria-hidden');
        if (newsStatus) newsStatus.textContent = '';
      });
  }
})();
