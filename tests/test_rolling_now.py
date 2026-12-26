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


def test_six_on_the_page_ten_in_store_core_first():
    prior = [record(n, hours=30 if n <= 2 else n / 10, salience=5 if n <= 2 else 3 + (n == 7))
             for n in range(1, 13)]
    _, sources, meta = compose(prior, quiet=True)
    shown = [s["title"] for s in sources]
    assert len(shown) == 6 and shown[0] == record(7)["headline"]
    assert record(1)["headline"] not in shown and len(meta["rolling_stories"]) == 10
    fresh = [item(n, f"Fresh story number {n}") for n in range(1, 8)]
    _, sources, _ = compose(prior, *fresh, sources=[source(n, chosen=True) for n in range(1, 8)])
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
        assert "https://g.test/topic" in urls and len(urls) == len(set(urls)) <= 40
        con.execute("DROP TABLE article_tags")
        broader = [c["url"] for c in articles.global_now_candidates(con, cutoff)]
        assert len(broader) == 40 and "https://g.test/topic" not in broader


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
    _, _, (briefing, meta, _, _) = run([ferry], selection, [] if judged is None else [judged])
    assert bool(meta["rolling_stories"]) is stays and ("Ferry resumes" in briefing) is stays
