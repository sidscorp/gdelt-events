"""Keep earlier, still-relevant stories on the Now page between editions. Pure functions.

Runs after an edition is written and checked. Carried stories are dated, marked
ONGOING and never fed back into that edition's payload, change claims or
publication memory. Retention is measured from a story's last coverage, so
quiet runs cannot keep one alive.
"""
import re
from datetime import datetime

import now_integrity

MAX_STORED = 18
MAX_SUPPORTING = 4
_CAPACITY = {
    **dict.fromkeys(("us", "geopolitics-conflict"), 12),
    **dict.fromkeys(("public-health", "medical-devices"), 8),
    **dict.fromkeys(("fda-agency", "nih-news", "cms-news", "va-news"), 6),
}
# (core, extended) hours: how long a story stays in view and how far back earlier coverage looks.
_WINDOWS = {
    **dict.fromkeys(("geopolitics-conflict", "cyber-attacks", "ai-general", "ai-defense",
                     "ai-regulation", "ai-sector-impact"), (24, 72)),
    **dict.fromkeys(("semiconductors", "energy-climate", "public-health", "supply-chain-alerts"), (48, 168)),
    **dict.fromkeys(("medical-devices", "oss-vulnerabilities", "fda-agency", "nih-news", "cms-news",
                     "va-news"), (72, 168)),
}
_GLOBAL_VIEWS = (None, "", "_all")
_JUDGEMENT = ("relevance", "impact", "reach", "salience")
MATTERS = "**What matters now**"
CHANGED = "**What changed since the previous briefing**"
FOCUS = "**Still in focus**"
ALSO = "**Also worth reading**"
MAX_EARLIER = 5


_CHALLENGE = re.compile(r"\b(?:appeals|appealed|challenges|challenged|seeks to overturn)\b", re.I)
_LEGAL = re.compile(r"\b(?:court|judge|ruling|decision|injunction)\b", re.I)


def windows(view_id):
    """(core hours, extended hours) a story may stay in view."""
    return _WINDOWS.get(view_id, (24, 48))


def span(hours):
    """How a look-back period is named to the reader."""
    return "7 days" if hours == 168 else f"{hours} hours"


def capacity(view_id):
    """Main stories a page holds before earlier ones stop being added. New ones are never cut."""
    return 15 if view_id in _GLOBAL_VIEWS else _CAPACITY.get(view_id, 10)


def clean(text):
    """Publisher text as one plain line that cannot pose as a citation, badge or heading."""
    text = re.sub(r"\[\s*\d[\d,\s–-]*\]", " ", str(text or ""))
    text = re.sub(r"[\[\]`]|\*+|__+", " ", text)
    return " ".join(text.split()).lstrip("#>- ")


def records(sources, payload):
    """What an edition published, with a copy of each story's source record."""
    return [{"headline": clean(r.get("headline") or r.get("title")),
             "text": clean(r.get("text")),
             "source": {k: v for k, v in r.items() if k not in ("headline", "text")}}
            for r in now_integrity.published(sources, payload)]


_FIRST_SENTENCE = re.compile(r"^(.{35,298}?[.!?])\s+(?=[A-Z])")
_ABBREVIATION = re.compile(
    r"(?:\b[A-Z]|\b(?:Dr|Mr|Mrs|Ms|St|Jr|Sr|Inc|Ltd|Co|Corp|vs|No|Gov|Sen|Rep|Gen|Prof|Lt|Col|Sgt|Capt|Rev|"
    r"Jan|Feb|Mar|Apr|Aug|Sept|Sep|Oct|Nov|Dec)|\b(?:e\.g|i\.e|a\.m|p\.m))\.$")
# A next sentence that qualifies or attributes the first one, which therefore cannot stand alone.
_LEANS_ON = re.compile(
    r"^(?:(?:But|However|Yet|Although|Though|Still|Nevertheless|That said|Only)\b"
    r"|[^.!?]{0,60}\b(?:said|says|according to|claim(?:s|ed)|told|reported)\b)")


def _opening_sentence(text):
    """The first sentence of a longer or cut-off summary, only where it is whole by itself."""
    match = _FIRST_SENTENCE.match(text)
    if not match:
        return ""
    sentence, rest = match.group(1), text[match.end():]
    if (len(sentence.split()) < 8 or sentence.endswith(("..", "?")) or "…" in sentence or "..." in sentence
            or "\ufffd" in sentence or re.search(r"\s[.,;:!?]", sentence) or sentence[0].islower()
            or sentence.count('"') % 2 or sentence.count("“") != sentence.count("”")
            or _ABBREVIATION.search(sentence) or _LEANS_ON.match(rest)):
        return ""
    return sentence


def _short_description(description, title):
    # A photo caption and whatever the publisher appended after it are not the summary.
    text = clean(re.split(r"\s+\[caption\b", str(description or ""), maxsplit=1, flags=re.I)[0])
    # A publisher's site-wide tagline, not a summary of this report.
    if text.casefold().rstrip('.') == ('vulnerability intelligence and regulatory resources for product security '
                                       'incident response teams'):
        return ''
    words = lambda value: re.findall(r"\w+", value.casefold())  # noqa: E731
    head = words(clean(title))
    if not text or head and words(text)[:len(head)] == head:
        return ""
    if len(text) <= 300 and text[-1] in ".!?\"”" and not text.endswith(("...", "…")):
        return text
    return _opening_sentence(text)


def _external(url):
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def _latest(record):
    try:
        return datetime.strptime(str(int(record["source"]["latest_seen"])), "%Y%m%d%H%M%S")
    except (KeyError, TypeError, ValueError):
        return None


def _salience(record):
    value = record["source"].get("salience")
    return value if type(value) is int else 0


def _eligible(record, now, view_id):
    source = record.get("source") if isinstance(record, dict) else None
    if not isinstance(source, dict) or not record.get("headline") or source.get("undated"):
        return False
    link = source.get("link")
    if not (source.get("cluster_id") or _external(link) or str(link or "").startswith("/event/")):
        return False
    latest = _latest(record)
    if latest is None or latest > now:
        return False
    age = (now - latest).total_seconds() / 3600
    core, extended = windows(view_id)
    impact = str(source.get("impact") or "").lower().strip(" .")
    if age > extended or source.get("relevance") != "direct" or impact in ("", "none", "n/a", "null"):
        return False
    salience = _salience(record)
    if view_id in _GLOBAL_VIEWS:
        reach = source.get("reach")
        if not (reach in ("national", "international") or reach == "sector" and salience >= 4):
            return False
    return salience >= (3 if age <= core else 4)


def _match(record):
    return dict(record["source"], headline=record["headline"])


def _same(a, b):
    return now_integrity.same_event(_match(a), _match(b))


def _pool(shown, sources, meta, prior, view_id, now):
    """Stories that may still be shown, newest first and one per event."""
    fulltext = bool(meta.get("fulltext_mode"))
    disqualified = [s for s in sources if s.get("n") in set(meta.get("disqualified_ids") or [])]
    prior = [r for r in prior or [] if isinstance(r, dict) and isinstance(r.get("source"), dict)]
    approved = []
    wanted = set() if fulltext else set(meta.get("context_ids") or [])
    for source in sources:
        if source.get("n") not in wanted or source.get("undated"):
            continue
        record = {"headline": clean(source.get("title")),
                  "text": _short_description(source.get("description"), source.get("title")),
                  "source": dict(source)}
        saved = next((r for r in prior if r.get("headline") and _same(r, record)), None)
        if saved:
            # The published wording and its date stand; only the judgement is refreshed.
            record = dict(saved, source=dict(saved["source"],
                                             **{k: source.get(k) for k in _JUDGEMENT}))
        approved.append(record)

    pool = []
    for record, earlier in [(r, False) for r in shown] + [(r, True) for r in approved + prior]:
        if not _eligible(record, now, view_id):
            continue
        if earlier and (any(_same(record, fresh) for fresh in shown)
                        or any(now_integrity.same_event(_match(record), s) for s in disqualified)
                        # Full-text mode shows only text that already passed its checks.
                        or fulltext and not record["source"].get("passages")):
            continue
        # One entry per story on the page, however each edition worded it.
        if not any(now_integrity.edition_copy(_match(record), _match(other)) for other in pool):
            pool.append(record)
    pool.sort(key=_latest, reverse=True)
    return pool


def _complete_headline(headline, title):
    if not headline.endswith(('…', '...')):
        return headline
    raw = str(title or '')
    prefix = headline.removesuffix('…').removesuffix('...').strip()
    full = clean(raw)
    if (len(prefix.split()) >= 4 and full.startswith(prefix) and len(full) > len(prefix)
            and not any(mark in raw for mark in ('…', '...', '<', '>'))):
        return full
    return headline


def restore_cached_headlines(text, sources):
    """Give carried entries of a stored edition their publisher's whole headline, at read time."""
    if not text or not isinstance(sources, list):
        return text

    def restore(match):
        number = int(match[3])
        if not 1 <= number <= len(sources):
            return match[0]
        source = sources[number-1]
        if not isinstance(source, dict) or not source.get('carried') or source.get('n') != number:
            return match[0]
        return '- **' + _complete_headline(match[1], source.get('title')) + match[2]

    return re.sub(r'^- \*\*([^*\n]+(?:…|\.\.\.))(\*\* — \[ONGOING\] [^\n]*?\[(\d{1,6})\])$', restore, text,
                  flags=re.M)


def _carried_source(record, number, when):
    source = dict(record["source"], n=number, chosen=True, carried=True, section="ONGOING",
                  discovery="ONGOING", temporal_display="ONGOING", new_fact=None, change_url=None,
                  temporal_tooltip=f"Still in focus. Last coverage {when}.")
    if str(source.get("link") or "").startswith("/event/") or source.get("cluster_id"):
        # Event pages can be pruned before a carried story ages out.
        urls = [m.get("url") for m in source.get("latest_coverage") or []] + [source.get("url")]
        article = next((u for u in [source.get("link")] + urls if _external(u)), None)
        if article:
            source["link"] = source["event_url"] = article
    return source


def _attach(carries, sources, meta):
    """Give each carried story a citation number, in the space the page resolves them."""
    lines = []
    for record in carries:
        original = record["source"]
        index = next((i for i, s in enumerate(sources) if not s.get("chosen") and (
            s.get("link") and s.get("link") == original.get("link")
            or s.get("cluster_id") and s.get("cluster_id") == original.get("cluster_id"))), None)
        number = len(sources) + 1 if index is None else index + 1
        latest = _latest(record)
        when = f"{latest:%b} {latest.day}, {latest:%H:%M} UTC"
        source = _carried_source(record, number, when)
        if index is None:
            sources.append(source)
        else:
            sources[index] = source
        # Cleaned again here: a stored copy must not be able to add its own citation.
        headline, said = clean(record["headline"]), clean(record.get("text"))
        title = clean(original.get("title"))
        headline = _complete_headline(headline, original.get("title"))
        if not said or said.casefold().rstrip(".") in (headline.casefold().rstrip("."), title.casefold().rstrip(".")):
            said = _short_description(original.get("description"), headline)
        if said and _restates(said, headline) and said == _short_description(original.get("description"), headline):
            said = clean(original.get("outlet"))
        if _CHALLENGE.search(title) and _LEGAL.search(title):
            # A paraphrase can reverse who is challenging what, so only the publisher's words stand.
            headline, said = title, clean(original.get("outlet"))
        text = f" · {said}" if said else ""
        lines.append(f"- **{headline}** — [ONGOING] {when}{text} [{number}]")
    if meta.get("fulltext_mode"):
        for source in sources:
            source.setdefault("passages", [])
    else:
        for source in sources:
            if source.get("carried"):
                source.pop("passages", None)
    return lines


def _sections(briefing):
    header, _, body = briefing.strip().partition("\n")
    parts = {"intro": [], MATTERS: [], CHANGED: []}
    current = "intro"
    for line in body.split("\n"):
        if line.strip() in (MATTERS, CHANGED):
            current = line.strip()
        elif line.strip():
            parts[current].append(line.strip())
    return header, parts["intro"], parts[MATTERS], parts[CHANGED]


def _items(lines):
    """Bullets with their continuation lines; any other line in a section is a fallback note."""
    items = []
    for line in lines:
        if line.startswith("- "):
            items.append(line)
        elif items:
            items[-1] += " " + line
    return items


def _wording(text):
    return re.sub(r"\[\d+\]|[\s*.]", "", text)


_QUALIFIERS = re.compile(r"\b(?:not|no|never|without|may|might|could|would|if|unless|denied|alleged|"
                         r"reportedly|disputed|proposed|pending|only|but|however)\b")


def _vocabulary(text):
    words = re.findall(r"\w+", re.sub(r"\[\d+\]", " ", text).casefold())
    return {w for w in words if len(w) > 3 or w.isdigit()}


def _only_repeats(paragraph, line, item):
    """Whether an overview says nearly nothing its one story does not already say."""
    said = " ".join((item.get("what_happened") or "").split())
    cites = set(re.findall(r"\[\d+\]", paragraph))
    if not cites or not cites <= set(re.findall(r"\[\d+\]", line)) or _wording(said) not in _wording(line):
        return False
    # A hedge or negation on one side only changes what is being said.
    hedges = [set(_QUALIFIERS.findall(re.sub(r"n['’]t\b", " not", t.casefold()))) for t in (paragraph, said)]
    if hedges[0] != hedges[1]:
        return False
    lead, body = _vocabulary(paragraph), _vocabulary(said)
    return (len(lead) >= 6 and len(lead & body) >= 0.8 * len(lead)
            and {w for w in lead if any(c.isdigit() for c in w)} <= body)


def _bullets(heading, lines):
    return ["", heading] + [part for line in lines for part in ("", line)] if lines else []


def _layout(briefing, payload, carried):
    """Verified changes first and listed once; an empty change section is left out."""
    header, intro, main, changes = _sections(briefing)
    main, changes = _items(main), _items(changes)
    matters = [i for i in payload.get("what_matters_now") or [] if isinstance(i, dict)]
    moved = set()
    for item in payload.get("what_changed") or []:
        cite = f"[{item.get('id')}]"
        index = next((i for i, line in enumerate(changes) if cite in line), None)
        if index is None or len(main) != len(matters):
            continue
        position = next((i for i, m in enumerate(matters) if m.get("id") == item.get("id")), None)
        if position is None:
            continue
        moved.add(position)
        context = " ".join((matters[position].get("what_happened") or "").split())
        # Only wording the page already carried moves with the story.
        if (context and cite not in " ".join(intro) and _wording(context) in _wording(main[position])
                and _wording(context) not in _wording(changes[index])):
            changes[index] += f" {context} {cite}"
    main = [line for i, line in enumerate(main) if i not in moved]
    if len(main) == 1 and len(matters) == 1 and len(intro) == 1 and not changes \
            and _only_repeats(intro[0], main[0], matters[0]):
        intro = []
    out = [header]
    if changes:
        out += ["", CHANGED, ""] + changes
    for paragraph in intro:
        out += ["", paragraph]
    out += _bullets(MATTERS, main)
    out += _bullets(FOCUS if main or changes else MATTERS, carried)
    return "\n".join(out) + "\n"


def _repeats(source, primary, links):
    return (any(now_integrity.redundant_link(source, story) for story in primary)
            or any(now_integrity.edition_copy(source, other) for other in links))


def _supporting(sources, meta, overflow, primary):
    """Reviewed stories left off only for want of a date or of room, as plain links."""
    if meta.get("fulltext_mode"):
        return []
    wanted = set(meta.get("supporting_ids") or [])
    offers = [(s, None) for s in sources if s.get("n") in wanted and not s.get("chosen")]
    offers += [(r["source"], r) for r in overflow]
    lines, listed = [], []
    for source, record in offers:
        link = source.get("link")
        headline = clean(source.get("title"))
        if len(lines) == MAX_SUPPORTING:
            break
        if (not headline or not (_external(link) or str(link or "").startswith("/event/"))
                or _repeats(source, primary, listed)):
            continue
        listed.append(source)
        if record is None:
            index = next(i for i, s in enumerate(sources) if s is source)
            note = "Publication date unverified"
        else:
            index = next((i for i, s in enumerate(sources) if not s.get("chosen") and not s.get("supporting")
                          and s.get("link") == link), None)
            latest = _latest(record)
            note = f"Last coverage {latest:%b} {latest.day}, {latest:%H:%M} UTC"
            if index is None:
                sources.append(dict(source, n=len(sources) + 1))
                index = len(sources) - 1
        sources[index] = dict(sources[index], chosen=False, supporting=True, carried=False,
                              section=None, temporal_display=None, temporal_tooltip=None,
                              new_fact=None, change_url=None)
        outlet = clean(source.get("outlet"))
        summary = _short_description(source.get("description"), source.get("title")) if record else ""
        said = " · ".join(x for x in (outlet, note, summary) if x)
        lines.append(f"- {headline} — {said} [{index + 1}]")
    return lines


def _earlier(sources, meta, primary, links):
    """Older reporting approved in this run, under its own headline and last-seen date."""
    if meta.get("fulltext_mode"):
        return []
    lines, listed = [], list(links)
    for number in meta.get("earlier_ids") or []:
        source = next((s for s in sources if s.get("n") == number), None)
        if source is None or source.get("chosen") or source.get("supporting"):
            continue
        headline, latest = clean(source.get("title")), _latest({"source": source})
        link = source.get("link")
        if (len(lines) == MAX_EARLIER or not headline or latest is None
                or not (_external(link) or str(link or "").startswith("/event/"))
                or _repeats(source, primary, listed)):
            continue
        listed.append(source)
        source.update(chosen=False, supporting=True, earlier=True, section=None,
                      temporal_display=None, temporal_tooltip=None, new_fact=None, change_url=None)
        said = " · ".join(x for x in (clean(source.get("outlet")),
                                      f"Covered {latest:%b} {latest.day}, {latest:%H:%M} UTC",
                                      _short_description(source.get("description"), source.get("title"))) if x)
        lines.append(f"- {headline} — {said} [{number}]")
    return lines


RELATED = "**Related reporting · last 7 days**"
RELATED_NOTE = ("Reporting on the programs, people and decisions around this agency. These are not "
                "necessarily agency actions.")


# What kind of report it is, without saying the agency did anything.
_TIER_LABELS = {"direct": "Agency reporting", "material": "Decisions and filings",
                "consequential": "Impact and access"}


# Openings that point at something the quote leaves behind, and stock speculation.
_DETACHED = re.compile(
    r"^(?:this|that|these|those|it|they|he|she|by|the docs|the documents|"
    r"a new (?:study|report|project|research center))\b"
    r"|\b(?:the requirement|raising (?:fears|questions|concerns)|highlighting the importance)\b", re.I)


def _restates(quote, title):
    said, head = _vocabulary(quote), _vocabulary(title)
    return min(len(said), len(head)) >= 6 and len(said & head) >= 0.65 * min(len(said), len(head))


def _quotable(source):
    """(entry text, quotation, outlet) where the publisher's summary can stand under its name."""
    nothing = "", "", ""
    raw = str(source.get("description") or "")
    title, outlet = str(source.get("title") or ""), str(source.get("outlet") or "")
    said = _short_description(raw, title)
    name = clean(outlet)
    if not name or len(name) > 60 or re.search(r"[<>\[\]*`_\"“”]", outlet):
        return nothing
    # The outlet's own byline is not part of what it reported; other wording is never altered.
    quote = said.removeprefix(f"By {name} — ")
    words = lambda value: re.findall(r"\w+", value.casefold())  # noqa: E731
    if (not said or said not in " ".join(raw.split()) or _DETACHED.search(quote) or not quote[:1].isupper()
            # A bare "The company" or a restated headline adds nothing away from its entry.
            or quote.startswith(("The device ", "The company ", "The agency ")) or _restates(quote, title)
            or "<" in raw or len(quote.split()) < 9 or not quote.endswith(".") or quote.endswith("...")
            or re.search(r"[…<>\[\]*`_?\"“”]", quote) or words(quote) == words(title)
            or _CHALLENGE.search(f"{title} {raw}") and _LEGAL.search(f"{title} {raw}")):
        return nothing
    return said, quote, name


def context_lead(briefing, sources, meta):
    """Open a page with no new reporting on what its earlier sources said, in their own words.

    Extracted and attributed, never generated. Related reporting stays in its own section.
    """
    if (not (meta.get("quiet") or meta.get("context_only")) or meta.get("fulltext_mode")
            or meta.get("current_freshness_failed")):
        return briefing
    lines = briefing.split("\n")
    offers = []
    for source in sources:
        if source.get("undated") or source.get("related"):
            continue
        kind = 0 if source.get("carried") and source.get("chosen") else 1 if source.get("earlier") else None
        said, quote, outlet = _quotable(source) if kind is not None else ("", "", "")
        if not said:
            continue
        suffix = f" · {said} [{source.get('n')}]"
        at = next((i for i, line in enumerate(lines) if line.startswith("- ") and line.endswith(suffix)), None)
        if at is not None:
            offers.append((kind, at, quote, outlet, source.get("n"), suffix))
    sentences, used = [], set()
    for _kind, at, said, outlet, number, suffix in sorted(offers):
        if len(sentences) == 2:
            break
        if said.casefold() in used:
            continue
        used.add(said.casefold())
        opening = f"{outlet} reported" if sentences else f"In earlier coverage, {outlet} reported"
        sentences.append(f"{opening}: “{said}” [{number}]")
        lines[at] = lines[at][:-len(suffix)] + f" [{number}]"
    first = next((i for i, line in enumerate(lines) if line.startswith("**")), None)
    if not sentences or first is None:
        return briefing
    lines[first:first] = [" ".join(sentences), ""]
    return "\n".join(lines)


def add_related(briefing, sources, meta, items):
    """List accepted related reports under their publishers' headlines, after all other citations."""
    sources = [dict(s) for s in sources]
    lines = []
    for event in items:
        latest, url = _latest({"source": event}), event.get("url")
        headline = clean(event.get("title"))
        if latest is None or not headline or not _external(url):
            continue
        index = next((i for i, s in enumerate(sources) if not s.get("chosen") and not s.get("supporting")
                      and url in (s.get("link"), s.get("url"))), None)
        if index is None:
            sources.append({})
            index = len(sources) - 1
        number = index + 1
        sources[index] = dict(
            sources[index], n=number, link=url, event_url=url, url=url, title=event.get("title"),
            outlet=event.get("outlet"), description=event.get("description"),
            latest_seen=str(event.get("latest_seen")), n_sources=event.get("n_sources", 1),
            chosen=False, supporting=True, related=True, section=None, temporal_display=None,
            temporal_tooltip=None, new_fact=None, change_url=None, undated=bool(event.get("_undated")),
            interest_tier=event.get("tier"), interest_paths=event.get("paths"),
            interest_reason=event.get("reason"))
        said = " · ".join(x for x in (
            clean(event.get("outlet")), _TIER_LABELS.get(event.get("tier"), ""), f"Covered {latest:%b} {latest.day}, {latest:%H:%M} UTC",
            "Publication date unverified" if event.get("_undated") else "",
            _short_description(event.get("description"), event.get("title"))) if x)
        lines.append(f"- {headline} — {said} [{number}]")
    if not lines:
        return briefing, sources, meta
    looked_back = re.compile(r"\n\nReporting from the last [^\n]+ was also checked; nothing earlier qualified\.")
    briefing = looked_back.sub("", briefing).rstrip("\n")
    briefing += "\n\n" + RELATED + "\n\n" + RELATED_NOTE + "\n" + "".join(f"\n{line}\n" for line in lines)
    return briefing, sources, dict(meta, related=len(lines))


def compose(briefing, sources, meta, prior, view_id, now):
    """(markdown, sources, meta) for the page. ``now`` is naive UTC.

    ``prior`` is the stored list from the last run, newest first. The new list
    goes to ``meta['rolling_stories']``.
    """
    sources = [dict(s) for s in sources]
    meta = dict(meta)
    payload = meta.get("payload") or {}
    quiet = bool(meta.get("quiet"))
    # A quiet edition published nothing new; what a widened search listed is not kept.
    shown = [] if quiet else records(sources, payload)
    pool = _pool(shown, sources, meta, prior, view_id, now)
    meta["rolling_stories"] = pool[:MAX_STORED]

    core = windows(view_id)[0]
    carries = [r for r in pool[:MAX_STORED] if not any(_same(r, fresh) for fresh in shown)]
    carries.sort(key=lambda r: ((now - _latest(r)).total_seconds() > core * 3600,
                                -_salience(r), -_latest(r).timestamp()))
    fresh = 0 if quiet else len(payload.get("what_matters_now") or [])
    room = max(0, capacity(view_id) - fresh)
    carries, overflow = carries[:room], carries[room:]
    listed = payload.get("what_matters_now") or [] if quiet else []

    if quiet and carries:
        for source in sources:
            source.update(chosen=False)
        meta["payload"] = dict(payload, what_matters_now=[])
        listed = []
    lines = _attach(carries, sources, meta)
    # A widened search's earlier picks are on the page too.
    on_page = shown + carries + records(sources, {"what_matters_now": listed})
    also = _supporting(sources, meta, overflow,
                       [dict(r["source"], headline=r["headline"]) for r in on_page])
    older = _earlier(sources, meta, [dict(r["source"], headline=r["headline"]) for r in on_page],
                     [s for s in sources if s.get("supporting")])
    looked_back = span(windows(view_id)[1])
    if quiet and (carries or (also or older) and not listed):
        out = [briefing.strip().partition("\n")[0]]
        if meta.get("widened"):
            out += ["", "The search for new reporting was widened to 72 hours."]
        if not carries:
            out += ["", "No new or continuing story qualified this time. "
                        + (f"This earlier reporting from the last {looked_back} may still be useful."
                           if older else "These reviewed reports may still be useful.")]
        briefing = "\n".join(out + _bullets(MATTERS, lines)) + "\n"
        meta.update(quiet=False, context_only=True)
    elif not quiet:
        briefing = _layout(briefing, payload, lines)
    elif meta.get("earlier_searched") and not older:
        briefing = (briefing.rstrip("\n") + f"\n\nReporting from the last {looked_back} was also checked; "
                                            "nothing earlier qualified.\n")
    if older:
        heading = f"**Earlier coverage · last {looked_back}**"
        briefing = briefing.rstrip("\n") + "\n" + "\n".join(_bullets(heading, older)) + "\n"
        meta["earlier"] = len(older)
    if also:
        briefing = briefing.rstrip("\n") + "\n" + "\n".join(_bullets(ALSO, also)) + "\n"
        meta["supporting"] = len(also)

    if carries:
        counts = dict(meta.get("counts") or {"new": 0, "material": 0, "continuing": 0})
        counts["continuing"] = (0 if meta.get("context_only") else counts.get("continuing", 0)) + len(carries)
        chosen = sum(1 for s in sources if s.get("chosen"))
        meta.update(counts=counts, carried=len(carries), n_sources=chosen)
        if meta.get("editor_selection"):
            meta["editor_selection"] = dict(meta["editor_selection"], n_chosen=chosen, counts=dict(counts))
    return briefing, sources, meta
