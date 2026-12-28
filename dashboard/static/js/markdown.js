// ---------------------------------------------------------------------------
// Briefing markdown renderer
//
// Briefing text reaches this file three ways — streamed raw from the model,
// replayed from briefing_cache (already run through briefing._normalize_briefing),
// or re-hydrated from a localStorage snapshot. They must all render identically,
// so every quirk is smoothed out here rather than upstream.
// ---------------------------------------------------------------------------

// The model is inconsistent run to run: some briefings cite [3], others 【3】
// (fullwidth brackets fall back to a CJK font, so they show as unlinked glyphs
// with a wide gap before the sentence period). It also sprinkles U+202F narrow
// no-break spaces and U+2011 non-breaking hyphens, which do the same thing
// mid-word. Fold all of it back to plain ASCII before parsing.
function normalizeBriefingText(text) {
  return String(text == null ? '' : text)
    // \u3010N\u3011 \u3014N\u3015 \uff3bN\uff3d [[N]] [N,M]  ->  [N] / [N][M]
    .replace(/[\u3010\u3014\uff3b\[]{1,2}\s*(\d+(?:\s*[,\uff0c\u3001]\s*\d+)*)\s*[\u3011\u3015\uff3d\]]{1,2}/g,
      (_m, nums) => nums.split(/[,\uff0c\u3001]/).map((n) => '[' + n.trim() + ']').join(''))
    .replace(/[\u00a0\u2009\u202f]/g, ' ')   // nbsp / thin space / narrow no-break space
    .replace(/\u2011/g, '-')                   // non-breaking hyphen
    // Citation placement drifts too: one briefing writes "...this week[3].",
    // the next "...this week. [3]". Pull a line-final period back inside and
    // drop any space before a marker so citations always hug their clause.
    .replace(/([.!?])[ \t]*((?:\[\d+\])+)[ \t\r]*$/gm, '$2$1')
    .replace(/[ \t]+((?:\[\d+\])+)/g, '$1');
}

// While the briefing streams, its tail is always mid-token: "**at least nine"
// has no closing "**" yet. Rendering that verbatim paints raw asterisks that
// snap to bold a beat later — the flicker you see on every load. Drop the
// dangling opener instead so the words keep flowing and the syntax never shows.
function trimOpenMarkup(text) {
  let s = text;
  // Two passes: a closing "**" arrives one character at a time, so the frame
  // where only its first "*" has landed leaves a lone "*" behind once the
  // unmatched opener is removed.
  for (let pass = 0; pass < 2; pass++) {
    // Scan for runs of '*', ignoring any that are a list marker ("* item").
    const runs = [];
    for (let i = 0; i < s.length; i++) {
      if (s[i] !== '*') continue;
      let j = i;
      while (s[j] === '*') j++;
      const len = j - i;
      const atLineStart = i === 0 || s[i - 1] === '\n';
      if (!(len === 1 && atLineStart && s[j] === ' ')) runs.push({ i: i, len: len });
      i = j - 1;
    }
    let bold = 0, ital = 0, lastBold = -1, lastItal = -1;
    for (const r of runs) {
      if (r.len >= 2) { bold++; lastBold = r.i; } else { ital++; lastItal = r.i; }
    }
    if (bold % 2 === 1) s = s.slice(0, lastBold) + s.slice(lastBold + 2);
    else if (ital % 2 === 1) s = s.slice(0, lastItal) + s.slice(lastItal + 1);
    else break;
  }
  // A half-arrived citation marker or heading hash, likewise.
  return s.replace(/[\[\u3010\u3014\uff3b][\d,\s]*$/, '').replace(/(^|\n)#{1,4}\s*$/, '$1');
}

function _mdEscape(s) {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function _mdInline(s) {
  return _mdEscape(s)
    // Deterministic quiet states link to their Daily archive. Only same-site
    // absolute paths are accepted; model-written external/HTML links stay inert.
    .replace(/\[([^\]\n]+)\]\((\/(?!\/)[^\s)"']*)\)/g, '<a href="$2">$1</a>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\*([^*\n]+)\*/g, '<em>$1</em>');
}

// Block-level render. Emits plain semantic tags with no inline styles — the
// briefing's look lives entirely in .briefing-body CSS. (The old renderer
// inline-styled its <ul> with list-style:disc, which beat the stylesheet's
// list-style:none and drew a second bullet next to the ▸ marker.)
function renderMd(text, opts) {
  let src = normalizeBriefingText(text);
  if (opts && opts.streaming) src = trimOpenMarkup(src);

  const out = [];
  let list = null;
  let para = [];

  const flushPara = () => {
    if (para.length) { out.push('<p>' + _mdInline(para.join(' ')) + '</p>'); para = []; }
  };
  const flushList = () => {
    if (list) { out.push('<ul>' + list.join('') + '</ul>'); list = null; }
  };

  for (const raw of src.split('\n')) {
    const line = raw.trim();
    if (!line) { flushPara(); flushList(); continue; }

    const li = line.match(/^(?:[-*\u2022\u2023\u25aa\u2013]|\d+[.)])\s+(.*)$/);
    if (li) {
      flushPara();
      (list || (list = [])).push('<li>' + _mdInline(li[1]) + '</li>');
      continue;
    }

    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      flushPara(); flushList();
      out.push('<h4>' + _mdInline(h[2]) + '</h4>');
      continue;
    }

    // Prose. Consecutive non-blank lines are one paragraph, so a hard-wrapped
    // paragraph doesn't shatter into a stack of one-line <p>s.
    flushList();
    para.push(line);
  }
  flushPara();
  flushList();
  return out.join('');
}

function _safeCitationLink(link) {
  if (typeof link !== 'string' || !link ||
      /[\x00-\x20\x7f-\x9f\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"'<>\\]/.test(link)) return false;
  return (link.startsWith('/') && !link.startsWith('//')) ||
    /^https?:\/\/(?:[^/?#@]*@)?(?:\[[0-9a-f:.]+\]|[^:/?#@\[\]]+)(?::[0-9]*)?(?:[/?#]|$)/i.test(link);
}

function _mdAttr(s) {
  return _mdEscape(s).replace(/"/g, '&quot;').replace(/'/g, '&#x27;');
}

let passageSerial = 0;
function passageCite(number, passages) {
  if (!Array.isArray(passages)) return '';
  const links = passages.filter(p => p && _safeCitationLink(p.url) &&
    typeof p.text === 'string' && p.text.trim()).map(p =>
    '<span>' + _mdAttr(p.text) + ' <a href="' + _mdAttr(p.url) +
    '" target="_blank" rel="noopener">Read report</a></span>');
  if (!links.length) return '';
  const id = 'passage-' + (++passageSerial);
  return '<sup class="cite"><button popovertarget="' + id +
    '" aria-label="Evidence for source ' + number + '">' + number + '</button></sup>' +
    '<span class="citation-passage" id="' + id + '" popover>' + links.join('') + '</span>';
}

const _TEMPORAL_BADGE_RE = /\[(NEW|ONGOING(?: · [^\]]+)?|REPORTED [A-Z]{3} \d{1,2}|MATERIAL UPDATE(?: · [^\]]+)?|YESTERDAY · [^\]]+|EVENT [A-Z]{3} \d{1,2} · [^\]]+|FOLLOW-UP COVERAGE|PRIOR COVERAGE)\]/;
const _CITE_REF_RE = /<sup class="cite"><(?:a|button)\b[^>]*>(\d+)<\/(?:a|button)><\/sup>/;
const _MONTHS_SHORT = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

function _temporalTone(label) {
  if (label === 'NEW') return 'new';
  if (label.startsWith('MATERIAL UPDATE')) return 'update';
  if (label.startsWith('ONGOING')) return 'ongoing';
  return 'prior';
}

function _fallbackTemporalTip(label, src) {
  const n = src && Number.isSafeInteger(src.n_sources) && src.n_sources > 1 ? src.n_sources : 0;
  const cov = n ? ` across ${n} articles` : '';
  let fsFmt = '';
  const fs = src && src.first_seen ? String(src.first_seen) : '';
  if (/^\d{8}/.test(fs)) {
    const mo = parseInt(fs.slice(4, 6), 10) - 1;
    const dy = parseInt(fs.slice(6, 8), 10);
    if (mo >= 0 && mo < 12) fsFmt = `${_MONTHS_SHORT[mo]} ${dy}, ${fs.slice(0, 4)}`;
  }
  const hasEvent = src && typeof src.event_url === 'string' && src.event_url.startsWith('/event/');
  const click = hasEvent ? 'Click to open the full event page.' : 'Click to open the source article.';
  if (label.startsWith('ONGOING') && fsFmt) return `Continuation of an event first tracked ${fsFmt}${cov}. ${click}`;
  if (label.startsWith('MATERIAL UPDATE') && fsFmt) return `Material update to an event first tracked ${fsFmt}${cov}. ${click}`;
  if (label === 'NEW') return `New story first tracked within the last 24 hours${cov}. ${click}`;
  if (fsFmt) return `Continued coverage of an event tracked since ${fsFmt}${cov}. ${click}`;
  return `${label}${cov}. ${click}`;
}

function _linkifyTemporalBadges(html, sources) {
  if (!Array.isArray(sources) || !sources.length) return html;
  return html.replace(/<li>([\s\S]*?)<\/li>/g, (full, inner) => {
    const bm = inner.match(_TEMPORAL_BADGE_RE);
    if (!bm) return full;
    const cm = inner.match(_CITE_REF_RE);
    const src = cm ? sources[parseInt(cm[1], 10) - 1] : null;
    const label = bm[1];
    const tone = _temporalTone(label);
    const seen = src && src.carried && typeof zonedStamp === 'function' ? _seenDate(src.latest_seen) : null;
    const tip = seen ? `Still in focus. Last coverage ${zonedStamp(seen)}.`
      : (src && typeof src.temporal_tooltip === 'string' && src.temporal_tooltip)
        ? src.temporal_tooltip
        : _fallbackTemporalTip(label, src);
    const tipSeen = seen ? ` data-tip-seen="${seen.toISOString()}"` : '';
    let href = null;
    if (src && typeof src === 'object') {
      if (_safeCitationLink(src.event_url)) href = src.event_url;
      else if (_safeCitationLink(src.link)) href = src.link;
    }
    // Say where the badge goes; the label itself still chooses the fallback tip.
    const suffix = tone !== 'ongoing' || !href ? ''
      : href.startsWith('/event/') ? ' · Event' : /^https?:/.test(href) ? ' · Source' : '';
    const displayLabel = label + suffix;
    const tipAttr = _mdAttr(tip);
    const aria = _mdAttr(`${displayLabel} — ${tip}`);
    const badge = href
      ? `<a class="temporal-badge tb-${tone}" href="${_mdAttr(href)}"${href.startsWith('/') ? '' : ' target="_blank" rel="noopener"'} data-tip="${tipAttr}"${tipSeen} aria-label="${aria}">${displayLabel}</a>`
      : `<span class="temporal-badge tb-${tone}" data-tip="${tipAttr}"${tipSeen}>${displayLabel}</span>`;
    return '<li>' + inner.slice(0, bm.index) + badge + inner.slice(bm.index + bm[0].length) + '</li>';
  });
}

// The server's source.latest_seen, 'YYYYMMDDHHMMSS' in UTC.
function _seenDate(value) {
  const m = /^(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)$/.exec(String(value || ''));
  return m ? new Date(Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6])) : null;
}

// Re-read the UTC dates the server wrote into its own lines in the reader's zone.
// A date is touched only where it is exactly the cited source's last coverage.
function _zonedLines(html, sources) {
  if (typeof zonedStamp !== 'function') return html;
  return html.replace(/<li>([\s\S]*?)<\/li>/g, (full, inner) => {
    const cites = [...inner.matchAll(/>(\d+)<\/(?:a|button)><\/sup>|\[(\d+)\]/g)];
    const last = cites[cites.length - 1];
    const src = last ? sources[parseInt(last[1] || last[2], 10) - 1] : null;
    if (!src || !(src.carried || src.earlier || src.supporting)) return full;
    const seen = _seenDate(src.latest_seen);
    if (!seen) return full;
    const two = n => String(n).padStart(2, '0');
    const written = `${_MONTHS_SHORT[seen.getUTCMonth()]} ${seen.getUTCDate()}, `
      + `${two(seen.getUTCHours())}:${two(seen.getUTCMinutes())} UTC`;
    const marker = ['[ONGOING] ', '· Covered ', '· Last coverage '].find(m => inner.includes(m + written));
    if (!marker) return full;
    const time = `<time class="zoned-time" datetime="${seen.toISOString()}">${zonedStamp(seen)}</time>`;
    return '<li>' + inner.replace(marker + written, () => marker + time) + '</li>';
  });
}

// Turn [N] citation markers into clickable superscripts linking to the source's
// event page (or article). The model only emits indices, so links can't be
// hallucinated; out-of-range markers are left as plain text.
function linkifyCitations(html, sources) {
  if (!Array.isArray(sources) || !sources.length) return html;
  const linked = html.replace(/\[(\d+)\]/g, (m, num) => {
    const s = sources[parseInt(num, 10) - 1];
    if (sources[0] && Object.prototype.hasOwnProperty.call(sources[0], 'passages')) {
      return passageCite(num, s && s.passages);
    }
    if (!s || typeof s !== 'object' || Array.isArray(s) || !_safeCitationLink(s.link)) return m;
    const cnt = Number.isSafeInteger(s.n_sources) && s.n_sources > 1 ? ` · ${s.n_sources} articles` : '';
    const outlet = typeof s.outlet === 'string' && s.outlet ? s.outlet : 'source';
    const title = typeof s.title === 'string' && s.title ? ' — ' + s.title : '';
    return `<sup class="cite"><a href="${_mdAttr(s.link)}" target="_blank" rel="noopener" title="${_mdAttr(outlet + cnt + title)}">${num}</a></sup>`;
  });
  return _linkifyTemporalBadges(_zonedLines(linked, sources), sources);
}

// AI Briefing — streams a summary for the current view/time via SSE
let _briefingView = null;
let _briefingAbort = null;

// Live freshness bar ticker
let _freshnessTimer = null;
let _freshnessData = null;
// Used to check age when the reader returns to this browser tab.
let _lastFreshness = null;

// The FDA's own announcements, shown beside that view's Now briefing. Declared
// here because fetchBriefing() runs at module load.
let _officialNotices = null;
const OFFICIAL_NOTICES_VIEW = 'fda-agency';

function setOfficialNotices(view, data) {
  _officialNotices = data ? { view, data } : null;
  renderOfficialNotices();
}

// Built from text nodes only: nothing from the feed is read as markup.
function renderOfficialNotices() {
  const host = document.getElementById('officialNotices');
  if (!host) return;
  const view = (typeof state !== 'undefined' && state.view) || '';
  const live = typeof _histViewing === 'undefined' || !_histViewing;
  const data = live && view === OFFICIAL_NOTICES_VIEW && _officialNotices?.view === view
    ? _officialNotices.data : null;
  host.hidden = !data;
  host.textContent = '';
  if (!data) return;
  const add = (parent, tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  };
  add(host, 'h4', '', 'From the U.S. FDA');
  const items = Array.isArray(data.items) ? data.items : [];
  const notes = {
    stale: 'The FDA feed could not be refreshed. These notices were retrieved earlier and may be out of date.',
    partial: 'Part of the FDA feed could not be refreshed, so this list may be incomplete or out of date.',
    unavailable: 'FDA notices are unavailable right now. See fda.gov for current announcements.',
  };
  const note = notes[data.status] || (items.length ? '' : 'No FDA notices dated in the last 30 days.');
  if (note) add(host, 'p', 'official-note', note);
  const list = add(host, 'ul', '');
  for (const item of items) {
    if (!/^https:\/\/(www\.)?fda\.gov\//.test(String(item.url || ''))) continue;
    const row = add(list, 'li', '');
    const published = new Date(item.published_at);
    const when = isNaN(published) ? '' : typeof zonedStamp === 'function'
      ? zonedStamp(published) : published.toISOString().slice(0, 10);
    const kind = item.kind === 'recall' ? 'Company recall notice' : 'Press release';
    add(row, 'span', 'official-kind', [kind, when].filter(Boolean).join(' · '));
    const link = add(row, 'a', '', String(item.title || 'FDA notice'));
    link.href = item.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    if (item.summary) add(row, 'p', '', String(item.summary));
  }
  if (items.some(item => item.kind === 'recall')) {
    add(host, 'p', 'official-note',
      'Recall notices are company announcements hosted by the FDA; hosting one does not mean the FDA ordered the recall.');
  }
}

// Briefing-history state. These MUST be declared above the module-load call to
// fetchBriefing() below, not down in the history section where they are used.
// fetchBriefing() calls _histExit() on its very first line of real work; the
// function declaration hoists, but a `let` does not initialize until its own
// line runs, so declaring these later put them in the temporal dead zone and
// _histExit() threw `Cannot access '_histViewing' before initialization` on
// EVERY page load. That throw happened *after* fetchBriefing() had already set
// _briefingView, so the unchanged-view guard then swallowed every
// later call and the briefing was never fetched client-side at all — the page
// showed whatever the server had rendered, however stale, with no freshness line
// and no regeneration. That was the original bug.
let _histList = null;     // snapshots for the current view|hours
let _histKey = null;
let _histOpen = false;
let _histViewing = null;  // briefing_history id currently displayed
let _liveBackup = null;   // {html, meta} to restore the live briefing

function stopFreshnessTicker() {
  if (_freshnessTimer) { clearInterval(_freshnessTimer); _freshnessTimer = null; }
  _freshnessData = null;
}

// "45s" / "12m" / "5h" / "3d". Never a bare number, never a promise.
function _bfAge(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return s + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm';
  if (s < 86400) return Math.floor(s / 3600) + 'h';
  return Math.floor(s / 86400) + 'd';
}

// Reader-local 24h clock from a server UTC 'YYYY-MM-DD HH:MM:SS' stamp.
function _bfClock(stamp) {
  const d = _bfTime(stamp);
  if (!d) return null;
  if (typeof dashboardZone === 'function') {
    return new Intl.DateTimeFormat('en-GB', {
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: dashboardZone(),
    }).format(d);
  }
  const h = d.getHours(), m = d.getMinutes();
  return (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m;
}

function _bfTime(stamp) {
  if (!stamp) return null;
  const utc = String(stamp).replace(' ', 'T');
  const d = new Date(utc.endsWith('Z') ? utc : utc + 'Z');
  return isNaN(d.getTime()) ? null : d;
}

function showBriefingAge(generatedAt) {
  const age = document.getElementById('briefingAge');
  const time = _bfTime(generatedAt);
  age.textContent = time ? 'Updated ' + _bfAge((Date.now() - time.getTime()) / 1000) + ' ago' : '';
  age.title = !time ? '' : typeof zonedStamp === 'function' ? zonedStamp(time) : time.toLocaleString();
}

// Use the same attempt fields for the initial and final SSE paints.
function _freshnessAttempt(data) {
  if (!data) return {};
  return {
    nextEligibleAt: data.next_eligible_at || null,
    lastAttemptAt: data.last_attempt_at || null,
    lastAttemptOutcome: data.last_attempt_outcome || null,
    consecutiveFailures: data.consecutive_failures || 0,
  };
}

// Renders observations only — never a countdown the schedule cannot keep.
//
// Until 2026-11-23 this bar computed "generated_at + ttl" and, for the whole
// band where a 3h briefing was 3h-6h old, printed "Next update in any moment".
// That was unachievable by construction: prewarm ran 5x/day with an 8-hour
// overnight gap against a 3h TTL, and nothing recorded whether an attempt had
// actually succeeded. Past the TTL the bar now says how old the text is and why
// it has not moved — the next scheduled run while fresh, or the failure while
// overdue. "any moment" is gone, not special-cased.
// A locked database is the scheduler's problem, not something the reader can act on.
const _BF_DELAYED = 'Scheduled update delayed · Showing the last saved briefing';

function updateFreshnessBar() {
  if (!_freshnessData) return;
  if (_freshnessData.product === 'now') return updateNowFreshnessBar();
  const el = document.getElementById('briefingFreshness');
  if (!el) return;
  const { generatedAt, ttlS, articleCount, attempt } = _freshnessData;
  const gen = new Date(generatedAt + 'Z');
  if (isNaN(gen.getTime())) { el.innerHTML = ''; return; }
  const elapsed = Math.max(0, Math.floor((Date.now() - gen.getTime()) / 1000));
  const age = _bfAge(elapsed);
  const sep = ' <span class="bf-sep">·</span> ';
  const count = articleCount
    ? sep + '<span class="bf-count">From ' + articleCount + ' articles</span>'
    : '';
  const a = attempt || {};
  const overdue = ttlS > 0 && elapsed >= ttlS;

  if (overdue) {
    const dueAt = gen.getTime() + ttlS * 1000;
    const lastAt = _bfTime(a.lastAttemptAt);
    const outcome = a.lastAttemptOutcome ? String(a.lastAttemptOutcome) : '';
    const failedSinceDue = outcome.indexOf('failed:') === 0
      && lastAt && lastAt.getTime() >= dueAt;
    el.className = 'briefing-freshness bf-stale';
    let html = '<span class="bf-elapsed">Updated ' + age + ' ago</span>';
    if (failedSinceDue && outcome === 'failed:db_busy') {
      html += sep + '<span class="bf-next">' + _BF_DELAYED + '</span>';
    } else if (failedSinceDue) {
      const code = outcome.slice('failed:'.length) || 'unknown';
      const agoS = Math.max(1, Math.floor((Date.now() - lastAt.getTime()) / 1000));
      html += sep + '<span class="bf-next">last attempt ' + _bfAge(agoS) +
        ' ago failed (' + code + ')</span>';
    } else {
      html += sep + '<span class="bf-next">update overdue</span>';
    }
    el.innerHTML = html + count;
    return;
  }

  const ratio = ttlS > 0 ? Math.min(1, elapsed / ttlS) : 0;
  let cls = '';
  if (ratio > 0.9) cls = 'bf-stale';
  else if (ratio > 0.5) cls = 'bf-aging';

  // next_eligible_at is the next scheduled run that may refresh this combo, so
  // the time shown is the schedule's, not a countdown invented from the TTL.
  const next = _bfClock(a.nextEligibleAt);
  el.className = 'briefing-freshness ' + cls;
  el.innerHTML = '<span class="bf-elapsed">Updated ' + age + ' ago</span>'
    + (next ? sep + '<span class="bf-next">next ~' + next + '</span>' : '')
    + count;
}

function startFreshnessTicker(generatedAt, ttlS, articleCount, attempt, extra) {
  if (!generatedAt) return;
  stopFreshnessTicker();
  _freshnessData = Object.assign({ generatedAt, ttlS: ttlS || 0, articleCount: articleCount || 0,
                                   attempt: attempt || {} }, extra || {});
  _lastFreshness = _freshnessData;
  updateFreshnessBar();
  _freshnessTimer = setInterval(updateFreshnessBar, 15000);
}

// Server stamps are UTC; shown in the reader's selected zone, or the browser's without one.
// Include the zone abbreviation so "Changes since 19:19" is never ambiguous.
function _bfLocalClock(stamp) {
  const d = _bfTime(stamp);
  if (!d) return null;
  try {
    return d.toLocaleTimeString(undefined, {
      hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short',
      timeZone: typeof dashboardZone === 'function' ? dashboardZone() : undefined,
    });
  } catch (_) {
    return _bfClock(stamp);
  }
}

// The Now-specific payload fields that must survive every repaint path.
function _nowExtra(data) {
  if (!data) return {};
  return {
    product: data.product || (data.delta_mode ? 'now' : undefined),
    baselineObservedAt: data.baseline_observed_at || null,
    baselineGeneratedAt: data.baseline_generated_at || null,
    baselineKind: data.baseline_kind || null,
    candidateObservedAt: data.candidate_observed_at || null,
    asofReason: data.asof_reason || null,
    deltaMode: data.delta_mode || null,
    deltaComprehensive: !!data.delta_comprehensive,
    quiet: !!data.quiet,
  };
}

// "Generated 22:03 EST · Changes since 19:00 EST · next ~01:00 EST".
// The requirement is an observation, not a promise: the next slot comes from the
// server's schedule, and a missed slot is named as overdue. Server UTC stamps
// are converted to the reader's selected zone.
function updateNowFreshnessBar() {
  const el = document.getElementById('briefingFreshness');
  if (!el || !_freshnessData) return;
  el.title = typeof dashboardZone === 'function'
    ? 'Times shown in your selected time zone' : 'Times shown in your browser’s local time zone';
  const d = _freshnessData;
  const gen = _bfTime(d.generatedAt);
  showBriefingAge(d.generatedAt);
  if (!gen) { el.innerHTML = ''; return; }
  const elapsed = Math.max(0, Math.floor((Date.now() - gen.getTime()) / 1000));
  const sep = ' <span class="bf-sep">·</span> ';
  const overdue = d.ttlS > 0 && elapsed >= d.ttlS;
  let html = '<span class="bf-elapsed">Generated '
    + (_bfLocalClock(d.generatedAt) || _bfAge(elapsed) + ' ago') + '</span>';
  if (d.deltaMode === 'since' && (d.baselineObservedAt || d.baselineGeneratedAt)) {
    const comparison = d.baselineKind === 'headlines' ? 'Compared with headlines from ' : 'Changes since ';
    html += sep + '<span class="bf-since">' + comparison
      + (_bfLocalClock(d.baselineObservedAt || d.baselineGeneratedAt) || '?')
      + (d.deltaComprehensive ? '' : ' (coverage gaps)') + '</span>';
  } else {
    html += sep + '<span class="bf-since">As of this update</span>';
  }
  const a = d.attempt || {};
  if (overdue) {
    const lastAt = _bfTime(a.lastAttemptAt);
    const outcome = String(a.lastAttemptOutcome || '');
    el.className = 'briefing-freshness bf-stale';
    if (outcome === 'failed:db_busy' && lastAt) {
      html += sep + '<span class="bf-next">' + _BF_DELAYED + '</span>';
    } else if (outcome.indexOf('failed:') === 0 && lastAt) {
      const agoS = Math.max(1, Math.floor((Date.now() - lastAt.getTime()) / 1000));
      html += sep + '<span class="bf-next">last attempt ' + _bfAge(agoS)
        + ' ago failed (' + (outcome.slice(7) || 'unknown') + ')</span>';
    } else {
      html += sep + '<span class="bf-next">update overdue (' + _bfAge(elapsed) + ' old)</span>';
    }
  } else {
    const ratio = d.ttlS > 0 ? Math.min(1, elapsed / d.ttlS) : 0;
    el.className = 'briefing-freshness ' + (ratio > 0.9 ? 'bf-stale' : ratio > 0.5 ? 'bf-aging' : '');
    const next = _bfLocalClock(a.nextEligibleAt);
    if (next) html += sep + '<span class="bf-next">next ~' + next + '</span>';
  }
  if (d.articleCount) html += sep + '<span class="bf-count">' + d.articleCount
    + (d.articleCount === 1 ? ' story' : ' stories') + '</span>';
  el.innerHTML = html;
}

async function fetchBriefing() {
  const view = (typeof state !== 'undefined' && state.view) || '';

  // The briefing is a view-level product now, not a summary of the feed's time
  // window. A search query only filters articles, so the briefing stays put.
  if (_briefingView !== null && view === _briefingView) return;
  _briefingView = view;
  _briefingAbort?.abort();
  setOfficialNotices(view, null);

  // Paint this view's cached Now instantly if the server didn't render it,
  // then still fetch the canonical cache (read-only) to confirm freshness.
  const existing = document.getElementById('briefingText');
  if (existing && existing.dataset.key !== `${view}|now`) {
    document.getElementById('briefingCoverage').textContent = '';
    _lastFreshness = null;
    if (typeof restoreNowSnapshot === 'function') restoreNowSnapshot();
  }
  if (typeof _histExit === 'function') _histExit();
  stopFreshnessTicker();
  const frEl = document.getElementById('briefingFreshness');
  if (frEl) frEl.innerHTML = '';

// --- "we are writing your briefing" state -----------------------------------
// Timings are measured, not guessed (perf_samples, 2026-08-29): a CACHED briefing
// lands at p50 0.2s / p90 0.8s, a LIVE generation shows its first text at p50 0.34s
// and finishes at p50 2.9s / p90 10.8s.
//
// Two consequences, both deliberate:
//   * The panel is delayed by SHOW_AFTER_MS. 90% of cached briefings arrive inside
//     0.8s, so showing it immediately would flash a "generating" message on almost
//     every warm page load, which reads as slowness rather than transparency.
//   * It stays up until `done`, not until the first token. First text lands at
//     ~0.34s; a note that disappears that fast is a note nobody reads, and the
//     wait people actually feel is the ~3s to a complete briefing.
const BRIEF_PROGRESS_SHOW_AFTER_MS = 700;
let _briefProgressTick = null;
let _briefProgressDelay = null;
let _briefProgressPriorAt = null;   // generated_at of the briefing this one is replacing, if known
let _briefProgressRepaint = null;   // current paint() closure, so a late-arriving prior can repaint in place

function _briefProgressHost() {
  let el = document.getElementById('briefingProgress');
  if (!el) {
    el = document.createElement('div');
    el.id = 'briefingProgress';
    el.className = 'brief-progress';
    el.setAttribute('role', 'status');      // announced to screen readers…
    el.setAttribute('aria-live', 'polite');  // …without interrupting them
    // Anchored ABOVE the briefing text, not below it: a cold-regen notice at the
    // bottom was invisible to a reader already scrolling through the old text.
    const textEl = document.getElementById('briefingText');
    textEl.parentNode.insertBefore(el, textEl);
  }
  return el;
}

function showBriefProgress(coldStart, priorGeneratedAt) {
  hideBriefProgress();
  const t0 = performance.now();
  _briefProgressPriorAt = priorGeneratedAt || null;
  _briefProgressDelay = setTimeout(() => {
    const host = _briefProgressHost();
    // The panel is the single status voice once it appears. Without this the
    // meta line's "Generating briefing…" sits directly above the panel's
    // "Loading this briefing · 3s" and the user reads the same fact twice.
    const meta = document.getElementById('briefingMeta');
    if (meta) meta.textContent = '';
    const paint = () => {
      const secs = Math.round((performance.now() - t0) / 1000);
      // Wove as a sentence rather than a terse timestamp tag, so the reader
      // gets the "why" (a version already exists, this replaces it) along
      // with the "when" — a bare "· 14:12" reads as cryptic on first glance.
      const priorSentence = _briefProgressPriorAt
        ? (coldStart
            ? 'The last version of this briefing was generated ' + _histFmt(_briefProgressPriorAt) + '. '
            : 'You’re currently viewing the version generated ' + _histFmt(_briefProgressPriorAt) +
              '; checking for a newer cached version. ')
        : '';
      host.innerHTML =
        '<div class="brief-progress-row">' +
          '<span class="brief-spinner" aria-hidden="true"></span>' +
          '<span class="brief-progress-label">' +
            (coldStart ? 'Loading this briefing' : 'Refreshing the cached briefing') +
            (secs >= 1 ? ' · ' + secs + 's' : '') +
          '</span>' +
        '</div>' +
        '<div class="brief-progress-note">' + priorSentence +
          'Briefings update on a schedule that varies by topic. Check the generation time for the latest update.' +
        '</div>';
    };
    _briefProgressRepaint = paint;
    paint();
    host.style.display = '';
    _briefProgressTick = setInterval(paint, 1000);
  }, BRIEF_PROGRESS_SHOW_AFTER_MS);
}

function hideBriefProgress() {
  if (_briefProgressDelay) { clearTimeout(_briefProgressDelay); _briefProgressDelay = null; }
  if (_briefProgressTick) { clearInterval(_briefProgressTick); _briefProgressTick = null; }
  _briefProgressRepaint = null;
  _briefProgressPriorAt = null;
  const el = document.getElementById('briefingProgress');
  if (el) { el.style.display = 'none'; el.innerHTML = ''; }
}

// Called when a stale cache's generated_at lands mid-stream (SSE phase 1),
// i.e. after showBriefProgress() already ran not knowing it existed. No-op
// once the progress panel has been hidden.
function noteBriefProgressPrior(generatedAt) {
  if (!generatedAt || _briefProgressPriorAt === generatedAt) return;
  _briefProgressPriorAt = generatedAt;
  if (_briefProgressRepaint) _briefProgressRepaint();
}

  const panel = document.getElementById('briefingPanel');
  const textEl = document.getElementById('briefingText');
  const metaEl = document.getElementById('briefingMeta');
  function showArticleFallback(status) {
    textEl.textContent = status === 404
      ? 'This topic has source articles only.'
      : 'The latest briefing is unavailable. Read the source articles below.';
    metaEl.textContent = '';
    openSourceArticles();
  }

  // Keep existing text visible ONLY if it belongs to this view/window (boot
  // restore and snapshot paints stamp textEl.dataset.key). Otherwise show a
  // shimmer skeleton — never another view's briefing posing as current.
  const wantKey = `${view}|now`;
  const keepText = textEl.dataset.key === wantKey && textEl.textContent.trim().length > 0;
  const priorGeneratedAt = keepText ? (textEl.dataset.generatedAt || null) : null;
  showBriefingAge(priorGeneratedAt);
  if (!keepText) {
    delete textEl.dataset.key;
    delete textEl.dataset.generatedAt;
    textEl.innerHTML =
      '<div class="brief-skel" aria-hidden="true">' +
        '<div class="skel-block skel-line w45"></div>' +
        '<div class="skel-block skel-line thin w95"></div>' +
        '<div class="skel-block skel-line thin w88"></div>' +
        '<div class="skel-block skel-line thin w60"></div>' +
      '</div>';
  }
  metaEl.textContent = keepText ? 'Checking for a newer version…' : 'Loading briefing…';
  showBriefProgress(!keepText, priorGeneratedAt);
  panel.style.display = '';
  const briefStart = performance.now();
  let briefFirstMarked = false;

  const params = new URLSearchParams();
  if (view) params.set('view', view);
  params.set('stream', '1');

  const controller = new AbortController();
  // Stop this view's timers before a new view starts its own loading indicator.
  controller.signal.addEventListener('abort', hideBriefProgress, { once: true });
  _briefingAbort = controller;

  try {
    const resp = await fetch('/api/now?' + params, { signal: controller.signal });
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let fullText = '';
    let articleCount = 0;
    let buffer = '';
    let sourcesMap = [];

    // Process one complete SSE "data:" line. Returns true if the stream
    // signalled that we should stop (error/return).
    const handleLine = (line) => {
      if (!line.startsWith('data: ')) return false;
      try {
        const data = JSON.parse(line.slice(6));
        if (data.error) {
          hideBriefProgress();
          if (!textEl.textContent.trim()) {
            showArticleFallback(resp.status);
          } else {
            metaEl.textContent = 'Using the cached briefing';
          }
          return true;
        }
        // /api/briefing streams in two phases: the cached briefing in full
        // (done:false), then — if that cache was stale — a freshly generated
        // one on the same connection. The server re-sends `sources` to open
        // phase two, which is the only signal that what follows REPLACES what
        // we have rather than continuing it. Without this reset the reader
        // sees the cached briefing with the new one appended to it.
        if (data.sources) {
          if (fullText) fullText = '';
          sourcesMap = data.sources;
        }
        if (data.text) {
          if (!briefFirstMarked && window.perfMark) { briefFirstMarked = true; window.perfMark('briefing_first', performance.now() - briefStart); }
          fullText += data.text;
          // streaming:true while tokens are still arriving — the trailing
          // half-written **bold** is hidden rather than shown as raw asterisks.
          textEl.innerHTML = linkifyCitations(
            renderMd(fullText, { streaming: !data.done }), sourcesMap);
          textEl.dataset.key = wantKey; // this content now belongs to this view/window
        }
        if (data.article_count) articleCount = data.article_count;
        // Phase 1 hands us cached text that can be HOURS older than the window it
        // claims to summarize (a 3h briefing served 11h stale was the bug that
        // found this). The server already sends generated_at here, so age the text
        // the moment it is painted — waiting for `done` means the whole time the
        // reader is on stale copy there is nothing on screen saying so.
        if (data.generated_at && !data.done) {
          startFreshnessTicker(data.generated_at, data.cache_ttl_s, data.article_count,
                               _freshnessAttempt(data), _nowExtra(data));
          textEl.dataset.generatedAt = data.generated_at;
          noteBriefProgressPrior(data.generated_at);
        }
        if (data.done) {
          setOfficialNotices(view, data.official_notices);
          hideBriefProgress();
          // Final repaint with markup complete, so nothing stays trimmed.
          if (fullText) textEl.innerHTML = linkifyCitations(renderMd(fullText), sourcesMap);
          // 'refreshed' means stale cached text was just replaced in place.
          let label;
          if (data.meta) label = data.meta;
          else if (data.refreshed) label = 'just refreshed';
          else if (data.cached) label = 'cached';
          else label = 'just generated';
          metaEl.textContent = articleCount ? `${articleCount} ${articleCount === 1 ? 'story' : 'stories'} · ${label}` : label;
          if (window.perfMark) { window.perfMark(data.cached ? 'briefing_done_cached' : 'briefing_done', performance.now() - briefStart); window.perfFlush(); }
          // Start the live freshness countdown: generated_at in UTC, TTL from server.
          // MUST run before saveNowSnapshot(): the snapshot serializes the freshness
          // element's innerHTML, so saving first persisted an empty label and the
          // instant-paint on next boot could never restore it.
          if (data.generated_at || data.cache_ttl_s) {
            startFreshnessTicker(data.generated_at, data.cache_ttl_s, data.article_count,
                                 _freshnessAttempt(data), _nowExtra(data));
          }
          if (data.generated_at) textEl.dataset.generatedAt = data.generated_at;
          if (typeof setBriefingCoverage === 'function') setBriefingCoverage(sourcesMap, data.quiet);
          if (typeof saveNowSnapshot === 'function') saveNowSnapshot();
          updateBriefHistoryLink();
        }
      } catch (_) {}
      return false;
    };

    while (true) {
      const { done, value } = await reader.read();
      if (controller.signal.aborted) return;
      if (done) break;

      // Buffer across reads: an SSE event can be split across network chunks,
      // so only parse complete lines and keep the trailing partial for later.
      buffer += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, nl);
        buffer = buffer.slice(nl + 1);
        if (handleLine(line)) return;
      }
    }
    // Flush any final line left without a trailing newline.
    if (buffer && handleLine(buffer)) return;
    hideBriefProgress();
    if (!fullText.trim()) {
      if (keepText) metaEl.textContent = 'Using the cached briefing';
      else showArticleFallback(resp.status);
    }
  } catch {
    if (controller.signal.aborted) return;
    hideBriefProgress();
    if (keepText) metaEl.textContent = 'Using the cached briefing';
    else if (!textEl.textContent.trim()) showArticleFallback();
  } finally {
    if (_briefingAbort === controller) _briefingAbort = null;
  }
}

// Trigger briefing on initial page load
fetchBriefing();

// A tab left open never re-checked: fetchBriefing() only runs at boot and on a
// view change, and early-returns otherwise. That is how a 3-hour briefing stayed
// on screen 11 hours after it was written. On refocus, re-read the cache only if
// the text we are showing has outlived its TTL. GET is cache-only, so this costs
// no model call; the scheduled worker owns generation.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  if (!_lastFreshness || !_lastFreshness.ttlS) return;
  const gen = _bfTime(_lastFreshness.generatedAt);
  if (!gen) return;
  const elapsed = (Date.now() - gen.getTime()) / 1000;
  if (elapsed < _lastFreshness.ttlS) return;
  _briefingView = null;   // defeat the unchanged-view guard
  fetchBriefing();
});

// ---------------------------------------------------------------------------
// FDA Regulatory Events panel
// ---------------------------------------------------------------------------
let _fdaPanelOpen = true;
let _fdaEventsLoaded = false;

function toggleFdaPanel() {
  _fdaPanelOpen = !_fdaPanelOpen;
  document.getElementById('fdaToggle').setAttribute('aria-expanded', String(_fdaPanelOpen));
  const list = document.getElementById('fdaEventsList');
  const label = document.getElementById('fdaPanelToggleLabel');
  list.style.display = _fdaPanelOpen ? '' : 'none';
  label.innerHTML = _fdaPanelOpen ? '&#9660; collapse' : '&#9654; expand';
}

function _fdaDateFmt(d) {
  if (!d || d.length < 8) return d || '';
  return d.slice(0, 4) + '-' + d.slice(4, 6) + '-' + d.slice(6, 8);
}

function _fdaBadgeClass(type) {
  if (type === 'recall') return 'fda-badge-recall';
  if (type === '510k') return 'fda-badge-510k';
  return 'fda-badge-enforcement';
}

function _fdaBadgeLabel(type) {
  if (type === 'recall') return 'RECALL';
  if (type === '510k') return '510(k)';
  return 'ENFORCE';
}

async function loadFdaEvents(hours) {
  const panel = document.getElementById('fdaEventsPanel');
  const list = document.getElementById('fdaEventsList');
  const countEl = document.getElementById('fdaEventCount');
  if (!panel) return;
  // display:'' alone does NOT show the panel - the stylesheet keeps the id at
  // display:none, so clearing the inline style falls back to hidden.
  panel.style.display = 'block';
  _fdaEventsLoaded = true;

  // Convert hours to days for the API. Floor at 30: FDA regenerates these feeds
  // weekly (510(k)s monthly), so a raw 24h feed window almost always reads
  // "No FDA regulatory actions" — a true-but-misleading empty state.
  const days = Math.max(30, Math.min(90, Math.ceil((hours || 168) / 24)));
  try {
    const resp = await fetch(`/api/fda_events?days=${days}`);
    const data = await resp.json();
    if (!resp.ok || !Array.isArray(data.events)) throw new Error('FDA events unavailable');
    const visible = data.events.slice(0, 50);
    countEl.textContent = `(${visible.length} shown · last ${days} days)`;
    if (!visible.length) {
      list.textContent = 'No matching FDA actions in this period.';
      return;
    }
    list.innerHTML = visible.map(e => {
      const firm = (e.firm_name || '').substring(0, 40);
      const fullDesc = (e.product_description || '').trim();
      const fullReason = (e.reason_for_recall || '').trim();
      const descFull = (fullDesc + (fullReason && fullReason !== fullDesc ? ' — Reason: ' + fullReason : '')).trim();
      const descShort = descFull.substring(0, 120);
      const classLabel = e.recall_class ? ` ${e.recall_class.replace(/^Class\s*/i, 'Class ')}` : '';
      // 510(k) clearances have a canonical FDA page keyed by the K-number;
      // enforcement/recall records have no stable public URL - those rows
      // expand for the full text and the firm name filters the news instead.
      const srcUrl = e.event_type === '510k'
        ? `https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm?ID=${encodeURIComponent(e.event_id)}` : null;
      return `<div class="fda-event-row" onclick="this.classList.toggle('open')" title="Click to expand">
        <span class="fda-event-badge ${_fdaBadgeClass(e.event_type)}">${_fdaBadgeLabel(e.event_type)}${classLabel}</span>
        <span class="fda-event-firm" title="Filter the news to this company" onclick="event.stopPropagation();applyFilter('org','${firm.replace(/'/g,"\\'")}')">${firm}</span>
        <span class="fda-event-desc"><span class="d-short">${descShort}</span><span class="d-full">${descFull}</span>${srcUrl ? ` <a class="fda-src" href="${srcUrl}" target="_blank" rel="noopener" onclick="event.stopPropagation()">FDA&nbsp;page&nbsp;↗</a>` : ''}</span>
        <span class="fda-event-date">${_fdaDateFmt(e.event_date)}</span>
      </div>`;
    }).join('');
  } catch (err) {
    countEl.textContent = '';
    list.textContent = 'Unable to load FDA events.';
  }
}

function hideFdaPanel() {
  const panel = document.getElementById('fdaEventsPanel');
  if (panel) panel.style.display = 'none';
  _fdaEventsLoaded = false;
}


// ---------------------------------------------------------------------------
// Briefing timeline ("scroll back in time")
//
// briefing_history has kept one row per briefing generation since 2026-07-26
// (~3k rows, growing ~70/day, mostly prewarm-driven for the popular combos).
// This module shows a snapshot strip for the current view|hours, renders a
// stored briefing through the same renderer as the live one on click, and a
// single click returns to live with the freshness ticker restored.
// ---------------------------------------------------------------------------
// NOTE: the state these functions read is declared near the top of this file,
// NOT here. fetchBriefing() runs at module load and calls _histExit(), which
// reads _histViewing — so a `let` declared at this point in the file is still
// in its temporal dead zone and throws. See the declaration site for details.

function _histHost() {
  return document.getElementById('briefHist');
}
function _histPanel() {
  return document.getElementById('briefHistPanel');
}
function _histFmt(ts) {
  // stored 'YYYY-MM-DD HH:MM:SS' is UTC; render local with day context
  const d = new Date(ts.replace(' ', 'T') + 'Z');
  if (isNaN(d)) return ts;
  if (typeof zonedStamp === 'function') return zonedStamp(d);
  const now = new Date();
  const dayAgo = (now - d) / 864e5;
  const hhmm = d.toTimeString().slice(0, 5);
  if (dayAgo < 1 && d.getDate() === now.getDate()) return 'today ' + hhmm;
  if (dayAgo < 2) return 'yesterday ' + hhmm;
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ' ' + hhmm;
}

async function updateBriefHistoryLink() {
  // Now has no view×hours timeline: membership was per window, which is exactly
  // the fragmentation this redesign removes. The Daily Recap archive is the
  // browse surface. Hide the legacy strip and make no request.
  const host = _histHost();
  if (host) host.innerHTML = '';
  return;
}

function toggleBriefHistory() {
  _histOpen = !_histOpen;
  const host = _histHost();
  if (!_histOpen) { hideBriefHistory(); return; }
  _histRenderList();
  host.innerHTML =
    '<button class="brief-hist-toggle open" onclick="toggleBriefHistory()">⏱ hide history</button>';
}

function hideBriefHistory() {
  _histOpen = false;
  const p = _histPanel();
  if (p) { p.style.display = 'none'; p.innerHTML = ''; }
  const host = _histHost();
  if (host && _histList && _histList.length > 1 && !_histViewing) {
    host.innerHTML = '<button class="brief-hist-toggle" onclick="toggleBriefHistory()">⏱ ' +
      _histList.length + ' past briefings</button>';
  }
}

function _histRenderList() {
  const p = _histPanel();
  if (!p || !_histList) return;
  p.innerHTML = _histList.map(s =>
    '<button class="brief-hist-item" data-bid="' + s.id + '" onclick="viewBriefSnapshot(' + s.id + ')">' +
      '<span class="hist-t">' + _histFmt(s.generated_at) + '</span>' +
      '<span class="hist-meta">' + (s.article_count || 0) + ' articles' +
        (s.trigger === 'visit' ? ' · viewed live' : '') + '</span>' +
    '</button>'
  ).join('');
  p.style.display = 'block';
}

async function viewBriefSnapshot(id) {
  const textEl = document.getElementById('briefingText');
  const metaEl = document.getElementById('briefingMeta');
  if (!textEl) return;
  // Snapshot the live briefing once so "back to latest" is instant and correct.
  if (!_liveBackup) {
    _liveBackup = { html: textEl.innerHTML, meta: metaEl ? metaEl.textContent : '' };
  }
  try {
    const r = await fetch('/api/briefing_history/' + id);
    if (!r.ok) return;
    const d = await r.json();
    _histViewing = id;
    renderOfficialNotices();
    stopFreshnessTicker();
    textEl.innerHTML =
      '<div class="hist-banner">You are reading the briefing as of <strong>' +
        _histFmt(d.generated_at) + '</strong> — ' + (d.article_count || 0) + ' articles then. ' +
        '<button class="hist-back" onclick="backToLiveBriefing()">back to the live briefing</button></div>' +
      linkifyCitations(renderMd(d.briefing || ''), d.sources || []);
    if (metaEl) metaEl.textContent = 'Historical snapshot';
    textEl.scrollIntoView({ block: 'start', behavior: 'smooth' });
  } catch (_) {}
}

function _histExit() {
  // Called whenever the live flow takes over (view change, refetch, dismiss).
  if (!_histViewing) return;
  backToLiveBriefing();
  hideBriefHistory();
}

function backToLiveBriefing() {
  const textEl = document.getElementById('briefingText');
  const metaEl = document.getElementById('briefingMeta');
  if (textEl && _liveBackup) textEl.innerHTML = _liveBackup.html;
  if (typeof repaintZonedTimes === 'function') repaintZonedTimes();
  if (metaEl && _liveBackup) metaEl.textContent = _liveBackup.meta;
  _liveBackup = null;
  _histViewing = null;
  renderOfficialNotices();
  if (_freshnessData) startFreshnessTicker(_freshnessData.generatedAt, _freshnessData.ttlS,
                                           _freshnessData.articleCount, _freshnessData.attempt);
}

document.addEventListener('DOMContentLoaded', () => setTimeout(updateBriefHistoryLink, 2000));
