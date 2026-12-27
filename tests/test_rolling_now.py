"""Earlier stories kept on the Now page between editions. Synthetic data, scripted model."""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

import briefing_evidence as be  # noqa: E402
import now_integrity as ni  # noqa: E402
import rolling_now as rn  # noqa: E402
from routes import api_briefing as route  # noqa: E402
from test_briefing_now_routes import client, users_db  # noqa: E402, F401
from test_now_integrity import BASE, CLAIM, OLD, fact, item, picks, run, story, writer  # noqa: E402, F401

NOW = datetime(2026, 12, 26, 20, 0)


def stamp(hours):
    return (NOW - timedelta(hours=hours)).strftime("%Y%m%d%H%M%S")


def source(n=1, hours=2, **extra):
    return {"n": n, "title": f"Harbor story {n}", "link": f"https://site.test/{n}", "cluster_id": None,
            "latest_seen": stamp(hours), "relevance": "direct", "impact": "Shipping halted.",
            "reach": "national", "salience": 4, "chosen": False, **extra}


def record(n=1, headline=None, hours=2, **extra):
    heads = ["Ferry service resumes across the strait", "Paper mill closes its second line",
             "Council approves a night bus route", "Museum returns island artefacts",
             "Regulator fines the dam operator", "Library reopens after roof works",
             "Bridge repairs finish before spring", "Market traders move to new hall",
             "School board adopts a phone ban", "Airport adds a second runway lane",
             "Utility restores mountain village power", "Court blocks the quarry expansion"]
    return {"headline": headline or heads[n - 1], "text": "Officials confirmed it.",
            "source": source(n, hours, title=headline or heads[n - 1], **extra)}


def edition(*items, changed=(), quiet=False, **meta):
    lines = ["## Global News — Now", ""]
    if not quiet:
        lines += [" ".join(f"Lead [{i['id']}]." for i in items), "", "**What matters now**", ""]
        lines += [f"- **{i['headline']}** — [NEW] It happened. [{i['id']}]" for i in items]
        lines += ["", "**What changed since the previous briefing**", ""]
        lines += [f"- **{i['headline']}** — {CLAIM} [{i['id']}]" for i in items if i["id"] in changed] or \
                 ["No verified updates to previously briefed stories."]
    else:
        lines.append("No significant new reporting was selected in the last 24 hours.")
    payload = {"what_matters_now": [] if quiet else list(items),
               "what_changed": [{"id": i} for i in changed]}
    return "\n".join(lines) + "\n", dict(meta, quiet=quiet, payload=payload,
                                         counts={"new": len(items), "material": 0, "continuing": 0})


def compose(prior, *items, sources=(), view="", now=NOW, **kwargs):
    briefing, meta = edition(*items, **kwargs)
    return rn.compose(briefing, list(sources), meta, prior, view, now)


def test_a_quiet_run_shows_the_dated_earlier_story_with_a_citation():
    briefing, sources, meta = compose([record()], quiet=True)
    assert briefing == ("## Global News — Now\n\n**What matters now**\n\n"
                        "- **Ferry service resumes across the strait** — [ONGOING] Dec 26, 18:00 UTC · "
                        "Officials confirmed it. [1]\n")
    assert sources[0]["chosen"] and sources[0]["carried"] and sources[0]["section"] == "ONGOING"
    assert sources[0]["new_fact"] is None and "Dec 26, 18:00 UTC" in sources[0]["temporal_tooltip"]
    assert meta["context_only"] and not meta["quiet"]
    assert meta["counts"] == {"new": 0, "material": 0, "continuing": 1}
    assert meta["rolling_stories"] == [record()] and "What changed" not in briefing


def test_nothing_eligible_stays_quiet_and_claims_no_update():
    before, _ = edition(quiet=True)
    for prior in ([], [record(hours=60)]):
        briefing, sources, meta = compose(prior, quiet=True)
        assert briefing == before and meta["quiet"] and "context_only" not in meta and not sources
        assert meta["rolling_stories"] == []


@pytest.mark.parametrize(("view", "core", "extended"), [
    ("", 24, 48), ("energy-climate", 24, 48), ("cyber-attacks", 24, 72),
    ("geopolitics-conflict", 24, 72), ("medical-devices", 48, 168), ("fda-agency", 72, 168),
])
def test_retention_depends_on_the_feed_and_salience(view, core, extended):
    assert rn.windows(view) == (core, extended)
    for hours, salience, kept in [(core - 1, 3, True), (core + 1, 3, False), (core + 1, 4, True),
                                  (extended - 1, 4, True), (extended + 1, 5, False), (1, 2, False)]:
        _, sources, _ = compose([record(hours=hours, salience=salience)], quiet=True, view=view)
        assert bool(sources) is kept, (view, hours, salience)


@pytest.mark.parametrize("extra", [
    {"latest_seen": None}, {"latest_seen": "soon"}, {"latest_seen": stamp(-1)}, {"undated": True},
    {"relevance": "incidental"}, {"impact": ""}, {"reach": "local"}, {"reach": "sector", "salience": 3},
    {"link": "javascript:alert(1)"}, {"link": None},
])
def test_unusable_records_are_not_carried(extra):
    bad = record()
    bad["source"].update(extra)
    assert not compose([bad], quiet=True)[1]


def test_quiet_runs_never_refresh_a_story():
    prior = [record(hours=2)]
    for later in (0, 20, 21):
        _, sources, meta = compose(prior, quiet=True, now=NOW + timedelta(hours=later))
        prior = meta["rolling_stories"]
        assert sources and prior[0]["source"]["latest_seen"] == stamp(2)
    assert not compose(prior, quiet=True, now=NOW + timedelta(hours=47))[1]


def test_the_page_fills_to_capacity_and_stores_more_core_first():
    prior = [record(n, hours=30 if n <= 2 else n / 10, salience=5 if n <= 2 else 3 + (n == 7))
             for n in range(1, 13)]
    _, sources, meta = compose(prior, quiet=True, view="fda-agency")
    shown = [s["title"] for s in sources if s["chosen"]]
    # Within this feed's core window, significance orders them.
    assert len(shown) == 6 and shown[:3] == [record(n)["headline"] for n in (1, 2, 7)]
    assert len(meta["rolling_stories"]) == 12
    fresh = [item(n, f"Fresh story number {n}") for n in range(1, 8)]
    _, sources, _ = compose(prior, *fresh, sources=[source(n, chosen=True) for n in range(1, 8)],
                            view="fda-agency")
    assert not any(s.get("carried") for s in sources)


def test_a_fresh_story_replaces_its_earlier_copy_and_changes_lead():
    old = record(headline=BASE)
    old["source"].update(link="https://site.test/1", title=BASE)
    fresh = source(1, chosen=True, title=BASE)
    briefing, sources, meta = compose([old, record(2)], item(1, "Dredging halt extended"),
                                      sources=[fresh], changed=(1,))
    assert briefing.index("**What changed") < briefing.index("Lead [1].") < briefing.index("**Still in focus**")
    assert "**What matters now**" not in briefing and briefing.count("Dredging halt extended") == 1
    assert f"{CLAIM} [1]" in briefing and "[2]" in briefing.split("**Still in focus**")[1]
    assert [r["headline"] for r in meta["rolling_stories"]] == ["Dredging halt extended", record(2)["headline"]]
    assert sum(s["chosen"] for s in sources) == 2 and meta["counts"]["continuing"] == 1


def test_an_empty_change_section_is_left_out():
    briefing, _, _ = compose([], item(1, "Ferry resumes"), sources=[source(1, chosen=True)])
    assert "What changed" not in briefing and "No verified updates" not in briefing
    assert "**What matters now**" in briefing and "Still in focus" not in briefing


def test_publisher_text_cannot_pose_as_citations_or_headings():
    nasty = record(headline="**Port** [9] [NEW] shuts\n## down")
    nasty["headline"] = rn.clean(nasty["headline"])
    nasty["text"] = rn.clean("Crews left [1, 2].\n**What changed**")
    briefing, _, _ = compose([nasty], quiet=True)
    line = briefing.strip().splitlines()[-1]
    assert line.count("[") == 2 and line.endswith("[1]") and "**What changed**" not in briefing
    assert "[9]" not in briefing and "[NEW]" not in briefing and "Port NEW shuts ## down" in line


def test_a_candidate_judged_off_feed_drops_its_earlier_copy():
    candidates = [source(1, title=record()["headline"], link="https://site.test/1", relevance="background")]
    _, sources, meta = compose([record()], quiet=True, sources=candidates, disqualified_ids=[1])
    assert meta["quiet"] and meta["rolling_stories"] == [] and not sources[0]["chosen"]


def test_an_approved_candidate_uses_only_its_own_complete_words():
    candidates = [source(1, description="Crews restored the service on Friday."),
                  source(2, title="Paper mill closes", description="The mill will close and then"),
                  source(3, title="Night bus approved", description="Night bus approved."),
                  source(4, title="Undated item", undated=True)]
    briefing, sources, _ = compose([], quiet=True, sources=candidates, context_ids=[1, 2, 3, 4])
    assert "Crews restored the service on Friday. [1]" in briefing
    assert "**Paper mill closes** — [ONGOING] Dec 26, 18:00 UTC [2]" in briefing
    assert "**Night bus approved** — [ONGOING] Dec 26, 18:00 UTC [3]" in briefing
    assert [s["chosen"] for s in sources] == [True, True, True, False]
    # A saved published story keeps its wording and date when it is approved again.
    saved = record(1, hours=20)
    saved["source"].update(title=candidates[0]["title"], link=candidates[0]["link"])
    briefing, _, _ = compose([saved], quiet=True, sources=candidates[:1], context_ids=[1])
    assert "Officials confirmed it." in briefing and "Dec 26, 00:00 UTC" in briefing


def test_full_text_mode_carries_only_checked_text():
    checked = record(2, passages=[{"url": "u", "text": "t"}])
    briefing, sources, _ = compose([record(1), checked], quiet=True, fulltext_mode=True,
                                   sources=[source(1, title="Unchecked candidate")], context_ids=[1])
    assert record(2)["headline"] in briefing and record(1)["headline"] not in briefing
    assert "Unchecked candidate" not in briefing and all("passages" in s for s in sources)


def test_a_pruned_event_page_gives_way_to_the_article():
    old = record(cluster_id="c1", latest_coverage=[{"url": "https://paper.test/a"}])
    old["source"]["link"] = "/event/c1"
    _, sources, meta = compose([old], quiet=True)
    assert sources[0]["link"] == sources[0]["event_url"] == "https://paper.test/a"
    assert meta["rolling_stories"][0]["source"]["link"] == "/event/c1"


def test_a_multiline_bullet_stays_whole_when_the_page_is_rearranged():
    first = item(1, "Ferry resumes", "Service resumed.\nA second sentence.")
    second = item(2, "Mill closes")
    briefing = ("## Global News — Now\n\nLead [2].\n\n**What matters now**\n\n"
                "- **Ferry resumes** — [NEW] Service resumed.\nA second sentence. [1]\n\n"
                "- **Mill closes** — [NEW] It happened.\nMore detail. [2]\n\n"
                "**What changed since the previous briefing**\n\n- **Ferry resumes** — Fares rose. [1]\n")
    meta = {"payload": {"what_matters_now": [first, second], "what_changed": [{"id": 1}]}}
    page, _, _ = rn.compose(briefing, [], meta, [], "", NOW)
    assert "- **Ferry resumes** — Fares rose. [1] Service resumed. A second sentence. [1]" in page
    assert "- **Mill closes** — [NEW] It happened. More detail. [2]" in page
    # Wording the page did not carry is not added to the change.
    meta["payload"]["what_matters_now"][0]["what_happened"] = "An unchecked sentence."
    assert "unchecked" not in rn.compose(briefing, [], meta, [], "", NOW)[0]


def test_a_stored_copy_cannot_add_its_own_citation():
    raw = record(headline="Port shuts [7]")
    raw["text"] = "Crews left [3]."
    page = compose([raw], quiet=True)[0]
    assert "[7]" not in page and "[3]" not in page and page.strip().endswith("[1]")


def test_future_candidates_are_never_shortlisted():
    import articles

    cards = [card(1, hours=-1), card(2, first=-1), card(3)]
    assert [c["url"] for c in articles.shortlist(cards, cards, NOW)] == ["https://c.test/3"]


# --- consecutive route runs --------------------------------------------------

FERRY = "Ferry service resumes across the eastern strait"
MILL = "Paper mill announces closure of its second line"


def test_consecutive_runs_keep_a_supported_story_and_never_feed_it_back(run):
    ferry = story("ferry", FERRY)
    run([ferry], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    response, calls, (briefing, meta, sources, _) = run([story("m", MILL)], picks(1), [fact(1)],
                                                        writer(item(1, "Mill line closes")))
    assert "**Still in focus**" in briefing and "**Ferry resumes** — [ONGOING]" in briefing
    assert [s["link"] for s in sources if s.get("carried")] == ["https://site.test/ferry"]
    assert response.json["article_count"] == 2 and "What changed" not in briefing
    assert [i["headline"] for i in meta["payload"]["what_matters_now"]] == ["Mill line closes"]
    assert [p["headline"] for p in meta["last_substantive"]["published"]] == ["Mill line closes"]

    # Nothing to brief: both stay, dated, and quiet runs do not restart their clocks.
    for _ in range(2):
        response, calls, (briefing, meta, sources, _) = run([], ())
        assert not calls and meta["context_only"] and not response.json["quiet"]
        assert "Ferry resumes" in briefing and "Mill line closes" in briefing
        assert "No significant" not in briefing and "widened to 72 hours" in briefing
    assert {r["headline"] for r in meta["rolling_stories"]} == {"Ferry resumes", "Mill line closes"}
    assert len(meta["recent_publications"]) == 2
    assert all("rolling_stories" not in r["source"] for r in meta["rolling_stories"])


def test_other_feeds_do_not_share_stories(run, client):
    run([story("ferry", FERRY)], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    with sqlite3.connect(run.path) as con:
        assert {r[0] for r in con.execute("SELECT cache_key FROM briefing_cache")} == {"now:_all"}
    assert route._continuity_context("us", 24)[4] == []
    assert [r["headline"] for r in route._continuity_context("", 24)[4]] == ["Ferry resumes"]
    body = client.get("/api/briefing_meta?product=now").json
    assert "rolling_stories" not in body["meta"]


def test_an_older_cache_without_stored_stories_seeds_nothing(run):
    run.previous([OLD])
    _, _, (briefing, meta, _, _) = run([], ())
    assert meta["quiet"] and meta["rolling_stories"] == [] and BASE not in briefing


# --- candidates --------------------------------------------------------------

def card(n, hours=1, first=None, outlet=None, **extra):
    return {"title": f"Distinct candidate headline number {n}", "url": f"https://c.test/{n}",
            "cluster_id": None, "outlet_name": outlet or f"Outlet {n}",
            "latest_seen": int(stamp(hours)), "first_seen": int(stamp(first or hours)), **extra}


def test_shortlist_mixes_leaders_topics_and_bounded_older_stories():
    import articles

    ranked = [card(n, first=40) for n in range(15)] + [card(n) for n in range(15, 90)]
    topical = [ranked[n] for n in range(70, 85)]
    chosen = articles.shortlist(ranked, topical, NOW)
    numbers = [int(c["url"].rsplit("/", 1)[1]) for c in chosen]
    assert len(chosen) == 40 and numbers[:6] == list(range(6))
    assert sum(n < 15 for n in numbers) == 6 and set(range(70, 80)) <= set(numbers)
    scarce = articles.shortlist([card(n, first=40) for n in range(30)] + [card(n) for n in range(30, 40)], [], NOW)
    assert sum(int(c["url"].rsplit("/", 1)[1]) < 30 for c in scarce) == 10

    repeats = [card(1), card(1), card(2, url="https://c.test/1"), card(3, cluster_id="k"),
               card(4, cluster_id="k"), card(5, title="short")]
    repeats += [card(n, outlet="Same Wire") for n in range(10, 20)]
    kept = articles.shortlist(repeats, [], NOW)
    assert [c["url"].rsplit("/", 1)[1] for c in kept] == ["1", "3", "10", "11", "12"]


def test_global_candidates_reach_every_topic_and_survive_without_tags(tmp_path, monkeypatch):
    import articles

    monkeypatch.setattr(articles, "_gal_recent_exists", False)
    recent = int((datetime.utcnow() - timedelta(hours=1)).strftime("%Y%m%d%H%M%S"))
    cutoff = int((datetime.utcnow() - timedelta(hours=72)).strftime("%Y%m%d%H%M%S"))
    with duckdb.connect(str(tmp_path / "g.duckdb")) as con:
        con.execute("CREATE TABLE gal(url VARCHAR, crawled_at BIGINT, domain VARCHAR, outlet_name VARCHAR, "
                    "title VARCHAR, image VARCHAR, description VARCHAR, language VARCHAR)")
        rows = [(f"https://g.test/{n}", recent + (n < 200), "d", f"Outlet {n}",
                 f"General report number {n} from town", None, "Summary.", "en") for n in range(200)]
        rows.append(("https://g.test/topic", recent, "d", "Specialist",
                     "Device maker recalls infusion pumps", None, "Summary.", "en"))
        con.executemany("INSERT INTO gal VALUES (?,?,?,?,?,?,?,?)", rows)
        con.execute("CREATE TABLE article_tags(article_id VARCHAR, category VARCHAR, source_type VARCHAR, "
                    "crawled_at BIGINT)")
        con.execute("INSERT INTO article_tags VALUES ('https://g.test/topic','medical_devices','gal',?)", [recent])
        urls = [c["url"] for c in articles.global_now_candidates(con, cutoff)]
        assert "https://g.test/topic" in urls and len(urls) == len(set(urls)) == 100
        con.execute("DROP TABLE article_tags")
        broader = [c["url"] for c in articles.global_now_candidates(con, cutoff)]
        assert len(broader) == 100 and "https://g.test/topic" not in broader


def test_a_story_already_on_the_page_does_not_come_back_as_new(run):
    """Seeded straight onto the page, so no publication memory knows it."""
    _, _, (_, meta, _, _) = run([story("a", FERRY, first=40)], picks(1), [fact(1)])
    assert [r["headline"] for r in meta["rolling_stories"]] == [FERRY]
    assert meta["recent_publications"] == [] and meta["last_substantive"]["published"] == []

    response, calls, (briefing, meta, sources, _) = run([story("a", FERRY, first=2)], picks(1), [fact(1)])
    assert len(calls) == 2 and "[NEW]" not in briefing and "[ONGOING]" in briefing
    assert [s["section"] for s in sources if s["chosen"]] == ["ONGOING"]
    assert meta["delta_mode"] == "asof" and FERRY not in calls[1].split("STORIES:")[0].split("PREVIOUS")[1]


@pytest.mark.parametrize(("judged", "stays"), [
    (None, True), (fact(1, salience=2), False), (fact(1, relevance="background"), False),
], ids=["not picked", "below the floor", "off the feed"])
def test_only_a_fresh_rejection_takes_a_story_off_the_page(run, judged, stays):
    ferry = story("ferry", FERRY)
    run([ferry], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    selection = [{"id": 1, "include": False}] if judged is None else picks(1)
    # Changed evidence, so it is judged again.
    ferry = dict(ferry, description="Officials revised the account of the ferry service.")
    _, _, (briefing, meta, _, _) = run([ferry], selection, [] if judged is None else [judged])
    assert bool(meta["rolling_stories"]) is stays and ("Ferry resumes" in briefing) is stays


# --- stable decisions --------------------------------------------------------

def harbor_events(count=3):
    words = ["ferry", "mill", "bus", "museum", "dam", "library", "bridge", "market", "school", "airport",
             "utility", "quarry", "harbor", "tunnel", "stadium", "clinic", "orchard", "foundry", "depot",
             "reservoir", "theatre", "brewery"]
    return [story(w, f"The {w} authority issues notice number {n}") for n, w in enumerate(words[:count], 1)]


def test_unchanged_evidence_keeps_its_answers_and_is_not_asked_again(run):
    events = harbor_events(2)
    written = writer(item(1, "Ferry notice"))
    _, calls, (_, meta, _, _) = run(events, picks(1), [fact(1)], written)
    first = meta["editorial_memory"]
    assert len(calls) == 3 and sorted(d["include"] for d in first.values()) == [False, True]
    assert meta["stage"]["selection"]["cached_in"] is None

    # The model now disagrees both ways; unchanged evidence keeps the earlier answers.
    _, calls, (briefing, meta, sources, _) = run(
        list(reversed(events)), picks(2), [fact(2, relevance="background")], written)
    assert "editor of a news briefing" not in calls[0] and meta["editorial_memory"] == first
    assert "[NEW]" not in briefing
    assert [s["link"] for s in sources if s["chosen"]] == ["https://site.test/ferry"]


def test_a_new_report_is_judged_and_old_rejections_hold(run):
    events = harbor_events(2)
    run(events[:1], picks(1), [fact(1, relevance="background")])
    _, calls, (_, meta, sources, _) = run(events, picks(1, 2), [fact(2)], writer(item(2, "Mill notice")))
    assert "editor of a news briefing" in calls[0]
    assert [s["n"] for s in sources if s["chosen"]] == [2]
    assert [r["why"] for r in meta["gate_rejections"]] == []
    # A new address for the same headline is new evidence.
    changed = dict(events[0], url="https://site.test/ferry-2", link="https://site.test/ferry-2")
    assert be.decision_key(changed, "Global News", "", 24) != be.decision_key(events[0], "Global News", "", 24)
    again = dict(events[0], n=9)
    assert be.decision_key(again, "Global News", "", 24) == be.decision_key(events[0], "Global News", "", 24)


def test_a_judgement_expires_six_hours_after_it_was_first_made(run):
    events = harbor_events(1)
    _, _, (_, meta, _, _) = run(events, picks(1), [fact(1, relevance="background")])
    stale = {k: dict(v, checked_at=(datetime.utcnow() - timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S"))
             for k, v in meta["editorial_memory"].items()}
    with sqlite3.connect(run.path) as con:
        con.execute("UPDATE briefing_cache SET meta_json=?", (json.dumps(dict(meta, editorial_memory=stale)),))
    _, calls, (_, meta, sources, _) = run(events, picks(1), [fact(1)], writer(item(1, "Ferry notice")))
    assert len(calls) == 3 and [s["n"] for s in sources if s["chosen"]] == [1]
    assert route._continuity_context("", 24, with_decisions=True)[5] == meta["editorial_memory"]
    assert len(route._continuity_context("", 24)) == 5


def test_a_sparse_first_pass_over_a_large_pool_gets_one_second_look(run):
    events = harbor_events(22)
    review = [{"id": 2, "include": True, "priority": 1}]
    _, calls, (_, meta, sources, _) = run(
        events, [picks(1), review], [fact(1), fact(2)], writer(item(1, "Ferry notice"), item(2, "Mill notice")))
    assert len(calls) == 4 and "SECOND LOOK" in calls[1] and "\n1. [" not in calls[1]
    assert sorted(s["n"] for s in sources if s["chosen"]) == [1, 2]


def test_the_second_look_adds_no_filler_and_a_broken_one_is_not_a_quiet_page(run):
    none = [{"id": 2, "include": False}]
    _, calls, (_, meta, sources, _) = run(harbor_events(22), [[{"id": 1, "include": False}], none])
    assert len(calls) == 2 and meta["quiet"] and not any(s["chosen"] for s in sources)

    run.previous([OLD])
    events = harbor_events(23)
    response, _, (briefing, _, _, _) = run(events, [[{"id": 1, "include": False}], "not json"])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and briefing == "## Old\n\nold text"


def test_a_small_pool_gets_no_second_look(run):
    _, calls, _ = run(harbor_events(5), [{"id": 1, "include": False}])
    assert len(calls) == 1
    assert "Return ONLY the stories you recommend, up to 12" in calls[0] and "for every candidate" not in calls[0]


# --- formal actions and undated reports --------------------------------------

ACTION = "The regulator approves a new pump for home use"


@pytest.mark.parametrize("quote", [ACTION, "regulator approves a new pump"])
def test_a_literal_formal_action_is_recognised(quote):
    assert be.supported_action({"title": ACTION + " this week", "description": ""}, quote)


@pytest.mark.parametrize(("source_text", "quote"), [
    (ACTION, "The regulator approves a new device"),
    ("The regulator may approve a new pump for home use", "regulator may approve a new pump"),
    ("The regulator may soon say it approves a new pump", "it approves a new pump"),
    ("The regulator has not approves a new pump today", "approves a new pump today"),
    ("Does the regulator approves a new pump for home use?", "regulator approves a new pump for"),
    ("Experts discuss the new pump for home use today", "Experts discuss the new pump"),
    ("approves a new pump for home use today", "approves a new pump for"),
    (ACTION, "approves a"),
])
def test_guesses_negations_and_commentary_are_not(source_text, quote):
    assert not be.supported_action({"title": source_text, "description": ""}, quote)


@pytest.mark.parametrize(("view", "kept"), [("Medical Devices", True), ("Global News", False)])
def test_a_formal_action_stands_in_for_a_missing_consequence_on_specialist_feeds(run, view, kept):
    judged = dict(fact(1, impact=""), action_quote=ACTION)
    _, _, (_, meta, sources, _) = run([story("a", ACTION)], picks(1), [judged],
                                      writer(item(1, "Pump approved")), view=view)
    assert any(s["chosen"] for s in sources) is kept


def test_an_undated_report_is_supporting_reading_and_a_stale_one_is_nothing(run, monkeypatch):
    events = [story("a", "Ferry service resumes across the eastern strait", n_sources=1),
              story("b", "Paper mill announces closure of its second line", n_sources=1),
              story("c", "Council approves a new night bus route downtown", n_sources=1),
              story("d", "Museum returns artefacts to the island community", n_sources=1)]
    reasons = {"a": "current", "b": "no_publication_date", "c": "stale_publication", "d": "fetch_failed:URLError"}
    monkeypatch.setattr(route, "_source_freshness",
                        lambda url: {"fresh": url.endswith("/a"), "reason": reasons[url.rsplit("/", 1)[1]]})
    response, _, (briefing, meta, sources, _) = run(
        events, picks(1, 2, 3, 4), [fact(1), fact(2)], writer(item(1, "Ferry resumes")))
    main, also = briefing.split("**Also worth reading**")
    assert "Ferry resumes" in main and "Paper mill" not in main
    assert "- Paper mill announces closure of its second line — Wire · Publication date unverified [2]" in also
    assert "night bus" not in briefing and "Museum" not in briefing
    assert [s["n"] for s in sources if s["chosen"]] == [1] and sources[1]["supporting"]
    assert response.json["article_count"] == 1 and "[NEW]" not in also
    assert all("Paper mill" not in str(e) for e in meta["recent_publications"])


def test_only_supporting_reading_has_a_plain_introduction(run, monkeypatch):
    monkeypatch.setattr(route, "_source_freshness", lambda url: {"fresh": False, "reason": "no_publication_date"})
    _, _, (briefing, meta, sources, _) = run(
        [story("b", "Paper mill announces closure of its second line", n_sources=1)], picks(1), [fact(1)])
    assert "These reviewed reports may still be useful." in briefing and "**What matters now**" not in briefing
    assert "No significant" not in briefing and meta["context_only"] and not any(s["chosen"] for s in sources)


def test_overflow_becomes_links_and_full_text_shows_none():
    prior = [record(n, hours=n / 10) for n in range(1, 13)]
    briefing, sources, meta = compose(prior, quiet=True, view="fda-agency")
    listed = [x for x in briefing.split("**Also worth reading**")[1].splitlines() if x.startswith("- ")]
    assert len(listed) == 4 == meta["supporting"] and all("Last coverage Dec 26" in line for line in listed)
    assert sum(s["chosen"] for s in sources) == 6 and sum(bool(s.get("supporting")) for s in sources) == 4
    assert meta["counts"]["continuing"] == 6
    for n, line in enumerate(listed, 7):
        assert line.endswith(f"[{n}]") and sources[n - 1]["link"].startswith("https://")
    checked = [record(n, passages=[{"url": "u"}]) for n in range(1, 13)]
    assert "Also worth reading" not in compose(checked, quiet=True, view="fda-agency", fulltext_mode=True)[0]


def test_each_feed_has_its_own_capacity():
    assert [rn.capacity(v) for v in ("", "us", "geopolitics-conflict", "semiconductors",
                                     "medical-devices", "public-health", "va-news")] == [15, 12, 12, 10, 8, 8, 6]


# --- damaged replies, failed checks, call limits -----------------------------

@pytest.mark.parametrize("reply", [
    '[{"id": 1, "include": true}, "junk"]',
    '[{"id": 1, "include": true}, {"id": 2}]',
    '[{"id": 1, "include": true}, {"id": "2", "include": false}]',
    '[{"id": 1, "include": true}, {"id": 2, "inclu',
    '{"id": 1, "include": true}',
], ids=["junk", "no include", "string id", "cut off", "not an array"])
def test_a_damaged_selection_reply_is_refused_and_nothing_is_remembered(run, reply):
    run.previous([OLD])
    response, calls, (briefing, meta, _, _) = run(harbor_events(3), reply)
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and len(calls) == 1
    assert briefing == "## Old\n\nold text" and "editorial_memory" not in meta


def test_a_broken_second_look_does_not_reject_what_it_never_judged(run):
    events = harbor_events(22)
    _, _, (_, meta, _, _) = run(events, [picks(1), "not json"], [fact(1)], writer(item(1, "Ferry notice")))
    assert meta["selection_review"] == "unusable" and not meta["selection_reused"]
    assert [d["include"] for d in meta["editorial_memory"].values()] == [True]


def test_a_story_that_got_no_facts_is_not_remembered(run):
    _, _, (_, meta, _, _) = run(harbor_events(2), picks(1, 2), [fact(1)], writer(item(1, "Ferry notice")))
    assert len(meta["editorial_memory"]) == 1
    _, calls, (_, meta, _, _) = run(harbor_events(1), picks(1), [fact(1)], writer(item(1, "Ferry notice")))
    assert meta["selection_reused"] and "editor of a news briefing" not in calls[0]


def test_a_freshness_check_that_raises_rejects_only_on_the_gated_path(run, monkeypatch):
    def broken(url):
        raise RuntimeError("resolver down")

    kept, rejected = be.filter_stale_sources([{"n": 1, "n_sources": 1, "link": "u"}], broken)
    assert len(kept) == 1 and not rejected
    monkeypatch.setattr(route, "_source_freshness",
                        lambda url: broken(url) if url.endswith("/a") else {"fresh": True})
    events = [story("a", "Ferry service resumes across the eastern strait", n_sources=1),
              story("b", "Paper mill announces closure of its second line", n_sources=1)]
    _, _, (briefing, meta, _, _) = run(events, picks(1, 2), [fact(2)], writer(item(2, "Mill line closes")))
    assert "Ferry" not in briefing
    assert any("fetch_failed" in r["why"] for r in meta["editor_selection"]["rejected"])


def test_supporting_links_do_not_repeat_a_widened_earlier_list():
    listed = source(1, chosen=True, title="Ferry service resumes across the eastern strait")
    copy = source(2, title=listed["title"], link="https://site.test/copy", undated=True)
    briefing = ("## Global News — Now\n\nNo significant new reporting was selected in the last 24 hours.\n\n"
                "**Earlier coverage · last 72 hours**\n\n- Ferry [1]\n")
    meta = {"quiet": True, "widened": True, "supporting_ids": [2],
            "payload": {"what_matters_now": [{"id": 1, "headline": listed["title"]}]}}
    page, _, _ = rn.compose(briefing, [listed, copy], meta, [], "", NOW)
    assert page == briefing


@pytest.mark.parametrize(("tokens", "timeout"), [(3000, 180), (4000, 180), (9000, 300)])
def test_large_calls_get_longer_to_answer(monkeypatch, tokens, timeout):
    seen = {}
    monkeypatch.setattr(route, "_chat", lambda prompt, **kw: seen.update(kw) or ("", {}))
    route._evidence_chat("p", tokens, 0.1)
    assert seen["timeout"] == timeout and seen["max_tokens"] == tokens


# --- thin feeds: earlier reporting beside current ----------------------------

def older(key, title, hours=40, **extra):
    return story(key, title, hours=hours, first=hours + 1, **extra)


WEAK = story("fresh", "Ferry service resumes across the eastern strait")
RULING = "Regulator approves a new infusion pump for home use"


def test_a_thin_day_lists_earlier_reporting_under_its_own_date(run):
    events = [WEAK, older("old", RULING), older("edge", "Paper mill announces closure of its second line", 23),
              older("stale", "Library reopens after a long roof replacement project", 73),
              story("future", "Council approves a new night bus route downtown", hours=-3, first=1),
              older("copy", RULING)]
    response, calls, row = run(
        events, picks(1, 2, 3), [fact(1), fact(2), fact(3, change="Regulator approves the pump")],
        writer(item(1, "Ferry resumes")))
    assert row, response.json
    briefing, meta, sources, _ = row
    assert len(calls) == 3 and calls[0].count("EARLIER ONLY -") == 1 and "never new" in calls[0]
    assert "EARLIER ONLY: background" in calls[1] and RULING not in calls[2]
    assert "night bus" not in calls[0] and "Library" not in calls[0]
    main, earlier = briefing.split("**Earlier coverage · last 72 hours**")
    # Just inside 24 hours is current, not earlier: no longer new, so kept in focus.
    assert "Ferry resumes" in main and RULING not in main and "Paper mill" not in earlier
    seen = datetime.strptime(str(events[1]["latest_seen"]), "%Y%m%d%H%M%S")
    assert f"- {RULING} — Wire · Last seen {seen:%b} {seen.day}, {seen:%H:%M} UTC [3]" in earlier
    assert sources[2]["earlier"] and not sources[2]["chosen"] and sources[2]["new_fact"] is None
    assert response.json["article_count"] == 2 and "What changed" not in briefing
    assert all(r["n"] != 3 for r in meta["editor_selection"]["rejected"])
    assert all(RULING not in str(x) for x in meta["recent_publications"] + meta["rolling_stories"])


def test_six_current_reports_or_none_leave_the_window_alone(run):
    events = harbor_events(6) + [older("old", RULING)]
    _, calls, (_, meta, _, _) = run(events, picks(1), [fact(1)], writer(item(1, "Ferry notice")))
    assert "EARLIER ONLY" not in calls[0] and not meta["earlier_searched"]
    _, calls, (briefing, meta, _, _) = run([older("o2", RULING)], picks(1), [fact(1)])
    assert meta["widened"] and "EARLIER ONLY" not in calls[0]


def test_an_already_briefed_repeat_stays_in_focus_beside_earlier_reporting(run):
    run([WEAK], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    _, _, (briefing, meta, sources, _) = run(
        [dict(WEAK, description="Ferry crews confirmed the timetable."), older("old", RULING)],
        picks(1, 2), [fact(1), fact(2)])
    assert briefing.index("Ferry resumes") < briefing.index("**Earlier coverage") < briefing.index(RULING)
    assert "[NEW]" not in briefing and meta["context_only"] and meta["earlier"] == 1
    assert [s["section"] for s in sources if s["chosen"]] == ["ONGOING"]


def test_earlier_alone_has_a_clear_heading_and_an_empty_search_says_so(run):
    _, _, (briefing, meta, sources, _) = run(
        [WEAK, older("old", RULING)], picks(1, 2), [fact(1, relevance="background"), fact(2)])
    assert "This earlier reporting from the last 72 hours may still be useful." in briefing
    assert "No significant" not in briefing and not any(s["chosen"] for s in sources)
    with sqlite3.connect(run.path) as con:
        con.execute("DELETE FROM briefing_cache")
        con.execute("DELETE FROM briefing_history")
    _, _, (briefing, meta, _, _) = run(
        [WEAK, older("old", RULING)], picks(1, 2), [fact(1, relevance="background"), fact(2, salience=2)])
    assert meta["quiet"] and "last 72 hours was also checked; nothing earlier qualified" in briefing


def test_the_decision_key_knows_earlier_reporting():
    event = older("old", RULING)
    assert be.decision_key(event, "v", "", 24) != be.decision_key(dict(event, _earlier_only=True), "v", "", 24)


# --- one extra look at missing impact ----------------------------------------

EXPANDED = "The port operator expanded its night ferry service on Friday"


def large(title=EXPANDED):
    return [story("a", title)] + harbor_events(21)


def test_a_literal_clause_can_supply_a_missing_impact(run):
    consolidation = [fact(1, impact=""), fact(2, impact="", salience=2)]
    reply = [{"id": 1, "quote": EXPANDED}, {"id": 2, "quote": "made up"}, {"id": 99, "quote": EXPANDED}]
    events = large()
    _, calls, (_, meta, sources, _) = run(events, picks(1, 2), [consolidation], writer(item(1, "Ferry expands")),
                                          review=reply)
    assert meta["impact_review"] == {"attempted": [1], "accepted": [1], "usable": True}
    assert EXPANDED in calls[-2] and "HEADLINE: " + EXPANDED in calls[-2]
    assert [s["impact"] for s in sources if s["chosen"]] == [EXPANDED]
    stored = [d for d in meta["editorial_memory"].values() if d.get("impact") == EXPANDED]
    assert len(stored) == 1


@pytest.mark.parametrize("reply", [
    "not json", {"id": 1, "quote": EXPANDED}, [{"id": 1, "quote": "The port operator greatly expanded its ferry fleet"}],
    [{"id": 1, "quote": EXPANDED}, {"id": 1, "quote": EXPANDED}], [{"id": "1", "quote": EXPANDED}],
], ids=["not json", "not an array", "invented", "duplicate", "string id"])
def test_a_doubtful_impact_reply_changes_nothing(run, reply):
    _, _, (_, meta, sources, _) = run(large(), picks(1), [fact(1, impact="")], review=reply)
    assert meta["quiet"] and not any(s["chosen"] for s in sources)
    assert meta["impact_review"]["accepted"] == [] and meta["editor_selection"]["rejected"]


@pytest.mark.parametrize("text", [
    "The port operator may have expanded its night ferry service",
    "Analysts said the port operator expanded its night ferry service",
    "The port operator expanded its stock listing on Friday",
    "Expanded night ferry service on Friday, the operator",
    "Did the port operator expanded its night ferry service?",
    "The port operator expanded",
])
def test_speculation_markets_and_fragments_are_not_evidence(text):
    assert not be.supported_action({"title": text, "description": ""}, text)


def test_attribution_cannot_be_trimmed_and_taking_effect_counts():
    said = "Officials said the port operator expanded its night ferry service"
    assert not be.supported_action({"title": said}, "the port operator expanded its night ferry service")
    assert be.supported_action({"title": said}, said)
    rule = "A new harbour safety rule takes effect on Monday"
    assert be.supported_action({"title": rule}, rule)


def test_a_small_pool_or_enough_stories_gets_no_impact_review(run):
    _, calls, (_, meta, _, _) = run([story("a", EXPANDED)], picks(1), [fact(1, impact="")])
    assert len(calls) == 2 and meta["impact_review"] is None


def test_missing_fields_are_asked_for_once_without_losing_valid_answers(run):
    first = [fact(1), {k: v for k, v in fact(2).items() if k != "reach"}]
    fix = [fact(1, relevance="background"), fact(2)]
    _, calls, (_, meta, sources, _) = run(
        large(), picks(1, 2), [first, fix], writer(item(1, "Ferry expands"), item(2, "Ferry notice")))
    fixes = [c for c in calls if "MISSING FIELDS" in c]
    assert len(fixes) == 1 and "relevance, impact or reach: 2. Return" in fixes[0]
    assert sorted(s["n"] for s in sources if s["chosen"]) == [1, 2]
    run.previous([OLD])
    response, calls, (briefing, _, _, _) = run(large("The quarry authority posts its notice"), picks(1, 2),
                                               [first, first])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and briefing == "## Old\n\nold text"


# --- copies inside one edition ------------------------------------------------

IRAQ = [("Iraq deploys security forces on highest alert after militia threatens US embassy",
         "Baghdad moved troops after Kataib Hezbollah issued a warning to American diplomats."),
        ("Iraq puts security forces on highest alert after militia threat",
         "Troops were placed on alert after a warning from Kataib Hezbollah on Friday.")]


def report(title, description):
    return {"title": title, "description": description}


def test_a_paraphrase_in_one_edition_is_one_story():
    assert ni.edition_copy(report(*IRAQ[0]), report(*IRAQ[1]))
    assert not ni.same_event(report(*IRAQ[0]), report("Another headline entirely", IRAQ[1][1]))


@pytest.mark.parametrize(("title", "description"), [
    ("Iran puts security forces on highest alert after militia threat", IRAQ[1][1]),
    (IRAQ[1][0], "Troops were placed on alert on Friday."),
    (IRAQ[1][0].replace("after militia", "after 3 militia"), IRAQ[1][1] + " Some 40 units moved."),
    ("Iraq plans to put security forces on highest alert after militia threat", IRAQ[1][1]),
    ("Iraq will not put security forces on highest alert after militia threat", IRAQ[1][1]),
], ids=["country", "no shared name", "numbers", "proposal", "negation"])
def test_differences_keep_two_stories(title, description):
    first = report(IRAQ[0][0], IRAQ[0][1] + " Some 20 units moved.")
    assert not ni.edition_copy(first, report(title, description))


def test_the_writer_sees_a_paraphrased_pair_once(run):
    events = [dict(story(str(i), title), description=text) for i, (title, text) in enumerate(IRAQ)]
    _, calls, (_, _, sources, _) = run(events, picks(1, 2), [fact(1)], writer(item(1, "Iraq on alert")))
    assert "STORY 2" not in calls[1] and [s["n"] for s in sources if s["chosen"]] == [1]


def test_a_mixed_pool_with_no_picks_still_says_what_was_searched(run):
    _, calls, (briefing, meta, sources, _) = run([WEAK, older("old", RULING)], [{"id": 1, "include": False}])
    assert len(calls) == 1 and meta["quiet"] and meta["earlier_searched"]
    assert "Reporting from the last 72 hours was also checked; nothing earlier qualified." in briefing
    assert not any(s["chosen"] for s in sources)


# --- extra links that only repeat a story on the page -------------------------

LIVE = [("Iraq deploys security forces on highest alert after militia threatens US embassy",
         "The latest threat follows an unconfirmed claim by Kataib Hezbollah that it attacked a U.S. "
         "military installation in Kuwait."),
        ("Iraq puts security forces on highest alert after militia threat",
         "Iraq put its security and military forces on the highest alert on Saturday after the Iran-backed "
         "militia Kataib Hezbollah told people living near the U.S. embassy in Baghdad t")]


def test_the_live_pair_is_only_suppressed_as_an_extra_link():
    first, second = (report(*pair) for pair in LIVE)
    assert not ni.edition_copy(first, second) and not ni.same_event(first, second)
    assert ni.redundant_link(first, second) and ni.redundant_link(second, first)


@pytest.mark.parametrize(("title", "description"), [
    (LIVE[1][0].replace("Iraq", "Iran"), LIVE[1][1]),
    (LIVE[1][0].replace("after militia", "after 3 militia"), LIVE[1][1] + " Some 40 units moved."),
    (LIVE[1][0], LIVE[1][1] + " Some 40 units moved."),
    (LIVE[1][0].replace("puts", "will not put"), LIVE[1][1]),
    (LIVE[1][0], "Troops moved after a warning was issued."),
], ids=["country", "numbers throughout", "summary numbers", "negation", "no shared name"])
def test_a_different_story_keeps_its_link(title, description):
    first = report(LIVE[0][0], LIVE[0][1] + " Some 20 units moved.")
    assert not ni.redundant_link(first, report(title, description))


@pytest.mark.parametrize("field", ["supporting_ids", "earlier_ids"])
def test_a_repeating_extra_link_is_dropped_from_the_page(field):
    main = source(1, chosen=True, title=LIVE[0][0], description=LIVE[0][1])
    extra = source(2, title=LIVE[1][0], description=LIVE[1][1], undated=field == "supporting_ids", hours=30)
    page, sources, meta = compose([], item(1, LIVE[0][0]), sources=[main, extra], **{field: [2]})
    assert "Also worth reading" not in page and "Earlier coverage" not in page
    assert not sources[1].get("supporting") and not sources[1].get("earlier")


def test_conflicting_headline_numbers_keep_both_links():
    first = report(LIVE[0][0].replace("after militia", "after 2 militia"), LIVE[0][1])
    assert not ni.redundant_link(first, report(LIVE[1][0].replace("after militia", "after 3 militia"), LIVE[1][1]))
