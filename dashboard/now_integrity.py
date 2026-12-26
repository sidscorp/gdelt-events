"""Deterministic editorial gates for the Now briefing. Pure functions, no I/O.

All of it errs toward "not new": two reports are merged only on an identical
link or cluster or on the same words in the same order, and a change is kept
only when one sentence of a newer, unseen report says it in the same words and
order. That is a filter on wording and timestamps, not proof that something
happened.
"""
import re
from datetime import datetime

# Words whose presence or absence does not change what a headline reports.
# Negations, modals, numbers, direction words and every name stay significant.
_FILLER = frozenset("""
a an the of in on at to for and as is are was were be been has have had that this its
their his her after amid over says said say report reports reported breaking update
updates live video watch exclusive news latest
""".split())
# Words that can fill a "change" without saying what changed.
_GENERIC = _FILLER | frozenset("""
new story stories first previously briefed briefing coverage updated development
developments developing outlet outlets source sources more further details emerged
emerging additional information since previous now today article articles not yet
""".split())
_SUFFIX = re.compile(r"\s+[-|–—]\s+([^-|–—]+)$")
# Generic words that mark a trailing segment as a publisher name.
_OUTLET_WORDS = frozenset("""
news times post gazette daily weekly tribune journal herald press network radio tv
online wire magazine chronicle observer standard globe mail media com
""".split())
_NEGATIONS = frozenset("""
not no never none without denied denies deny denying rejected rejects reject refused
refuses refuse failed fails fail cannot
""".split())
# Words that turn a statement into something weaker than, or other than, a report that it happened.
_POLARITY = _NEGATIONS | frozenset("""
may might could would should can will shall if whether unlikely likely possible possibly
reportedly alleged allegedly expected plans plan proposes proposed seeks seek sought bid
vows urges asks considers weighs dismissed dismisses false fake hoax rumor rumour
""".split())
# Who says it is part of what is reported.
_ATTRIBUTION = frozenset("""
say says said claim claims claimed report reports reported according allege alleges alleged
told tells stated
""".split())
_ARTICLES = frozenset("a an the".split())
_CURRENCY = frozenset("$ € £ ¥".split())
# A figure quoted without what follows it here would change its size or meaning.
_UNITS = _CURRENCY | frozenset("""
% percent pct per hundred thousand million billion trillion m bn k dollars euros pounds yen
km miles metres meters feet kg tonnes tons
""".split())
# May not be the word skipped inside a claim: each can change who did what to whom.
_NOT_BETWEEN = frozenset("""
and or but by as after before while who whom which when than against from to for with
if because over amid of is are was were be been being
""".split())
_OPPOSITES = [("rise", "fall"), ("approv", "reject"), ("halt", "resum"), ("open", "clos"),
              ("win", "lose"), ("increas", "decreas")]
_NUMBER_WORDS = {w: str(n) for n, w in enumerate(
    "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty".split(), 2)}


def _words(text):
    return re.findall(r"\w+", re.sub(r"[’']s\b", "", str(text or "")).casefold())


def _content(text, outlet=None):
    """Significant words of a headline or summary, in order, without a publisher suffix."""
    text = str(text or "").strip()
    suffix = _SUFFIX.search(text)
    if suffix:
        tail = _words(suffix[1])
        publisher = tail == _words(outlet) or bool(set(tail) & _OUTLET_WORDS)
        if (publisher and len(tail) <= 4 and not set(tail) & _POLARITY
                and not any(c.isdigit() for c in suffix[1])):
            head = [w for w in _words(text[:suffix.start()]) if w not in _FILLER]
            if len(head) >= 4:
                return head
    return [w for w in _words(text) if w not in _FILLER]


def _numbers(words):
    return {w for w in words if any(c.isdigit() for c in w)}


def _same_headline(a, b, outlet_a=None, outlet_b=None):
    a, b = _content(a, outlet_a), _content(b, outlet_b)
    return len(a) >= 4 and a == b


def _same_summary(a, b):
    """Syndicated copy under a different headline: same summary, related titles."""
    body_a, body_b = _content(a.get("description")), _content(b.get("description"))
    if len(body_a) < 8 or body_a != body_b:
        return False
    title_a, title_b = set(_content(a.get("title"))), set(_content(b.get("title")))
    if not title_a or not title_b or _numbers(title_a) != _numbers(title_b):
        return False
    return len(title_a & title_b) / len(title_a | title_b) >= 0.5


def same_event(a, b):
    """True only when two records are clearly the same report of the same event."""
    for key in ("link", "cluster_id"):
        if a.get(key) and a.get(key) == b.get(key):
            return True
    if any(_same_headline(a.get(x), b.get(y), a.get("outlet"), b.get("outlet"))
           for x in ("title", "headline") for y in ("title", "headline")):
        return True
    return _same_summary(a, b)


def dedupe(items):
    """Keep the first of each event, in order. Records are not renumbered."""
    kept = []
    for item in items:
        if not any(same_event(item, other) for other in kept):
            kept.append(item)
    return kept


def published(sources, payload):
    """What a previous edition actually showed, not everything it considered."""
    sources = [s for s in sources or [] if isinstance(s, dict)]
    items = payload.get("what_matters_now") if isinstance(payload, dict) else None
    if isinstance(items, list):
        by_n = {s.get("n", index): s for index, s in enumerate(sources, 1)}
        return [dict(by_n[item.get("id")], headline=item.get("headline") or "",
                     text=item.get("what_happened") or "")
                for item in items if isinstance(item, dict) and item.get("id") in by_n]
    if any("chosen" in s for s in sources):
        return [dict(s) for s in sources if s.get("chosen")]
    return [dict(s) for s in sources]


def _stamp(value):
    try:
        return datetime.strptime(str(int(value)), "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None


def _stem(word):
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def _distinctive(text):
    return {_stem(w) for w in _words(text) if w not in _GENERIC and len(w) >= 3}


def _figures(text):
    text = re.sub(r"(?<=\d),(?=\d)", "", str(text or "")).casefold()
    words = re.findall(r"\d+(?:\.\d+)+|\w+", text)
    return {_NUMBER_WORDS.get(w, w) for w in words
            if w in _NUMBER_WORDS or any(c.isdigit() for c in w)}


def _clash(a, b):
    return bool(a and b and not (a <= b or b <= a))


def corroborates(a, b):
    """Enough in common to believe a model that two records are one occurrence."""
    text_a, text_b = (f"{r.get('title') or ''} {r.get('description') or ''}" for r in (a, b))
    shared = _distinctive(text_a) & _distinctive(text_b)
    # Stock summary sentences share words on their own, so the headlines must overlap too.
    if (len(shared) < 2 or not any(len(w) >= 6 for w in shared)
            or not _distinctive(a.get("title")) & _distinctive(b.get("title"))):
        return False
    if (_clash(_figures(a.get("title")), _figures(b.get("title")))
            or _clash(_figures(text_a), _figures(text_b))):
        return False
    title_a, title_b = (set(_words(r.get("title"))) for r in (a, b))
    if bool(title_a & _NEGATIONS) != bool(title_b & _NEGATIONS):
        return False
    stems_a, stems_b = ({w[:len(stem)] for w in words for pair in _OPPOSITES for stem in pair
                         if w.startswith(stem)} for words in (title_a, title_b))
    return not any((x in stems_a and y in stems_b) or (y in stems_a and x in stems_b)
                   for x, y in _OPPOSITES)


def recalls(event, record):
    """Enough in common to believe a model that ``event`` was already published as ``record``."""
    ours = [event.get("title"), event.get("description")]
    theirs = [record.get(k) for k in ("headline", "title", "text", "description")]
    text_a, text_b = (" ".join(str(t) for t in texts if t) for texts in (ours, theirs))
    shared = _distinctive(text_a) & _distinctive(text_b)
    if len(shared) < 4 or sum(len(w) >= 6 for w in shared) < 2:
        return False
    words_a, words_b = set(_words(text_a)), set(_words(text_b))
    if _clash(_figures(text_a), _figures(text_b)) or bool(words_a & _NEGATIONS) != bool(words_b & _NEGATIONS):
        return False
    if any((any(w.startswith(x) for w in words_a) and any(w.startswith(y) for w in words_b)
            and not any(w.startswith(y) for w in words_a)) for pair in _OPPOSITES
           for x, y in (pair, pair[::-1])):
        return False
    # Each side naming someone or somewhere the other never mentions is a different story.
    return not (_names(ours) - words_b and _names(theirs) - words_a)


def _names(texts):
    """Capitalised words inside a sentence. Title-case headlines say nothing about names."""
    names = set()
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+", str(text or "")):
            rest = re.findall(r"[^\W\d_]+", re.sub(r"[’']s\b", "", sentence))[1:]
            capitals = [w for w in rest if w[0].isupper()]
            if len(capitals) * 2 <= len(rest):
                names.update(w.casefold() for w in capitals)
    return names


def _tokens(text):
    text = re.sub(r"n[’']t\b", " not", str(text or "").casefold())
    text = re.sub(r"(?<=\d),(?=\d)", "", re.sub(r"[’']s\b", " ’s", text))
    return [_stem(w) for w in re.findall(r"’s|\d+(?:\.\d+)+|\w+|[$€£¥%]", text) if w not in _ARTICLES]


def _is_figure(word):
    return word[0].isdigit()


def _in_order(wanted, have):
    """The claim's words side by side, allowing one describing word after the first two."""
    size = len(wanted)
    for i in range(len(have) - size + 1):
        if have[i:i + size] == wanted:
            end = i + size
        elif (size > 2 and i + size < len(have) and have[i:i + 2] == wanted[:2]
              and have[i + 3:i + size + 1] == wanted[2:] and have[i + 2].isalpha()
              and have[i + 2] not in _NOT_BETWEEN | _UNITS):
            end = i + size + 1
        else:
            continue
        # Neither edge may cut off a figure, its unit or the thing a possessor owns.
        before = have[i - 1] if i else ""
        after = have[end] if end < len(have) else ""
        if (before == "’s" or after == "’s" or (before and _is_figure(before))
                or (after and _is_figure(after))
                or (_is_figure(wanted[0]) and before in _CURRENCY)
                or (_is_figure(wanted[-1]) and after in _UNITS)):
            continue
        return True
    return False


def _states(claim, text):
    """Whether one sentence of ``text`` says the claim, with the same stance and attribution."""
    wanted = _tokens(claim)
    hedges = {_stem(w) for w in _POLARITY | _ATTRIBUTION}
    stance = set(wanted) & hedges
    for sentence in re.split(r"(?<!\b[A-Z]\.)(?<!Mr\.)(?<!Dr\.)(?<=[.!?])\s+|\n+", str(text or "")):
        if sentence.rstrip().endswith("?") or set(_tokens(sentence)) & hedges != stance:
            continue
        clauses = re.split(r"[,;:]\s+|\s+[-|–—]\s+", sentence)
        if any(_in_order(wanted, _tokens(clause)) for clause in clauses):
            return True
        # A claim running over punctuation has to be those whole clauses and nothing less.
        if any(wanted == _tokens(" ".join(clauses[a:b]))
               for a in range(len(clauses)) for b in range(a + 2, len(clauses) + 1)):
            return True
    return False


def _replaces(claim, item):
    """The claim states a figure this published item did not, in place of one it did."""
    told = [item.get(k) for k in ("headline", "title", "text", "description", "new_fact")]
    told += [m.get("title") for m in item.get("latest_coverage") or []]
    old, new = _figures(" ".join(str(t) for t in told if t)), _figures(claim)
    return bool(new - old and old - new)


def _seen_urls(prior):
    urls = set()
    for item in prior:
        urls.update([item.get("link"), item.get("change_url"), *(item.get("evidence") or [])])
        urls.update(m.get("url") for m in item.get("latest_coverage") or [])
    urls.discard(None)
    return urls


def _prior_titles(prior):
    for item in prior:
        yield item, item.get("title")
        yield item, item.get("headline")
        for member in item.get("latest_coverage") or []:
            yield item, member.get("title")


def _support(claim, event, prior, baseline, now):
    """(URL of a new report stating the claim, None) or (None, why not)."""
    if baseline is None:
        return None, "no recent previous briefing to compare with"
    words = _distinctive(claim)
    if len(words) < 2:
        return None, "change does not say what changed"
    latest = _stamp(event.get("latest_seen"))
    if latest is None or not baseline < latest <= now:
        return None, "no coverage since the previous briefing"
    for item in prior:
        told = set()
        for field in ("headline", "title", "text", "description", "new_fact"):
            told |= _distinctive(item.get(field))
        if len(words & told) >= 0.8 * len(words) and not _replaces(claim, item):
            return None, "already in a previous briefing"
    seen = _seen_urls(prior)
    own = {event.get("link"), event.get("url")} - {None, ""}
    reason = "no new report since the previous briefing"
    for member in (event.get("new_coverage") or []) + (event.get("latest_coverage") or []):
        url, when = member.get("url"), _stamp(member.get("crawled_at"))
        if not url or url in seen or when is None or not baseline < when <= now:
            continue
        title, body = member.get("title"), member.get("description")
        if url in own and not event.get("cluster_id"):
            title, body = title or event.get("title"), body or event.get("description")
        # An unchanged headline over a changed figure is not a reprint.
        if any(_same_headline(title, old) and not _replaces(claim, item)
               for item, old in _prior_titles(prior)):
            reason = "new report repeats earlier coverage"
            continue
        # Title and summary are judged apart: a claim may not be assembled from both.
        if _states(claim, title) or _states(claim, body):
            return url, None
        reason = "new reports do not state the change"
    return None, reason


def gate(event, ev, prior, baseline, now):
    """Mark repeats and keep ``material_change`` only when a new report supports it.

    Mutates ``ev``. ``baseline`` and ``now`` are naive UTC. Returns why a claimed
    change was rejected, else None.
    """
    prior = prior or []
    ev["_repeat"] = any(same_event(event, item) for item in prior)
    ev["change_url"] = None
    claim = ev.get("material_change")
    if not claim:
        ev["material_change"] = None
        return None
    url, reason = _support(str(claim), event, prior, baseline, now)
    ev["change_url"] = url
    if not url:
        ev["material_change"] = None
    return reason
