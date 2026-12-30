"""AI-briefing generation for the GDELT dashboard.

Self-contained briefing logic extracted from app.py (pure move). The Flask
route ``api_briefing`` stays in app.py and imports the needed symbols from
this module.
"""

import json
import os
import re
import time
import logging
import threading
import unicodedata
from datetime import datetime, timedelta
from urllib.parse import quote

import fulltext_fetch
from db import get_db, _arm_statement_timeout, _hours_cutoff
from views import find_view
from webutil import usable_title
from _paths import DATA_DIR, OPENROUTER_KEY_PATH

# Same singleton logger app.py configures; getLogger by name returns it (no
# circular import on app).
req_log = logging.getLogger("dashboard.requests")


# Routed through the self-hosted LLM gateway (LiteLLM). The key
# file now holds the gateway virtual key, and the model is a gateway alias.
GATEWAY_URL_FILE = DATA_DIR / ".gateway_url"


def _briefing_gateway_url() -> str:
    """LLM gateway endpoint, configured on the host.

    Resolution: GDELT_BRIEFING_GATEWAY_URL, then data/.gateway_url. Never a
    literal in the repo: this repository is public and the endpoint is internal
    infrastructure.
    """
    url = os.environ.get("GDELT_BRIEFING_GATEWAY_URL") or (
        GATEWAY_URL_FILE.read_text(encoding="utf-8").strip()
        if GATEWAY_URL_FILE.exists() else None
    )
    if not url:
        raise RuntimeError(
            "no LLM gateway configured: set GDELT_BRIEFING_GATEWAY_URL or write "
            f"{GATEWAY_URL_FILE}"
        )
    return url
# Stable gateway alias. The gateway determines the current provider and pricing.
BRIEFING_MODEL = "accounts/fireworks/models/gpt-oss-120b"
# The prewarm planner owns freshness too: its schedule and these TTLs are two
# halves of one contract and must not drift independently.
_OPENROUTER_KEY_PATH = OPENROUTER_KEY_PATH
_BRIEFING_KEY_PATH = OPENROUTER_KEY_PATH.parent / ".gdelt_briefings_gateway_key"


def _get_openrouter_key():
    import os
    # The GDELT briefing virtual key has a separate gateway limit and model
    # allow-list.  The legacy key is retained only as a local-dev fallback.
    key = os.environ.get("GDELT_BRIEFINGS_GATEWAY_KEY") or os.environ.get("OPENROUTER_API_KEY")
    if not key and _BRIEFING_KEY_PATH.exists():
        key = _BRIEFING_KEY_PATH.read_text().strip()
    if key:
        return key
    if _OPENROUTER_KEY_PATH.exists():
        return _OPENROUTER_KEY_PATH.read_text().strip()
    return None


# --- Langfuse observability (optional; fully no-op if unconfigured) ---
# Keys live in <data>/.langfuse_key (gitignored), env-style:
#   LANGFUSE_PUBLIC_KEY=pk-lf-...
#   LANGFUSE_SECRET_KEY=sk-lf-...
#   LANGFUSE_HOST=https://langfuse.internal
LANGFUSE_KEY_PATH = _OPENROUTER_KEY_PATH.parent / ".langfuse_key"
_langfuse = None
_langfuse_checked = False


def _get_langfuse():
    """Lazy-init the Langfuse client. Returns None (and never raises) when
    credentials are absent or the SDK fails to initialize."""
    global _langfuse, _langfuse_checked
    if _langfuse_checked:
        return _langfuse
    _langfuse_checked = True
    try:
        import os
        if LANGFUSE_KEY_PATH.exists():
            for line in LANGFUSE_KEY_PATH.read_text().splitlines():
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        from langfuse import Langfuse
        lf = Langfuse()
        if getattr(lf, "_tracing_enabled", False):
            _langfuse = lf
            req_log.info("Langfuse tracing enabled (host=%s)", os.environ.get("LANGFUSE_HOST"))
        else:
            req_log.info("Langfuse tracing disabled (no credentials)")
    except Exception:
        req_log.debug("Langfuse init failed", exc_info=True)
    return _langfuse


def _trace_generation(name, prompt, output, usage, metadata=None):
    """Record one non-streaming generation in Langfuse. Never raises.

    Worth having for every call, not just the briefing: the editor's real cost
    is dominated by reasoning tokens, which are invisible in the response body
    but billed as output, so per-call usage is the only honest cost signal.
    """
    lf = _get_langfuse()
    if not lf:
        return
    try:
        with lf.start_as_current_observation(
            name=name, as_type="generation", model=BRIEFING_MODEL,
            input=prompt[:2000], output=(output or "")[:4000],
            metadata=metadata or {},
        ) as gen:
            if usage:
                gen.update(usage_details={
                    "input": usage.get("prompt_tokens"),
                    "output": usage.get("completion_tokens"),
                    "total": usage.get("total_tokens"),
                })
    except Exception:
        req_log.debug("Langfuse trace failed for %s", name, exc_info=True)


PREV_BRIEFING_MAX_AGE_S = 48 * 3600   # older than this = not a useful anchor
PREV_BRIEFING_MAX_CHARS = 1500

# --- Product identity (2026-11-25 redesign) ---------------------------------
# Exactly two products are generated. 'window' is the retired legacy product:
# its cached rows stay readable, but nothing writes new ones.
PRODUCT_WINDOW = "window"
PRODUCT_NOW = "now"
PRODUCT_DAILY = "daily"

# Now: one briefing per view on its own cadence. NOW_LOOKBACK_H is an INTERNAL
# candidate pool (coverage activity), never a user-facing time window.
NOW_FRESH_S = 3 * 3600
NOW_LOOKBACK_H = 72
# A delta older than this is still presented, but not as a complete change log:
# two missed cadence slots means stories can have entered and left the
# importance-ranked candidate pool without being seen here.
NOW_DELTA_MAX_S = 2 * NOW_FRESH_S
# With no usable previous briefing there is nothing to compare against, so the
# product is an as-of briefing. "Newly discovered" then means first discovered
# by the monitor within this window, not "changed since last time".
NOW_ASOF_DISCOVERY_S = 6 * 3600
NOW_MAX_ITEMS = 12
NOW_CONTINUING_MAX = 3
NOW_FALLBACK_NEW_MAX = 6      # deterministic fallback when the editor fails
NOW_EVIDENCE_PER_STORY = 5    # newest new-coverage items kept per candidate
NOW_EVIDENCE_DESC_CHARS = 240 # bounded supporting text shown to the editor
NOW_PRIORITY_CARDS_MAX = 3    # detailed cards per update; remaining items stay concise

# Daily Recap: one canonical recap per view per completed UTC day.
DAILY_MAX_ITEMS = 12

BRIEFING_EVENT_BUFFER = 400   # articles pulled before dedup (pills/filtered)
# Candidates handed to the EDITOR, and how many it aims to keep. This was a
# single limit of 12 until 2026-08-26: the importance score picked 12 and the
# model narrated them in order, with no editorial judgement anywhere.
#
# 12 was itself a cost cut (50 -> 20 -> 12, commit 1aabb80, "Cut briefing LLM
# spend ~30x"), but measured against real stored prompts a source line is ~64
# tokens, so 12->40 costs about $0.24/month. The saving was never the point of
# that commit — leaving Cerebras and fixing prewarm were.
BRIEFING_CANDIDATE_LIMIT = 40
NOW_GLOBAL_LIMIT = 100        # Now only: candidates offered to its editor
NOW_TOPIC_LIMIT = 70
NOW_EARLIER_LIMIT = 24        # older reports offered to the earlier-coverage editor
NOW_EARLIER_PER_OUTLET = 5
BRIEFING_SELECT_TARGET = 12
# Kept: imported by routes/api_briefing.py and surfaced on /methodology via
# _doc_facts(). Now means "how many the editor aims to select".
BRIEFING_EVENT_LIMIT = BRIEFING_SELECT_TARGET
BRIEFING_DESC_CHARS = 220
NOW_DESC_CHARS = 400          # the Now candidate's representative description



def _age_label(generated_at: str) -> tuple[float, str]:
    """(age_seconds, human label like 'about 3 hours ago') for a UTC timestamp."""
    age_s = (datetime.utcnow() - datetime.strptime(generated_at, "%Y-%m-%d %H:%M:%S")).total_seconds()
    if age_s < 90 * 60:
        label = f"about {max(1, int(age_s // 60))} minutes ago"
    elif age_s < 24 * 3600:
        label = f"about {int(round(age_s / 3600))} hours ago"
    elif age_s < 48 * 3600:
        label = "yesterday"
    else:
        label = f"{int(age_s // 86400)} days ago"
    return age_s, label


# Normalize citation formatting variance across model outputs: the same model
# writes [3] on one run and 【3】 the next. These patterns convert exotic
# brackets back to plain [N] so SSR (_briefing_html in pages.py) and the
# streaming client (markdown.js) produce identical HTML.
_CITE_BRACKETS = re.compile(r"[【〔［\[]{1,2}\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*[】〕］\]]{1,2}")
_CITE_TRAILING_PUNCT = re.compile(r"([.!?])[ \t]*((?:\[\d+\])+)[ \t\r]*$", re.M)
_CITE_LEADING_SPACE = re.compile(r"[ \t]+((?:\[\d+\])+)")
_LEAD_LABEL = re.compile(r"^\*\*(?:Executive Summary|Summary|Overview|Lead|TL;DR)\s*:?\*\*\s*:?\s*", re.I)


# Certainty follows the source, not the pitch. The exact sentence is reproduced
# verbatim by the Now and Daily writers; the legacy window writer keeps its own
# copy, pinned to replay.EDITS_V1 by tests/test_briefing_prompt.py. Keeping the
# measured 2026-09-27 wording out of a second paraphrase is the point.
_CERTAINTY_RULE = (
    "Be specific and concrete. No filler. KEEP EACH STORY'S CERTAINTY: if a story "
    "describes a plan, proposal, signal, probe, allegation or possibility, say exactly "
    "that; never state it as decided, announced or done. Add no names, numbers, causes, "
    "reactions, or 'first'/'largest'-style claims that the story text does not contain. "
)


def _normalize_text(text):
    """Fold model formatting variance back to plain ASCII markdown.

    The model cites [3] on one run and 【3】 the next, and sprinkles U+202F
    narrow no-break spaces / U+2011 non-breaking hyphens that fall back to a
    different font and open visible gaps mid-word."""
    text = _CITE_BRACKETS.sub(
        lambda m: "".join(f"[{n.strip()}]" for n in re.split(r"[,，、]", m.group(1))),
        text,
    )
    text = text.translate({0x00A0: " ", 0x2009: " ", 0x202F: " ", 0x2011: "-"})
    # Citation placement drifts too ("week[3]." vs "week. [3]"). Pull a
    # line-final period back inside and drop any space before a marker.
    text = _CITE_TRAILING_PUNCT.sub(r"\2\1", text)
    return _CITE_LEADING_SPACE.sub(r"\1", text)


def _normalize_briefing(text, view_name, hours):
    """Post-process a model-generated briefing for consistent structure.

    Small models produce variable formatting — stray bullets, duplicate
    text, missing headers. This pass enforces a clean, predictable shape
    before the briefing is cached, so the dashboard never shows mess."""
    text = _normalize_text(text.strip())

    # Build the canonical header
    if hours <= 1:
        time_label = "the last hour"
    elif hours <= 24:
        time_label = f"Last {hours} Hours"
    elif hours <= 72:
        time_label = f"Last {hours // 24} Days"
    elif hours <= 168:
        time_label = "Last Week"
    elif hours <= 720:
        time_label = "Last 30 Days"
    else:
        time_label = f"Last {hours // 24} Days"
    canonical_header = f"## {view_name} — {time_label}"

    # 1. Ensure the canonical header is present.
    #    If the model wrote a different H2 header, replace it.
    #    If there's no H2 header at all, prepend one.
    lines = text.split("\n")
    header_replaced = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## "):
            lines[i] = canonical_header
            header_replaced = True
            break
    if not header_replaced:
        lines.insert(0, canonical_header)
        lines.insert(1, "")  # blank line after header

    # 2. Fix stray bullet characters. Normalize all to "- ".
    cleaned = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- - "):
            stripped = "- " + stripped[4:]
        elif stripped.startswith("* - "):
            stripped = "- " + stripped[4:]
        elif stripped.startswith("*  ") and not stripped.startswith("* **"):
            stripped = "- " + stripped[3:]
        elif stripped.startswith("* ") and len(stripped) > 2:
            if not stripped[2:].startswith("**"):
                stripped = "- " + stripped[2:]
        cleaned.append(stripped)

    # 3. Collapse repeated blank lines (max 1 blank between sections).
    final = []
    prev_blank = False
    for line in cleaned:
        is_blank = not line.strip()
        if is_blank and prev_blank:
            continue
        prev_blank = is_blank
        final.append(line)

    return "\n".join(final).strip()


def _json_array(text: str):
    """Parse a JSON array out of a model response, tolerating a stray code
    fence and surrounding prose. Raises ValueError if there is no array."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        raise ValueError("no JSON array in response")
    parsed = json.loads(text[start:end + 1])
    if not isinstance(parsed, list):
        raise ValueError("response is not a list")
    return parsed


# gpt-oss-120b is a reasoning model: it spends output budget on hidden
# reasoning before emitting anything, and those tokens are billed as output.
# At max_tokens=1800 a 40-candidate selection came back COMPLETELY EMPTY —
# not truncated, empty — because the budget was gone before the JSON started.
# Give any structured call real headroom; the same note explains the writer's
# 8000 further down.
EDITOR_MAX_TOKENS = 4000


# Gateway aliases whose replies may be named after the provider's own model.
_PROVIDER_MODELS = {"gdelt-gemma": "google-gemma-4-31b-it", "venice-gpt-oss": "openai-gpt-oss-120b"}


def _chat(prompt: str, max_tokens: int, temperature: float,
          timeout: int = 180, reasoning_effort: str | None = None, *,
          model: str | None = None) -> tuple[str, dict]:
    """One non-streaming gateway completion -> (content, usage).

    A named ``model`` is asked once, and its reply is refused unless it finished
    and came from that model."""
    from urllib.request import Request, urlopen

    key = _get_openrouter_key()
    if not key:
        raise RuntimeError("no gateway key")
    body_kwargs = {
        "model": model or BRIEFING_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if reasoning_effort:
        # Reasoning tokens are billed as output and dominate the editor's cost.
        # Selection is a judgement call over a short list, not a derivation, so
        # it does not need deep reasoning. Ignored harmlessly by models and
        # gateways that do not support the field.
        body_kwargs["reasoning_effort"] = reasoning_effort
    payload = json.dumps(body_kwargs).encode()
    req = Request(_briefing_gateway_url(), data=payload, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    })
    # The gateway throttles per key, and a prewarm run plus a manual refresh can
    # overlap. Without this, one 429 became a 500 on the page (2026-11-30).
    import urllib.error

    attempts = 1 if model else 3
    for attempt in range(attempts):
        try:
            with urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            break
        except urllib.error.HTTPError as exc:
            retryable = exc.code in (429, 500, 502, 503, 529)
            if retryable and attempt + 1 < attempts:
                wait = _retry_after_s(exc, default=2 * (attempt + 1) ** 2)
                req_log.warning("gateway %s on briefing call, retrying in %ss",
                                exc.code, wait)
                time.sleep(wait)
                continue
            raise
    if model:
        provider = _PROVIDER_MODELS.get(model)
        served = (model, provider, f"hosted_vllm/{provider}") if provider else (model,)
        if ((body.get("choices") or [{}])[0].get("finish_reason") != "stop" or body.get("model") not in served
                or (body.get("venice_parameters") or {}).get("replaced_model")):
            raise RuntimeError("the requested model did not complete the reply")
    content = (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
    return content, (body.get("usage") or {})


def _retry_after_s(exc, default: float) -> float:
    """Seconds to wait from a Retry-After header, bounded so a run stays alive."""
    try:
        value = float((exc.headers or {}).get("Retry-After") or "")
    except (TypeError, ValueError):
        return default
    return max(1.0, min(30.0, value))


def _seen_age_label(value, now):
    """Relative age ('3d ago', '5h ago', '12m ago') for a YYYYMMDDHHMMSS
    cluster/GAL timestamp; None when absent or unparseable. This is the
    signal that lets the model tell a story that broke inside the window
    from an older one recirculating on a fresh crawl."""
    try:
        dt = datetime.strptime(str(int(value)), "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None
    secs = (now - dt).total_seconds()
    if secs < 0:
        return "just now"
    if secs < 3600:
        return f"{max(1, int(secs // 60))}m ago"
    if secs < 48 * 3600:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def _fmt_source(s, prev_links=None, now=None):
    """One candidate rendered for a prompt: [outlet × N sources] Title — desc.

    The tag carries first/last-seen ages so both the editor and the writer
    can see recirculation (an old event on a fresh crawl) instead of
    treating every window hit as breaking news."""
    now = now or datetime.utcnow()
    outlet = s.get("outlet") or "source"
    n = s.get("n_sources") or 1
    tag = f"{outlet} × {n} sources" if n > 1 else outlet
    if prev_links and s.get("link") not in prev_links:
        tag = f"NEW × {tag}"
    first = _seen_age_label(s.get("first_seen"), now)
    last = _seen_age_label(s.get("latest_seen"), now)
    if first and last and first != last:
        tag += f" × first seen {first}, last seen {last}"
    elif last:
        tag += f" × seen {last}"
    line = f"[{tag}] {s.get('title') or ''}"
    desc = (s.get("description") or "").strip()
    if desc:
        line += f" — {desc}"
    return line


def _time_label(hours):
    if hours <= 1:
        return "the last hour"
    if hours <= 24:
        return f"the last {hours} hours"
    if hours <= 72:
        return f"the last {hours // 24} days"
    if hours <= 168:
        return "the last week"
    return f"the last {hours // 24} days"


def _select_events(candidates: list[dict], view_name: str, view_desc: str,
                   hours: int, threads: list[dict] | None = None, *,
                   target: int = BRIEFING_SELECT_TARGET, fill: bool = True,
                   require_editor: bool = False,
                   period_label: str | None = None) -> tuple[list[dict], list[dict]]:
    """Editor pass: choose which candidates the briefing should cover.

    Returns ``(selected, verdicts)``. ``selected`` is a list of candidate dicts,
    each carrying its 1-based candidate number as ``n`` and the editor's
    justification as ``editor_reason``. ``verdicts`` is the full per-candidate
    record kept for the ⓘ panel, including what was passed over and why.

    ``fill=False`` removes the breadth top-up: the Daily Recap uses it so a
    quiet day produces fewer stories instead of filler. ``period_label``
    replaces the rolling-window phrase for a product bounded by explicit UTC
    dates. The legacy window route is the only caller that keeps fill=True.
    """
    # Full text requires a real editor verdict, even on a small Daily pool.
    fallback = [] if require_editor else candidates[:target]
    for i, s in enumerate(fallback):
        s.setdefault("n", i + 1)
    if not require_editor and len(candidates) <= target:
        return fallback, []

    for i, s in enumerate(candidates):
        s["n"] = i + 1
    now = datetime.utcnow()
    def _candidate_line(s):
        ev_fmt = dict(s)
        if s.get("origin_first_seen"):
            ev_fmt["first_seen"] = s["origin_first_seen"]
        tag = ""
        if s.get("carryover"):
            peak = s.get("prior_peak_label") or "an earlier day"
            tag = f"[CARRYOVER — peaked {peak}, mostly reprints] "
        extra = f"\n   (prior context: {s['prior_summary']})" if s.get("prior_summary") else ""
        return f"{s['n']}. {tag}{_fmt_source(ev_fmt, now=now)}{extra}"
    listing = "\n".join(_candidate_line(s) for s in candidates)

    thread_block = ""
    active = [t for t in (threads or []) if (t.get("status") or "active") == "active"]
    if active:
        thread_block = (
            "STORYLINES ALREADY BEING TRACKED for this feed — a candidate that advances "
            "one of these is more valuable than an isolated item of similar size:\n"
            + "\n".join(f"- {t.get('title')}: {t.get('summary')}" for t in active[:8])
            + "\n\n"
        )

    topic = (f'The feed is "{view_name}" — {view_desc}. ' if view_name and view_name != "Global News"
             else "The feed is general world news. ")

    prompt = (
        f"You are the editor of a news briefing, deciding what it should cover. "
        f"{topic}The period is {period_label or _time_label(hours)}.\n"
        f"CURRENT TIME: {now:%A, %B %d, %Y, %H:%M} UTC. "
        f"Each candidate shows when it was first and last seen; a candidate first seen "
        f"before this period is an OLDER event recirculating on fresh coverage, not a new one.\n\n"
        f"{thread_block}"
        f"Below are {len(candidates)} candidate stories, de-duplicated into distinct events. "
        f"'× N sources' means N outlets carried it, which is a signal of reach but NOT of "
        f"importance — a wire story reprinted 30 times is still one story, and a single-source "
        f"report can be the most consequential item here.\n\n"
        + (f"Choose about {target} (between 8 and 12) for the briefing. Judge on:\n"
           if fill else
           f"Choose up to {target} for the briefing — fewer is better than filler. Judge on:\n")
        + f"- consequence: who is affected, what changes, what is at stake\n"
        f"- genuine movement IN THIS PERIOD: prefer events that actually occurred or escalated "
        f"during this period over standing situations or prior-day carryover reprints. Pass on "
        f"[CARRYOVER] candidates unless the day is genuinely thin and the item still matters\n"
        f"- advancing a tracked storyline listed above\n\n"
        f"Deliberately include AT LEAST ONE consequential but under-covered story — a "
        f"single-source or low-coverage item a reader would not have seen elsewhere. Do not "
        f"pad this with a second angle on the lead story.\n\n"
        f"Reject as 'not_news' anything that is not a real news event: section indexes, job "
        f"postings, listicles, evergreen explainers, buying guides, sponsored/advertorial "
        f"features (e.g. paid brand profiles), TV/sports broadcast schedules, celebrity or "
        f"influencer boxing/entertainment gossip, routine holiday or royal photo-ops, routine "
        f"local traffic accidents with no broader impact, quote/profile pages, and bot or "
        f"paywall interstitials.\n\n"
        f"Output ONLY a JSON array (no prose, no code fence). Include an object ONLY for:\n"
        f"  - each story you choose, and\n"
        f"  - each story you are rejecting as not a news article.\n"
        f"Say NOTHING about the rest — do not emit an object for a candidate you are simply "
        f"not picking. Keep it to roughly {target + 6} objects.\n"
        f'{{"n": <candidate number>, "verdict": "chosen"|"not_news", "reason": "<8 words max>"}}\n\n'
        f"Candidates:\n{listing}"
    )

    t0 = time.monotonic()
    try:
        raw, usage = _chat(prompt, max_tokens=EDITOR_MAX_TOKENS, temperature=0.2,
                           reasoning_effort="low")
        verdicts = _json_array(raw)
    except Exception as e:
        req_log.warning("briefing editor failed (%s)", e)
        return fallback, []
    _trace_generation("gdelt-briefing-editor", prompt, raw, usage,
                      {"view": view_name, "hours": hours, "n_candidates": len(candidates),
                       "latency_s": round(time.monotonic() - t0, 2)})

    by_n = {s["n"]: s for s in candidates}
    clean, chosen = [], []
    seen_verdicts = set()  # models sometimes emit the same n twice — take the first
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        try:
            n = int(v.get("n"))
        except (TypeError, ValueError):
            continue
        if n not in by_n or n in seen_verdicts:
            continue
        verdict = v.get("verdict")
        if verdict not in ("chosen", "not_news", "passed"):
            continue
        seen_verdicts.add(n)
        reason = (v.get("reason") or "").strip()[:120]
        clean.append({"n": n, "verdict": verdict, "reason": reason,
                      "title": (by_n[n].get("title") or "")[:110]})
        if verdict == "chosen":
            src = by_n[n]
            src["editor_reason"] = reason
            chosen.append(src)

    if not chosen:
        req_log.warning("briefing editor selected nothing")
        return fallback, clean

    # A readable briefing needs a stable breadth promise. Models sometimes
    # under-select despite the prompt (for example 7 when asked for 12); fill
    # from the remaining importance-ranked news candidates rather than silently
    # presenting a narrower briefing. Never revive something the editor marked
    # as not-news. fill=False (Daily) deliberately skips this: a quiet day must
    # produce fewer stories, not filler.
    not_news = {v["n"] for v in clean if v["verdict"] == "not_news"}
    selected_ns = {s["n"] for s in chosen}
    if fill and len(chosen) < target:
        for src in candidates:
            if src["n"] in selected_ns or src["n"] in not_news:
                continue
            src["editor_reason"] = "Included for breadth across the ranked events"
            chosen.append(src)
            selected_ns.add(src["n"])
            clean.append({"n": src["n"], "verdict": "chosen",
                          "reason": src["editor_reason"],
                          "title": (src.get("title") or "")[:110]})
            if len(chosen) >= target:
                break

    # Guard against a runaway selection; keep the editor's own ordering.
    chosen = chosen[:target + 2]
    req_log.info("briefing editor: %d candidates -> %d chosen in %.1fs",
                 len(candidates), len(chosen), time.monotonic() - t0)
    return chosen, clean


def _build_briefing_prompt(sources: list[dict], view_name: str, view_desc: str,
                            hours: int, prev: dict | None = None,
                            threads: list[dict] | None = None) -> str:
    """Build a time-aware, context-rich briefing prompt with numbered sources
    the model can cite by index. ``prev`` (the last cached briefing for this
    view/window) and ``threads`` (persistent storylines) make the briefing
    continue from prior coverage instead of restarting from scratch."""
    # Previous-briefing continuity: only if recent enough to be a useful anchor.
    prev_block = ""
    prev_links = set()
    if prev and prev.get("briefing") and prev.get("generated_at"):
        try:
            age_s, age_label = _age_label(prev["generated_at"])
        except (ValueError, TypeError):
            age_s = None
        if age_s is not None and age_s < PREV_BRIEFING_MAX_AGE_S:
            prev_links = {s.get("link") for s in (prev.get("sources") or []) if s.get("link")}
            # A compact "previously covered" TITLE LIST, not the previous
            # briefing's full prose: embedding the whole prior narrative
            # anchored the model so hard it omitted brand-new top stories
            # (2026-07-09 Platner incident) even against explicit instructions.
            prev_titles = [
                f"- {(s.get('title') or '')[:110]}"
                for s in (prev.get("sources") or [])[:8] if s.get("title")
            ]
            prev_block = (
                f"CONTINUITY: You last briefed this reader {age_label}. Stories you "
                f"already covered then (do NOT re-explain their background — describe "
                f"only what moved, escalated, or resolved; if one has gone quiet, say "
                f"so in one short line):\n" + "\n".join(prev_titles) + "\n"
                f"Stories marked NEW in the source list were not covered before — a "
                f"heavily-covered NEW story always outranks continuing coverage.\n\n"
            )

    threads_block = ""
    if threads:
        lines = []
        for t in threads[:8]:
            if (t.get("status") or "active") != "active":
                continue
            since = str(t.get("first_seen") or "")
            age = ""
            try:
                days = (datetime.utcnow() - datetime.strptime(since, "%Y-%m-%d")).days
                if days >= 0:
                    age = f", {days}d old"
            except (ValueError, TypeError):
                age = ""
            lines.append(f"- {t.get('title')} (tracking since {since}{age}): {t.get('summary')}")
        if lines:
            threads_block = (
                "ONGOING STORY THREADS you have been tracking across briefings. Use them "
                "ONLY to convey progression ('day 4 of...', 'the third such incident this "
                "week') and to note when one resolves. They are notes from earlier "
                "briefings and may be out of date, so do NOT copy a temporal or political "
                "claim out of a thread: phrases like 'ahead of the election', 'next week', "
                "'later this year', 'incoming' or 'newly installed' are allowed only when a "
                "cited source in THIS briefing says so. If a thread calls something "
                "upcoming that CURRENT TIME is already past, it is stale - say it has "
                "happened, or leave it out.\n" + "\n".join(lines) + "\n\n"
            )

    # Numbering is the CANDIDATE index (1..N over the full candidate list), not
    # a fresh 1..len(selected). sources_json persists all candidates in that
    # order and the client maps [N] -> sources[N-1], so renumbering here would
    # silently point every citation at the wrong story.
    now = datetime.utcnow()
    numbered = "\n".join(
        f"{s.get('n', i + 1)}. {_fmt_source(s, prev_links, now=now)}"
        + (f"\n   (selected: {s['editor_reason']})" if s.get("editor_reason") else "")
        for i, s in enumerate(sources)
    )

    time_label = _time_label(hours)

    topic_context = ""
    if view_name and view_name != "Global News":
        topic_context = (
            f'This feed monitors "{view_name}" — {view_desc}. '
            f"Focus your analysis on developments relevant to this topic. "
        )

    format_instructions = (
        f"OutPUT THIS EXACT STRUCTURE, nothing else:\n\n"
        f"## {view_name} — {time_label}\n\n"
        f"A 2-3 sentence lede about the biggest stories.\n\n"
        f"- **Topic:** one-sentence description [1]\n"
        f"- **Topic:** one-sentence description [3]\n\n"
        f"(5-8 bullets in that exact format. Bracketed numbers like [1] are "
        f"citations — use real numbers from the list below, never write [N].)\n\n"
        f"What to watch next: one sentence.\n\n"
        f"Do not write the words CITATIONS, IMPORTANT, or NOTE anywhere. "
        f"Do not repeat or list the sources. Cover stories 1-5. Be specific.\n\n"
    ) if "local" in BRIEFING_MODEL else (
        f"Write a structured intelligence briefing in this format:\n\n"
        f"Start with a markdown H2 header line (begins with '## ') stating the topic and time window "
        f"(e.g., '## AI & Machine Learning — Last 24 Hours' or '## Global News — Last 7 Days'). "
        f"The topic is \"{view_name}\" and the time window is {time_label}.\n\n"
        f"Then write a 3-5 sentence executive summary that LEADS with the single most "
        f"consequential new development — a specific event, actor, and stake — not a survey. "
        # Summary citation + lead-source rule: replay A/B 2026-09-27
        # (eval/briefing_audit/replay.py EDITS_V1) cut uncited summary
        # sentences 96% -> 16%. Keep the text identical to what was measured.
        f"Cite every factual sentence of the summary exactly as you cite highlights. "
        f"Lead with a story covered by 2+ outlets or a primary news outlet; if the lead rests on a single "
        f"outlet or an aggregator, attribute it ('according to <outlet>'). "
        f"Say why it matters and, where the context below supports it, how it relates to what "
        f"you reported previously. "
        f"Never open with panoramic filler like 'The global landscape is dominated by…' or "
        f"'The last {hours} hours have been marked by…'.\n\n"
        f"Then provide 8-12 key highlights as a markdown bullet list (use '- ' for each bullet). "
        f"Open each with a short bolded label, then TWO sentences: the first states what "
        f"happened, naming concrete companies, countries, people or figures; the second says why "
        f"it matters — the consequence, who is exposed, what it connects to, or what it changes. "
        f"Do not pad the second sentence with restatement; if a story genuinely warrants only one "
        f"sentence, leave it at one.\n\n"
        f"Then a section '**What to watch:**' — a short paragraph (2-4 sentences), not a single "
        f"line, on what would confirm or break the developments above.\n\n"
        f"Then a section '**Quieter but notable:**' — one or two sentences on a single "
        f"less-covered story from the list that could matter later. Pick something genuinely "
        f"under-reported rather than a second take on the lead story. Omit this section only if "
        f"nothing in the list qualifies.\n\n"
        f"CITATIONS: After each highlight AND each factual sentence of the executive summary, cite the supporting "
        f"story/stories using ASCII square brackets that match the numbered list below, e.g. '[3]' or "
        f"'[3][7]'. Each number is one story even if covered by many outlets — cite it once, not per "
        f"outlet. Cite only stories that directly support the claim; aim for 1-2 citations per "
        f"highlight. Use only numbers from the list — never invent numbers, and never write URLs.\n\n"
        f"NUMBERING: the numbers in the list below are fixed identifiers, not positions. Use each "
        f"story's own number exactly as given. Do NOT renumber them 1, 2, 3 in the order you "
        f"write about them.\n\n"
        f"COVERAGE DUTY: every story in the list below was chosen deliberately for this briefing, "
        f"and most carry a note explaining why. Cover all of them, even where one does not fit "
        f"the prior narrative.\n\n"
        f"TIME ANCHORING: the current time is stated above; the window ends at that moment, and "
        f"every 'seen' age below is relative to it. Convert relative datelines in story text "
        f"('on Tuesday', 'yesterday') into concrete dates before writing. If a story's 'first "
        f"seen' is older than the window, the underlying event is NOT new: say when it actually "
        f"happened ('on Friday', 'three days ago') and describe only what has moved since. Never "
        f"present an older event as just-happened.\n\n"
        # "No hedging" is what turned a wn.com headline's "Signals" into "has moved
        # to shut down the H-1B program" (09-27). Certainty now follows the source.
        f"Be specific and concrete. No filler. KEEP EACH STORY'S CERTAINTY: if a story describes a plan, "
        f"proposal, signal, probe, allegation or possibility, say exactly that; never state it as decided, "
        f"announced or done. Add no names, numbers, causes, reactions, or 'first'/'largest'-style claims "
        f"that the story text does not contain. "
        f"Use markdown formatting for emphasis and structure.\n\n"
    )

    selected = any(s.get("editor_reason") for s in sources)
    provenance = (
        "These were SELECTED FOR YOU by an editor from a larger candidate pool, on "
        "consequence rather than volume; most carry a one-line note on why it was picked. "
        "Their numbers are identifiers from that pool, so they are not consecutive — "
        "that is expected.\n\n"
        if selected else
        "The list is RANKED BY IMPORTANCE (coverage + momentum + recency): low-numbered items "
        "are the biggest stories right now.\n\n"
    )
    return (
        f"You are a senior news intelligence analyst writing a briefing for a decision-maker. "
        f"Below are {len(sources)} numbered news stories from {time_label}, drawn from "
        f"44,000+ global sources monitored in real-time and de-duplicated into distinct events "
        f"(a story covered by many outlets shows a 'N sources' count and is a single numbered item).\n"
        f"CURRENT TIME: {now:%A, %B %d, %Y, %H:%M} UTC.\n"
        # 2026-10-19: without a named anchor, gpt-oss-120b twice attributed a
        # Trump-administration story to the "Biden administration" when the
        # source text named no president. Update on administration change.
        f"WORLD ANCHOR: as of the date above, the sitting U.S. president is Donald Trump. "
        f"Never attribute a story to an administration, president, or officeholder the "
        f"source text does not name.\n"
        f"{provenance}"
        f"{topic_context}"
        f"{prev_block}"
        f"{threads_block}"
        f"{format_instructions}"
        f"Numbered sources:\n{numbered}"
    )


def _generate_briefing_stream(sources, view_name, view_desc, hours, prev=None, threads=None, prompt=None):
    """Stream briefing tokens from OpenRouter as SSE.

    When Langfuse is configured, the full generation (model, token usage, cost,
    latency, view/hours) is logged once the stream completes."""
    import time
    from urllib.request import Request, urlopen

    key = _get_openrouter_key()
    if not key:
        return

    if prompt is None:
        prompt = _build_briefing_prompt(sources, view_name, view_desc, hours, prev=prev, threads=threads)
    payload = json.dumps({
        "model": BRIEFING_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 8000,  # headroom for reasoning models (e.g. neuralwatt fallback); GLM stops naturally well under this
        "temperature": 0.3,
        "stream": True,
        "stream_options": {"include_usage": True},  # OpenAI-style: usage in the final stream chunk
    }).encode()

    req = Request(
        _briefing_gateway_url(),
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
    )

    lf = _get_langfuse()
    t0 = time.monotonic()
    collected = []
    usage = None
    try:
        with urlopen(req, timeout=180) as resp:
            for line in resp:
                # 'replace' so a chunk-boundary split can never crash (and truncate)
                # the stream; malformed events are skipped by the json guard below.
                line = line.decode("utf-8", "replace").strip()
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content", "")
                    if content:
                        collected.append(content)
                        yield content
                except (json.JSONDecodeError, IndexError, KeyError):
                    continue
    finally:
        if lf:
            try:
                meta = {
                    "view": view_name,
                    "hours": hours,
                    "n_sources": len(sources),
                    "latency_s": round(time.monotonic() - t0, 2),
                }
                with lf.start_as_current_observation(
                    name="gdelt-briefing",
                    as_type="generation",
                    model=BRIEFING_MODEL,
                    input=f"[{view_name} / {hours}h] {len(sources)} de-duplicated sources",
                    output="".join(collected),
                    metadata=meta,
                ) as gen:
                    if usage:
                        try:
                            gen.update(usage_details={
                                "input": usage.get("prompt_tokens"),
                                "output": usage.get("completion_tokens"),
                                "total": usage.get("total_tokens"),
                            })
                            if usage.get("cost") is not None:
                                gen.update(cost_details={"total": usage.get("cost")})
                        except Exception:
                            pass
            except Exception:
                req_log.debug("Langfuse briefing trace failed", exc_info=True)


class BriefingGenerationError(RuntimeError):
    """A generation attempt that produced no briefing.

    Carries a short, stable ``code`` so the attempt record — and the reader's
    freshness line — can name what went wrong instead of a bare "failed".
    Codes are deliberately coarse: they are read by a person under a briefing,
    not by a debugger. See ``classify_generation_error`` for the mapping.
    """

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def classify_generation_error(exc: BaseException) -> str:
    """Map a generation exception to one attempt code ('failed:<code>').

    ``provider_unavailable`` is the case the label exists for: the gateway
    refused or errored (429/5xx), so nothing was written and the reader is
    still looking at old text. Timeouts are called out separately because a
    180s read timeout looks identical from the outside to "no attempt at all".
    """
    import socket
    from urllib.error import HTTPError, URLError
    if isinstance(exc, HTTPError):
        code = getattr(exc, "code", 0) or 0
        if code in (429, 500, 502, 503, 504):
            return "provider_unavailable"
        return f"http_{code}" if code else "provider_error"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, URLError):
        if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
            return "timeout"
        return "provider_unreachable"
    if isinstance(exc, RuntimeError) and "no gateway key" in str(exc):
        return "no_gateway_key"
    return "generation_error"


def _generate_briefing(sources, view_name, view_desc, hours, prev=None, threads=None, prompt=None):
    """Non-streaming briefing generation (for caching).

    Raises ``BriefingGenerationError`` instead of returning None so the caller
    can record *why* an attempt produced nothing. Until 2026-11-23 that reason
    was dropped on the floor and the reader's bar kept promising an update that
    had already failed.
    """
    if not _get_openrouter_key():
        raise BriefingGenerationError("no_gateway_key", "briefing gateway key is not configured")
    parts = []
    try:
        for chunk in _generate_briefing_stream(sources, view_name, view_desc, hours, prev=prev, threads=threads, prompt=prompt):
            parts.append(chunk)
    except BriefingGenerationError:
        raise
    except Exception as e:
        code = classify_generation_error(e)
        req_log.warning("Briefing generation failed (%s): %s", code, e)
        raise BriefingGenerationError(code, str(e)) from e
    text = "".join(parts).strip() if parts else ""
    if not text:
        raise BriefingGenerationError("empty_response", "model returned no text")
    return text


# Per-(view, window) attempt state — what the reader's freshness line reads.
#
# This is a small STATE table, not another history log:
#   * briefing_history is the append-only archive of *successful* generations
#     with the full briefing body (NOT NULL). A failure has no body, and the
#     Bluesky publisher reads that table — writing ~250 failed-attempt rows a
#     day into it would corrupt a consumer for no benefit.
#   * "last attempt / consecutive failures" is by definition one row per combo,
#     so an upsert keyed on (view_id, hours) is ~150 rows total and every read
#     on the public briefing path is a single point lookup.
# It lives in users.db (SQLite) beside briefing_cache: the article DB is DuckDB
# single-writer, and a write there would contend with ingest for a status row.
ATTEMPT_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS briefing_attempt_state (
    view_id               TEXT NOT NULL,
    hours                 INTEGER NOT NULL,
    cache_key             TEXT,
    last_attempt_at       TEXT,
    last_attempt_outcome  TEXT,
    last_attempt_trigger  TEXT,
    last_attempt_detail   TEXT,
    last_success_at       TEXT,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    attempt_count         INTEGER NOT NULL DEFAULT 0,
    failure_count         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (view_id, hours)
)
"""


def _attempt_view_id(view_id) -> str:
    """briefing_history stores the global briefing as '_all'; match it."""
    return view_id or "_all"


def record_briefing_attempt(view_id, hours, outcome, trigger="prewarm", detail=None):
    """Record one generation attempt for a (view, window) combo.

    outcome is 'ok', 'skipped_fresh', or 'failed:<code>'. A success resets
    consecutive_failures; a skip (the cache was still fresh, nothing was tried)
    leaves the counter alone — it says nothing about the provider. Never
    raises: this is telemetry for the freshness label and must not break the
    briefing the reader is waiting for.
    """
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    is_ok = outcome == "ok"
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            con.execute(ATTEMPT_TABLE_DDL)
            con.execute(
                "INSERT INTO briefing_attempt_state "
                "(view_id, hours, cache_key, last_attempt_at, last_attempt_outcome, "
                " last_attempt_trigger, last_attempt_detail, last_success_at, "
                " consecutive_failures, attempt_count, failure_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(view_id, hours) DO UPDATE SET "
                " cache_key = excluded.cache_key,"
                " last_attempt_at = excluded.last_attempt_at,"
                " last_attempt_outcome = excluded.last_attempt_outcome,"
                " last_attempt_trigger = excluded.last_attempt_trigger,"
                " last_attempt_detail = excluded.last_attempt_detail,"
                " last_success_at = COALESCE(excluded.last_success_at, last_success_at),"
                " consecutive_failures = CASE"
                "   WHEN excluded.last_attempt_outcome = 'ok' THEN 0"
                "   WHEN excluded.last_attempt_outcome = 'skipped_fresh' THEN consecutive_failures"
                "   ELSE consecutive_failures + 1 END,"
                " attempt_count = attempt_count + 1,"
                " failure_count = failure_count + CASE"
                "   WHEN excluded.last_attempt_outcome LIKE 'failed:%' THEN 1 ELSE 0 END",
                (
                    _attempt_view_id(view_id), int(hours),
                    f"{_attempt_view_id(view_id)}:{int(hours)}",
                    now, outcome, trigger, (detail or "")[:300] or None,
                    now if is_ok else None,
                    # A first-ever row: a skip is not a failure (found live on
                    # 2026-11-23 — the first attempt for global:24 was a skip
                    # and the row was born with consecutive_failures=1).
                    0 if (is_ok or outcome == "skipped_fresh") else 1,
                    1 if outcome.startswith("failed:") else 0,
                ),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        req_log.warning("briefing attempt record failed for %s:%s",
                        _attempt_view_id(view_id), hours, exc_info=True)


def get_briefing_attempt(view_id, hours):
    """Last recorded attempt for a (view, window), or None.

    Returns None on an install that has never recorded an attempt (the table is
    created on first write), so the public read path must treat "no row" as
    "no observation", never as a failure.
    """
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT last_attempt_at, last_attempt_outcome, last_attempt_trigger,"
                "       last_attempt_detail, last_success_at, consecutive_failures,"
                "       attempt_count, failure_count "
                "FROM briefing_attempt_state WHERE view_id = ? AND hours = ?",
                (_attempt_view_id(view_id), int(hours)),
            ).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    return dict(row) if row else None


def record_briefing_history(cache_key, view_id, hours, briefing, sources_json,
                            article_count, meta_json, generated_at, trigger="visit",
                            product=PRODUCT_WINDOW, recap_date=None):
    """Append one generation row to the permanent briefing_history table.

    Failure is logged only — never affects the briefing the user just received.
    Called from the Now, Daily and legacy routes after a successful cache write.
    ``trigger`` distinguishes scheduled generations ('prewarm') from organic
    visits ('visit'), so a bot reader can filter synthetic generations out.
    ``product``/``recap_date`` are the 2026-11-25 product dimension; the Daily
    partial unique index, not application logic, is the final guard on one
    canonical recap per (view, date)."""
    try:
        from models import get_user_db
        con = get_user_db()
        con.execute(
            "INSERT INTO briefing_history "
            "(cache_key, view_id, hours, generated_at, briefing, "
            " article_count, sources_json, meta_json, trigger, product, recap_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cache_key, view_id, hours, generated_at,
             briefing, article_count, sources_json, meta_json, trigger, product, recap_date),
        )
        con.commit()
        con.close()
    except Exception:
        req_log.warning("briefing_history insert failed for %s", cache_key, exc_info=True)


# Candidate/size limits live near the top, with the other product constants.


def _cluster_ids(con, urls):
    """url -> cluster_id for any of urls that are cluster members (chunked, guarded)."""
    out = {}
    try:
        for i in range(0, len(urls), 400):
            chunk = urls[i:i + 400]
            ph = ",".join(["?"] * len(chunk))
            for u, cid in con.execute(
                f"SELECT article_url, cluster_id FROM cluster_members WHERE article_url IN ({ph})",
                chunk,
            ).fetchall():
                out[u] = cid
    except Exception:
        pass  # cluster_members absent -> all singletons
    return out


def _cluster_sizes(con, cids):
    sizes = {}
    cids = [c for c in cids if c]
    try:
        for i in range(0, len(cids), 400):
            chunk = cids[i:i + 400]
            ph = ",".join(["?"] * len(chunk))
            for cid, size in con.execute(
                f"SELECT cluster_id, size FROM clusters WHERE cluster_id IN ({ph})", chunk,
            ).fetchall():
                sizes[cid] = size
    except Exception:
        pass
    return sizes


def _cluster_meta(con, cids):
    """cid -> (size, first_seen, latest_seen) for importance scoring. Chunked and
    guarded (returns {} if the clusters table is absent)."""
    meta = {}
    cids = [c for c in cids if c]
    try:
        for i in range(0, len(cids), 400):
            chunk = cids[i:i + 400]
            ph = ",".join(["?"] * len(chunk))
            for cid, size, fs, ls in con.execute(
                f"SELECT cluster_id, size, first_seen, latest_seen "
                f"FROM clusters WHERE cluster_id IN ({ph})", chunk,
            ).fetchall():
                meta[cid] = (size, fs, ls)
    except Exception:
        pass
    return meta


def _cluster_meta_in_range(con, cids, start, end):
    """cid -> (count, first_seen, latest_seen) from coverage INSIDE [start, end].

    The cluster row's size/first_seen/latest_seen are lifetime values. A Daily
    Recap must describe the requested UTC day only, so its metadata is computed
    from cluster_members.added_at (the member crawl time) bounded to the day.
    Chunked and guarded; an install without cluster_members returns {} and the
    caller falls back to the in-day rows it already has.
    """
    meta = {}
    cids = [c for c in cids if c]
    try:
        for i in range(0, len(cids), 400):
            chunk = cids[i:i + 400]
            ph = ",".join(["?"] * len(chunk))
            for cid, n, lo, hi in con.execute(
                f"SELECT cluster_id, count(*), min(added_at), max(added_at) "
                f"FROM cluster_members WHERE cluster_id IN ({ph}) "
                f"AND added_at >= ? AND added_at <= ? GROUP BY cluster_id",
                chunk + [int(start), int(end)],
            ).fetchall():
                meta[cid] = (int(n), lo, hi)
    except Exception:
        req_log.debug("day-bounded cluster meta failed", exc_info=True)
        return {}
    return meta


def _fetch_briefing_events(view_id, hours):
    """Fetch the window's most-IMPORTANT events for a briefing — the *same*
    ranked set the feed's Importance sort shows (importance = coverage +
    velocity + recency; see importance.py), so the AI summary reflects the top
    cards for the selected pill/timeslice rather than a differently-ranked list.

    Returns (events, view_name, view_desc), where each event has title,
    description, outlet, n_sources, and a 'link' to its event page (all outlets)
    or the article.

    A genuinely quiet window returns an empty list. A window we could not READ
    raises ``BriefingGenerationError`` instead: this function used to swallow
    every exception (and a null connection) into ``[]``, so a locked or failing
    database was reported to the reader as "insufficient articles" — the same
    class of untrue label this issue exists to remove. Observed live on
    2026-11-23: a forced global 3h refresh returned `failed:insufficient_articles`
    in 3.9 s while the same query in a fresh process returned 40 events.
    """
    # Lazy import: articles.py imports the cluster helpers from this module, so a
    # module-level import here would create a cycle. By request time both are loaded.
    from articles import _window_events

    con = get_db()
    if con is None:
        raise BriefingGenerationError("db_busy", "no database connection available")

    events = []
    view_name, view_desc = "Global News", "All articles from 44K+ sources worldwide"
    try:
        cutoff = _hours_cutoff(hours) if hours else _hours_cutoff(168)
        view = find_view(view_id) if view_id else None
        if view:
            view_name = view["name"]
            view_desc = view.get("description", "") or view_desc

        # Clustering leaves near-identical headlines in the ranked list — measured
        # at ~3 repeats per prompt, which burned tokens and pushed the model to
        # write the same bullet twice. Dedup on a normalized title BEFORE taking
        # the top N, so the model gets N *distinct* stories rather than N rows.
        seen = set()
        for c in _window_events(con, view, cutoff):
            if len(events) >= BRIEFING_CANDIDATE_LIMIT:
                break
            title = (c.get("title") or "").strip()
            if not usable_title(title):
                continue
            key = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:70]
            if key in seen:
                continue
            seen.add(key)
            events.append({
                "title": title,
                "description": (c.get("description") or "")[:BRIEFING_DESC_CHARS],
                "outlet": c.get("outlet_name") or c.get("source"),
                "n_sources": c.get("n_sources", 1),
                "report_label": c.get("report_label"),
                "link": c.get("event_url") or c.get("url"),
                "first_seen": c.get("first_seen"),
                "latest_seen": c.get("latest_seen"),
            })
    except Exception as e:
        req_log.warning("briefing event fetch failed: %s", e)
        raise BriefingGenerationError("event_query_failed", str(e)) from e
    finally:
        try:
            con.close()
        except Exception:
            pass

    return events, view_name, view_desc


# ---------------------------------------------------------------------------
# Product storage: Now + Daily Recap
#
# briefing_cache/briefing_history gain `product` and `recap_date` (see
# models._migrate_briefing_products). Legacy window rows keep product='window'
# and their existing keys, so nothing is rewritten. These helpers are the only
# writers of the two new product state tables.
# ---------------------------------------------------------------------------

def now_cache_key(view_id) -> str:
    return f"{PRODUCT_NOW}:{view_id or '_all'}"


def daily_cache_key(view_id, recap_date) -> str:
    return f"{PRODUCT_DAILY}:{view_id or '_all'}:{recap_date}"


NOW_STATE_DDL = """
CREATE TABLE IF NOT EXISTS briefing_now_state (
    view_id              TEXT PRIMARY KEY,
    last_attempt_at      TEXT,
    last_attempt_outcome TEXT,
    last_attempt_trigger TEXT,
    last_attempt_detail  TEXT,
    last_success_at      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    attempt_count        INTEGER NOT NULL DEFAULT 0,
    failure_count        INTEGER NOT NULL DEFAULT 0
)
"""

DAILY_STATE_DDL = """
CREATE TABLE IF NOT EXISTS daily_recap_state (
    view_id              TEXT NOT NULL,
    recap_date           TEXT NOT NULL,
    state                TEXT NOT NULL DEFAULT 'pending',
    cache_key            TEXT NOT NULL,
    claimed_at           TEXT,
    completed_at         TEXT,
    last_attempt_at      TEXT,
    last_attempt_outcome TEXT,
    last_attempt_detail  TEXT,
    attempts             INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (view_id, recap_date)
)
"""

# A claim older than this is treated as abandoned (a worker died mid-generation)
# and may be retaken by the next scheduled run.
DAILY_CLAIM_LEASE_S = 15 * 60


def record_now_attempt(view_id, outcome, trigger="prewarm", detail=None):
    """Record one Now generation attempt. Never raises.

    Same contract as record_briefing_attempt: a skip says nothing about the
    provider, so it neither resets nor increments consecutive_failures. A first
    row born from a skip must not look like a failure.
    """
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    is_ok = outcome == "ok"
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            con.execute(NOW_STATE_DDL)
            con.execute(
                "INSERT INTO briefing_now_state "
                "(view_id, last_attempt_at, last_attempt_outcome, last_attempt_trigger, "
                " last_attempt_detail, last_success_at, consecutive_failures, "
                " attempt_count, failure_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(view_id) DO UPDATE SET "
                " last_attempt_at = excluded.last_attempt_at,"
                " last_attempt_outcome = excluded.last_attempt_outcome,"
                " last_attempt_trigger = excluded.last_attempt_trigger,"
                " last_attempt_detail = excluded.last_attempt_detail,"
                " last_success_at = COALESCE(excluded.last_success_at, last_success_at),"
                " consecutive_failures = CASE"
                "   WHEN excluded.last_attempt_outcome = 'ok' THEN 0"
                "   WHEN excluded.last_attempt_outcome = 'skipped_fresh' THEN consecutive_failures"
                "   ELSE consecutive_failures + 1 END,"
                " attempt_count = attempt_count + 1,"
                " failure_count = failure_count + CASE"
                "   WHEN excluded.last_attempt_outcome LIKE 'failed:%' THEN 1 ELSE 0 END",
                (
                    view_id or "_all", now, outcome, trigger, (detail or "")[:300] or None,
                    now if is_ok else None,
                    0 if (is_ok or outcome == "skipped_fresh") else 1,
                    1 if outcome.startswith("failed:") else 0,
                ),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        req_log.warning("now attempt record failed for %s", view_id, exc_info=True)


def get_now_state(view_id):
    """Last recorded Now attempt for a view, or None (never an error)."""
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT last_attempt_at, last_attempt_outcome, last_attempt_trigger,"
                "       last_attempt_detail, last_success_at, consecutive_failures,"
                "       attempt_count, failure_count "
                "FROM briefing_now_state WHERE view_id = ?",
                (view_id or "_all",),
            ).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    return dict(row) if row else None


def claim_daily_generation(view_id, recap_date, cache_key):
    """Try to become the one worker allowed to generate this (view, date).

    Returns 'ready' (a canonical recap already exists — serve it, no model),
    'claimed' (this caller may generate), or 'busy' (another worker holds a
    live claim). The claim is a single conditional UPDATE, so two scheduled
    runs cannot both proceed.
    """
    from models import get_user_db
    con = get_user_db()
    try:
        con.execute(DAILY_STATE_DDL)
        con.execute(
            "INSERT OR IGNORE INTO daily_recap_state "
            "(view_id, recap_date, state, cache_key) VALUES (?, ?, 'pending', ?)",
            (view_id or "_all", recap_date, cache_key),
        )
        row = con.execute(
            "SELECT state FROM daily_recap_state WHERE view_id = ? AND recap_date = ?",
            (view_id or "_all", recap_date),
        ).fetchone()
        if row and row["state"] == "ready":
            con.commit()
            return "ready"
        cur = con.execute(
            "UPDATE daily_recap_state SET state = 'pending', claimed_at = datetime('now'),"
            " attempts = attempts + 1 "
            "WHERE view_id = ? AND recap_date = ? AND state != 'ready' "
            "AND (claimed_at IS NULL OR claimed_at <= datetime('now', ?))",
            (view_id or "_all", recap_date, f"-{DAILY_CLAIM_LEASE_S // 60} minutes"),
        )
        con.commit()
        return "claimed" if cur.rowcount else "busy"
    finally:
        con.close()


def finish_daily_generation(view_id, recap_date, outcome, detail=None):
    """Close a Daily claim: ready on success, failed otherwise. Never raises."""
    state = "ready" if outcome == "ok" else "failed"
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            con.execute(DAILY_STATE_DDL)
            con.execute(
                "UPDATE daily_recap_state SET state = ?, completed_at = CASE WHEN ? = 'ready' "
                "THEN datetime('now') ELSE completed_at END, last_attempt_at = datetime('now'), "
                "last_attempt_outcome = ?, last_attempt_detail = ?, "
                "consecutive_failures = CASE WHEN ? = 'ready' THEN 0 "
                "ELSE consecutive_failures + 1 END "
                "WHERE view_id = ? AND recap_date = ?",
                (state, state, outcome, (detail or "")[:300] or None, state,
                 view_id or "_all", recap_date),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        req_log.warning("daily state update failed for %s/%s", view_id, recap_date,
                        exc_info=True)


def get_daily_state(view_id, recap_date):
    """The canonical Daily row for (view, date), or None. Never raises."""
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT * FROM daily_recap_state WHERE view_id = ? AND recap_date = ?",
                (view_id or "_all", recap_date),
            ).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    return dict(row) if row else None


def daily_archive_page(view_id=None, limit=90, before_date=None):
    """One page of canonical recaps, paginated by DISTINCT DATES.

    ``limit`` counts dates, not view rows. With 20 views a 365-row cap used to
    be only ~18 days of archive; counting dates makes the same number mean a
    year. Rows for the selected dates are fetched afterwards, so a topic-only
    date stays visible and every recap on it can be linked. Read-only.

    An omitted view (None) requests all topics. An explicit empty view selects
    the global recap, stored as _all, before the date limit is applied.
    """
    import re
    if view_id == "":
        view_id = "_all"
    try:
        limit = max(1, min(365, int(limit)))
    except (TypeError, ValueError):
        limit = 90
    if before_date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before_date or ""):
        before_date = None
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            where = ["s.state = 'ready'"]
            params = []
            if view_id:
                where.append("s.view_id = ?")
                params.append(view_id)
            if before_date:
                where.append("s.recap_date < ?")
                params.append(before_date)
            clause = " AND ".join(where)
            dates = [r[0] for r in con.execute(
                "SELECT DISTINCT s.recap_date FROM daily_recap_state s "
                "JOIN briefing_cache c ON c.cache_key = s.cache_key "
                f"WHERE {clause} ORDER BY s.recap_date DESC LIMIT ?",
                params + [limit + 1],
            ).fetchall()]
            has_more = len(dates) > limit
            dates = dates[:limit]
            if not dates:
                return {"rows": [], "dates": [], "has_more": False, "next_before": None}
            ph = ",".join(["?"] * len(dates))
            # The date list was filtered by view; the row fetch must be too,
            # or a per-view archive page would return every view's recap for
            # the shared dates (found in the v2 review).
            row_where = ["s.state = 'ready'", f"s.recap_date IN ({ph})"]
            row_params = list(dates)
            if view_id:
                row_where.append("s.view_id = ?")
                row_params.append(view_id)
            rows = con.execute(
                "SELECT s.view_id, s.recap_date, s.completed_at, c.generated_at, "
                "       c.article_count "
                "FROM daily_recap_state s JOIN briefing_cache c "
                "  ON c.cache_key = s.cache_key "
                f"WHERE {' AND '.join(row_where)} "
                "ORDER BY s.recap_date DESC, s.view_id",
                row_params,
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return {"rows": [], "dates": [], "has_more": False, "next_before": None}
    return {
        "rows": [dict(r) for r in rows],
        "dates": dates,
        "has_more": has_more,
        "next_before": dates[-1] if has_more else None,
    }


def daily_archive(view_id=None, limit=180, before_date=None):
    """Rows for one archive page (compatibility wrapper). Read-only."""
    return daily_archive_page(view_id, limit, before_date)["rows"]


def read_briefing_cache(cache_key):
    """(briefing, article_count, generated_at, sources, meta) or None.

    Read-only and product-agnostic so the Now, Daily and legacy paths share one
    decoder.
    """
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT briefing, article_count, generated_at, sources_json, meta_json "
                "FROM briefing_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row:
        return None
    try:
        sources = json.loads(row["sources_json"]) if row["sources_json"] else []
    except Exception:
        sources = []
    try:
        meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
    except Exception:
        meta = {}
    return row["briefing"], row["article_count"], row["generated_at"], sources, meta


def desk_history(view_id, now):
    """Headlines this desk itself briefed 24 hours to 7 days ago, newest first. Errors propagate."""
    from models import get_user_db
    con = get_user_db()
    try:
        rows = con.execute(
            "SELECT h.generated_at, json_extract(s.value,'$.title') AS title, "
            "json_extract(s.value,'$.cluster_id') AS cluster_id, json_extract(s.value,'$.link') AS link "
            "FROM (SELECT generated_at, sources_json FROM briefing_history WHERE product='now' AND view_id=? "
            "AND hours=0 AND generated_at>=? AND generated_at<? ORDER BY generated_at DESC,id DESC LIMIT 64) h, "
            "json_each(CASE WHEN json_valid(h.sources_json) THEN h.sources_json ELSE '[]' END) s "
            "WHERE s.type='object' AND json_extract(s.value,'$.chosen')=1 "
            "AND NOT coalesce(json_extract(s.value,'$.carried'),0) "
            "AND NOT coalesce(json_extract(s.value,'$.undated'),0) "
            "AND NOT coalesce(json_extract(s.value,'$.supporting'),0) "
            "ORDER BY h.generated_at DESC, s.key LIMIT 320",
            (view_id or '_all', (now - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S'),
             (now - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')),
        ).fetchall()
        return [{"generated_at": r[0], "title": r[1], "cluster_id": r[2], "link": r[3]} for r in rows]
    finally:
        con.close()


def previous_now(view_id):
    """The previous successful Now generation for this view, or None.

    Prefers the cache row (what the reader is looking at). Falls back to the
    append-only history so a cache that was never written — or a race with a
    manual cleanup — cannot hide a real previous briefing. Daily rows can never
    satisfy this query: the product filter is explicit.
    """
    from models import get_user_db
    try:
        con = get_user_db()
        try:
            cached = con.execute(
                "SELECT briefing, article_count, generated_at, sources_json, meta_json "
                "FROM briefing_cache WHERE cache_key = ?",
                (now_cache_key(view_id),),
            ).fetchone()
        finally:
            con.close()
    except Exception as e:
        # A failed baseline read is NOT "no previous briefing": treating it as
        # as-of would silently replace a real continuity chain with an as-of
        # update. Fail the attempt instead; the reader keeps the previous text.
        raise BriefingGenerationError("db_busy",
                                      f"previous Now lookup failed: {e}") from e

    if cached:
        return {"briefing": cached["briefing"], "generated_at": cached["generated_at"],
                "sources": _json_list(cached["sources_json"]),
                "meta": _json_obj(cached["meta_json"])}
    try:
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT briefing, generated_at, sources_json, meta_json FROM briefing_history "
                "WHERE product = 'now' AND view_id = ? "
                "ORDER BY generated_at DESC, id DESC LIMIT 1",
                (view_id or "_all",),
            ).fetchone()
        finally:
            con.close()
    except Exception as e:
        raise BriefingGenerationError("db_busy",
                                      f"previous Now history lookup failed: {e}") from e
    if not row:
        return None
    return {"briefing": row["briefing"], "generated_at": row["generated_at"],
            "sources": _json_list(row["sources_json"]), "meta": _json_obj(row["meta_json"])}


def _json_list(value):
    try:
        parsed = json.loads(value) if value else []
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _json_obj(value):
    try:
        parsed = json.loads(value) if value else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _ts_dt(value):
    """YYYYMMDDHHMMSS (int/str, GDELT crawl time) -> naive UTC datetime."""
    try:
        return datetime.strptime(str(int(value)), "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None


def _utc_stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Now: candidate pool, deterministic temporal classification, editor, writer
# ---------------------------------------------------------------------------

def _title_key(title):
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:70]


def _now_event(c, title):
    return {
        "title": title,
        "description": (c.get("description") or "")[:NOW_DESC_CHARS],
        "outlet": c.get("outlet_name") or c.get("source"),
        "n_sources": c.get("n_sources", 1),
        "report_label": c.get("report_label"),
        "link": c.get("event_url") or c.get("url"),
        "url": c.get("url"),
        "cluster_id": c.get("cluster_id"),
        "first_seen": c.get("first_seen") or c.get("sort_key"),
        "latest_seen": c.get("latest_seen") or c.get("sort_key"),
    }


def _earlier_now_events(con, view, view_id, current, now):
    """Reports from before the last 24 hours, queried apart so busy days cannot crowd them out.

    Core and deeper ages are separate bounded queries, taken alternately.
    """
    from articles import _window_events
    from rolling_now import windows

    core, extended = windows(view_id)
    middle = core if core > 24 else 48
    edges = [(24, middle), (middle, extended)] if middle < extended else [(24, extended)]
    day_ago = int((now - timedelta(hours=24)).strftime("%Y%m%d%H%M%S"))
    taken = set()
    for event in current:
        if int(event.get("latest_seen") or 0) >= day_ago:
            taken |= {event.get("url"), event.get("cluster_id"), _title_key(event["title"])}
    buckets = []
    for newest, oldest in edges:
        start = int((now - timedelta(hours=oldest)).strftime("%Y%m%d%H%M%S"))
        end = int((now - timedelta(hours=newest, seconds=1)).strftime("%Y%m%d%H%M%S"))
        bucket, outlets = [], {}
        for c in _window_events(con, view, start, en_only=True, end=end):
            title = (c.get("title") or "").strip()
            mine = {c.get("url"), c.get("cluster_id"), _title_key(title)} - {None, ""}
            outlet = c.get("outlet_name") or c.get("source") or ""
            if (not usable_title(title) or mine & taken or outlets.get(outlet, 0) >= NOW_EARLIER_PER_OUTLET
                    or len(bucket) >= NOW_EARLIER_LIMIT):
                continue
            taken |= mine
            outlets[outlet] = outlets.get(outlet, 0) + 1
            bucket.append(dict(_now_event(c, title), new_coverage=[], latest_coverage=[], _history=True))
        buckets.append(bucket)
    mixed = [bucket[i] for i in range(NOW_EARLIER_LIMIT) for bucket in buckets if i < len(bucket)]
    return mixed[:NOW_EARLIER_LIMIT]


def _fetch_now_events(view_id):
    """Candidates for a Now briefing: up to NOW_LOOKBACK_H of coverage activity.

    This is the *same* importance-ranked event set the feed ranks, deliberately
    including older clusters that received fresh coverage — that is how a
    genuine development in a three-day-old story can be found. Nothing here
    decides recency; that is the deterministic classification's job.
    """
    from articles import _window_events, global_now_candidates, shortlist

    con = get_db()
    if con is None:
        raise BriefingGenerationError("db_busy", "no database connection available")

    events = []
    view_name, view_desc = "Global News", "All articles from 44K+ sources worldwide"
    cancel = _arm_statement_timeout(con, 30)
    try:
        cutoff = _hours_cutoff(NOW_LOOKBACK_H)
        view = find_view(view_id) if view_id else None
        if view:
            view_name = view["name"]
            view_desc = view.get("description", "") or view_desc

        seen = set()
        limit = NOW_TOPIC_LIMIT if view_id else NOW_GLOBAL_LIMIT
        pool = (shortlist(_window_events(con, view, cutoff), [], datetime.utcnow(), limit=limit)
                if view_id else global_now_candidates(con, cutoff))
        for c in pool:
            if len(events) >= limit:
                break
            title = (c.get("title") or "").strip()
            if not usable_title(title):
                continue
            key = _title_key(title)
            if key in seen:
                continue
            seen.add(key)
            events.append(_now_event(c, title))
        # Attach the widest possible evidence window here (the classification
        # step narrows it to the real baseline). Keeping the query bounded by the
        # product's internal lookback is what makes "new coverage" cheap and
        # deterministic.
        _attach_new_coverage(con, events, datetime.utcnow() - timedelta(hours=NOW_LOOKBACK_H))
        try:
            events += _earlier_now_events(con, view, view_id, events, datetime.utcnow())
        except Exception:
            # Current news does not depend on the older reporting.
            req_log.warning("earlier now event fetch failed", exc_info=True)
            events.append({"_history": True, "_history_failed": True})
        if view and not fulltext_fetch.enabled():
            # Wider reporting for the agency pages' related list only; it never fails the fetch.
            from agency_retrieval import retrieve
            events.extend(e for e in retrieve(con, view_id, view.get("tag_category"), datetime.utcnow())
                          if e.get("_interest_failed") or usable_title(e.get("title")))
    except BriefingGenerationError:
        raise
    except Exception as e:
        req_log.warning("now event fetch failed: %s", e)
        raise BriefingGenerationError("event_query_failed", str(e)) from e
    finally:
        cancel()
        try:
            con.close()
        except Exception:
            pass

    return events, view_name, view_desc


def _attach_new_coverage(con, events, floor_dt):
    """Attach member articles crawled after ``floor_dt`` to each candidate.

    Evidence is deliberately crawl time (cluster_members.added_at, copied from
    GAL crawled_at), never published_at: scrapers forge that field. For a
    singleton the article itself is the only possible evidence.

    The result is a *candidate* evidence list. A story is only allowed into
    Material developments if the editor names a fact and cites one of these.
    """
    floor_ts = int(floor_dt.strftime("%Y%m%d%H%M%S"))
    by_cid = {}
    cids = [e["cluster_id"] for e in events if e.get("cluster_id")]
    for i in range(0, len(cids), 200):
        chunk = cids[i:i + 200]
        ph = ",".join(["?"] * len(chunk))
        try:
            rows = con.execute(
                f"SELECT cluster_id, article_url, added_at FROM cluster_members "
                f"WHERE cluster_id IN ({ph}) AND added_at > ? "
                f"ORDER BY added_at DESC",
                chunk + [floor_ts],
            ).fetchall()
        except Exception:
            # cluster_members may be absent on an install without clustering;
            # evidence is then simply unavailable (the safe direction).
            req_log.debug("now evidence query failed", exc_info=True)
            rows = []
        for cid, url, added_at in rows:
            items = by_cid.setdefault(cid, [])
            if len(items) < NOW_EVIDENCE_PER_STORY:
                items.append({"url": url, "crawled_at": int(added_at or 0)})

    urls = [m["url"] for items in by_cid.values() for m in items if m.get("url")]
    titles = _gal_titles(con, urls) if urls else {}

    for e in events:
        cid = e.get("cluster_id")
        items = by_cid.get(cid, []) if cid else []
        if not items and not cid and e.get("url"):
            ts = _ts_dt(e.get("latest_seen"))
            if ts and ts > floor_dt:
                items = [{"url": e["url"], "crawled_at": int(e["latest_seen"])}]
        out = []
        for m in items[:NOW_EVIDENCE_PER_STORY]:
            info = titles.get(m["url"], {})
            out.append({
                "url": m["url"],
                "title": (info.get("title") or "")[:160],
                "outlet": info.get("outlet") or "",
                "description": (info.get("description") or "")[:NOW_EVIDENCE_DESC_CHARS],
                "crawled_at": m["crawled_at"],
            })
        e["new_coverage"] = out
        # The same newest members are useful analytical BACKGROUND even when
        # they do not qualify as material development evidence. Keep them
        # separate: classify_now narrows only new_coverage to the delta floor.
        e["latest_coverage"] = [dict(m) for m in out[:3]]


def _gal_titles(con, urls):
    """url -> {title, outlet, description} for up to a few hundred members.

    The description is the editor's only view of the actual new coverage when it
    is asked for a specific new fact. It is truncated at the caller
    (NOW_EVIDENCE_DESC_CHARS) so the editor prompt stays bounded.
    """
    from articles import _gal_table, RECENT_HOURS
    out = {}
    table = _gal_table(con, cutoff=_hours_cutoff(RECENT_HOURS))
    for i in range(0, len(urls), 400):
        chunk = urls[i:i + 400]
        ph = ",".join(["?"] * len(chunk))
        try:
            rows = con.execute(
                f"SELECT url, title, outlet_name, description FROM {table} "
                f"WHERE url IN ({ph})", chunk,
            ).fetchall()
        except Exception:
            req_log.debug("now evidence title lookup failed", exc_info=True)
            rows = []
        for url, title, outlet, description in rows:
            out[url] = {"title": title or "", "outlet": outlet or "",
                        "description": description or ""}
    return out


def classify_now(events, baseline_dt, now=None, baseline_kind="observed"):
    """Deterministically label every candidate. Returns the mode dict.

    ``baseline_dt`` is the CANDIDATE-OBSERVATION cutoff of the previous update
    (when its candidate list was fetched), never its completion time. Using the
    completion time would hide stories that arrived while the previous writer
    was running: they were not in the previous candidates but are older than
    the completion stamp, so they would be classified known and their evidence
    filtered out.

    * new      first_seen is after the baseline (or the as-of discovery floor)
    * known    first_seen is at or before it
    * unknown  the card carries no usable crawl time — never promoted

    Nothing here infers when the underlying event happened; first_seen and
    latest_seen are GDELT crawl timestamps.
    """
    now = now or datetime.utcnow()
    original_baseline = baseline_dt
    # A baseline older than the candidate pool cannot support a delta claim:
    # stories may have entered and left the pool unseen. Present an as-of
    # briefing instead of pretending the change set is complete.
    if baseline_dt and (now - baseline_dt).total_seconds() > NOW_LOOKBACK_H * 3600:
        baseline_dt = None
    mode = {
        "mode": "since" if baseline_dt else "asof",
        # The raw cutoff is kept even when it is too old to use, so the ⓘ
        # panel can say why this update is as-of.
        "baseline_at": _utc_stamp(original_baseline) if original_baseline else None,
        "baseline_usable": bool(baseline_dt),
        "baseline_kind": baseline_kind if baseline_kind else
                         ("observed" if original_baseline else "none"),
        "baseline_age_s": int((now - original_baseline).total_seconds()) if original_baseline else None,
        "asof_reason": (None if baseline_dt else
                        ("previous_missing_observed_cutoff"
                         if baseline_kind == "legacy_missing_observed"
                         else ("no_previous" if not original_baseline else "baseline_too_old"))),
        "comprehensive": False,
        "asof_discovery_s": NOW_ASOF_DISCOVERY_S,
        "discovery_floor": None,
    }
    if baseline_dt:
        gap_s = (now - baseline_dt).total_seconds()
        mode["comprehensive"] = gap_s <= min(NOW_DELTA_MAX_S, NOW_LOOKBACK_H * 3600)
        floor = baseline_dt
    else:
        floor = now - timedelta(seconds=NOW_ASOF_DISCOVERY_S)
    mode["discovery_floor"] = _utc_stamp(floor)

    for e in events:
        first = _ts_dt(e.get("first_seen"))
        latest = _ts_dt(e.get("latest_seen"))
        if first is None:
            discovery = "unknown"
        elif first > floor:
            discovery = "new"
        else:
            discovery = "known"
        # Evidence = member coverage crawled after the same floor used for the
        # delta. Anything older is background, not a new fact.
        evidence = []
        for m in e.get("new_coverage") or []:
            ts = _ts_dt(m.get("crawled_at"))
            if ts and ts > floor:
                evidence.append(m)
        e["temporal"] = {
            "discovery": discovery,
            "first_seen_at": _utc_stamp(first) if first else None,
            "latest_seen_at": _utc_stamp(latest) if latest else None,
            "first_seen_age_s": int((now - first).total_seconds()) if first else None,
            "new_coverage": evidence[:NOW_EVIDENCE_PER_STORY],
            "new_coverage_count": len(evidence),
        }
    return mode


def _age_text(seconds):
    if seconds is None:
        return "unknown"
    if seconds < 90 * 60:
        return f"{max(1, int(seconds // 60))}m"
    if seconds < 48 * 3600:
        return f"{max(1, int(seconds // 3600))}h"
    return f"{max(1, int(seconds // 86400))}d"


def _now_listing(events, now):
    """Candidate listing for the Now editor, with the deterministic facts it
    is not allowed to override."""
    lines = []
    for s in events:
        t = s["temporal"]
        tag = _fmt_source(s, now=now)
        lines.append(f"{s['n']}. {tag}")
        if t["discovery"] == "new":
            lines.append(
                f"   STATUS: NEWLY DISCOVERED after {t.get('_discovery_floor') or 'the previous briefing'} "
                f"(first seen {_age_text(t['first_seen_age_s'])} ago)."
            )
        elif t["discovery"] == "known":
            lines.append(
                f"   STATUS: ALREADY KNOWN at the previous briefing "
                f"(first seen {_age_text(t['first_seen_age_s'])} ago). "
                f"{t['new_coverage_count']} new article(s) since then."
            )
            for i, m in enumerate(t["new_coverage"][:3], start=1):
                age = _age_text(int((now - _ts_dt(m["crawled_at"])).total_seconds())
                                if _ts_dt(m["crawled_at"]) else None)
                desc = (m.get("description") or "").strip()
                lines.append(
                    f"     {s['n']}.{i} [{age} ago, {m.get('outlet') or 'source'}] "
                    f"{(m.get('title') or '')[:140]}"
                    + (f" — {desc}" if desc else "")
                )
        else:
            lines.append(
                "   STATUS: DISCOVERY TIME UNKNOWN — it may be neither new nor materially updated."
            )
    return "\n".join(lines)


def _now_editor_prompt(events, view_name, view_desc, mode, threads, now):
    topic = (f'The feed is "{view_name}" — {view_desc}. ' if view_name and view_name != "Global News"
             else "The feed is general world news. ")
    if mode["mode"] == "since":
        frame = (
            f"The previous successful Now briefing for this view was generated at "
            f"{mode['baseline_at']} UTC. The question this briefing answers is: "
            f"what has changed since then?"
        )
        if not mode["comprehensive"]:
            frame += (
                f" That briefing is {_age_text(mode['baseline_age_s'])} old, so coverage has gaps: "
                f"do not describe this as a complete change log."
            )
    else:
        frame = (
            "There is no usable previous Now briefing for this view (missing or older than the "
            f"candidate pool). The question is: what matters in the coverage right now? "
            f"'Newly discovered' here means first discovered within the last "
            f"{NOW_ASOF_DISCOVERY_S // 3600} hours, not 'changed since last time'."
        )

    thread_block = ""
    active = [t for t in (threads or []) if (t.get("status") or "active") == "active"]
    if active:
        thread_block = (
            "STORYLINES ALREADY BEING TRACKED for this feed — a candidate that advances one of "
            "these is a better Continuing item than an isolated item of similar size:\n"
            + "\n".join(f"- {t.get('title')}: {t.get('summary')}" for t in active[:8])
            + "\n\n"
        )

    return (
        f"You are the editor of a live news briefing. {topic}{frame}\n"
        f"CURRENT TIME: {now:%A, %B %d, %Y, %H:%M} UTC.\n\n"
        f"{thread_block}"
        f"Below are {len(events)} candidate stories, de-duplicated into distinct events. "
        f"'× N sources' is reach, NOT importance or newness. A wire story reprinted 30 times is "
        f"still one story; a single-source report can be the most consequential item.\n\n"
        f"Each candidate carries a STATUS computed from GDELT crawl timestamps. You may NOT "
        f"override it:\n"
        f"- 'new' verdict is valid ONLY for STATUS: NEWLY DISCOVERED.\n"
        f"- 'material' verdict is valid ONLY for STATUS: ALREADY KNOWN with at least one new "
        f"article listed, and ONLY if you can state a specific new fact from those new articles "
        f"(a decision, signed agreement, new casualty figure, policy taking effect, collapsed "
        f"talks, or a materially changed situation). A new article, extra outlet, recap or "
        f"syndicated copy repeating existing facts is NOT material — say 'continuing' or pass.\n"
        f"- 'continuing' is valid ONLY for STATUS: ALREADY KNOWN. It is for important tracked "
        f"stories; at most {NOW_CONTINUING_MAX} will be used.\n"
        f"- Reject as 'not_news' section indexes, job ads, listicles, evergreen explainers, "
        f"quote/profile pages and paywalls.\n"
        f"- Do NOT fill a quota. If nothing qualifies, choose nothing and it will be reported "
        f"as a quiet update. Between 0 and {NOW_MAX_ITEMS} items is the whole range.\n\n"
        f"For each verdict output an object only for stories you are choosing or rejecting as "
        f"not a news article; say nothing about the rest:\n"
        f'{{"n": <number>, "verdict": "new"|"material"|"continuing"|"not_news", '
        f'"reason": "<8 words max>", "new_fact": "<material only: the specific new fact>", '
        f'"evidence": [<material only: the numbered new-coverage items, e.g. 1,2>]}}\n'
        f"Output ONLY a JSON array, no prose, no code fence.\n\n"
        f"Candidates:\n{_now_listing(events, now)}"
    )


def _headline_key(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()[:90]


def _only_recirculated_headlines(src, temporal):
    """True when every new-coverage headline is the story's existing headline.

    Syndication is the canonical false "update": two or three outlets crawl the
    same wire copy under the same headline, the cluster's latest_seen moves, and
    a naive pipeline calls it a development. Requiring at least two new items
    makes this a real signal rather than a guess about one article; one new
    article with a new fact is left to the editor and its evidence.
    """
    items = [m for m in (temporal.get("new_coverage") or []) if m.get("title")]
    if len(items) < 2:
        return False
    rep = _headline_key(src.get("title"))
    if not rep:
        return False
    return all(_headline_key(m["title"]) == rep for m in items)


# ---------------------------------------------------------------------------
# RETIRED 2026-11-29: the sectioning Now generator.
#
# The Now product is generated by dashboard/briefing_evidence.py. These
# functions are no longer in the request path. They are kept because
# eval/briefing_audit/replay.py --preflight-now and
# tests/test_briefing_preflight.py still audit the rows this generator wrote
# between 2026-11-25 and 2026-11-29. Remove both together, not this alone.
# ---------------------------------------------------------------------------
def _select_now(events, view_name, view_desc, mode, threads=None, now=None):
    """Editor pass for Now, with server-side validation of the temporal gates.

    Returns ``(sections, verdicts, meta)`` where sections is
    ``{"new": [...], "material": [...], "continuing": [...]}``.

    FAILS SAFE, not open: if the editor call fails, only deterministically
    NEWLY DISCOVERED candidates may enter the briefing (up to
    NOW_FALLBACK_NEW_MAX). Old clusters can never be promoted into New or
    Material developments by a failure, because no fallback path assigns them.
    """
    now = now or datetime.utcnow()
    for i, s in enumerate(events):
        s["n"] = i + 1
        s["temporal"]["_discovery_floor"] = mode.get("discovery_floor")

    sections = {"new": [], "material": [], "continuing": []}
    meta = {"n_candidates": len(events), "fell_back": False, "rejected": [],
            "counts": {"new": 0, "material": 0, "continuing": 0}}

    def _fallback(reason):
        picked = [s for s in events if s["temporal"]["discovery"] == "new"][:NOW_FALLBACK_NEW_MAX]
        for s in picked:
            s["section"] = "new"
            s["editor_reason"] = "Newly discovered since the previous briefing (editor unavailable)"
        sections["new"] = picked
        meta.update({"fell_back": True, "fallback_reason": reason,
                     "counts": {"new": len(picked), "material": 0, "continuing": 0}})
        return sections, [], meta

    prompt = _now_editor_prompt(events, view_name, view_desc, mode, threads, now)
    t0 = time.monotonic()
    try:
        raw, usage = _chat(prompt, max_tokens=EDITOR_MAX_TOKENS, temperature=0.2,
                           reasoning_effort="low")
        verdicts = _json_array(raw)
    except Exception as e:
        req_log.warning("now editor failed (%s) — deterministic newly-discovered fallback", e)
        return _fallback(str(e)[:160])
    _trace_generation("gdelt-now-editor", prompt, raw, usage,
                      {"view": view_name, "product": PRODUCT_NOW,
                       "mode": mode["mode"], "n_candidates": len(events),
                       "latency_s": round(time.monotonic() - t0, 2)})

    by_n = {s["n"]: s for s in events}
    clean, seen = [], set()
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        try:
            n = int(v.get("n"))
        except (TypeError, ValueError):
            continue
        if n not in by_n or n in seen:
            continue
        verdict = str(v.get("verdict") or "").strip().lower()
        if verdict not in ("new", "material", "continuing", "not_news", "passed"):
            continue
        seen.add(n)
        src = by_n[n]
        t = src["temporal"]
        reason = (v.get("reason") or "").strip()[:120]
        row = {"n": n, "verdict": verdict, "reason": reason,
               "title": (src.get("title") or "")[:110], "status": t["discovery"]}

        if verdict == "not_news":
            clean.append(row)
            continue
        if verdict == "passed":
            clean.append(row)
            continue
        if verdict == "new":
            if t["discovery"] != "new":
                meta["rejected"].append(
                    {"n": n, "wanted": "new", "why": f"status={t['discovery']}",
                     "title": row["title"]})
                continue
            src["section"] = "new"
            src["editor_reason"] = reason
            sections["new"].append(src)
            clean.append(row)
            continue
        if verdict == "material":
            if mode["mode"] != "since" or t["discovery"] != "known":
                meta["rejected"].append(
                    {"n": n, "wanted": "material",
                     "why": f"mode={mode['mode']} status={t['discovery']}",
                     "title": row["title"]})
                continue
            fact = (v.get("new_fact") or "").strip()
            evidence = v.get("evidence")
            valid = []
            if isinstance(evidence, (list, tuple)) and t["new_coverage"]:
                for item in evidence:
                    try:
                        idx = int(item)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= idx <= len(t["new_coverage"]) and idx not in valid:
                        valid.append(idx)
            if not fact or not valid:
                meta["rejected"].append(
                    {"n": n, "wanted": "material",
                     "why": "no supported new fact/evidence" if not valid else "no new fact stated",
                     "title": row["title"]})
                continue
            if _only_recirculated_headlines(src, t):
                meta["rejected"].append(
                    {"n": n, "wanted": "material",
                     "why": "new coverage is syndicated copies of the existing headline",
                     "title": row["title"]})
                continue
            src["section"] = "material"
            src["editor_reason"] = reason
            src["new_fact"] = fact[:240]
            src["evidence_urls"] = [t["new_coverage"][i - 1]["url"] for i in valid][:3]
            sections["material"].append(src)
            clean.append(row)
            continue
        if verdict == "continuing":
            if t["discovery"] != "known":
                meta["rejected"].append(
                    {"n": n, "wanted": "continuing", "why": f"status={t['discovery']}",
                     "title": row["title"]})
                continue
            src["section"] = "continuing"
            src["editor_reason"] = reason
            sections["continuing"].append(src)
            clean.append(row)

    # Never exceed the product caps; the candidate order is importance order.
    sections["new"] = sections["new"][:NOW_MAX_ITEMS]
    sections["material"] = sections["material"][:NOW_MAX_ITEMS]
    sections["continuing"] = sections["continuing"][:NOW_CONTINUING_MAX]
    total = len(sections["new"]) + len(sections["material"])
    if total > NOW_MAX_ITEMS:
        keep_new = sections["new"][:NOW_MAX_ITEMS]
        sections["new"] = keep_new
        sections["material"] = sections["material"][:max(0, NOW_MAX_ITEMS - len(keep_new))]
    meta["counts"] = {k: len(v) for k, v in sections.items()}
    meta["verdicts"] = clean
    req_log.info("now editor: %d candidates -> new %d / material %d / continuing %d in %.1fs",
                 len(events), meta["counts"]["new"], meta["counts"]["material"],
                 meta["counts"]["continuing"], time.monotonic() - t0)
    return sections, clean, meta


def _now_section_block(title, items, now, note=None):
    if not items:
        return ""
    lines = [f"### {title}"]
    if note:
        lines.append(note)
    for s in items:
        line = f"- {s['n']}. {_fmt_source(s, now=now)}"
        if s.get("editor_reason"):
            line += f"\n  (selected: {s['editor_reason']})"
        if s.get("new_fact"):
            line += f"\n  NEW FACT: {s['new_fact']}"
        if s.get("evidence_urls"):
            line += "\n  SUPPORTING NEW COVERAGE: " + " | ".join(s["evidence_urls"][:3])
        latest = s.get("latest_coverage") or []
        if latest:
            line += "\n  LATEST COVERAGE AS BACKGROUND (not automatically a new development):"
            for m in latest[:3]:
                when = _ts_dt(m.get("crawled_at"))
                age = _age_text(int((now - when).total_seconds())) if when else "unknown"
                desc = re.sub(r"\s+", " ", (m.get("description") or "")).strip()
                line += (f"\n  - [{age} ago, {m.get('outlet') or 'source'}] "
                         f"{m.get('title') or ''}" + (f" — {desc}" if desc else ""))
        lines.append(line)
    return "\n".join(lines) + "\n\n"


def _build_now_prompt(sections, view_name, view_desc, mode, now, threads=None):
    """Writer prompt for the Now product.

    The section assignment is STRUCTURED INPUT, not a request. The writer is
    told explicitly that it cannot move a story, and is given the event's
    discovery age so a newly discovered old event is never presented as a
    fresh occurrence.
    """
    blocks = ""
    if sections["new"]:
        blocks += _now_section_block(
            "Newly discovered", sections["new"], now,
            note=("These were first discovered by GDELT Monitor after the previous briefing. "
                  "The event itself may be days old: write 'newly reported' or 'newly discovered', "
                  "give its age where the first-seen age shows one, and never say or imply the "
                  "event just happened.")
        )
    if sections["material"]:
        blocks += _now_section_block(
            "Material developments", sections["material"], now,
            note=("Each item below has a new fact supported by coverage newer than the previous "
                  "briefing. State the new fact and what changed; do not re-explain the background.")
        )
    if sections["continuing"]:
        blocks += _now_section_block(
            "Continuing", sections["continuing"], now,
            note=("Important tracked stories that did not gain a verified new fact. Say only what "
                  "is supported; do not use breaking/new/today language.")
        )

    if mode["mode"] == "since":
        changed = f"the previous Now briefing at {mode['baseline_at']} UTC"
        if mode["comprehensive"]:
            changed += " (coverage since then is complete)"
        else:
            changed += (f" ({_age_text(mode['baseline_age_s'])} ago; coverage has gaps, so this "
                        f"is not a complete change log)")
    else:
        changed = ("an as-of view of current coverage. There is no usable previous Now briefing, "
                   "so do not claim anything changed since one")

    thread_block = ""
    active = [t for t in (threads or []) if (t.get("status") or "active") == "active"]
    if active:
        thread_block = (
            "ONGOING STORY THREADS you have been tracking. Use them ONLY for progression "
            "('day 4 of...') and resolution. They are notes from earlier briefings and may be "
            "stale: do not copy a temporal or political claim out of a thread. If a thread calls "
            "something upcoming that CURRENT TIME is already past, it has happened or is stale.\n"
            + "\n".join(f"- {t.get('title')}: {t.get('summary')}" for t in active[:8])
            + "\n\n"
        )

    total = sum(len(v) for v in sections.values())
    shape = [f"## {view_name} — Now"]
    if sections["new"]:
        shape.append("### Newly discovered\n**Analytical title [n]**\n"
                     "Current situation and the newly reported fact [n]")
    if sections["material"]:
        shape.append("### Material developments\n**Analytical title [n]**\n"
                     "Current situation, the specific new fact and what changed [n]")
    if sections["continuing"]:
        shape.append(f"### {_NOW_SECTION_TITLES['continuing']}\n"
                     "**Analytical title [n]**\nCurrent situation, what did not change and why it remains relevant [n]")
    allowed = "; ".join(
        f"{title}: " + (",".join(str(s["n"]) for s in sections[key]) or "none")
        for key, title in _NOW_SECTION_TITLES.items()
    )
    return (
        f"You are a senior news intelligence analyst writing a 'Now' briefing for a decision-maker. "
        f"The verified change set is relative to {changed}. Independently, explain the current "
        f"situation using the supplied stories with coverage observed in the last {NOW_LOOKBACK_H} hours. "
        f"The two frames are different: coverage age is not event occurrence time.\n"
        f"CURRENT TIME: {now:%A, %B %d, %Y, %H:%M} UTC.\n"
        f"WORLD ANCHOR: as of the date above, the sitting U.S. president is Donald Trump. "
        f"Never attribute a story to an administration, president, or officeholder the source "
        f"text does not name.\n"
        f"{thread_block}"
        f"The server has already classified these {total} stories into sections. You may NOT move "
        f"a story between sections, add a story, or promote one to a fresher category. Omit any "
        f"section with no stories. Do not pad. Story threads are context only: never turn a thread "
        f"into an additional bullet or use it to fill an empty section.\n\n"
        f"Write only this structure, including only the temporal section headings shown:\n"
        + "\n\n".join(shape) + "\n\n"
        f"For the first min(number selected, {NOW_PRIORITY_CARDS_MAX}) priority stories, you MUST write "
        f"an analytical card of roughly 120-180 words, not a one-line source bullet. Take the stories in "
        f"input order, Newly discovered, Material developments, then ongoing situations. If the evidence "
        f"does not support that depth, write fewer words only when necessary, always with substantive "
        f"source-grounded analysis rather than a bare title or candidate listing. Keep any additional "
        f"selected stories beyond the priority cards to one concise cited bullet each.\n"
        f"Each priority card starts with the single most informative supplied headline for that story: "
        f"use VERBATIM either the candidate's main title or one of its LATEST COVERAGE titles, with [n]. "
        f"Do not rewrite it, use a different story, or invent an analytical title. A clickbait representative "
        f"title may be improved only by choosing a more substantive member's exact headline. Every "
        f"other fact must appear in the supplied description or headlines: no vote counts, dates, actors, "
        f"locations, causes, quotations, operational details or status claims from general knowledge. If "
        f"the supplied text does not establish something, omit it. Never write a story the sources do not "
        f"describe, and never repeat the raw SELECTED STORIES input block in the response. Use separate "
        f"paragraphs for CURRENT SITUATION, WHAT CHANGED (or 'Since previous Now: no verified new fact' "
        f"for an ongoing situation), WHY IT REMAINS RELEVANT when the reporting supports that analysis, "
        f"and FIRST SEEN / latest coverage / source-count metadata. Attribute uncertain or actor-claim "
        f"language. Citations go on every paragraph, including the title and metadata.\n"
        f"Do not write any other section heading, a 'What changed' group heading or a product-definition "
        f"lead: the server adds those deterministically. Do not write placeholder text such as 'No "
        f"material developments were identified'. An empty section is omitted entirely.\n"
        f"Allowed citation IDs by section — {allowed}. Every paragraph and bullet must cite only IDs "
        f"assigned to its section; any lead may cite any selected IDs and no others.\n"
        f"CITATIONS: cite every factual sentence with ASCII square brackets matching the numbers below "
        f"('[3]' or '[3][7]'). Use only numbers from this list. Never write URLs. One number is one story, "
        f"however many outlets carried it.\n"
        f"TIME RULES: first-seen and last-seen ages below are GDELT crawl times. A story's "
        f"'first seen' older than this update does not mean it happened today. Convert relative "
        f"datelines ('on Tuesday', 'yesterday') to concrete dates before writing. Never use "
        f"'breaking', 'just now', 'today' or 'this morning' unless the supplied source text "
        f"supports it.\n"
        f"{_CERTAINTY_RULE}Use markdown.\n\n"
        f"{blocks}"
        f"INPUT ENDS HERE. Do not echo candidate metadata, section instructions or this sentence.\n"
    )


def _now_listing_select(sections, now):
    """The writer's numbered list. Numbers are the candidate ids, not 1..N."""
    out = []
    for section in ("new", "material", "continuing"):
        for s in sections[section]:
            out.append(f"{s['n']}. {_fmt_source(s, now=now)}")
            latest = s.get("latest_coverage") or []
            if latest:
                out.append("   LATEST COVERAGE AS BACKGROUND (not automatically a new development):")
                for m in latest[:3]:
                    when = _ts_dt(m.get("crawled_at"))
                    age = _age_text(int((now - when).total_seconds())) if when else "unknown"
                    desc = re.sub(r"\s+", " ", (m.get("description") or "")).strip()
                    out.append(
                        f"   - [{age} ago, {m.get('outlet') or 'source'}] "
                        f"{m.get('title') or ''}" + (f" — {desc}" if desc else ""))
    return "\n".join(out)


_NOW_SITUATION_TITLE = f"Situation now · active in the last {NOW_LOOKBACK_H} hours"
_NOW_CHANGE_TITLE = "What changed since the previous update"

_NOW_HEADINGS = {
    "newly discovered": "Newly discovered",
    "new developments": "Newly discovered",
    "new": "Newly discovered",
    "material developments": "Material developments",
    "material development": "Material developments",
    "developments": "Material developments",
    "continuing": _NOW_SITUATION_TITLE,
    "ongoing": _NOW_SITUATION_TITLE,
    _NOW_SITUATION_TITLE.lower(): _NOW_SITUATION_TITLE,
}


def _normalize_now(text, view_name):
    """Canonicalise the Now structure. Returns '' when the writer ignored it.

    A body without one of the three allowed section headings is not served:
    categories are the product's whole claim, so a mislabelled body must fail
    rather than quietly become an undifferentiated list of stories.
    """
    text = _normalize_text(text.strip())
    header = f"## {view_name} — Now"
    lines = text.split("\n")
    out, saw_header = [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## ") and not saw_header:
            out.append(header)
            saw_header = True
            continue
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip().lower().rstrip(":")
            if title in _NOW_HEADINGS:
                out.append(f"### {_NOW_HEADINGS[title]}")
                continue
        if stripped.startswith("- - "):
            stripped = "- " + stripped[4:]
        out.append(stripped)
    if not saw_header:
        out.insert(0, "")
        out.insert(0, header)
    body = "\n".join(out)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if not any(f"### {h}" in body for h in set(_NOW_HEADINGS.values())):
        return ""
    return body


def _now_delta_summary(sections, mode):
    counts = [f"{len(sections[k])} {label}"
              for k, singular, plural in (
                  ("new", "newly discovered story", "newly discovered stories"),
                  ("material", "material development", "material developments"),
                  ("continuing", "ongoing situation", "ongoing situations"))
              for label in ((singular if len(sections[k]) == 1 else plural),)
              if sections[k]]
    if sections["new"] or sections["material"]:
        return " · ".join(counts)
    ongoing = len(sections["continuing"])
    verb = "remains" if ongoing == 1 else "remain"
    if mode.get("mode") == "since":
        return f"No newly discovered or material developments since the previous update. {counts[-1]} {verb} active."
    return f"No priority developments cleared this update's editorial bar. {counts[-1]} {verb} active."


def _frame_now_briefing(text, sections, mode):
    """Add the fixed definition and change outline around normalized writer text.

    These are editorial metadata, not things the writer may improvise. One quiet
    statement covers the whole update; story cards can then explain the current
    situation without pretending that every active story just changed.
    """
    lines = text.splitlines()
    headings = {f"### {title}" for title in _NOW_SECTION_BY_TITLE}
    first = next((i for i, line in enumerate(lines) if line.strip() in headings), None)
    if first is None:
        return text
    intro = (f"**Now** shows significant stories with coverage observed during the last "
             f"{NOW_LOOKBACK_H} hours; it does not imply the underlying events occurred "
             f"during that period. ")
    if mode.get("mode") == "since":
        intro += "**What changed** reports only the verified delta since the previous update."
    else:
        intro += ("**What changed** reports only this as-of update's deterministic editorial "
                  "findings; there is no previous-update change claim.")
    framed = [lines[0], "", intro]
    framed.extend(lines[1:first])
    framed.extend(["", f"### {_NOW_CHANGE_TITLE}", "", _now_delta_summary(sections, mode), ""])
    framed.extend(lines[first:])
    return re.sub(r"\n{3,}", "\n\n", "\n".join(framed)).strip()


_FRESHENING = re.compile(
    r"\b(today|this morning|this afternoon|tonight|just happened|just announced|"
    r"moments ago|breaking|hours ago)\b", re.I)


_NOW_SECTION_BY_TITLE = {
    "Newly discovered": "new",
    "Material developments": "material",
    "Continuing": "continuing",  # legacy stored briefings remain auditable
    _NOW_SITUATION_TITLE: "continuing",
}
_NOW_SECTION_TITLES = {v: k for k, v in _NOW_SECTION_BY_TITLE.items()}


def _now_text_blocks(briefing):
    """Split a normalized Now body into lead/section text blocks.

    Returns ``(lead_blocks, section_blocks, unknown_headings)``. A block is one
    bullet plus its continuation lines, or one paragraph. Continuation lines are
    included deliberately: checking only the first line of a bullet let a
    promotion or a freshening claim hide on the next line.
    """
    lead, sections = [], {k: [] for k in _NOW_SECTION_TITLES}
    unknown = []
    current = lead
    block = None
    saw_header = False
    for raw in (briefing or "").splitlines():
        line = raw.strip()
        if not line:
            block = None
            continue
        if line.startswith("## "):
            if not saw_header:
                saw_header = True
                continue
            unknown.append(line[3:].strip())
            current, block = None, None
            continue
        if line.startswith("#"):
            title = line.lstrip("#").strip().rstrip(":").lower()
            if title == _NOW_CHANGE_TITLE.lower():
                current = lead
                block = None
                continue
            canonical = _NOW_HEADINGS.get(title)
            if not canonical:
                unknown.append(line.lstrip("#").strip())
                current, block = None, None
                continue
            current = sections[_NOW_SECTION_BY_TITLE[canonical]]
            block = None
            continue
        if current is None:
            continue
        if line.startswith("- "):
            block = [line[2:].strip()]
            current.append(block)
        elif block is not None:
            block.append(line)
        else:
            block = [line]
            current.append(block)
    return ([" ".join(b) for b in lead],
            {k: [" ".join(b) for b in v] for k, v in sections.items()},
            unknown)


def _citations(text):
    return sorted({int(n) for n in re.findall(r"\[(\d+)\]", text or "")})


def _standalone_bold_title(text):
    """Leading rich-card title, including a hard-broken title/body block."""
    text = (text or "").strip()
    if not text.startswith("**"):
        return None
    close = text.find("**", 2)
    if close < 0:
        return None
    title = text[:close + 2]
    tail = re.match(r"\s*((?:\[\d+\])+)", text[close + 2:])
    cited_title = title + (tail.group(1) if tail else "")
    return cited_title if _citations(cited_title) else None


def _plain_headline_key(text):
    raw = re.sub(r"\[\d+\]", "", text or "")
    normalized = unicodedata.normalize("NFKC", raw).casefold()
    return " ".join("".join(ch if ch.isalnum() else " " for ch in normalized).split())


def _supplied_headline_keys(story):
    titles = [story.get("title") or ""]
    titles.extend((m.get("title") or "") for m in story.get("latest_coverage") or [])
    return {_plain_headline_key(t) for t in titles if _plain_headline_key(t)}


def temporal_language_flags(briefing, sections):
    """Freshening language applied to an old, newly-discovered story.

    Covers the lead and every line of a multiline bullet. Only stories older
    than 24h are considered: a genuinely new event may legitimately be
    described as happening today. The validator below turns these into a hard
    failure, so a flagged briefing is never stored.
    """
    flags = []
    if not briefing:
        return flags
    old_new = {s["n"]: s.get("temporal", {}).get("first_seen_age_s")
               for s in sections.get("new") or []
               if (s.get("temporal", {}).get("first_seen_age_s") or 0) > 24 * 3600}
    if not old_new:
        return flags
    lead, sec_blocks, _unknown = _now_text_blocks(briefing)
    for where, blocks in (("lead", lead), ("newly discovered", sec_blocks.get("new") or [])):
        for text in blocks:
            hit = _FRESHENING.search(text)
            if not hit:
                continue
            for n in _citations(text):
                if n in old_new:
                    flags.append({"n": n, "phrase": hit.group(1).lower(),
                                  "where": where, "first_seen_age_s": old_new[n]})
    seen, unique = set(), []
    for f in flags:
        key = (f["n"], f["phrase"], f["where"])
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def validate_now_output(briefing, sections):
    """Deterministic section-membership check for a normalized Now body.

    The writer receives the section assignment as structured input, but model
    output is not a guarantee. This enforces it before anything is cached:

      * every bullet/paragraph inside a section may cite only that section's
        story IDs (a known story moved into Newly discovered is an error);
      * the lead may cite selected stories but never an unselected one;
      * unknown section headings and citations to unselected candidates are
        errors, not silently dropped;
      * an old newly-discovered story may not carry freshening language in the
        lead or any part of its bullet.

    Missing selected stories are allowed — the product has no quota. Returns
    ``(errors, flags)``; callers must not store a briefing with errors.
    """
    if not briefing:
        return ["empty briefing"], []
    lead, sec_blocks, unknown = _now_text_blocks(briefing)
    errors = []
    if unknown:
        errors.append("unknown section heading(s): " + ", ".join(unknown[:3]))
    if (briefing or "").count(f"### {_NOW_CHANGE_TITLE}") > 1:
        errors.append("duplicate What changed framing")
    seen_headings = set()
    duplicate_headings = set()
    for line in (briefing or "").splitlines():
        title = line.lstrip("#").strip().rstrip(":").lower()
        canonical = _NOW_HEADINGS.get(title)
        if canonical and canonical in seen_headings:
            duplicate_headings.add(canonical)
        elif canonical:
            seen_headings.add(canonical)
    if duplicate_headings:
        errors.append("duplicate temporal section heading(s): "
                      + ", ".join(sorted(duplicate_headings)[:3]))

    assigned = {}
    for key in _NOW_SECTION_TITLES:
        for s in sections.get(key) or []:
            assigned[s["n"]] = key
    allowed = {k: {s["n"] for s in sections.get(k) or []} for k in _NOW_SECTION_TITLES}

    for text in lead:
        bad = [n for n in _citations(text) if n not in assigned]
        if bad:
            errors.append("lead cites unselected candidate(s): "
                          + ", ".join(f"[{n}]" for n in bad[:4]))

    for key, title in _NOW_SECTION_TITLES.items():
        for text in sec_blocks.get(key) or []:
            cites = _citations(text)
            if not cites:
                errors.append(f"{title}: a text block has no citation")
                continue
            bad = [n for n in cites if n not in allowed[key]]
            for n in bad[:4]:
                if n in assigned:
                    errors.append(
                        f"{title} cites [{n}], which the editor assigned to "
                        f"{_NOW_SECTION_TITLES[assigned[n]]}")
                else:
                    errors.append(f"{title} cites unselected candidate [{n}]")

            # Rich cards may choose a more substantive member headline, but may
            # not invent another story under a valid cluster citation. This is a
            # structural title check, not a demand that analysis paraphrase a
            # particular seed headline word-for-word.
            standalone = _standalone_bold_title(text)
            if standalone:
                owners = _citations(standalone)
                expected = set()
                for n in owners:
                    for story in sections.get(key) or []:
                        if story["n"] == n:
                            expected.update(_supplied_headline_keys(story))
                if _plain_headline_key(standalone) not in expected:
                    errors.append(f"{title}: rich-card title is not a supplied headline")

    if f"### {_NOW_CHANGE_TITLE}" in (briefing or ""):
        # New-format updates must not pass off the old one-line source list as
        # a rich briefing. Legacy stored rows do not carry the fixed framing and
        # remain auditable without this additional presentation requirement.
        required = [story for key in _NOW_SECTION_TITLES
                    for story in sections.get(key) or []][:NOW_PRIORITY_CARDS_MAX]
        titled = set()
        for key in _NOW_SECTION_TITLES:
            for text in sec_blocks.get(key) or []:
                standalone = _standalone_bold_title(text)
                if standalone:
                    titled.update(_citations(standalone))
        for story in required:
            key = assigned.get(story["n"])
            n = story["n"]
            if n not in titled:
                errors.append(f"[{n}] missing a supplied rich-card title and substantive analysis")
                continue
            body_blocks = [text for text in sec_blocks.get(key) or []
                           if n in _citations(text) and not _standalone_bold_title(text)]
            analysis = " ".join(re.sub(r"\[\d+\]|https?://\S+|[*_`]", "", text)
                                for text in body_blocks)
            if not body_blocks or len(analysis.split()) < 40:
                errors.append(f"[{n}] rich card lacks substantive cited analysis")

    flags = temporal_language_flags(briefing, sections)
    for f in flags[:6]:
        errors.append(
            f"{f['where']} uses '{f['phrase']}' for [{f['n']}], an event older than 24h")

    return errors[:10], flags


def _quiet_background(events, verdicts):
    """Up to three known stories for a useful bounded quiet-update brief.

    These are explicitly ongoing context, not new developments. The editor's
    not-news rejects stay excluded; no importance-ranked old story can enter New
    or Material through this path.
    """
    not_news = {v.get("n") for v in (verdicts or []) if v.get("verdict") == "not_news"}
    background = [e for e in events
                  if (e.get("temporal") or {}).get("discovery") == "known"
                  and e.get("n") not in not_news][:NOW_CONTINUING_MAX]
    for e in background:
        e["section"] = "continuing"
        e["editor_reason"] = "Ongoing context; no verified new fact"
    return background


def _quiet_now_briefing(view_name, mode, background=None, now=None, view_id=""):
    if mode["mode"] == "since":
        lead = "No material changes since the previous update."
    else:
        lead = ("No material developments cleared this update's editorial bar. "
                "This is an as-of view, not a complete change log.")
    text = f"## {view_name} — Now\n\n{lead}"
    if background:
        lines = ["", "Ongoing coverage below is context, not a new development.", "", "### Continuing"]
        for s in background:
            title = re.sub(r"\s+", " ", (s.get("title") or "").replace("**", "")).strip()
            if not title:
                continue
            description = re.sub(
                r"\s+", " ", (s.get("description") or "").replace("**", "")).strip()
            if len(description) > 240:
                description = description[:237].rsplit(" ", 1)[0].rstrip() + "…"
            age = _age_text((s.get("temporal") or {}).get("first_seen_age_s"))
            detail = f"{description} " if description else ""
            lines.append(f"- **{title}** — {detail}First seen {age} ago [{s['n']}]")
        text += "\n" + "\n".join(lines)
    else:
        daily_href = "/daily" + (f"?view={quote(view_id)}" if view_id else "")
        text += ("\n\nNo suitable ongoing stories are available for additional context. "
                 f"[Open the Daily Recap archive]({daily_href}).")
    return text


# ---------------------------------------------------------------------------
# Daily Recap: completed UTC day, canonical
# ---------------------------------------------------------------------------

def daily_bounds(recap_date):
    """(start_ts, end_ts, start_dt, end_dt) for a YYYY-MM-DD UTC day.

    Raises ValueError for a malformed date or a day that has not completed.
    """
    try:
        start = datetime.strptime(recap_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise ValueError("Invalid recap date (expected YYYY-MM-DD)") from None
    end = start + timedelta(days=1) - timedelta(seconds=1)
    if end >= datetime.utcnow():
        raise ValueError("Recap date is not a completed UTC day")
    return (int(start.strftime("%Y%m%d000000")), int(end.strftime("%Y%m%d235959")),
            start, end)


def daily_period_label(recap_date):
    _, _, start, end = daily_bounds(recap_date)
    return f"{recap_date} 00:00–23:59 UTC"


def _fetch_daily_events(view_id, recap_date):
    """All candidate events whose coverage activity falls inside the UTC day.

    Bounded at BOTH ends: generation happens later, but the recap must describe
    the requested day, not "24 hours before the worker ran".
    """
    from articles import _window_events

    start_ts, end_ts, _start, _end = daily_bounds(recap_date)
    con = get_db()
    if con is None:
        raise BriefingGenerationError("db_busy", "no database connection available")

    events = []
    view_name, view_desc = "Global News", "All articles from 44K+ sources worldwide"
    try:
        view = find_view(view_id) if view_id else None
        if view:
            view_name = view["name"]
            view_desc = view.get("description", "") or view_desc

        seen = set()
        for c in _window_events(con, view, start_ts, end=end_ts):
            if len(events) >= BRIEFING_CANDIDATE_LIMIT:
                break
            title = (c.get("title") or "").strip()
            if not usable_title(title):
                continue
            key = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:70]
            if key in seen:
                continue
            seen.add(key)
            events.append({
                "title": title,
                "description": (c.get("description") or "")[:BRIEFING_DESC_CHARS],
                "outlet": c.get("outlet_name") or c.get("source"),
                "n_sources": c.get("n_sources", 1),
                "report_label": c.get("report_label"),
                "link": c.get("event_url") or c.get("url"),
                "url": c.get("url"),
                "cluster_id": c.get("cluster_id"),
                "first_seen": c.get("first_seen") or c.get("sort_key"),
                "latest_seen": c.get("latest_seen") or c.get("sort_key"),
            })
        # _window_events day-bounds first_seen to [start_ts, end_ts], so fetch
        # each cluster's real origin timestamp and prior-day members (strictly
        # <= end_ts) to separate genuinely NEW stories, active multi-day
        # progressions, and pure prior-day syndicated CARRYOVER reprints ($0).
        cids = sorted({e["cluster_id"] for e in events if e.get("cluster_id")})
        if cids:
            try:
                ph = ",".join("?" for _ in cids)
                origin_rows = con.execute(
                    f"SELECT cluster_id, first_seen, members_json FROM clusters "
                    f"WHERE cluster_id IN ({ph})",
                    cids,
                ).fetchall()
                origin_map = {r[0]: (r[1], r[2]) for r in origin_rows}
                for e in events:
                    cid = e.get("cluster_id")
                    row = origin_map.get(cid)
                    if not row:
                        continue
                    ofs, mjson = row
                    if ofs and int(ofs) <= end_ts:
                        e["origin_first_seen"] = ofs
                    if ofs and int(ofs) < start_ts:
                        _annotate_daily_carryover(e, mjson, start_ts, end_ts)
            except Exception as exc:
                req_log.debug("daily origin/carryover lookup skipped: %s", exc)
        # Also run deterministic morning-after weekday detection on every candidate
        # (catches e.g. Friday print editions leading with "told NBC News on Thursday").
        for e in events:
            _annotate_prev_weekday_carryover(e, recap_date)
    except BriefingGenerationError:
        raise
    except Exception as e:
        req_log.warning("daily event fetch failed: %s", e)
        raise BriefingGenerationError("event_query_failed", str(e)) from e
    finally:
        try:
            con.close()
        except Exception:
            pass
    _attach_daily_prior_summaries(events, recap_date)
    return events, view_name, view_desc


_CARRYOVER_STOP = frozenset({
    "about", "after", "against", "amid", "before", "being", "between", "could",
    "during", "first", "from", "have", "into", "more", "most", "news", "over",
    "report", "reports", "said", "says", "some", "that", "their", "them",
    "there", "these", "they", "this", "through", "today", "under", "what",
    "when", "where", "which", "while", "will", "with", "would", "christmas",
})


def _carryover_tokens(text):
    return {
        w for w in re.findall(r"[a-z0-9]{4,}", (text or "").lower())
        if w not in _CARRYOVER_STOP
    }


def _annotate_daily_carryover(event, members_json, start_ts, end_ts):
    """Flag prior-day syndicated carryover using only members with crawled_at <= end_ts.

    Never inspects after-midnight coverage (> end_ts). Sets ``carryover``,
    ``prior_peak_label``, and a fallback ``prior_summary`` from the highest-volume
    prior day so the editor and writer never mistake syndicated reprints for a
    new recap-day announcement.
    """
    try:
        members = json.loads(members_json) if isinstance(members_json, str) else (members_json or [])
    except Exception:
        return
    prior, inday = [], []
    prior_by_day = {}
    for m in members:
        if not isinstance(m, dict):
            continue
        try:
            ts = int(m.get("crawled_at") or 0)
        except (TypeError, ValueError):
            continue
        if ts <= 0 or ts > end_ts:
            continue
        if ts < start_ts:
            prior.append(m)
            day = str(ts)[:8]
            prior_by_day.setdefault(day, []).append(m)
        else:
            inday.append(m)
    if len(prior) < 2:
        return

    prior_tokens = set()
    for m in prior:
        prior_tokens |= _carryover_tokens(f"{m.get('title') or ''} {m.get('desc') or ''}")
    if not prior_tokens:
        return

    rep_tokens = _carryover_tokens(f"{event.get('title') or ''} {event.get('description') or ''}")
    rep_novel = (len(rep_tokens - prior_tokens) / len(rep_tokens)) if rep_tokens else 0.0

    inday_tokens = set()
    for m in inday:
        inday_tokens |= _carryover_tokens(f"{m.get('title') or ''} {m.get('desc') or ''}")
    inday_novel = (len(inday_tokens - prior_tokens) / len(inday_tokens)) if inday_tokens else rep_novel

    peak_day, peak_members = max(prior_by_day.items(), key=lambda kv: (len(kv[1]), kv[0]))
    try:
        peak_dt = datetime.strptime(peak_day, "%Y%m%d")
        peak_lbl = f"{peak_dt.strftime('%b')} {peak_dt.day}"
    except ValueError:
        peak_lbl = peak_day

    inday_count = max(len(inday), int(event.get("n_sources") or 1))
    is_carryover = (
        rep_novel < 0.28
        or (len(peak_members) >= inday_count and inday_novel < 0.32)
    )
    event["prior_peak_label"] = f"{peak_lbl} ({len(peak_members)} articles)"
    if is_carryover:
        event["carryover"] = True


def _annotate_prev_weekday_carryover(event, recap_date):
    """Flag morning-after print/syndicated reports anchored strictly to the prior weekday.

    Example: on Friday Dec 25, a lead reading "President Donald Trump told NBC News
    on Thursday that he planned to sign..." without mentioning Friday or Dec 25 is
    next-morning coverage of a Thursday Dec 24 event, not a new Dec 25 action.
    """
    try:
        cur_dt = datetime.strptime(recap_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return
    prev_dt = cur_dt - timedelta(days=1)
    prev_wd = prev_dt.strftime("%A")
    cur_wd = cur_dt.strftime("%A")
    prev_lbl = f"{prev_dt.strftime('%b')} {prev_dt.day}"
    cur_mon_short = cur_dt.strftime("%b")
    cur_mon_full = cur_dt.strftime("%B")
    cur_day = cur_dt.day

    blob = f"{event.get('title') or ''} {event.get('description') or ''}"
    if not blob.strip():
        return
    # Match explicit prior-weekday event anchors ("on Thursday", "Thursday night",
    # "said Thursday", "told ... on Thursday")
    prev_anchor = re.search(
        rf"\b(?:on\s+{prev_wd}|{prev_wd}\s+(?:morning|afternoon|evening|night)|"
        rf"(?:said|announced|reported|confirmed|voted|signed|struck|killed|launched)\s+(?:on\s+)?{prev_wd})\b",
        blob,
        re.IGNORECASE,
    )
    if not prev_anchor:
        return
    # If the same snippet also anchors to today's weekday or explicit calendar date, keep it active.
    cur_anchor = re.search(
        rf"\b(?:{cur_wd}|(?:{cur_mon_short}\.?|{cur_mon_full})\s+{cur_day}\b|\b{cur_day}\s+(?:{cur_mon_short}\.?|{cur_mon_full}))\b",
        blob,
        re.IGNORECASE,
    )
    if cur_anchor:
        return
    event["carryover"] = True
    if not event.get("prior_peak_label"):
        event["prior_peak_label"] = f"{prev_lbl} ({prev_wd} event printed next morning)"
    else:
        event["prior_peak_label"] = f"{event['prior_peak_label']}; lead cites {prev_wd} ({prev_lbl})"


def _attach_daily_prior_summaries(events, recap_date):
    """Cross-check saved SQLite event_day_summaries without ever overriding deterministic carryover.

    Never injects prior-day LLM prose into the writer prompt (which can contradict
    a later-in-the-day development in the current source); only lets an explicit
    ``continued_coverage`` classification reinforce ``carryover=True``.
    """
    cids = [e["cluster_id"] for e in events if e.get("cluster_id") and e.get("origin_first_seen")]
    if not cids:
        return
    try:
        from models import get_user_db
        from pipeline import event_timeline as et
        uc = get_user_db()
        try:
            for e in events:
                cid = e.get("cluster_id")
                if not cid or not e.get("origin_first_seen"):
                    continue
                saved = et.load_saved_day_summaries(uc, cid)
                if not saved:
                    continue
                today_ai = saved.get(recap_date)
                if today_ai and today_ai.get("kind") == "continued_coverage":
                    e["carryover"] = True
        finally:
            uc.close()
    except Exception:
        pass


def _daily_fulltext(selected, recap_date):
    """Look up only picked clusters and close DuckDB before any network I/O."""
    start, end, _, _ = daily_bounds(recap_date)
    picks = [dict(event) for event in selected]
    if any(event.get("cluster_id") for event in picks):
        con = get_db()
        if con is None:
            raise BriefingGenerationError("db_busy", "no database connection available")
        try:
            for event in picks:
                if event.get("cluster_id"):
                    rows = con.execute(
                        "SELECT article_url FROM cluster_members WHERE cluster_id = ? "
                        "AND added_at BETWEEN ? AND ? ORDER BY added_at DESC, article_url LIMIT ?",
                        [event["cluster_id"], start, end, fulltext_fetch.MAX_URLS],
                    ).fetchall()
                    event["latest_coverage"] = [{"url": row[0]} for row in rows]
        except Exception as exc:
            raise BriefingGenerationError("event_query_failed", "daily coverage unavailable") from exc
        finally:
            con.close()
    return fulltext_fetch.enrich(picks)


def _build_daily_prompt(selected, view_name, view_desc, recap_date):
    """Writer prompt for the canonical Daily Recap.

    Pre-groups selected stories into NEW vs STILL DEVELOPING using the server's
    archive-safe temporal classification (true cluster origin_first_seen vs
    recap_date) so the model writes directly to the two-section layout without
    guessing which stories are genuinely new.
    """
    from briefing_evidence import temporal_display, temporal_label

    now = datetime.utcnow()
    _, end_ts, day_start, day_end = daily_bounds(recap_date)
    day_label = f"{day_start.strftime('%b')} {day_start.day}"
    period = daily_period_label(recap_date)
    forecast_rule = (fulltext_fetch.SPECULATION_RULE + " "
                     if any(s.get("bodies") for s in selected) else "")

    new_lines, ongoing_lines = [], []
    for i, s in enumerate(selected):
        ev_calc = dict(s)
        origin_fs = s.get("origin_first_seen") or s.get("first_seen")
        if origin_fs:
            ev_calc["first_seen"] = origin_fs
        if ev_calc.get("latest_seen"):
            try:
                if int(ev_calc["latest_seen"]) > end_ts:
                    ev_calc["latest_seen"] = end_ts
            except (TypeError, ValueError):
                pass
        sec = temporal_label(ev_calc, {}, day_start, now=day_end)
        t_disp = temporal_display(ev_calc, {}, day_start, now=day_end)
        carry_note = ""
        if s.get("carryover"):
            peak = s.get("prior_peak_label") or "an earlier day"
            carry_note = f" [CARRYOVER — {peak}; {day_label} articles are mostly next-morning reprints, NOT a new announcement]"
        elif s.get("prior_peak_label"):
            carry_note = f" [prior coverage peaked {s['prior_peak_label']}]"
        line = (
            f"{s.get('n', i + 1)}. [{t_disp}]{carry_note} {_fmt_source(ev_calc, now=day_end)}"
            + (f"\n   (selected: {s['editor_reason']})" if s.get("editor_reason") else "")
            + fulltext_fetch.prompt_block(s)
        )
        if sec == "BROKE_IN_WINDOW":
            new_lines.append(line)
        else:
            ongoing_lines.append(line)

    source_blocks = []
    if new_lines:
        source_blocks.append(f"NEW ON {day_label.upper()} (broke during this UTC day):\n" + "\n".join(new_lines))
    if ongoing_lines:
        source_blocks.append("STILL DEVELOPING (running before this UTC day, updated during it):\n" + "\n".join(ongoing_lines))
    numbered = "\n\n".join(source_blocks)

    topic = (f'This feed monitors "{view_name}" — {view_desc}. ' if view_name and view_name != "Global News"
             else "")
    return (
        f"You are a sharp, dry-witted news intelligence editor writing a Daily Recap for a "
        f"decision-maker (think The Economist's Espresso desk meets an intelligence brief). "
        f"The recap covers the completed UTC day {period}. It answers: what actually broke on "
        f"{day_label}, what genuinely moved on stories already underway, and why it matters.\n"
        f"CURRENT TIME: {now:%A, %B %d, %Y, %H:%M} UTC. The day is closed; do not describe events "
        f"after 23:59 UTC as part of it.\n"
        f"WORLD ANCHOR: as of the date above, the sitting U.S. president is Donald Trump. Never "
        f"attribute a story to an administration, president, or officeholder the source text does "
        f"not name.\n"
        f"{topic}\n"
        f"VOICE, TEMPORAL HONESTY & GROUNDING:\n"
        f"- Facts stay bone-dry, concrete, and strictly grounded in the numbered sources. Never "
        f"invent motives, reactions, or unstated facts.\n"
        f"- CARRYOVER RULE: if a source is tagged [CARRYOVER] or carries a '(already happened "
        f"earlier)' note with no new {day_label} event, NEVER lead the executive summary with it "
        f"and NEVER invent a 'reiteration' or 'confirmed again'. State plainly that coverage "
        f"continued on the earlier day's development (or skip it if stronger stories exist).\n"
        f"- Put your dry wit in the framing and 'why it matters' — sharp, understated contrast "
        f"grounded in facts. Example of the right register: instead of 'highlighting ongoing "
        f"market tensions despite the rate cut', write 'the central bank cut rates on the same "
        f"afternoon long-term bond yields climbed anyway'; instead of 'raising concerns over "
        f"commuter disruption', write 'the transit strike emptied rail platforms while surge "
        f"fares tripled across town'. Never copy these examples — apply the same understated "
        f"sharpness to today's actual stories. No exclamation marks, no puns.\n"
        f"- Hard ban on AI filler: never use 'underscoring', 'underscores', 'highlighting', "
        f"'signaling', 'raising concerns', 'stark reminder', 'could reshape', or 'broader "
        f"implications'. Name specifically who loses leverage, money, time, or safety.\n\n"
        f"Write exactly this shape:\n"
        f"## {view_name} — Daily Recap, {recap_date}\n\n"
        f"A 3-4 sentence executive summary leading with the single most consequential geopolitical, "
        f"economic, security, policy, infrastructure, or public-safety story that actually "
        f"happened or escalated on {day_label} (never a [CARRYOVER] reprint, and never sports, "
        f"celebrity, or entertainment even if listed first). Cite every factual sentence with [n].\n\n"
        f"**Desk note:** (Optional — include ONLY if two stories form a real contrast, irony, or "
        f"throughline worth noting in 1-2 crisp, understated sentences, cited with [n]. Skip if forced.)\n\n"
        f"### New on {day_label}\n"
        f"'- ' bullets for stories from the NEW ON {day_label.upper()} group (omit this section "
        f"if that group is empty). Format each EXACTLY as: `- **Short bold label** — 1-2 crisp "
        f"sentences [n].` Keep the ' — ' OUTSIDE the bold markers. Do NOT write [NEW] or "
        f"[ONGOING] tags yourself — the server stamps badges automatically.\n\n"
        f"### Still developing\n"
        f"'- ' bullets for stories from the STILL DEVELOPING group (omit this section if that "
        f"group is empty). Format each EXACTLY as: `- **Short bold label** — 1-2 crisp sentences "
        f"[n].` Lead with what moved on {day_label} (or note honestly if coverage is continuing "
        f"from an earlier date's event).\n\n"
        f"**What to watch:** 2-3 sentences on concrete signals that would confirm or break these "
        f"developments next.\n\n"
        f"CITATIONS: cite every factual sentence with ASCII square brackets matching the numbered "
        f"list below ('[3]' or '[3][7]'). Use only numbers from the list; never write URLs.\n"
        f"TIME RULES: every date, weekday and time you write must be inside {recap_date} UTC or "
        f"explicitly marked as earlier context. Never write 'today', 'yesterday', 'this morning' "
        f"or 'last 24 hours' — the reader may open this archive weeks later. Use the concrete date.\n"
        f"{_CERTAINTY_RULE}{forecast_rule}Use markdown.\n\n"
        f"Numbered sources:\n{numbered}"
    )


def _normalize_daily(text, view_name, recap_date):
    text = _normalize_text(text.strip())
    header = f"## {view_name} — Daily Recap, {recap_date}"
    lines = text.split("\n")
    out, saw = [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## ") and not saw:
            out.append(header)
            saw = True
            continue
        if stripped.startswith("- - "):
            stripped = "- " + stripped[4:]
        if stripped.startswith("- "):
            # Move a trailing dash out of bold labels: "- **Foo —** Bar" -> "- **Foo** — Bar"
            stripped = re.sub(r"^(-\s+)\*\*([^*\n]+?)\s*[—–\-]\*\*\s*", r"\1**\2** — ", stripped)
        out.append(stripped)
    if not saw:
        out.insert(0, "")
        out.insert(0, header)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# ---------------------------------------------------------------------------
# Story threads — persistent per-view storylines so briefings can continue
# ("day 4 of…") instead of restarting. Maintained by a small follow-up LLM
# call after each generation; failures never affect the briefing itself.
# ---------------------------------------------------------------------------

THREADS_MAX = 8
THREADS_STALE_DAYS = 7


def thread_key(cache_key: str) -> str:
    """view_id from a briefing cache key.

    Threads belong to a topic, not a product or a time window: a story is
    'day 4 of' the same story whether you are reading Now, a legacy window
    briefing, or a Daily Recap. Product prefixes must be stripped explicitly —
    splitting on the first ':' would return 'now' for 'now:europe' and silently
    give every view one shared thread list.
    """
    if cache_key.startswith(f"{PRODUCT_NOW}:"):
        return cache_key[len(PRODUCT_NOW) + 1:]
    if cache_key.startswith(f"{PRODUCT_DAILY}:"):
        rest = cache_key[len(PRODUCT_DAILY) + 1:]
        return rest.rsplit(":", 1)[0] if ":" in rest else rest
    return cache_key.split(":", 1)[0] if ":" in cache_key else cache_key


def get_threads(cache_key: str) -> list[dict]:
    """Load active story threads for a view. Never raises."""
    try:
        from models import get_user_db
        con = get_user_db()
        row = con.execute(
            "SELECT threads_json FROM briefing_threads WHERE view_id = ?",
            (thread_key(cache_key),),
        ).fetchone()
        con.close()
        if row and row["threads_json"]:
            threads = json.loads(row["threads_json"])
            return threads if isinstance(threads, list) else []
    except Exception:
        req_log.debug("thread load failed for %s", cache_key, exc_info=True)
    return []


# A thread list is per-VIEW, so the six windows of one view would otherwise each
# pay for the same update. Rate-limit per view, and on prewarm only bother for
# views a human has actually opened recently — the same demand signal
# prewarm_briefings.py uses to decide what to warm at all.
THREAD_MIN_INTERVAL_S = 3 * 3600
THREAD_DEMAND_DAYS = 30


def should_update_threads(cache_key: str, trigger: str) -> bool:
    """Whether this generation should pay for a thread update. Never raises."""
    view_id = thread_key(cache_key)
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT (julianday('now') - julianday(updated_at)) * 86400.0 AS age "
                "FROM briefing_threads WHERE view_id = ?", (view_id,)
            ).fetchone()
            if row and row["age"] is not None and row["age"] < THREAD_MIN_INTERVAL_S:
                return False
            if trigger != "prewarm":
                return True   # a human is reading this one; always keep it current
            seen = con.execute(
                "SELECT 1 FROM briefing_history WHERE trigger = 'visit' AND view_id = ? "
                "AND generated_at >= date('now', ?) LIMIT 1",
                (view_id, f"-{THREAD_DEMAND_DAYS} day"),
            ).fetchone()
            return bool(seen)
        finally:
            con.close()
    except Exception:
        req_log.debug("thread gate check failed for %s", view_id, exc_info=True)
        return trigger != "prewarm"


def _update_threads(cache_key: str, old_threads: list[dict], briefing_text: str):
    if not _get_openrouter_key():
        return
    today = datetime.utcnow().strftime("%Y-%m-%d")
    prompt = (
        f"You maintain a compact list of ongoing news story threads for a briefing "
        f"service. Today is {today}.\n\n"
        f"CURRENT THREADS (JSON):\n{json.dumps(old_threads, indent=None)}\n\n"
        f"LATEST BRIEFING:\n{re.sub(r'\[\d+\]', '', briefing_text)[:3000]}\n\n"
        f"Update the thread list:\n"
        f"- For threads the briefing progressed: advance 'last_update' to today and rewrite "
        f"'summary' (<=25 words, the latest development).\n"
        f"- ADD a new thread (first_seen = today) only for a story that is genuinely likely to "
        f"produce follow-up news AND is substantial enough to be worth tracking: conflicts, "
        f"disasters, investigations, elections, policy fights, market-moving events. Prefer "
        f"stories carried by several outlets. A one-off human-interest item, a celebrity rumour "
        f"or a lottery result is NOT a thread. Adding nothing is a perfectly good outcome.\n"
        f"- Set status='resolved' for concluded stories; DROP resolved threads and threads "
        f"with no update in the last {THREADS_STALE_DAYS} days.\n"
        f"- Keep at most {THREADS_MAX} threads, most significant first.\n\n"
        f"Output ONLY a JSON array (no prose, no code fence). Each element: "
        f'{{"slug": "kebab-case-id", "title": "...", "first_seen": "YYYY-MM-DD", '
        f'"last_update": "YYYY-MM-DD", "summary": "...", "status": "active"}}. '
        f"Preserve 'slug' and 'first_seen' of existing threads exactly."
    )
    t0 = time.monotonic()
    text, usage = _chat(
        prompt,
        max_tokens=EDITOR_MAX_TOKENS,
        temperature=0.1,
        reasoning_effort="low",
    )
    threads = _json_array(text)
    threads = [t for t in threads if isinstance(t, dict) and t.get("title")][:THREADS_MAX]

    from models import get_user_db
    con = get_user_db()
    con.execute(
        "INSERT OR REPLACE INTO briefing_threads (view_id, threads_json, updated_at) "
        "VALUES (?, ?, datetime('now'))",
        (thread_key(cache_key), json.dumps(threads)),
    )
    con.commit()
    con.close()

    lf = _get_langfuse()
    if lf:
        try:
            with lf.start_as_current_observation(
                name="gdelt-thread-update", as_type="generation", model=BRIEFING_MODEL,
                input=f"[{cache_key}] {len(old_threads)} threads in",
                output=json.dumps(threads),
                metadata={"latency_s": round(time.monotonic() - t0, 2)},
            ) as gen:
                gen.update(usage_details={
                    "input": usage.get("prompt_tokens"),
                    "output": usage.get("completion_tokens"),
                    "total": usage.get("total_tokens"),
                })
        except Exception:
            req_log.debug("Langfuse thread-update trace failed", exc_info=True)


def update_threads_async(cache_key: str, old_threads: list[dict], briefing_text: str):
    """Fire-and-forget thread maintenance after a briefing is generated.
    Any failure leaves the previous threads untouched."""
    def _run():
        try:
            _update_threads(cache_key, old_threads, briefing_text)
        except Exception as e:
            req_log.warning("thread update failed for %s: %s", cache_key, e)
    t = threading.Thread(target=_run, daemon=True)
    t.start()
