"""Temporal selection gates for the Now product (2026-11-25 redesign).

The product's integrity rests on three deterministic claims:

  * "newly discovered" means first_seen after the previous successful Now;
  * "material development" needs a new fact plus evidence from coverage newer
    than that baseline — recirculated copies never qualify;
  * an editor failure cannot promote an old cluster into either section.

These tests exercise the selection layer directly (no DuckDB, no network) and
the route layer with a temp SQLite store. Nothing here calls a model: `_chat`
is scripted or made to fail.

Run:  .venv\\Scripts\\python.exe -m pytest tests\\test_briefing_now.py -v
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import briefing  # noqa: E402
import models  # noqa: E402
from routes import api_briefing as route  # noqa: E402
from routes import pages  # noqa: E402

NOW = datetime(2026, 11, 24, 18, 0, 0)


def ts(dt):
    return int(dt.strftime("%Y%m%d%H%M%S"))


def mk(n, title, first, latest, new=(), cid=None, n_sources=1):
    """One candidate shaped exactly like _fetch_now_events produces."""
    return {
        "n": n, "title": title, "description": "one-line summary",
        "outlet": f"outlet{n}", "n_sources": n_sources,
        "link": f"https://example.test/story/{n}",
        "url": f"https://example.test/story/{n}",
        "cluster_id": cid or f"c{n}",
        "first_seen": ts(first), "latest_seen": ts(latest),
        "new_coverage": [
            {"url": url, "title": t, "outlet": "wire", "crawled_at": ts(c)}
            for url, t, c in new
        ],
    }


def scripted(*verdicts):
    """A fake gateway that returns a fixed editor verdict array."""
    body = json.dumps(list(verdicts))

    def _chat(prompt, **kwargs):
        return body, {}

    return _chat


def choose(events, baseline=NOW - timedelta(hours=3), mode=None):
    mode = mode or briefing.classify_now(events, baseline, now=NOW)
    return briefing._select_now(events, "Global News", "", mode, None, now=NOW)


# ---------------------------------------------------------------------------
# 1. A three-day-old cluster with one new copy of the same story
# ---------------------------------------------------------------------------

def test_recirculated_old_cluster_is_not_new_and_not_material(monkeypatch):
    old = mk(1, "Port workers strike continues",
             NOW - timedelta(days=3), NOW - timedelta(minutes=10),
             new=[("https://copy.test/1", "Port workers strike continues",
                   NOW - timedelta(minutes=10))])
    mode = briefing.classify_now([old], NOW - timedelta(hours=3), now=NOW)
    assert mode["mode"] == "since"
    assert old["temporal"]["discovery"] == "known"

    # A correct editor declines to call it a development.
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "continuing", "reason": "still running"}))
    sections, _, meta = choose([old], mode=mode)
    assert sections["new"] == [] and sections["material"] == []
    assert [s["n"] for s in sections["continuing"]] == [1]
    assert meta["fell_back"] is False

    # Even if it tries, the server refuses the fresher category.
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "new", "reason": "looks fresh"}))
    sections, _, meta = choose([old], mode=mode)
    assert sections["new"] == []
    assert meta["rejected"][0]["wanted"] == "new"
    assert "status=known" in meta["rejected"][0]["why"]

    # Material without evidence is refused too.
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "material", "reason": "moved on",
         "new_fact": "Talks resumed."}))
    sections, _, meta = choose([old], mode=mode)
    assert sections["material"] == []
    assert "no supported new fact/evidence" in meta["rejected"][0]["why"]


# ---------------------------------------------------------------------------
# 2. The same old cluster, this time with a genuine new fact
# ---------------------------------------------------------------------------

def test_old_cluster_with_a_real_new_fact_is_a_material_development(monkeypatch):
    old = mk(2, "Border talks resume",
             NOW - timedelta(days=3), NOW - timedelta(minutes=20),
             new=[("https://agency.test/signed",
                   "Ministers sign border agreement", NOW - timedelta(minutes=25))])
    mode = briefing.classify_now([old], NOW - timedelta(hours=3), now=NOW)
    assert old["temporal"]["discovery"] == "known"
    assert old["temporal"]["new_coverage_count"] == 1

    monkeypatch.setattr(briefing, "_chat", scripted({
        "n": 1, "verdict": "material", "reason": "agreement signed",
        "new_fact": "The two governments signed a border agreement.",
        "evidence": [1],
    }))
    sections, _, meta = choose([old], mode=mode)

    assert [s["n"] for s in sections["material"]] == [1]
    assert sections["material"][0]["evidence_urls"] == ["https://agency.test/signed"]
    assert sections["material"][0]["new_fact"].startswith("The two governments")
    assert meta["rejected"] == []

    prompt = briefing._build_now_prompt(sections, "Global News", "", mode, NOW)
    assert "https://agency.test/signed" in prompt
    assert "NEW FACT: The two governments signed a border agreement." in prompt
    assert "### Material developments" in prompt


# ---------------------------------------------------------------------------
# 3. Newly discovered cluster describing an old event
# ---------------------------------------------------------------------------

def test_newly_discovered_old_event_is_new_but_never_called_just_happened(monkeypatch):
    found = mk(3, "Report from the 2023 flood resurfaces",
               NOW - timedelta(minutes=40), NOW - timedelta(minutes=5))
    mode = briefing.classify_now([found], NOW - timedelta(hours=3), now=NOW)
    assert found["temporal"]["discovery"] == "new"

    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "new", "reason": "not seen before"}))
    sections, _, _ = choose([found], mode=mode)
    assert [s["n"] for s in sections["new"]] == [1]

    prompt = briefing._build_now_prompt(sections, "Global News", "", mode, NOW)
    assert "The event itself may be days old" in prompt
    assert "never say or imply the event just happened" in prompt
    assert "### Newly discovered" in prompt
    # The writer is told the first-seen age so it can state the event's age.
    assert "first seen 40m ago" in prompt


# ---------------------------------------------------------------------------
# 4. Additional syndicated copies alone
# ---------------------------------------------------------------------------

def test_additional_syndicated_copies_do_not_make_a_material_development(monkeypatch):
    title = "Port workers strike continues"
    old = mk(4, title, NOW - timedelta(days=2), NOW - timedelta(minutes=5),
             new=[(f"https://copy.test/{i}", title, NOW - timedelta(minutes=10))
                  for i in range(3)])
    mode = briefing.classify_now([old], NOW - timedelta(hours=3), now=NOW)

    monkeypatch.setattr(briefing, "_chat", scripted({
        "n": 1, "verdict": "material", "reason": "more outlets",
        "new_fact": "The strike continues.", "evidence": [1, 2],
    }))
    sections, _, meta = choose([old], mode=mode)
    assert sections["material"] == []
    assert any("syndicated copies" in r["why"] for r in meta["rejected"])


# ---------------------------------------------------------------------------
# 5. A quiet update: bounded rich context, empty fallback writer-free
# ---------------------------------------------------------------------------

@pytest.fixture
def users_db(tmp_path, monkeypatch):
    path = tmp_path / "users.db"

    def connect():
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        return con

    con = connect()
    con.executescript("""
        CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, briefing TEXT,
          article_count INTEGER, generated_at TEXT, sources_json TEXT, meta_json TEXT,
          product TEXT NOT NULL DEFAULT 'window', recap_date TEXT);
        CREATE TABLE briefing_history (id INTEGER PRIMARY KEY AUTOINCREMENT,
          cache_key TEXT NOT NULL, view_id TEXT NOT NULL, hours INTEGER NOT NULL,
          generated_at TEXT NOT NULL, briefing TEXT NOT NULL, article_count INTEGER,
          sources_json TEXT, meta_json TEXT, trigger TEXT NOT NULL DEFAULT 'visit',
          product TEXT NOT NULL DEFAULT 'window', recap_date TEXT);
        CREATE TABLE briefing_threads (view_id TEXT PRIMARY KEY, threads_json TEXT,
          updated_at TEXT);
        CREATE TABLE briefing_now_state (view_id TEXT PRIMARY KEY,
          last_attempt_at TEXT, last_attempt_outcome TEXT, last_attempt_trigger TEXT,
          last_attempt_detail TEXT, last_success_at TEXT,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          failure_count INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE daily_recap_state (view_id TEXT NOT NULL, recap_date TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'pending', cache_key TEXT NOT NULL,
          claimed_at TEXT, completed_at TEXT, last_attempt_at TEXT,
          last_attempt_outcome TEXT, last_attempt_detail TEXT,
          attempts INTEGER NOT NULL DEFAULT 0,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (view_id, recap_date));
        CREATE UNIQUE INDEX ux_bh_daily ON briefing_history(view_id, recap_date)
          WHERE product = 'daily';
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(models, "get_user_db", connect)
    monkeypatch.setattr(route, "get_threads", lambda key: [])
    monkeypatch.setattr(route, "should_update_threads", lambda *a: False)
    return path


def test_a_quiet_update_gets_one_bounded_rich_writer_call(users_db, monkeypatch):
    events = [
        mk(1, "Ongoing budget dispute", NOW - timedelta(days=4), NOW - timedelta(minutes=5)),
        mk(2, "Standing drought conditions", NOW - timedelta(days=2), NOW - timedelta(minutes=8)),
    ]
    events[0]["latest_coverage"] = [{
        "url": "https://example.test/story/1/latest", "title": "Budget negotiators remain divided",
        "outlet": "wire", "crawled_at": 0, "description": "Detailed fiscal context."
    }]
    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: (events, "Global News", ""))
    observed = (datetime.utcnow() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(route, "previous_now", lambda view_id: {
        "briefing": "old text", "generated_at": "2026-11-24 15:00:00",
        "sources": [], "meta": {"candidate_observed_at": observed}})
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "passed", "reason": "nothing new"},
        {"n": 2, "verdict": "not_news", "reason": "evergreen"}))
    calls = []

    def rich_writer(*args, **kwargs):
        calls.append(kwargs["prompt"])
        return ("## Global News — Now\n\n### Continuing\n"
                "**Budget negotiators remain divided [1]**\n\n"
                "Negotiators remain divided over the central appropriations measures, "
                "leaving the broader fiscal dispute unresolved [1].\n\n"
                "**Since previous Now:** no verified new fact emerged from the latest coverage [1].\n\n"
                "**Why it remains relevant:** the impasse still shapes agency planning and funding "
                "decisions even though recirculated reports do not establish a development [1].\n\n"
                "First seen 4d ago · latest coverage 5m ago · 1 source [1]")

    monkeypatch.setattr(route, "_generate_briefing", rich_writer)

    text, sources, generated_at, meta = route._generate_now("", "prewarm")

    assert len(calls) == 1
    assert "120-180 words" in calls[0]
    assert "VERBATIM" in calls[0]
    assert "Do not rewrite it, use a different story" in calls[0]
    assert "no vote counts, dates, actors, locations" in calls[0]
    assert "Budget negotiators remain divided" in calls[0]
    assert "Detailed fiscal context" in calls[0]
    assert meta["quiet"] is True
    assert meta["prompt"] is not None
    assert meta["counts"] == {"new": 0, "material": 0, "continuing": 1}
    assert text.startswith("## Global News — Now")
    assert "**Now** shows significant stories" in text
    assert "### What changed since the previous update" in text
    assert "No newly discovered or material developments" in text
    assert "1 ongoing situation remains active" in text
    assert "### Situation now · active in the last 72 hours" in text
    assert "Budget negotiators remain divided" in text
    assert "Why it remains relevant" in text
    assert "UTC" not in text
    assert "Standing drought conditions" not in text
    assert sources[0]["chosen"] is True and sources[0]["section"] == "continuing"
    assert sources[0]["description"] == "one-line summary"
    assert sources[0]["latest_coverage"][0]["title"] == "Budget negotiators remain divided"
    assert sources[1]["chosen"] is False
    assert generated_at


# ---------------------------------------------------------------------------
# 8. Views never share a Now baseline or cache
# ---------------------------------------------------------------------------

def test_views_do_not_share_now_baselines_or_cached_briefings(users_db):
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES (?,?,?,?,?,?, 'now')",
                ("now:europe", "EUROPE TEXT", 1, "2026-11-24 17:40:00", "[]", "{}"))
    con.commit()
    con.close()

    assert briefing.previous_now("europe")["briefing"] == "EUROPE TEXT"
    assert briefing.previous_now("asia") is None
    assert briefing.previous_now("") is None

    eu = mk(1, "EU story", NOW - timedelta(hours=1), NOW - timedelta(minutes=5))
    asia = mk(1, "Asia story", NOW - timedelta(hours=1), NOW - timedelta(minutes=5))
    eu_mode = briefing.classify_now([eu], datetime(2026, 11, 24, 17, 40, 0), now=NOW)
    asia_mode = briefing.classify_now([asia], None, now=NOW)
    assert eu_mode["mode"] == "since" and eu["temporal"]["discovery"] == "known"
    assert asia_mode["mode"] == "asof" and asia["temporal"]["discovery"] == "new"


# ---------------------------------------------------------------------------
# 12. Editor failure cannot bypass the temporal gates
# ---------------------------------------------------------------------------

def test_editor_failure_falls_back_only_to_newly_discovered(monkeypatch):
    new = mk(1, "Newly reported cabinet reshuffle",
             NOW - timedelta(minutes=50), NOW - timedelta(minutes=5))
    old = mk(2, "Three-day-old standoff", NOW - timedelta(days=3), NOW - timedelta(minutes=20),
             new=[("https://wire.test/x", "Standoff continues", NOW - timedelta(minutes=25))])
    events = [new, old]
    mode = briefing.classify_now(events, NOW - timedelta(hours=3), now=NOW)

    def boom(prompt, **kwargs):
        raise RuntimeError("gateway 503")

    monkeypatch.setattr(briefing, "_chat", boom)
    sections, verdicts, meta = choose(events, mode=mode)

    assert meta["fell_back"] is True
    assert [s["n"] for s in sections["new"]] == [1]
    assert sections["material"] == [] and sections["continuing"] == []
    assert verdicts == []


def test_editor_failure_never_writes_an_old_story_into_the_briefing(users_db, monkeypatch):
    # _generate_now uses the real clock, so route-level fixtures are relative to it.
    real_now = datetime.utcnow()
    new = mk(1, "Newly reported cabinet reshuffle",
             real_now - timedelta(minutes=50), real_now - timedelta(minutes=5))
    old = mk(2, "Three-day-old standoff",
             real_now - timedelta(days=3), real_now - timedelta(minutes=20))
    events = [new, old]
    seen = {}

    def boom(prompt, **kwargs):
        raise RuntimeError("gateway 503")

    def writer(sources, view_name, view_desc, hours, prev=None, threads=None, prompt=None):
        seen["titles"] = [s["title"] for s in sources]
        return "## Global News — Now\n\n" + _rich_card("Newly reported cabinet reshuffle", 1)

    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: (events, "Global News", ""))
    monkeypatch.setattr(route, "previous_now", lambda view_id: {
        "briefing": "old", "generated_at": "2026-11-24 15:00:00",
        "sources": [],
        "meta": {"candidate_observed_at":
                 (real_now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")}})
    monkeypatch.setattr(briefing, "_chat", boom)   # used inside _select_now
    monkeypatch.setattr(route, "_generate_briefing", writer)

    text, sources, _generated, meta = route._generate_now("", "prewarm")
    assert seen["titles"] == ["Newly reported cabinet reshuffle"]
    assert "Three-day-old standoff" not in text
    assert meta["editor_selection"]["fell_back"] is True


# ---------------------------------------------------------------------------
# 13. A stale or missing baseline must not claim completeness
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("age_h, mode_name, comprehensive", [
    (None, "asof", False),
    (100, "asof", False),      # older than the 72h candidate pool
    (30, "since", False),      # covered, but too old to call complete
    (5, "since", True),
])
def test_baseline_age_controls_the_change_claim(age_h, mode_name, comprehensive):
    baseline = None if age_h is None else NOW - timedelta(hours=age_h)
    event = mk(1, "Something", NOW - timedelta(days=4), NOW - timedelta(minutes=5))
    mode = briefing.classify_now([event], baseline, now=NOW)

    assert mode["mode"] == mode_name
    assert mode["comprehensive"] is comprehensive

    prompt = briefing._build_now_prompt(
        {"new": [], "material": [], "continuing": [event]}, "Global News", "", mode, NOW)
    if mode_name == "asof":
        assert "There is no usable previous Now briefing" in prompt
        assert "Changes since" not in prompt
    else:
        assert mode["baseline_at"] in prompt
        if comprehensive:
            assert "coverage since then is complete" in prompt
        else:
            assert "not a complete change log" in prompt


def test_quiet_text_never_claims_a_delta_in_asof_mode():
    mode = briefing.classify_now([], None, now=NOW)
    text = briefing._quiet_now_briefing("Global News", mode)
    assert "as-of view, not a complete change log" in text
    assert "No material changes since" not in text


def test_quiet_without_ongoing_items_is_compact_and_links_to_daily():
    mode = briefing.classify_now([], None, now=NOW)
    text = briefing._quiet_now_briefing("AI Sector", mode, view_id="ai-sector")

    assert "No suitable ongoing stories" in text
    assert "[Open the Daily Recap archive](/daily?view=ai-sector)" in text
    assert "### Continuing" not in text
    assert "UTC" not in text
    html = pages._render_briefing_markdown(text, [])
    assert '<a href="/daily?view=ai-sector">Open the Daily Recap archive</a>' in html


def test_empty_quiet_state_still_skips_the_writer(users_db, monkeypatch):
    real_now = datetime.utcnow()
    item = mk(1, "Evergreen explainer", real_now - timedelta(days=2),
              real_now - timedelta(minutes=5))
    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: ([item], "AI Sector", ""))
    monkeypatch.setattr(route, "previous_now", lambda view_id: {
        "briefing": "old", "generated_at": real_now.strftime("%Y-%m-%d %H:%M:%S"),
        "sources": [], "meta": {"candidate_observed_at":
                                (real_now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")}})
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "not_news", "reason": "evergreen"}))

    def no_writer(*args, **kwargs):
        raise AssertionError("an empty quiet state has nothing useful for the writer")

    monkeypatch.setattr(route, "_generate_briefing", no_writer)
    text, sources, _generated, meta = route._generate_now("ai-sector", "prewarm")

    assert meta["quiet"] is True and meta["prompt"] is None
    assert "No suitable ongoing stories" in text
    assert "### What changed" not in text
    assert sources[0]["chosen"] is False


# ---------------------------------------------------------------------------
# Caps: no fill-to-N, continuing capped, total capped
# ---------------------------------------------------------------------------

def test_section_caps_are_enforced_without_filling(monkeypatch):
    # 12 newly discovered + 5 known candidates; the editor picks everything.
    now_events = [mk(i, f"New story {i}", NOW - timedelta(minutes=60 - i),
                     NOW - timedelta(minutes=2))
                  for i in range(1, 13)]
    known = [mk(100 + i, f"Tracked story {i}", NOW - timedelta(days=4),
                NOW - timedelta(minutes=10)) for i in range(1, 6)]
    events = now_events + known
    mode = briefing.classify_now(events, NOW - timedelta(hours=3), now=NOW)

    # _select_now numbers candidates by position (1..N), not by the mk helper's n.
    verdicts = [{"n": i + 1, "verdict": "new", "reason": "new"}
                for i in range(len(now_events))]
    verdicts += [{"n": len(now_events) + i + 1, "verdict": "continuing", "reason": "tracked"}
                 for i in range(len(known))]
    monkeypatch.setattr(briefing, "_chat", scripted(*verdicts))
    sections, _, meta = choose(events, mode=mode)

    assert len(sections["new"]) <= briefing.NOW_MAX_ITEMS
    assert len(sections["continuing"]) == briefing.NOW_CONTINUING_MAX
    assert len(sections["new"]) + len(sections["material"]) <= briefing.NOW_MAX_ITEMS
    assert meta["counts"]["continuing"] == briefing.NOW_CONTINUING_MAX


# ---------------------------------------------------------------------------
# Wording safeguard: an old event may not be written as if it happened today
# ---------------------------------------------------------------------------

def test_freshening_language_on_an_old_newly_discovered_story_is_flagged(monkeypatch):
    old = mk(1, "Report from the 2023 flood resurfaces",
             NOW - timedelta(hours=48), NOW - timedelta(minutes=10))
    # A 60-hour-old baseline (inside the 72h pool) makes this 48-hour-old story
    # newly discovered — old enough to trip the wording check.
    mode = briefing.classify_now([old], NOW - timedelta(hours=60), now=NOW)
    assert old["temporal"]["discovery"] == "new"
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "new", "reason": "not seen before"}))
    sections, _, _ = choose([old], mode=mode)

    text = ("## Global News — Now\n\n### Newly discovered\n"
            "- **Flood report:** the flood happened today, officials said [1].")
    flags = briefing.temporal_language_flags(text, sections)
    assert flags and flags[0]["n"] == 1 and flags[0]["phrase"] == "today"

    # A story genuinely seen for the first time within 24h is not flagged.
    fresh = mk(2, "Ministers sign agreement", NOW - timedelta(minutes=50),
               NOW - timedelta(minutes=5))
    mode2 = briefing.classify_now([fresh], NOW - timedelta(hours=3), now=NOW)
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "new", "reason": "not seen before"}))
    sections2, _, _ = choose([fresh], mode=mode2)
    assert briefing.temporal_language_flags(
        "### Newly discovered\n- **Agreement:** ministers signed it today [2].",
        sections2) == []


# ---------------------------------------------------------------------------
# Structure normalisation: categories are the product's claim
# ---------------------------------------------------------------------------

def test_normalize_now_canonicalises_headings_and_rejects_an_unlabelled_body():
    body = ("## Global News — Last 3 Hours\n\nLead [1].\n\n"
            "## New developments\n- **A:** b [1]\n\n"
            "## Ongoing\n- **C:** d [2]\n")
    out = briefing._normalize_now(body, "Global News")
    assert out.startswith("## Global News — Now")
    assert "### Newly discovered" in out
    assert "### Situation now · active in the last 72 hours" in out
    assert "## New developments" not in out

    # No temporal category at all: not servable, so the caller keeps the old one.
    assert briefing._normalize_now("## Global News — Now\n\nJust a paragraph [1].", "Global News") == ""


def test_citation_cleanup_preserves_paragraph_boundaries():
    body = ("## Global News — Now\n\n### Newly discovered\n"
            "**New report [1]**\n\nFirst supporting paragraph [1].\n\n"
            "Second supporting paragraph [1].\n")
    normalized = briefing._normalize_now(body, "Global News")
    _lead, blocks, unknown = briefing._now_text_blocks(normalized)

    assert unknown == []
    assert len(blocks["new"]) == 3
    assert "\n\nFirst supporting paragraph" in normalized


def test_frame_separates_verified_delta_from_current_situation():
    sections = {
        "new": [_sec(1, "New report", 600, "new", "new")], "material": [],
        "continuing": [_sec(2, "Long strike", 4 * 86400, "continuing")],
    }
    normalized = briefing._normalize_now(
        "## Global News — Now\n\n" + _rich_card("New report", 1) + "\n\n" +
        _rich_card("Long strike", 2, "continuing"), "Global News")
    text = briefing._frame_now_briefing(normalized, sections, {"mode": "since"})

    assert text.index("**Now** shows") < text.index("### What changed") < text.index(
        "### Newly discovered") < text.index("### Situation now")
    assert "1 newly discovered story · 1 ongoing situation" in text
    assert briefing.validate_now_output(text, sections)[0] == []


def test_asof_frame_does_not_invent_a_previous_update_claim():
    sections = {"new": [], "material": [],
                "continuing": [_sec(1, "Tracked issue", 4 * 86400, "continuing")]}
    normalized = briefing._normalize_now(
        "## Global News — Now\n\n### Continuing\n- **Issue:** continuing [1]", "Global News")
    text = briefing._frame_now_briefing(normalized, sections, {"mode": "asof"})

    assert "there is no previous-update change claim" in text
    assert "verified delta since the previous update" not in text
    assert "No priority developments" in text


def test_normalize_daily_pins_the_canonical_dated_header():
    out = briefing._normalize_daily("## Whatever\n\nA day [1].", "Europe", "2026-11-20")
    assert out.startswith("## Europe — Daily Recap, 2026-11-20")


# ---------------------------------------------------------------------------
# Baseline = the previous CANDIDATE CUTOFF, not its completion time
# ---------------------------------------------------------------------------

def test_baseline_uses_previous_candidate_cutoff_not_completion(users_db, monkeypatch):
    """Coverage arriving during the previous writer call stays eligible.

    Previous candidate fetch 15:00, story arrives 15:02, previous writer
    completes 15:04. The next baseline must be 15:00 (the observed cutoff), so
    the story is newly discovered; using 15:04 would hide it forever.
    """
    real_now = datetime.utcnow()
    observed = real_now - timedelta(hours=3)
    completed = observed + timedelta(minutes=4)
    arrived = observed + timedelta(minutes=2)

    prev_meta = {
        "candidate_observed_at": observed.strftime("%Y-%m-%d %H:%M:%S"),
        "baseline_observed_at": (observed - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
        "delta_mode": "since",
    }
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES ('now:_all','previous',1,?, '[]', ?, 'now')",
                (completed.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(prev_meta)))
    con.commit()
    con.close()

    story = mk(1, "Agreement signed during the previous write",
               arrived, real_now - timedelta(minutes=1))
    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: ([story], "Global News", ""))
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "new", "reason": "arrived after the last fetch"}))
    monkeypatch.setattr(route, "_generate_briefing",
                        lambda *a, **k: "## Global News — Now\n\n" +
                        _rich_card("Agreement signed during the previous write", 1))

    _text, sources, _generated, meta = route._generate_now("", "prewarm")

    assert meta["baseline_observed_at"] == observed.strftime("%Y-%m-%d %H:%M:%S")
    assert meta["baseline_generated_at"] == completed.strftime("%Y-%m-%d %H:%M:%S")
    assert meta["delta_mode"] == "since"
    assert sources[0]["discovery"] == "new"
    assert sources[0]["chosen"] is True and sources[0]["section"] == "new"

    # The completion stamp would have produced the loss this test prevents.
    direct = mk(99, "same story", arrived, real_now)
    briefing.classify_now([direct], completed, now=real_now)
    assert direct["temporal"]["discovery"] == "known"


def test_a_legacy_row_without_a_candidate_cutoff_is_asof(users_db, monkeypatch):
    """Rows written before candidate_observed_at existed must not reuse the
    completion stamp as a delta baseline."""
    real_now = datetime.utcnow()
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES ('now:_all','previous',1,?, '[]', ?, 'now')",
                ((real_now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
                 json.dumps({"baseline_generated_at":
                             (real_now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")})))
    con.commit()
    con.close()

    story = mk(1, "An old story", real_now - timedelta(hours=2), real_now - timedelta(minutes=1))
    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: ([story], "Global News", ""))
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "passed", "reason": "nothing"}))
    monkeypatch.setattr(route, "_generate_briefing",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("quiet")))
    _text, _sources, _generated, meta = route._generate_now("", "prewarm")

    assert meta["delta_mode"] == "asof"
    assert meta["baseline_kind"] == "legacy_missing_observed"
    assert meta["asof_reason"] == "previous_missing_observed_cutoff"
    assert "Changes since" not in _text


# ---------------------------------------------------------------------------
# Writer output: section membership is enforced before storage
# ---------------------------------------------------------------------------

def _sec(n, title, age_s, section, discovery="known"):
    return {"n": n, "title": title, "section": section,
            "temporal": {"discovery": discovery, "first_seen_age_s": age_s}}


def _rich_card(title, n=1, heading="Newly discovered"):
    if heading == "continuing":
        heading = "Situation now · active in the last 72 hours"
    return (f"### {heading}\n**{title} [{n}]**\n\n"
            f"Current reporting supplies concrete developments, named actors and operational context "
            f"so the reader can understand the situation without opening every source [{n}].\n\n"
            f"**Since previous Now:** the supplied evidence distinguishes the verified change from "
            f"background coverage and does not treat recirculation as a new development [{n}].\n\n"
            f"**Why it remains relevant:** the unresolved operational and institutional consequences "
            f"make this an important situation to track through subsequent updates [{n}].")


def test_known_story_moved_into_newly_discovered_is_rejected():
    sections = {
        "new": [_sec(1, "A genuinely new report", 600, "new", "new")],
        "material": [],
        "continuing": [_sec(2, "Three-day-old standoff", 3 * 86400, "continuing")],
    }
    body = ("## Global News — Now\n\nA lead [1].\n\n### Newly discovered\n"
            "- **Old story:** presented as new [2]\n")
    errors, _flags = briefing.validate_now_output(body, sections)
    assert any("Newly discovered" in e and "[2]" in e for e in errors)


def test_material_story_moved_into_continuing_is_rejected():
    sections = {
        "new": [],
        "material": [_sec(1, "Signed agreement", 3 * 86400, "material")],
        "continuing": [_sec(2, "Ongoing strike", 3 * 86400, "continuing")],
    }
    body = ("## Global News — Now\n\nA lead [1].\n\n### Continuing\n"
            "- **Agreement:** moved down a section [1]\n")
    errors, _flags = briefing.validate_now_output(body, sections)
    assert any("Situation now" in e and "[1]" in e for e in errors)


def test_unselected_citation_is_rejected_in_the_lead_and_a_bullet():
    sections = {
        "new": [_sec(1, "New report", 600, "new", "new")],
        "material": [], "continuing": [],
    }
    lead_bad = "## Global News — Now\n\nSomething happened [9].\n\n### Newly discovered\n- Fine [1]\n"
    errors, _ = briefing.validate_now_output(lead_bad, sections)
    assert any("lead cites unselected" in e for e in errors)

    bullet_bad = "## Global News — Now\n\nLead [1].\n\n### Newly discovered\n- Fine [1] and [9]\n"
    errors, _ = briefing.validate_now_output(bullet_bad, sections)
    assert any("unselected candidate [9]" in e for e in errors)


def test_valid_writer_output_is_accepted():
    sections = {
        "new": [_sec(1, "New report", 600, "new", "new")],
        "material": [_sec(2, "Signed deal", 3 * 86400, "material")],
        "continuing": [_sec(3, "Long strike", 4 * 86400, "continuing")],
    }
    body = ("## Global News — Now\n\nA new report and a signing [1][2].\n\n"
            "### Newly discovered\n- **Report:** newly reported [1]\n\n"
            "### Material developments\n- **Deal:** signed [2]\n\n"
            "### Continuing\n- **Strike:** still running [3]\n")
    errors, flags = briefing.validate_now_output(body, sections)
    assert errors == [] and flags == []


def test_unknown_section_and_unsourced_section_text_are_rejected():
    sections = {"new": [_sec(1, "New report", 600, "new", "new")],
                "material": [], "continuing": []}
    unknown = "## Global News — Now\n\nLead [1].\n\n### Rumours\n- Something [1]\n"
    errors, _ = briefing.validate_now_output(unknown, sections)
    assert any("unknown section" in e for e in errors)

    unsourced = "## Global News — Now\n\nLead [1].\n\n### Newly discovered\n- No citation here\n"
    errors, _ = briefing.validate_now_output(unsourced, sections)
    assert any("no citation" in e for e in errors)


def test_rich_situation_card_still_requires_a_citation_on_every_paragraph():
    sections = {"new": [], "material": [],
                "continuing": [_sec(3, "Long strike", 4 * 86400, "continuing")]}
    body = ("## Global News — Now\n\n### Situation now · active in the last 72 hours\n"
            "**Long strike [3]**\n\n"
            "This analysis makes a factual claim but deliberately omits its citation.\n")
    errors, _flags = briefing.validate_now_output(body, sections)
    assert any("no citation" in e for e in errors)


def test_rich_card_title_must_be_a_supplied_story_or_member_headline():
    story = _sec(3, "Long strike", 4 * 86400, "continuing")
    story["latest_coverage"] = [{
        "title": "Negotiators remain divided as long strike continues",
        "description": "Talks are scheduled to resume next week."}]
    sections = {"new": [], "material": [], "continuing": [story]}

    supplied = ("## Global News — Now\n\n### Situation now · active in the last 72 hours\n"
                "**Negotiators remain divided as long strike continues [3]**\n\n"
                "Talks are scheduled to resume next week [3].\n")
    errors, _flags = briefing.validate_now_output(supplied, sections)
    assert errors == []

    invented = supplied.replace(
        "Negotiators remain divided as long strike continues",
        "Unrelated House leadership shift")
    errors, _flags = briefing.validate_now_output(invented, sections)
    assert "rich-card title is not a supplied headline" in " | ".join(errors)

    # Real writers sometimes use a hard break rather than a blank paragraph;
    # the guard must also catch that exact title/body presentation.
    hard_broken = ("## Global News — Now\n\n### Situation now · active in the last 72 hours\n"
                   "**Unrelated House leadership shift [3]**  \n"
                   "A fabricated leadership transition is described instead of the strike [3].\n")
    normalized = briefing._normalize_now(hard_broken, "Global News")
    errors, _flags = briefing.validate_now_output(normalized, sections)
    assert "rich-card title is not a supplied headline" in " | ".join(errors)


def test_new_framing_rejects_a_thin_candidate_listing():
    sections = {"new": [], "material": [],
                "continuing": [_sec(1, "Ongoing budget dispute", 4 * 86400, "continuing")]}
    body = ("## Global News — Now\n\n### What changed since the previous update\n"
            "No developments. 1 ongoing situation remains active.\n\n"
            "### Situation now · active in the last 72 hours\n"
            "- 1. [Wire × 3 sources] Ongoing budget dispute — talks continue [1]\n")
    errors, _flags = briefing.validate_now_output(body, sections)
    assert any("[1] missing a supplied rich-card title" in e for e in errors)


def test_duplicate_what_changed_framing_is_rejected():
    sections = {"new": [_sec(1, "New report", 600, "new", "new")],
                "material": [], "continuing": []}
    body = ("## Global News — Now\n\n"
            "### What changed since the previous update\nOne story [1].\n\n"
            "### What changed since the previous update\nOne story again [1].\n\n"
            "### Newly discovered\n- **Report:** newly reported [1]\n")
    errors, _flags = briefing.validate_now_output(body, sections)
    assert "duplicate What changed framing" in errors


def test_duplicate_situation_headings_are_rejected_instead_of_merged():
    sections = {"new": [], "material": [],
                "continuing": [_sec(1, "Tracked issue", 4 * 86400, "continuing")]}
    body = ("## Global News — Now\n\n### Situation now · active in the last 72 hours\n"
            "- First item [1]\n\n### Continuing\n- Echoed instruction [1]\n")
    errors, _flags = briefing.validate_now_output(body, sections)
    assert any("duplicate temporal section heading" in e for e in errors)


def test_freshening_language_is_detected_in_the_lead_and_continuation_lines():
    sections = {"new": [_sec(1, "2023 flood report resurfaces", 48 * 3600, "new", "new")],
                "material": [], "continuing": []}
    lead = "## Global News — Now\n\nThe flood happened today, officials said [1].\n\n### Newly discovered\n- Fine [1]\n"
    errors, flags = briefing.validate_now_output(lead, sections)
    assert flags and flags[0]["where"] == "lead"
    assert any("older than 24h" in e for e in errors)

    multiline = ("## Global News — Now\n\nLead [1].\n\n### Newly discovered\n"
                 "- **Report:** it resurfaced [1]\n   and the flood happened today, officials said.\n")
    errors, flags = briefing.validate_now_output(multiline, sections)
    assert flags and any(f["where"] == "newly discovered" for f in flags)
    assert any("older than 24h" in e for e in errors)


def test_now_prompt_omits_empty_section_templates(monkeypatch):
    found = mk(1, "Newly reported cabinet reshuffle",
               NOW - timedelta(minutes=40), NOW - timedelta(minutes=5))
    mode = briefing.classify_now([found], NOW - timedelta(hours=3), now=NOW)
    monkeypatch.setattr(briefing, "_chat", scripted(
        {"n": 1, "verdict": "new", "reason": "new"}))
    sections, _, _ = choose([found], mode=mode)

    prompt = briefing._build_now_prompt(sections, "Global News", "", mode, NOW)

    assert "### Newly discovered" in prompt
    assert "### Material developments" not in prompt
    assert "### Continuing" not in prompt
    assert "placeholder" in prompt
    assert "Story threads are context only" in prompt
    assert "Newly discovered: 1" in prompt
    assert "Material developments: none" in prompt
    assert "Situation now · active in the last 72 hours: none" in prompt


def test_invalid_writer_output_gets_one_bounded_correction(users_db, monkeypatch):
    real_now = datetime.utcnow()
    new = mk(1, "New report", real_now - timedelta(minutes=40), real_now - timedelta(minutes=2))
    old = mk(2, "Three-day-old standoff", real_now - timedelta(days=3),
             real_now - timedelta(minutes=5))
    for n, e in ((1, new), (2, old)):
        e["n"] = n
        e["temporal"] = {"discovery": "new" if n == 1 else "known",
                         "first_seen_age_s": 2400 if n == 1 else 3 * 86400}
    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: ([new, old], "Global News", ""))
    monkeypatch.setattr(route, "_select_now", lambda *a, **k: (
        {"new": [new], "material": [], "continuing": []}, [],
        {"n_candidates": 2, "n_chosen": 1, "verdicts": [], "fell_back": False,
         "rejected": [], "counts": {"new": 1, "material": 0, "continuing": 0}}))
    calls = []

    def writer(sources, view_name, view_desc, hours, prev=None, threads=None, prompt=None):
        calls.append(prompt)
        if len(calls) == 1:
            return ("## Global News — Now\n\n### Newly discovered\n"
                    "- **Old:** promoted [2]\n\n### Continuing\n- **Old again:** [2]")
        return "## Global News — Now\n\n" + _rich_card("New report", 1)

    monkeypatch.setattr(route, "_generate_briefing", writer)
    text, _sources, _generated, meta = route._generate_now("", "prewarm")

    assert len(calls) == 2
    assert "VALIDATION FAILURE" in calls[1]
    assert "unselected candidate [2]" in calls[1]
    assert meta["editor_selection"]["writer_retries"] == 1
    assert meta["editor_selection"]["writer_first_validation_errors"]
    assert "unresolved operational and institutional consequences" in text
    con = sqlite3.connect(users_db)
    assert con.execute("SELECT count(*) FROM briefing_history").fetchone()[0] == 1
    con.close()


def test_writer_promotion_fails_generation_and_keeps_the_previous_cache(users_db, monkeypatch):
    real_now = datetime.utcnow()
    observed = (real_now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES ('now:_all','PREVIOUS TEXT',1,?, '[]', ?, 'now')",
                (observed, json.dumps({"candidate_observed_at": observed, "delta_mode": "since"})))
    con.commit()
    con.close()

    new = mk(1, "New report", real_now - timedelta(minutes=40), real_now - timedelta(minutes=2))
    old = mk(2, "Three-day-old standoff", real_now - timedelta(days=3),
             real_now - timedelta(minutes=5))
    for n, e in ((1, new), (2, old)):
        e["n"] = n
        e["temporal"] = {"discovery": "new" if n == 1 else "known",
                         "first_seen_age_s": 2400 if n == 1 else 3 * 86400}

    monkeypatch.setattr(route, "_fetch_now_events",
                        lambda view_id: ([new, old], "Global News", ""))
    monkeypatch.setattr(route, "_select_now", lambda *a, **k: (
        {"new": [new], "material": [], "continuing": [old]}, [],
        {"n_candidates": 2, "n_chosen": 2, "verdicts": [], "fell_back": False,
         "rejected": [], "counts": {"new": 1, "material": 0, "continuing": 1}}))
    monkeypatch.setattr(route, "_build_now_prompt", lambda *a, **k: "prompt")
    calls = []

    def invalid_writer(*args, **kwargs):
        calls.append(kwargs.get("prompt"))
        return ("## Global News — Now\n\nLead [2].\n\n"
                "### Newly discovered\n- **Old:** promoted [2]")

    monkeypatch.setattr(route, "_generate_briefing", invalid_writer)

    with pytest.raises(briefing.BriefingGenerationError) as exc:
        route._generate_now("", "prewarm")
    assert exc.value.code == "now_validation"
    assert "[2]" in exc.value.detail
    assert len(calls) == 2

    cached = briefing.previous_now("")
    assert cached["briefing"] == "PREVIOUS TEXT"
    con = sqlite3.connect(users_db)
    assert con.execute("SELECT count(*) FROM briefing_history").fetchone()[0] == 0
    con.close()


# ---------------------------------------------------------------------------
# The editor sees bounded supporting text, not just a headline
# ---------------------------------------------------------------------------

def test_material_editor_prompt_carries_evidence_description(monkeypatch):
    captured = {}
    old = mk(2, "Border talks resume", NOW - timedelta(days=3), NOW - timedelta(minutes=20),
             new=[("https://agency.test/signed", "Ministers sign border agreement",
                   NOW - timedelta(minutes=25))])
    old["new_coverage"][0]["description"] = (
        "The two governments signed a border agreement on Tuesday, ending three days of talks.")
    mode = briefing.classify_now([old], NOW - timedelta(hours=3), now=NOW)

    def fake_chat(prompt, **kwargs):
        captured["prompt"] = prompt
        return json.dumps([{"n": 1, "verdict": "continuing", "reason": "x"}]), {}

    monkeypatch.setattr(briefing, "_chat", fake_chat)
    briefing._select_now([old], "Global News", "", mode, None, now=NOW)

    prompt = captured["prompt"]
    assert "1.1" in prompt
    assert "Ministers sign border agreement" in prompt
    assert "The two governments signed a border agreement" in prompt
    # The description is on the same evidence line as its ID.
    line = next(l for l in prompt.splitlines() if "1.1" in l)
    assert "Ministers sign border agreement" in line
    assert "signed a border agreement" in line


def test_latest_background_is_kept_when_it_is_not_delta_evidence(monkeypatch):
    crawled = NOW - timedelta(hours=2)
    event = mk(1, "Long-running fiscal talks", NOW - timedelta(days=4),
               NOW - timedelta(minutes=10), cid="cluster-1")

    class Rows:
        def __init__(self, values): self.values = values
        def fetchall(self): return self.values

    class Conn:
        def execute(self, sql, params):
            assert "cluster_members" in sql
            assert params == ["cluster-1", int((NOW - timedelta(hours=72)).strftime("%Y%m%d%H%M%S"))]
            return Rows([("cluster-1", "https://example.test/context", int(crawled.strftime("%Y%m%d%H%M%S")))])

    monkeypatch.setattr(briefing, "_gal_titles", lambda con, urls: {
        "https://example.test/context": {
            "title": "Broad fiscal context", "outlet": "wire",
            "description": "Context that is useful but predates the one-hour delta cutoff."}})
    briefing._attach_new_coverage(Conn(), [event], NOW - timedelta(hours=72))
    briefing.classify_now([event], NOW - timedelta(hours=1), now=NOW)

    assert event["temporal"]["new_coverage_count"] == 0
    assert event["latest_coverage"][0]["title"] == "Broad fiscal context"
    assert event["latest_coverage"] is not event["new_coverage"]
