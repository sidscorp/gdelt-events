"""Optional additions to a validated Global Now page.

The published page is the fallback: its story lines are kept byte for byte, and
anything unexpected returns it whole. A second model has to point at the evidence
for every added sentence.
"""
import json
import logging
import re
import time

import rolling_now
from global_enhancement import Story, merge
from global_prompts import CHECK, WRITE

log = logging.getLogger("dashboard.requests")

TOP_STORIES = 5
MAX_ITEMS = 22
MAX_LEAD = 4
MAX_PAYLOAD_BYTES = 32000
THIN_CHARS = 45
TOP_HEADING = "**Top Stories**"
MORE_HEADING = "**Also Worth Knowing**"
_EARLIER = "**Earlier coverage · last "
_MAIN = (rolling_now.MATTERS, rolling_now.FOCUS, rolling_now.CHANGED)
_FIELDS = ("title", "description", "passage")
_CITE = re.compile(r"\[(\d+)\]")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_ABBREVIATION = re.compile(r"\b(?:[A-Z]\.){2,}|\b(?:Mr|Mrs|Ms|Dr|Gen|Sen|Rep|Gov|Prof|St|Lt|Col|Sgt|Inc|Co|Corp|"
                           r"Ltd|Jr|Sr|No|vs)\.")
_UNSAFE = re.compile(r"[<>*_`\[\]#|\\\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]|"
                     r"(?i:https?:|www\.)")
_RELATIVE = re.compile(
    r"(?i)\b(?:today|yesterday|tonight|tomorrow|recently|ago|earlier this|(?:last|next|this) "
    r"(?:night|morning|afternoon|evening|week|month|year))\b")
# Words that bound or qualify a report; dropping one changes what was said.
_QUALIFIERS = tuple(re.compile(rf"(?i)\b{words}\b") for words in (
    "at least", "more than", "suspected", "expected", "alleged", "accused", "plans to", "proposed",
    "scheduled", "may", "could", "will", "not", "nearly")) + (
    re.compile(r"(?i)\b(?:about|approximately)\s+(?=(?:US)?[$€£]?\d)"),)
# Words that may open a sentence with a capital without appearing in the evidence.
_OPENERS = frozenset(
    "the a an in on at after during according officials authorities prosecutors police he she it they from "
    "more under both about following over nearly some crews workers".split())


def enhance(briefing, sources, selected, now, chat):
    """(page, metadata). The page is the given one unless something checked can be added."""
    try:
        return _edit(briefing, sources, selected, now, chat)
    except Exception as exc:
        log.warning("global editor kept the published page: %s", type(exc).__name__)
        return briefing, {"status": "baseline", "reason": type(exc).__name__}


def _cited(line):
    return {int(n) for n in _CITE.findall(line)}


def _parse(briefing):
    """(header, intro, main, supporting); ValueError for any page shaped differently."""
    lines = briefing.split("\n")
    if not lines[0].startswith("## "):
        raise ValueError("no header")
    intro, main, supporting = [], [], []
    section, blank, listed, closed = None, False, False, False
    for line in lines[1:]:
        text = line.strip()
        if not text:
            blank = True
            continue
        if text in _MAIN or text == rolling_now.ALSO or text.startswith(_EARLIER) and text.endswith("**"):
            section, listed, closed = text, False, False
        elif text.startswith(("**", "#")):
            raise ValueError("unknown section")
        elif line.startswith("- "):
            if section is None or closed:
                raise ValueError("unexpected story")
            if section in _MAIN:
                main.append((line, section == rolling_now.CHANGED))
            else:
                supporting.append((line, section.startswith(_EARLIER)))
            listed = True
        elif section is None:
            intro.append(line)
        elif section == rolling_now.CHANGED and listed and (blank or closed):
            intro.append(line)          # the opening follows the verified changes
            closed = True
        else:
            raise ValueError("unparsed text")
        blank = False
    if not main:
        raise ValueError("no main stories")
    return lines[0], intro, main, supporting


def _anchors(intro, main, supporting, by_n):
    """One reference for each main and supporting line, none shared."""
    for line in intro + [line for line, _ in main + supporting]:
        if not _cited(line) <= by_n.keys():
            raise ValueError("unknown reference")
    anchors, extra = [], []
    for line, _ in main:
        cited = _cited(line)
        if len(cited) != 1 or not by_n[min(cited)].get("chosen"):
            raise ValueError("unanchored story")
        anchors.append(min(cited))
    for line, earlier in supporting:
        if not earlier:
            cited = _cited(line)
            if len(cited) != 1:
                raise ValueError("unanchored link")
            extra.append((min(cited), line))
    every = anchors + [n for n, _ in extra]
    if len(set(every)) != len(every):
        raise ValueError("repeated reference")
    return anchors, extra


def _public(value, limit):
    return _URL.sub("", str(value or ""))[:limit]


def _passage(source, selected):
    """The opening of this story's own page, never another's."""
    if source.get("carried"):
        return ""
    for event in selected:
        if event.get("n") == source.get("n") and event.get("link") == source.get("link"):
            bodies = event.get("bodies") or []
            return str(bodies[0].get("text") or "")[:600] if bodies else ""
    return ""


def _thin(line, source, main):
    """Whether the line says little beyond its headline."""
    if main:
        _, found, rest = line.partition("** — ")
        rest = re.sub(r"^\s*\[[^\]\d][^\]]*\]", "", rest)
        rest = re.sub(r"^\s*[A-Z][a-z]{2} \d{1,2}, \d\d:\d\d UTC", "", rest)
    else:
        _, found, rest = line.partition(f"- {rolling_now.clean(source.get('title'))} — ")
        outlet = rolling_now.clean(source.get("outlet"))
        rest = " ".join(
            part for part in _CITE.sub("", rest).split(" · ")
            if part.strip() != outlet and not part.strip().startswith(("Last coverage ", "Publication date ")))
    return bool(found) and len(_CITE.sub("", rest).strip(" ·")) < THIN_CHARS


def _words(text):
    return [re.sub(r"['’]s$", "", w).casefold() for w in re.findall(r"[^\W\d_][\w’'-]*", text)]


def _plain(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def _safe(text, evidence, line):
    """A single plain sentence that brings in nothing its cited fields do not hold."""
    if not 30 <= len(text) <= 340 or _UNSAFE.search(text) or _RELATIVE.search(text):
        return False
    bare = _ABBREVIATION.sub(lambda m: m[0].replace(".", ""), text)
    if not re.search(r"[.!?][\"”’)]?$", bare) or re.search(r"[.!?][\"”’)]?\s+\S", bare):
        return False
    if not set(_NUMBER.findall(text)) <= set(_NUMBER.findall(evidence)):
        return False
    tokens = re.findall(r"[^\W\d_][\w’'-]*", text)
    names = [w for i, w in enumerate(tokens) if w[0].isupper() and (i or w.casefold() not in _OPENERS)]
    if not set(_words(" ".join(names))) <= set(_words(evidence)):
        return False
    said, shown = (re.sub(r"n['’]t\b", " not", value) for value in (text, evidence))
    if any(q.search(shown) and not q.search(said) for q in _QUALIFIERS):
        return False
    return _plain(text) not in _plain(line)


def _claims(draft, items, mains):
    if not isinstance(draft, dict) or set(draft) != {"lead", "details"}:
        raise ValueError("draft shape")
    lead, details = draft["lead"], draft["details"]
    if not (isinstance(lead, list) and len(lead) <= MAX_LEAD and isinstance(details, dict)
            and len(details) <= MAX_ITEMS):
        raise ValueError("draft shape")
    claims = {}
    for index, pair in enumerate(lead):
        if not (isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int and str(pair[0]) in items
                and isinstance(pair[1], str)):
            raise ValueError("draft lead")
        if pair[0] in mains:
            claims[f"lead{index}"] = [pair[0], pair[1].strip()]
    for key, text in details.items():
        if key not in items or not isinstance(text, str):
            raise ValueError("draft detail")
        claims[f"detail{key}"] = [int(key), text.strip()]
    return claims


def _accepted(claims, verdict, items):
    """The claims whose checker pointed at real evidence and that pass the fixed rules."""
    if not isinstance(verdict, dict) or set(verdict) != set(claims):
        raise ValueError("verdict shape")
    accepted = {}
    for key, value in verdict.items():
        number, text = claims[key]
        item = items[str(number)]
        if value is False:
            continue
        if not (isinstance(value, list) and 1 <= len(value) <= 3
                and all(isinstance(f, str) and f in _FIELDS and item[f].strip() for f in value)):
            raise ValueError("verdict value")
        if _safe(text, " ".join(item[f] for f in value), item["line"]):
            accepted[key] = (number, text)
    return accepted


def _edit(briefing, sources, selected, now, chat):
    started = time.monotonic()
    by_n = {s["n"]: s for s in sources if type(s.get("n")) is int}
    header, intro, main, supporting = _parse(briefing)
    anchors, extra = _anchors(intro, main, supporting, by_n)
    records = ([(n, line, True) for n, (line, _) in zip(anchors, main)]
               + [(n, line, False) for n, line in extra])[:MAX_ITEMS]
    items = {str(n): {"line": line, "title": _public(by_n[n].get("title"), 300),
                      "description": _public(by_n[n].get("description"), 500),
                      "passage": _public(_passage(by_n[n], selected), 600)}
             for n, line, _ in records}
    thin = {n for n, line, is_main in records if _thin(line, by_n[n], is_main)}
    mains = {n for n, _, is_main in records if is_main}
    if not thin and (intro or len(mains) < 2):
        return briefing, {"status": "baseline", "reason": "nothing to add"}

    payload = {"as_of_utc": now.isoformat(), "items": items}

    def ask(model, prompt, data):
        raw = json.dumps(data, ensure_ascii=False)
        if len(raw.encode()) > MAX_PAYLOAD_BYTES:
            raise ValueError("payload too large")
        text, _ = chat(prompt + "\n" + raw, max_tokens=2200, temperature=0.1 if model == "gdelt-gemma" else 0,
                       timeout=45, model=model, reasoning_effort="low" if model == "venice-gpt-oss" else None)
        return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))

    claims = _claims(ask("gdelt-gemma", WRITE, payload), items, mains)
    # Only what could be used is checked, each claim beside its own evidence.
    claims = {key: pair for key, pair in claims.items()
              if key.startswith("lead") and not intro or key.startswith("detail") and pair[0] in thin}
    inline = {key: [n, text, items[str(n)]] for key, (n, text) in claims.items()}
    accepted = _accepted(claims, ask("venice-gpt-oss", CHECK, {"as_of_utc": now.isoformat(), "claims": inline}),
                         items) if claims else {}

    details = {n: text for key, (n, text) in accepted.items() if key.startswith("detail") and n in thin}
    lead = [accepted[f"lead{i}"] for i in range(MAX_LEAD) if f"lead{i}" in accepted]
    if intro or len({n for n, _ in lead}) < 2:
        lead = []

    def titled(n, sentences):
        title = re.sub(r"[<>*]", " ", rolling_now.clean(by_n[n].get("title"))).strip() or f"Story {n}"
        return Story(title, sentences, (n,), (n,))

    lines = {n: (f"- What changed: {line[2:]}" if changed else line)
             for n, (line, changed) in zip(anchors, main)}
    merged = merge("_all", [titled(n, ()) for n in anchors],
                   [titled(n, (details[n],)) for n in anchors if n in details], set(anchors))
    added = 0
    stories = []
    for story in merged:
        n = story.covers[0]
        if story.sentences:
            lines[n] += f" {story.sentences[0]} [{n}]"
            added += 1
        stories.append(lines[n])
    links = []
    for line, earlier in supporting:
        n = min(_cited(line), default=None)
        if not earlier and n in details:
            line += f" {details[n]} [{n}]"
            added += 1
        links.append(f"- Earlier coverage: {line[2:]}" if earlier else line)
    if not added and not lead:
        return briefing, {"status": "baseline", "reason": "no usable additions"}

    opening = [" ".join(f"{text} [{n}]" for n, text in lead)] if lead else intro
    out = [header]
    for paragraph in opening:
        out += ["", paragraph]
    for heading, group in ((TOP_HEADING, stories[:TOP_STORIES]), (MORE_HEADING, stories[TOP_STORIES:] + links)):
        if group:
            out += ["", heading]
            for line in group:
                out += ["", line]
    log.info("global editor added %d sentences and %d opening in %.1fs", added, len(lead),
             time.monotonic() - started)
    return "\n".join(out) + "\n", {"status": "enhanced", "added": added, "lead": len(lead)}
