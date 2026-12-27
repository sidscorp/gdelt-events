"""Deterministic editorial gates for the Now briefing. Pure functions, no I/O.

All of it errs toward "not new". Reports are merged on an identical link or
cluster, on the same headline words in the same order, on summaries that plainly
retell one occurrence, or on a model's reference that the words and figures bear
out. A change is kept only when one sentence of a newer, unseen report says it in
the same words and order. That is a filter on wording and timestamps, not proof that something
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
online wire magazine chronicle observer standard globe mail media com fm am
""".split())
# A broadcast frequency or call letters.
_STATION = re.compile(r"\b(?:\d{2,3}\.\d|[KW][A-Z]{3})\b")
# Words that do not make a shared phrase say anything.
_PLAIN = frozenset("of to his her their its he she it they them him by with from on at in and or but who".split())
# Capitalised, but naming neither a person nor a place.
_CALENDAR = frozenset("""
monday tuesday wednesday thursday friday saturday sunday january february march april may june
july august september october november december
""".split())
_DATES = re.compile(
    r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)"
    r"\s+\d{1,2}\b|\b(?:19|20)\d\d\b|\b\d{1,2}:\d\d\b", re.I)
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
    head, bar, tail = text.partition(" | ")
    if bar and _is_publisher(tail, outlet):
        words = [w for w in _words(head) if w not in _FILLER]
        if len(words) >= 4:
            return words
    suffix = _SUFFIX.search(text)
    if suffix:
        tail = _words(suffix[1])
        if len(tail) <= 4 and _is_publisher(suffix[1], outlet) and not any(c.isdigit() for c in suffix[1]):
            words = [w for w in _words(text[:suffix.start()]) if w not in _FILLER]
            if len(words) >= 4:
                return words
    return [w for w in _words(text) if w not in _FILLER]


def _is_publisher(tail, outlet):
    words = _words(tail)
    if len(words) > 8 or set(words) & _POLARITY:
        return False
    return words == _words(outlet) or bool(set(words) & _OUTLET_WORDS or _STATION.search(tail))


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
    if (any(_same_headline(a.get(x), b.get(y), a.get("outlet"), b.get("outlet"))
            for x in ("title", "headline") for y in ("title", "headline"))
            # The same headline over a different count is a different report.
            and not _clash(_counts(a.get("description")), _counts(b.get("description")))):
        return True
    return _same_summary(a, b) or _same_report(a, b) or _same_milestone(a, b)


_DATELINE = re.compile(
    r"^.{0,80}?\b(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},?\s+\d{4}\s+")


def _headline_text(title, outlet):
    """A title without the publisher named after its first bar."""
    head, bar, tail = str(title or "").partition(" | ")
    return head if bar and _is_publisher(tail, outlet) else str(title or "")


def _summary_text(description, outlet):
    """A summary without a leading dateline, only when that dateline names its publisher."""
    text = str(description or "")
    dateline = _DATELINE.match(text)
    if dateline and outlet and str(outlet).casefold() in dateline[0].casefold():
        return text[dateline.end():]
    return text


def _same_report(a, b):
    """Two source summaries that plainly describe one occurrence under different headlines.

    Records without a summary, such as old publication fingerprints, are never compared this way.
    """
    body_a, body_b = (_summary_text(r.get("description"), r.get("outlet"))[:600] for r in (a, b))
    if not body_a or not body_b:
        return False
    titles = [_headline_text(r.get("title") or r.get("headline"), r.get("outlet")) for r in (a, b)]
    text_a, text_b = f"{titles[0]} {body_a}", f"{titles[1]} {body_b}"
    shared = _distinctive(text_a) & _distinctive(text_b)
    if len(shared) < 4 or _conflicts([titles[0], body_a], [titles[1], body_b]):
        return False
    title_a, title_b = (_distinctive(t) for t in titles)
    if (len(shared) >= 9 and sum(len(w) >= 6 for w in shared) >= 3 and len(title_a & title_b) >= 2
            and _figures(text_a) & _figures(text_b)):
        return True
    anchors = [w for w in shared & _distinctive(body_a) & _distinctive(body_b) & (title_a | title_b)
               if len(w) >= 9]
    return len(anchors) >= 2 and bool(_phrases(body_a) & _phrases(body_b))


def _phrases(text):
    """Runs of four words that carry at least two words of substance."""
    words = _words(text)
    return {run for run in zip(words, words[1:], words[2:], words[3:])
            if sum(w not in _FILLER | _PLAIN for w in run) >= 2}


def _counts(text):
    """Figures that are not dates or times."""
    return _figures(_DATES.sub(" ", str(text or "")))


# Where a measure or event stands; two headlines at different stages are two stories.
_STAGES = {word: stage for stage, words in {
    "proposed": "propose proposes proposed proposal plan plans planned draft seeks",
    "passed": "pass passes passed approve approves approved enact enacts enacted sign signs signed adopts",
    "refused": "reject rejects rejected block blocks blocked veto vetoes withdraw withdraws withdrawn",
}.items() for word in words.split()}


def _same_bill_sent_for_signature(titles):
    """Two headlines saying one export-control bill passed Congress and awaits the same signature."""
    def key(title):
        t = title.casefold()
        if not re.search(r'\b(?:house|congress)\b', t) or not re.search(r'\b(?:passes|passed|approves|approved)\b', t):
            return None
        if re.search(r'\b(?:senate|state|not|never|veto|amendment|committee|could|may|expected|fails|failed)\b', t):
            return None
        recipient = re.search(r"\b(\w+)[’']s (?:desk|signature)\b", t)
        subject = re.search(r'\b(\w+)[ -]export (?:controls|restrictions|curbs)\b', t)
        # "Sweeping export controls" names no subject.
        if subject and subject[1] in {'sweeping', 'new', 'tighter', 'strict', 'tough', 'more', 'broad', 'further',
                                      'additional'}:
            return None
        if recipient and subject and len(subject[1]) >= 4:
            return recipient[1], subject[1]
    # Named destinations that do not overlap are different measures.
    targets = [set(re.findall(r"\b(?:to|targeting|against|on)\s+([A-Z][a-z]+)\b(?![’'])", title))
               for title in titles]
    if all(targets) and targets[0].isdisjoint(targets[1]):
        return False
    return bool(key(titles[0]) and key(titles[0]) == key(titles[1]))


def edition_copy(a, b):
    """Two reports of one story inside a single edition, told in slightly different words.

    Looser than ``same_event`` and therefore never used against older editions.
    """
    if same_event(a, b):
        return True
    titles = [_headline_text(r.get("title") or r.get("headline"), r.get("outlet")) for r in (a, b)]
    if _same_bill_sent_for_signature(titles) and not _clash(_counts(titles[0]), _counts(titles[1])):
        return True
    bodies = [_summary_text(r.get("description"), r.get("outlet"))[:600] for r in (a, b)]
    if len(_distinctive(titles[0]) & _distinctive(titles[1])) < 5:
        return False
    if not {name for _, name in _names([bodies[0]])} & {name for _, name in _names([bodies[1]])}:
        return False
    words = [set(_words(t)) for t in titles]
    if ({_STAGES[w] for w in words[0] if w in _STAGES} != {_STAGES[w] for w in words[1] if w in _STAGES}
            or _clash(_counts(titles[0]), _counts(titles[1]))
            or _conflicts([titles[0], bodies[0]], [titles[1], bodies[1]])):
        return False
    # Each headline naming a place or actor the other does not is a different story.
    only = [{w.casefold() for w in re.findall(r"\b[A-Z][^\W\d_]*", title)} - words[1 - i] - _ARTICLES
            for i, title in enumerate(titles)]
    return not all(only)


def redundant_link(a, b):
    """Whether an extra link would only repeat a story already on the page.

    Looser than ``edition_copy``: enough to drop a link, never enough to merge facts.
    """
    if edition_copy(a, b):
        return True
    titles = [_headline_text(r.get("title") or r.get("headline"), r.get("outlet")) for r in (a, b)]
    bodies = [_summary_text(r.get("description"), r.get("outlet"))[:600] for r in (a, b)]
    if len(_distinctive(titles[0]) & _distinctive(titles[1])) < 6:
        return False
    if len({name for _, name in _names([bodies[0]])} & {name for _, name in _names([bodies[1]])}) < 2:
        return False
    words = [set(_words(t)) for t in titles]
    if ({_STAGES[w] for w in words[0] if w in _STAGES} != {_STAGES[w] for w in words[1] if w in _STAGES}
            or _conflicts([titles[0]], [titles[1]])
            or _clash(_figures(bodies[0]), _figures(bodies[1]))):
        return False
    # A place or actor in each headline alone, the opening word included, is another story.
    only = [{w.casefold() for w in re.findall(r"\b[A-Z][^\W\d_]*", title)} - words[1 - i] - _ARTICLES
            for i, title in enumerate(titles)]
    return not all(only)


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


# Words that introduce a milestone without saying which one.
_INTRODUCTORY = frozenset("meet first know known becom become becomes receive receives".split())
_REPEATED = frozenset("second third fourth next another".split())


def _same_milestone(a, b):
    """Two headlines announcing the same "first" in different words.

    Needs no summary, so it also works against old publication fingerprints.
    """
    titles = [_headline_text(r.get("title") or r.get("headline"), r.get("outlet")) for r in (a, b)]
    words = [set(_words(t)) for t in titles]
    if not all("first" in w and not w & _REPEATED for w in words):
        return False
    if (_clash(_counts(titles[0]), _counts(titles[1]))
            or bool(words[0] & _NEGATIONS) != bool(words[1] & _NEGATIONS)):
        return False
    # Different people introduced, or each naming somewhere or someone the other does not.
    met = [{m.casefold() for m in re.findall(r"\b[Mm]eet\s+([A-Z][\w’'-]*)", t)} - _ARTICLES for t in titles]
    if all(met) and met[0] != met[1]:
        return False
    only = [{w.casefold() for w in re.findall(r"\b[A-Z][^\W\d_]*", title)}
            - words[1 - i] - _ARTICLES - _INTRODUCTORY - met[i]
            for i, title in enumerate(titles)]
    if all(only):
        return False
    forms = [{_stem(w): w for w in _words(t) if w not in _FILLER and len(w) >= 3} for t in titles]
    shared = forms[0].keys() & forms[1].keys()
    anchors = [s for s in shared if s not in _INTRODUCTORY and min(len(f[s]) for f in forms) >= 8]
    others = shared - set(anchors) - (_INTRODUCTORY - {"receive", "receives"})
    return len(anchors) >= 2 and len(anchors) + len(others) >= 3


def corroborates_any(group, record):
    """``record`` agrees with a report already merged into this story and contradicts none."""
    mine = _figures(f"{record.get('title') or ''} {record.get('description') or ''}")
    return (any(corroborates(member, record) for member in group)
            and not any(_clash(_figures(f"{m.get('title') or ''} {m.get('description') or ''}"), mine)
                        for m in group))


def corroborates(a, b):
    """Enough in common to believe a model that two records are one occurrence."""
    text_a, text_b = (f"{r.get('title') or ''} {r.get('description') or ''}" for r in (a, b))
    shared = _distinctive(text_a) & _distinctive(text_b)
    if len(shared) < 2 or not any(len(w) >= 6 for w in shared):
        return False
    if (_clash(_figures(a.get("title")), _figures(b.get("title")))
            or _clash(_figures(text_a), _figures(text_b))):
        return False
    title_a, title_b = (set(_words(r.get("title"))) for r in (a, b))
    if bool(title_a & _NEGATIONS) != bool(title_b & _NEGATIONS):
        return False
    stems_a, stems_b = ({w[:len(stem)] for w in words for pair in _OPPOSITES for stem in pair
                         if w.startswith(stem)} for words in (title_a, title_b))
    if any((x in stems_a and y in stems_b) or (y in stems_a and x in stems_b)
           for x, y in _OPPOSITES):
        return False
    # Stock summary sentences share words on their own, so without a shared headline word
    # the whole reports have to overlap substantially.
    return bool(_distinctive(a.get("title")) & _distinctive(b.get("title"))) or recalls(a, b)


def recalls(event, record):
    """Enough in common to believe a model that ``event`` was already published as ``record``."""
    ours, theirs = ([_headline_text(r.get("headline"), r.get("outlet")),
                     _headline_text(r.get("title"), r.get("outlet")), r.get("text"),
                     _summary_text(r.get("description"), r.get("outlet"))] for r in (event, record))
    ours = [ours[1], ours[3]]
    text_a, text_b = (" ".join(str(t) for t in texts if t) for texts in (ours, theirs))
    shared = _distinctive(text_a) & _distinctive(text_b)
    if len(shared) < 4 or sum(len(w) >= 6 for w in shared) < 2:
        return False
    return not _conflicts(ours, theirs)


def _conflicts(ours, theirs):
    """Different figures, opposite outcomes, or different people or places."""
    text_a, text_b = (" ".join(str(t) for t in texts if t) for texts in (ours, theirs))
    words_a, words_b = set(_words(text_a)), set(_words(text_b))
    if _clash(_figures(text_a), _figures(text_b)) or bool(words_a & _NEGATIONS) != bool(words_b & _NEGATIONS):
        return True
    if any((any(w.startswith(x) for w in words_a) and any(w.startswith(y) for w in words_b)
            and not any(w.startswith(y) for w in words_a)) for pair in _OPPOSITES
           for x, y in (pair, pair[::-1])):
        return True
    # Each side naming a place, or a someone, that the other never mentions is another story.
    only_a = {role for role, name in _names(ours) if name not in words_b}
    return bool(only_a & {role for role, name in _names(theirs) if name not in words_a})


def _names(texts):
    """(role, name) for capitalised words inside a sentence. Title-case text says nothing."""
    names = set()
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+", str(text or "")):
            words = re.findall(r"[^\W\d_]+", re.sub(r"[’']s\b", "", sentence))
            if sum(w[0].isupper() for w in words[1:]) * 2 > len(words) - 1:
                continue
            role = "other"
            for index, word in enumerate(words):
                low = word.casefold()
                if index and word[0].isupper():
                    if low not in _CALENDAR:
                        names.add((role, low))
                elif low not in ("the", "a", "an", "of"):
                    role = "place" if low in ("in", "at", "near") else "other"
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
