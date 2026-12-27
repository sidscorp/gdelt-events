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
    ("", 24, 48), ("us", 24, 48), ("cyber-attacks", 24, 72), ("ai-general", 24, 72),
    ("geopolitics-conflict", 24, 72), ("energy-climate", 48, 168), ("public-health", 48, 168),
    ("medical-devices", 72, 168), ("fda-agency", 72, 168),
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


def carried_sources():
    keep = {"carried": True, "link": "https://paper.test/a", "event_url": "https://paper.test/a"}
    return [dict(keep, n=1, cluster_id="live"), dict(keep, n=2, cluster_id="pruned"),
            dict(keep, n=3, cluster_id="live", carried=False), dict(keep, n=4, cluster_id="x';--"),
            dict(keep, n=5, cluster_id=None)]


def test_only_carried_stories_with_an_existing_event_get_it_back(tmp_path, monkeypatch):
    path = str(tmp_path / "g.duckdb")
    with duckdb.connect(path) as con:
        con.execute("CREATE TABLE clusters(cluster_id VARCHAR)")
        con.execute("INSERT INTO clusters VALUES ('live')")
    monkeypatch.setattr(route, "get_db", lambda max_retries=1: duckdb.connect(path, read_only=True))
    sources = carried_sources()
    route._restore_carried_events(sources)
    assert [s["event_url"] for s in sources] == ["/event/live"] + ["https://paper.test/a"] * 4
    assert all(s["link"] == "https://paper.test/a" for s in sources)


@pytest.mark.parametrize("database", [None, "broken"])
def test_an_unavailable_event_lookup_keeps_the_publisher(monkeypatch, database):
    def get_db(max_retries=1):
        if database:
            raise RuntimeError("locked")

    monkeypatch.setattr(route, "get_db", get_db)
    sources = carried_sources()
    route._restore_carried_events(sources)
    assert sources == carried_sources()


def test_nothing_carried_means_no_lookup(monkeypatch):
    monkeypatch.setattr(route, "get_db", lambda **k: pytest.fail("opened"))
    route._restore_carried_events([{"cluster_id": "live", "event_url": "https://paper.test/a"}])


FIRST = "The county board approved a $4 million repair plan for the bridge."


@pytest.mark.parametrize("rest", [
    " Work starts in March and will close two lanes for a year. " * 8, " Crews will then begin to...",
    " Work starts in March and the contractor has not yet been cho",
])
def test_a_long_or_cut_off_summary_gives_its_first_whole_sentence(rest):
    assert rn._short_description(FIRST + rest, "Bridge repairs") == FIRST


def test_a_short_complete_summary_is_kept_whole():
    whole = FIRST + " But the money is not yet released."
    assert rn._short_description(whole, "Bridge repairs") == whole


@pytest.mark.parametrize("text", [
    FIRST + " However, the money is not yet released and may never be...",
    FIRST + " But state officials must still sign off before anything is...",
    "The bridge will be closed for the whole of next year starting soon. Officials said it depends on...",
    "The plan was approved by the board after a long meeting with the U.S. Army Corps of Engine...",
    "Repairs to the old river crossing were ordered this week by Dr. Alvarez and the...",
    'The mayor called it "a disaster. Nobody should have to drive across that thing again...',
    "The initial verified report was . Officials gave a longer account later in the...",
    "Too short to stand alone. Then the report goes on and is cut...",
    "A plan for the crossing was discussed... Officials then moved to other business and...",
    "What will happen to the old river crossing now that funds ran out? Nobody is...",
    "Bridge repairs approved by the county board on a narrow vote. Work starts in...",
])
def test_a_summary_that_cannot_stand_is_left_out(text):
    assert rn._short_description(text, "Bridge repairs approved by the county board") == ""


def test_dated_overflow_links_carry_a_summary_and_undated_ones_do_not():
    prior = [record(n, hours=n / 10) for n in range(1, 8)]
    prior[-1]["source"]["description"] = FIRST
    page, _, _ = compose(prior, quiet=True, view="fda-agency")
    assert f"Last coverage Dec 26, 19:18 UTC · {FIRST} [7]" in page
    undated = source(1, title="Night bus route approved", description=FIRST, undated=True)
    page, _, _ = compose([], quiet=True, sources=[undated], supporting_ids=[1])
    assert "Publication date unverified [1]" in page and FIRST not in page


CHIPS = ("SK Hynix will invest 4 billion dollars in an Indiana chip packaging plant employing "
         "1000 workers.")


def lone(intro, what=CHIPS, changed=()):
    story_item = item(1, "SK Hynix plans Indiana plant", what)
    briefing, meta = edition(story_item, changed=changed)
    briefing = briefing.replace("Lead [1].", f"{intro} [1]").replace("It happened.", what)
    return rn.compose(briefing, [source(1, chosen=True)], meta, [], "", NOW)[0]


def test_an_overview_that_only_repeats_its_one_story_is_dropped():
    intro = "SK Hynix will invest 4 billion dollars in an Indiana chip packaging plant."
    page = lone(intro)
    assert intro + " [1]" not in page and page.count("SK Hynix will invest") == 1
    assert "**What matters now**" in page


@pytest.mark.parametrize("intro", [
    "SK Hynix will invest 5 billion dollars in an Indiana chip packaging plant.",
    "Federal subsidies of 458 million dollars back the Hynix project announced this spring.",
    "Chip plant announced.",
])
def test_an_overview_with_something_of_its_own_stays(intro):
    assert intro in lone(intro)


@pytest.mark.parametrize("word", ["will not invest", "won't invest", "may invest"])
def test_an_overview_that_hedges_or_denies_differently_stays(word):
    intro = f"SK Hynix {word} 4 billion dollars in an Indiana chip packaging plant."
    assert intro in lone(intro)


def test_a_caption_and_what_follows_it_are_not_part_of_a_summary():
    said = "The foundation raised K250 million toward a K300 million dialysis machine for Zomba."
    junk = said + ' [caption id="attachment_1" width="600"] Read the latest breaking news on Nyasa Times.'
    assert rn._short_description(junk, "Foundation fundraises for dialysis") == said


def test_an_overview_beside_a_change_stays():
    intro = "SK Hynix will invest 4 billion dollars in an Indiana chip packaging plant."
    assert intro + " [1]" in lone(intro, changed=(1,))


TRIAL = ("HLX43 earns FDA breakthrough status after tumors shrank in 15 of 33 patients with rare thymic "
         "cancer\u2014but the early trial was small and had no comparison group")
CUT = TRIAL[:TRIAL.index("but the") + len("but the")]


@pytest.mark.parametrize("ellipsis", ["\u2026", "..."])
def test_a_cut_off_carried_headline_takes_the_complete_publisher_one(ellipsis):
    def shown(headline, original):
        old = record(headline=headline)
        old["source"]["title"] = original
        return compose([old], quiet=True)[0]

    assert f"**{TRIAL}** —" in shown(CUT + ellipsis, TRIAL)
    for original in (CUT + "...", TRIAL.replace("15 of 33", "3 of 33"), TRIAL + " <b>", ""):
        assert f"**{CUT}{ellipsis}**" in shown(CUT + ellipsis, original)
    # Too little to identify the headline by.
    assert "**HLX43 earns FDA\u2026**" in shown("HLX43 earns FDA\u2026", TRIAL)


@pytest.mark.parametrize("ellipsis", ["\u2026", "..."])
def test_a_cached_page_shows_the_whole_headline_without_being_rewritten(ellipsis):
    line = f"- **{CUT}{ellipsis}** \u2014 [ONGOING] Dec 26, 18:00 UTC \u00b7 Words. [3]"
    text = f"## FDA \u2014 Now\n\n**What matters now**\n\n{line}\n"
    sources = [{"n": 1}, {"n": 2}, {"n": 3, "carried": True, "title": TRIAL + " [7]"}]
    stored = json.dumps(sources)
    restored = rn.restore_cached_headlines(text, sources)
    assert restored == text.replace(CUT + ellipsis, TRIAL)
    assert "[7]" not in restored and restored.endswith("18:00 UTC \u00b7 Words. [3]\n")
    assert json.dumps(sources) == stored


@pytest.mark.parametrize("change", [
    {"carried": False}, {"n": 4}, {"title": "HLX43 earns FDA breakthrough status after a different trial"},
    {"title": None},
])
def test_a_cached_line_without_a_matching_carried_source_is_left_alone(change):
    text = f"- **{CUT}\u2026** \u2014 [ONGOING] Dec 26, 18:00 UTC [1]"
    source = dict({"n": 1, "carried": True, "title": TRIAL}, **change)
    assert rn.restore_cached_headlines(text, [source]) == text


def test_malformed_cached_input_is_returned_as_it_was():
    text = f"- **{CUT}\u2026** \u2014 [ONGOING] Dec 26, 18:00 UTC [9]"
    assert rn.restore_cached_headlines(text, [{"n": 1}]) == text
    assert rn.restore_cached_headlines(text, "junk") == text and rn.restore_cached_headlines(None, []) is None
    assert rn.restore_cached_headlines(text.replace("[9]", "[1]"), [None]) == text.replace("[9]", "[1]")


# --- latest reports that cannot be dated -------------------------------------

def refuse(monkeypatch, *keys, reason="stale_publication"):
    monkeypatch.setattr(route, "_source_freshness",
                        lambda url: {"fresh": url.rsplit("/", 1)[1] not in keys, "reason": reason})


@pytest.mark.parametrize("reason", ["stale_publication", "fetch_failed:URLError"])
def test_dated_earlier_reporting_stands_as_background(run, client, monkeypatch, reason):
    refuse(monkeypatch, "a", reason=reason)
    events = [story("a", "Ferry service resumes across the eastern strait", n_sources=1),
              older("old", RULING, n_sources=1)]
    response, calls, (briefing, meta, sources, _) = run(events, picks(1), earlier=[pick(2, RULING)])
    assert response.status_code == 200 and len(calls) == 2
    assert briefing.startswith("## Global News — Now\n\nWe could not verify the dates of the latest reports. "
                               "The coverage below is background, not a new development.\n\n**")
    assert RULING in briefing and "Ferry" not in briefing and "[NEW]" not in briefing
    assert "No significant" not in briefing and "No new or continuing" not in briefing
    assert meta["current_freshness_failed"] and meta["context_only"] and not meta["quiet"]
    assert response.json["current_freshness_failed"] and response.json["article_count"] == 0
    assert client.get("/api/now").json["current_freshness_failed"]
    assert meta["recent_publications"] == [] and not any(s["chosen"] for s in sources)
    assert meta["last_substantive"]["published"] == []


def test_an_earlier_story_whose_page_was_not_checked_cannot_stand_alone(run, monkeypatch):
    run.previous([OLD])
    refuse(monkeypatch, "a")
    events = [story("a", "Ferry service resumes across the eastern strait", n_sources=1), older("old", RULING)]
    response, _, (briefing, _, _, _) = run(events, picks(1), earlier=[pick(2, RULING)])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and briefing == "## Old\n\nold text"


def test_stories_in_focus_stay_under_their_own_heading(run, client, monkeypatch):
    run([story("m", MILL)], picks(1), [fact(1)], writer(item(1, "Mill line closes")))
    refuse(monkeypatch, "a")
    events = [story("a", FERRY, n_sources=1), older("old", RULING, n_sources=1)]
    _, _, (briefing, _, _, _) = run(events, picks(1), earlier=[pick(2, RULING)])
    assert "**Still in focus**" in briefing and "**What matters now**" not in briefing
    assert briefing.index("Mill line closes") < briefing.index(RULING)
    assert '"current_freshness_failed": true' in client.get("/api/now?stream=1").get_data(as_text=True)


@pytest.mark.parametrize("earlier", [[], None], ids=["nothing earlier", "no history"])
def test_with_no_dated_background_the_previous_page_stays(run, monkeypatch, earlier):
    run.previous([OLD])
    refuse(monkeypatch, "a")
    events = [story("a", "Ferry service resumes across the eastern strait", n_sources=1)]
    if earlier is not None:
        events.append(older("old", RULING))
    response, _, (briefing, _, _, _) = run(events, picks(1), earlier=[])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and briefing == "## Old\n\nold text"
    assert "source-freshness" in response.json["last_attempt_detail"]


def test_full_text_mode_still_fails_when_nothing_can_be_dated(run, monkeypatch):
    run.previous([OLD])
    refuse(monkeypatch, "a")
    monkeypatch.setattr(be.fulltext_fetch, "enabled", lambda: True)
    monkeypatch.setattr(be.fulltext_fetch, "enrich", lambda selected: (selected, {}))
    response, _, (briefing, _, _, _) = run(
        [story("a", "Ferry service resumes across the eastern strait", n_sources=1)], picks(1))
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and briefing == "## Old\n\nold text"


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
        assert "No significant" not in briefing and "widened" not in briefing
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
    # On the minute: a second is added to some rows below, which must stay a real time.
    recent = int((datetime.utcnow() - timedelta(hours=1)).strftime("%Y%m%d%H%M00"))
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


# --- earlier coverage, reviewed on its own -----------------------------------

def older(key, title, hours=40, **extra):
    return story(key, title, hours=hours, first=hours + 1, **extra)


WEAK = story("fresh", "Ferry service resumes across the eastern strait")
RULING = "Regulator approves a new infusion pump for home use"
CLOSURE = "Paper mill announces closure of its second line"


def pick(n, title, salience=4, reach="national", relevance="direct", quote=None):
    return {"id": n, "relevance": relevance, "salience": salience, "reach": reach, "quote": quote or title}


def cached(run):
    with sqlite3.connect(run.path) as con:
        row = con.execute("SELECT briefing, meta_json, sources_json, article_count FROM briefing_cache").fetchone()
    return row[0], json.loads(row[1]), json.loads(row[2]), row[3]


def test_earlier_coverage_is_reviewed_even_beside_a_full_current_pool(run):
    events = harbor_events(6) + [older("old", RULING)]
    response, calls, (briefing, meta, sources, _) = run(
        events, picks(1), [fact(1)], writer(item(1, "Ferry notice")), earlier=[pick(7, RULING)])
    prompts = [c for c in calls if "earlier coverage editor" in c]
    assert len(prompts) == 1 and RULING in prompts[0] and "7. [last seen" in prompts[0]
    assert all(RULING not in c for c in calls if c not in prompts)
    main, earlier = briefing.split("**Earlier coverage · last 48 hours**")
    seen = datetime.strptime(str(events[6]["latest_seen"]), "%Y%m%d%H%M%S")
    assert f"- {RULING} — Wire · Covered {seen:%b} {seen.day}, {seen:%H:%M} UTC [7]" in earlier
    assert RULING not in main and "[NEW]" not in earlier
    source = sources[6]
    assert source["n"] == 7 and source["earlier"] and source["supporting"] and not source["chosen"]
    assert response.json["article_count"] == 1 and meta["n_candidates"] == 7
    assert meta["desk_hours"] == [24, 48] and meta["earlier_ids"] == [7]
    assert meta["earlier_review"] == {"status": "ok", "considered": 1, "accepted": [7], "rejected": []}
    assert "earlier_selection" in meta["stage"] and not meta["widened"]
    assert all(RULING not in str(x) for x in meta["recent_publications"] + meta["rolling_stories"])
    assert all(d.get("impact") != RULING for d in meta["editorial_memory"].values())


def test_with_nothing_current_earlier_coverage_stands_on_its_own(run):
    _, calls, (briefing, meta, sources, _) = run([older("old", RULING)], earlier=[pick(1, RULING)])
    assert len(calls) == 1 and meta["window_hours"] == 24 and not meta["widened"]
    assert "This earlier reporting from the last 48 hours may still be useful." in briefing
    assert "No significant" not in briefing and "widened" not in briefing and "[NEW]" not in briefing
    assert meta["context_only"] and not any(s["chosen"] for s in sources)


def test_no_older_reports_means_no_extra_call(run):
    _, calls, (_, meta, _, _) = run([WEAK], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    assert len(calls) == 3 and meta["earlier_review"]["status"] == "skipped" and not meta["earlier_searched"]


def test_an_empty_recommendation_is_stated_truthfully(run):
    _, _, (briefing, meta, _, _) = run([older("old", RULING)])
    assert meta["quiet"] and "Reporting from the last 48 hours was also checked; nothing earlier qualified." in briefing


def test_stories_already_on_the_page_or_briefed_are_not_offered_as_earlier(run):
    run([WEAK], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    again = dict(older("fresh", WEAK["title"]), cluster_id=None)
    retold = older("retold", WEAK["title"] + " - Harbor News")
    _, calls, (briefing, meta, _, _) = run([again, retold, older("old", RULING)], earlier=[pick(1, RULING)])
    prompt = next(c for c in calls if "earlier coverage editor" in c)
    assert prompt.count("[last seen") == 1 and RULING in prompt
    assert briefing.index("Ferry resumes") < briefing.index("**Earlier coverage") < briefing.index(RULING)


@pytest.mark.parametrize("reply", [
    [pick(1, RULING, quote="Regulator approves a brand new pump today")],
    [pick(1, RULING, quote="Regulator approves a new")],
    [pick(1, RULING, relevance="background")],
    [pick(1, RULING, salience=2)],
    [pick(1, RULING, reach="local")],
    [pick(1, RULING, reach="sector", salience=3)],
    [pick(1, RULING), pick(1, RULING)],
    [pick(9, RULING)],
], ids=["invented", "too short", "background", "weak", "local", "minor sector", "duplicate", "unknown"])
def test_a_recommendation_that_fails_a_check_is_not_listed(run, reply):
    _, _, (briefing, meta, sources, _) = run([older("old", RULING)], earlier=reply)
    assert meta["earlier_review"]["status"] == "ok" and meta["earlier_ids"] == []
    assert RULING not in briefing and not any(s.get("earlier") for s in sources)


def test_older_than_the_core_needs_more_significance(run):
    events = [older("core", RULING, 30), older("deep", CLOSURE, 40)]
    _, _, (briefing, meta, _, _) = run(events, earlier=[pick(1, RULING, salience=3), pick(2, CLOSURE, salience=3)])
    # Global News has a 24-hour core, so both are past it.
    assert meta["earlier_ids"] == []
    with sqlite3.connect(run.path) as con:
        con.execute("DELETE FROM briefing_cache")
        con.execute("DELETE FROM briefing_history")
    _, _, (briefing, meta, _, _) = run(events, earlier=[pick(1, RULING), pick(2, CLOSURE)])
    assert meta["earlier_ids"] == [1, 2]


def test_stale_undated_and_unfetched_single_sources_are_refused(run, monkeypatch):
    titles = [RULING, CLOSURE, "Council approves a new night bus route downtown",
              "Museum returns artefacts to the island community", "Library reopens after a long roof project"]
    events = [older(k, t, n_sources=1) for k, t in zip("abcde", titles)]
    reasons = {"a": "current", "b": "no_publication_date", "c": "stale_publication", "d": "fetch_failed:URLError"}

    def check(url):
        key = url.rsplit("/", 1)[1]
        if key == "e":
            raise RuntimeError("resolver down")
        return {"fresh": key == "a", "reason": reasons[key]}

    monkeypatch.setattr(route, "_source_freshness", check)
    _, _, (briefing, meta, _, _) = run(events, earlier=[pick(n, t) for n, t in enumerate(titles, 1)])
    assert meta["earlier_ids"] == [1] and CLOSURE not in briefing
    assert len(meta["earlier_review"]["rejected"]) == 3


def test_a_thin_listing_without_a_summary_is_not_listed(run):
    event = dict(older("old", RULING), description=RULING)
    _, _, (_, meta, _, _) = run([event], earlier=[pick(1, RULING)])
    assert meta["earlier_ids"] == []


@pytest.mark.parametrize("reply", ["not json", {"id": 1}, [{"id": "1"}]], ids=["text", "object", "no shape"])
def test_a_broken_earlier_reply_never_reads_as_nothing_qualified(run, reply):
    _, _, (briefing, meta, _, _) = run([WEAK, older("old", RULING)], picks(1), [fact(1)],
                                       writer(item(1, "Ferry resumes")), earlier=reply)
    assert meta["earlier_review"]["status"] == "failed" and "Ferry resumes" in briefing
    assert "nothing earlier qualified" not in briefing and not meta["earlier_searched"]
    before = cached(run)
    response, _, _ = run([older("other", CLOSURE)], earlier=reply)
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and cached(run) == before


def test_unavailable_history_is_a_failure_and_never_an_empty_result(run):
    lost = {"_history": True, "_history_failed": True}
    _, calls, (briefing, meta, _, _) = run([WEAK, older("old", RULING), lost], picks(1), [fact(1)],
                                           writer(item(1, "Ferry resumes")))
    assert not any("earlier coverage editor" in c for c in calls)
    assert meta["earlier_review"] == {"status": "failed", "considered": 0, "accepted": [],
                                      "error": "earlier retrieval unavailable"}
    assert "Ferry resumes" in briefing and "nothing earlier qualified" not in briefing
    before = cached(run)
    response, calls, _ = run([lost])
    assert not calls and response.json["last_attempt_outcome"] == "failed:now_pipeline"
    assert cached(run) == before


def test_a_failed_history_query_is_marked_not_swallowed(monkeypatch):
    import articles
    import briefing

    class Con:
        def close(self):
            pass

    def broken(*args, **kwargs):
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(briefing, "get_db", lambda: Con())
    monkeypatch.setattr(articles, "global_now_candidates", lambda con, cutoff: [])
    monkeypatch.setattr(briefing, "_attach_new_coverage", lambda *a: None)
    monkeypatch.setattr(briefing, "_earlier_now_events", broken)
    assert briefing._fetch_now_events("")[0] == [{"_history": True, "_history_failed": True}]


@pytest.mark.parametrize(("core", "extended", "expected"), [
    (24, 48, "All reports here are beyond the core window and need salience 4 or more."),
    (72, 168, "Prefer reports from the last 72 hours; those need salience 3 or more."),
])
def test_the_earlier_editor_is_told_a_rule_it_can_follow(core, extended, expected):
    prompt = be._earlier_prompt([], "Global News", "", core, extended, datetime(2026, 12, 26))
    assert expected in prompt and "technical detail" not in prompt and "public warnings" in prompt
    assert ("Prefer reports from the last 24 hours" in prompt) is False


LICENCE = ("Diagnos (ADK TSXV) expands CARA System AI licence to new features",
           "DIAGNOS Receives Health Canada Amended Medical Device Licence of New Features to CARA System")


def licensed(key, title):
    return older(key, title, description=f"{title}, the company said in its announcement on Friday.")


@pytest.mark.parametrize("flip", [False, True])
def test_one_decision_is_listed_once_under_the_fuller_headline(run, flip):
    titles = list(LICENCE)[::-1] if flip else list(LICENCE)
    events = [licensed("a", titles[0]), licensed("b", titles[1]), older("c", CLOSURE)]
    _, _, (briefing, meta, _, _) = run(
        events, earlier=[pick(1, titles[0]), pick(2, titles[1]), pick(3, CLOSURE)])
    assert LICENCE[1] in briefing and LICENCE[0] not in briefing and CLOSURE in briefing
    assert meta["earlier_review"]["exclusions"] == [{"n": titles.index(LICENCE[0]) + 1, "why": "duplicate"}]


@pytest.mark.parametrize("other", [
    "DIAGNOS Receives Health Canada Medical Device Licence of New Features to NEXA System",
    "DIAGNOS expects to market new features of the CARA System next year",
])
def test_another_device_or_no_action_is_not_the_same_decision(other):
    assert not be._same_earlier_decision({"title": LICENCE[0]}, {"title": other})


def test_different_figures_are_different_decisions():
    first = {"title": "DIAGNOS licence adds 2 features to CARA System screening"}
    assert not be._same_earlier_decision(first, {"title": first["title"].replace("2", "3")})
    assert be._same_earlier_decision(first, dict(first))


@pytest.mark.parametrize("ending", ["\u2026", "..."])
def test_a_cut_off_headline_is_refused(run, ending):
    title = "DIAGNOS Receives Health Canada Amended Licence of New Features to CARA Syst" + ending
    _, _, (_, meta, _, _) = run([licensed("a", title)], earlier=[pick(1, title[:40])])
    assert meta["earlier_ids"] == []
    assert meta["earlier_review"]["exclusions"] == [{"n": 1, "why": "truncated title"}]


@pytest.mark.parametrize("name", ["U.S. FDA", "U.S. Food and Drug Administration"])
def test_a_quote_may_run_across_an_abbreviation(name):
    said = f"The {name} cleared the pump for home use."
    assert be._literal_quote({"title": "", "description": said + " More followed."}, said)
    assert not be._literal_quote({"title": said, "description": ""}, "cleared the pump for home use. More")


def test_every_refusal_says_why_without_repeating_the_reply(run):
    events = [older("a", RULING), older("b", CLOSURE)]
    reply = [pick(1, RULING, relevance="background"), pick(2, CLOSURE, quote="words that are not in the report"),
             pick(9, RULING), {"id": 4, "salience": "high"}]
    _, _, (_, meta, _, _) = run(events, earlier=reply)
    assert meta["earlier_review"]["exclusions"] == [
        {"n": 4, "why": "invalid shape"}, {"n": 1, "why": "relevance"}, {"n": 2, "why": "quote"},
        {"n": 9, "why": "unknown id"}]
    assert "not in the report" not in str(meta["earlier_review"])


def test_earlier_links_carry_a_short_distinct_publisher_description(run):
    said = "The agency cleared it for adults after a review of [3] two studies."
    _, _, (briefing, _, _, _) = run([older("old", RULING, description=said)], earlier=[pick(1, RULING)])
    # With nothing new, the summary opens the page and its entry keeps the date and citation.
    # Removing the publisher's own bracketed number changed the text, so it is not quoted.
    assert "UTC · The agency cleared it for adults after a review of two studies. [1]" in briefing
    assert "In earlier coverage" not in briefing


def carried_line(title, outlet="Health Wire"):
    old = record(headline="Administration appeals a ruling")
    old["text"] = "According to one outlet, the court decision stripped people of the requirement."
    old["source"].update(title=title, outlet=outlet)
    briefing, sources, meta = compose([old], quiet=True)
    assert sources[0]["title"] == title and meta["rolling_stories"] == [old]
    return briefing.strip().splitlines()[-1]


def test_a_carried_legal_challenge_uses_only_the_publisher_headline():
    title = "Trump CMS Appeals Decision Shielding ‘Medically Frail’ People From Medicaid Work Requirements"
    assert carried_line(title) == f"- **{title}** — [ONGOING] Dec 26, 18:00 UTC · Health Wire [1]"


@pytest.mark.parametrize("title", [
    "Charity appeals for winter coats as donations fall",
    "Court announces new opening hours for the public",
])
def test_other_carried_stories_keep_their_published_wording(title):
    line = carried_line(title)
    assert line.startswith("- **Administration appeals a ruling** —") and "According to one outlet" in line


def test_a_long_carried_headline_is_kept_whole():
    briefing, _, meta = compose([], quiet=True, sources=[source(1, title=TRIAL)], context_ids=[1])
    assert f"**{TRIAL}** —" in briefing and meta["rolling_stories"][0]["headline"] == TRIAL


def test_full_text_mode_keeps_its_own_path(run, monkeypatch):
    monkeypatch.setattr(be.fulltext_fetch, "enabled", lambda: True)
    monkeypatch.setattr(be.fulltext_fetch, "enrich", lambda selected: (selected, {}))
    _, calls, (_, meta, _, _) = run([older("old", RULING)], picks(1), [fact(1)])
    assert not any("earlier coverage editor" in c for c in calls) and meta["widened"]
    assert meta["earlier_review"]["status"] == "skipped"


@pytest.mark.parametrize("extended", [48, 72, 168])
def test_the_earlier_pool_is_exactly_the_feeds_window(extended):
    base = datetime(2026, 12, 26, 12)

    def event(hours):
        return {"title": f"Report number {hours} about a distinct matter", "link": f"https://e.test/{hours}",
                "latest_seen": int((base - timedelta(hours=hours)).strftime("%Y%m%d%H%M%S"))}

    events = [event(h) for h in (-1, 1, 24, 25, extended, extended + 1)]
    pool = route._earlier_pool(events, [], base - timedelta(hours=24), base - timedelta(hours=extended), 5)
    assert [e["link"] for e in pool] == ["https://e.test/25", f"https://e.test/{extended}"]
    assert [e["n"] for e in pool] == [5, 6]


def test_deep_reports_survive_a_saturated_recent_window(monkeypatch):
    import articles
    import briefing

    now = datetime(2026, 12, 26, 12)
    asked = []

    def window(con, view, start, en_only=True, end=None):
        asked.append((start, end))
        hours = (now - datetime.strptime(str(end), "%Y%m%d%H%M%S")).total_seconds() / 3600
        tag = "core" if hours < 48 else "deep"
        rows = 400 if tag == "core" else 3
        return [{"title": f"A distinct {tag} report number {n}", "url": f"https://{tag}.test/{n}",
                 "outlet_name": f"Outlet {n % 100 if tag == 'core' else 0}", "sort_key": end} for n in range(rows)]

    monkeypatch.setattr(articles, "_window_events", window)
    got = briefing._earlier_now_events(None, {"id": "medical-devices"}, "medical-devices", [], now)
    deep = [e for e in got if "deep" in e["url"]]
    assert len(got) == 24 and len(deep) == 3 and all(e["_history"] and e["new_coverage"] == [] for e in got)
    assert asked == [(20261223120000, 20261225115959), (20261219120000, 20261223115959)]
    # A current report is not offered again, and one outlet is capped per bucket.
    monkeypatch.setattr(articles, "_window_events", lambda *a, **k: [
        {"title": f"Same outlet report number {n}", "url": f"https://o.test/{n}", "outlet_name": "Wire"}
        for n in range(9)])
    current = [{"title": "x" * 20, "url": "https://o.test/0", "latest_seen": 20261226110000}]
    got = briefing._earlier_now_events(None, None, "", current, now)
    assert [e["url"] for e in got] == [f"https://o.test/{n}" for n in range(1, 6)]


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
    assert len(calls) == 2 and meta["quiet"] and meta["earlier_searched"]
    assert "earlier coverage editor" in calls[1] and RULING in calls[1]
    assert "Reporting from the last 48 hours was also checked; nothing earlier qualified." in briefing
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


# --- a week of desk history ---------------------------------------------------

def seed_history(path, entries):
    """(age in hours, view, product, sources) rows in a real history table."""
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE IF NOT EXISTS briefing_history (id INTEGER PRIMARY KEY, cache_key TEXT, "
                    "view_id TEXT, hours INTEGER, generated_at TEXT, product TEXT, sources_json TEXT, "
                    "briefing TEXT, article_count INTEGER)")
        for hours, view, product, sources in entries:
            at = (datetime.utcnow() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            con.execute("INSERT INTO briefing_history (cache_key, view_id, hours, generated_at, product, "
                        "sources_json, briefing, article_count) VALUES ('seed',?,0,?,?,?,'seeded',0)",
                        (view, at, product, sources if isinstance(sources, str) else json.dumps(sources)))


def told(title, **extra):
    return [dict({"title": title, "chosen": True, "link": "https://h.test/" + title[:12]}, **extra)]


HARBOUR = "Harbour dredging contract awarded to the Seaway consortium"


def test_history_is_this_desks_own_published_now_stories_of_the_past_week(run):
    import briefing

    seed_history(run.path, [
        (25, "_all", "now", told("Kept one day old")), (144, "_all", "now", told("Kept six days old")),
        (23, "_all", "now", told("Too fresh")), (192, "_all", "now", told("Too old")),
        (30, "us", "now", told("Another desk")), (30, "_all", "daily", told("A daily recap")),
        (30, "_all", "now", told("Carried", carried=True) + told("Supporting", supporting=True)
         + told("Unchosen", chosen=False) + told("Undated", undated=True) + [None, "x", 3]),
        (31, "_all", "now", "not json"),
    ])
    got = briefing.desk_history("", datetime.utcnow())
    assert [r["title"] for r in got] == ["Kept one day old", "Kept six days old"]
    assert [r["title"] for r in briefing.desk_history("us", datetime.utcnow())] == ["Another desk"]


def test_matching_history_reaches_only_the_fact_stage(run):
    # A cached edition that showed nothing: the history rows are not the baseline.
    run.previous([])
    seed_history(run.path, [(30, "_all", "now", told(HARBOUR) + told("Unrelated museum wing opens"))])
    _, calls, (briefing, meta, sources, _) = run(
        [story("d", HARBOUR)], picks(1), [fact(1)], writer(item(1, "Dredging contract awarded")))
    assert "DESK HISTORY" in calls[1] and calls[1].count(HARBOUR) >= 2 and "museum wing" not in calls[1]
    assert all("DESK HISTORY" not in c for c in (calls[0], calls[2])) and "museum" not in calls[2]
    assert meta["desk_history_status"] == "ok" and meta["desk_history_count"] == 1
    assert meta["delta_mode"] == "asof" and "What changed" not in briefing and "h.test" not in str(sources)


def test_history_that_is_already_the_baseline_or_absent_adds_nothing(run):
    run.previous([{"title": HARBOUR, "description": "Awarded.", "link": "https://h.test/base"}])
    seed_history(run.path, [(30, "_all", "now", told(HARBOUR))])
    _, calls, (_, meta, _, _) = run([story("d", HARBOUR)], picks(1), [fact(1)])
    assert all("DESK HISTORY" not in c for c in calls) and meta["desk_history_count"] == 0


def test_unreadable_history_never_fails_a_run(run, monkeypatch):
    def broken(view_id, now):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(route, "desk_history", broken)
    response, _, (_, meta, _, _) = run([story("d", HARBOUR)], picks(1), [fact(1)],
                                       writer(item(1, "Dredging contract awarded")))
    assert response.status_code == 200 and meta["desk_history_status"] == "unavailable"


# --- five earlier, selected by headline ---------------------------------------

def test_five_earlier_stories_can_be_chosen_by_their_headline(run):
    titles = [RULING, CLOSURE, "Council approves a new night bus route downtown",
              "Museum returns artefacts to the island community", "Library reopens after a long roof project",
              "Harbour dredging contract awarded to local consortium"]
    events = [older(f"k{n}", t) for n, t in enumerate(titles)]
    reply = [{k: v for k, v in pick(n, t).items() if k != "quote"} | {"quote_field": "title"}
             for n, t in enumerate(titles, 1)]
    _, calls, (briefing, meta, _, _) = run(events, earlier=reply)
    assert 'quote_field: "title"' in calls[0]
    assert meta["earlier_ids"] == [1, 2, 3, 4, 5] and all(t in briefing for t in titles[:5])


@pytest.mark.parametrize("item_", [
    {"id": 9, "relevance": "direct", "salience": 4, "reach": "national", "quote_field": "title"},
    {"id": 1, "relevance": "direct", "salience": 4, "reach": "national", "quote_field": "description"},
    dict(pick(1, RULING, quote="Regulator approves a brand new pump today"), quote_field="title"),
], ids=["unknown id", "other field", "invented quote kept"])
def test_the_headline_selector_does_not_rescue_a_bad_reply(run, item_):
    run([WEAK], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    _, _, (_, meta, _, _) = run([older("old", RULING)], earlier=[item_])
    assert meta["earlier_ids"] == []


# --- the quoted opening of a quiet page ---------------------------------------

SAID = "Crews restored the crossing on Friday after eight days of repair work."
ALSO_SAID = "The board said the second pier will be inspected again before the summer season."


def quiet_page(*rows, **meta):
    sources = [dict({"n": n, "chosen": True, "carried": True, "title": f"Head {n}", "outlet": "Wire",
                     "description": SAID}, **row) for n, row in enumerate(rows, 1)]
    lines = [f"- **Head {s['n']}** — [ONGOING] Dec 26, 18:00 UTC · {s['description']} [{s['n']}]" for s in sources]
    page = "## G — Now\n\n**What matters now**\n\n" + "\n\n".join(lines) + "\n"
    return page, rn.context_lead(page, sources, dict({"context_only": True}, **meta))


def test_a_quiet_page_opens_on_its_sources_own_words():
    _, page = quiet_page({}, {"description": SAID}, {"description": ALSO_SAID, "outlet": "Harbor News"})
    lead = (f"In earlier coverage, Wire reported: “{SAID}” [1] Harbor News reported: “{ALSO_SAID}” [3]")
    assert page.startswith(f"## G — Now\n\n{lead}\n\n**What matters now**")
    assert "- **Head 1** — [ONGOING] Dec 26, 18:00 UTC [1]" in page
    assert "- **Head 3** — [ONGOING] Dec 26, 18:00 UTC [3]" in page
    assert page.count(ALSO_SAID) == 1 and f"· {SAID} [2]" in page


@pytest.mark.parametrize("row", [
    {"undated": True}, {"related": True, "carried": False}, {"carried": False, "chosen": False},
    {"outlet": ""}, {"outlet": "<b>Wire</b>"}, {"title": "City appeals the court ruling on the bridge"},
    {"description": "Too short to quote here."}, {"description": "Is the crossing really safe to use again now?"},
    {"description": 'The mayor called it "a triumph" for the whole of the town.'},
    {"description": "Crews restored the crossing on Friday after eight days of repair..."},
    {"title": SAID.rstrip(".")},
])
def test_nothing_unsafe_is_quoted(row):
    before, page = quiet_page(row)
    assert page == before


@pytest.mark.parametrize("meta", [
    {"context_only": False}, {"fulltext_mode": True}, {"current_freshness_failed": True},
])
def test_current_full_text_and_failed_pages_get_no_quoted_opening(meta):
    before, page = quiet_page({}, **meta)
    assert page == before


@pytest.mark.parametrize("description", [
    "The docs reveal a far closer relationship than what was previously known.",
    "The Senate added the requirement after an investigation into the VA claim errors.",
    "Crews restored the crossing on Friday, raising fears about the second pier.",
    "This decision ends eight days of repair work on the river crossing.",
    "A new study finds the crossing was restored after eight days of repair work.",
    "By Another Paper — Crews restored the crossing on Friday after eight days of repair work.",
    "Crews restored the crossing [3] on Friday after eight days of repair work.",
    "crews restored the crossing on Friday after eight days of repair work.",
])
def test_detached_speculative_or_altered_summaries_are_not_quoted(description):
    before, page = quiet_page({"description": description})
    assert page == before


def test_the_outlets_own_byline_is_left_out_of_the_quotation():
    _, page = quiet_page({"description": f"By Wire — {SAID}"})
    assert f"In earlier coverage, Wire reported: “{SAID}” [1]" in page
    assert "By Wire" not in page and "UTC [1]" in page


def test_a_route_run_quotes_the_earlier_story_and_keeps_memory(run):
    events = [older("old", RULING, description="Adults were cleared to use it after reviewers weighed two "
                                               "separate clinical studies.")]
    _, _, (briefing, meta, sources, _) = run(events, earlier=[pick(1, RULING)])
    assert "In earlier coverage, Wire reported: “Adults were cleared to use it" in briefing
    assert briefing.count("clinical studies") == 1 and briefing.count("[1]") == 2
    assert meta["recent_publications"] == [] and sources[0]["description"].endswith("studies.")


def test_both_cached_read_paths_restore_the_headline(run, client):
    run.previous([])
    line = f"- **{CUT}\u2026** \u2014 [ONGOING] Dec 26, 18:00 UTC [1]"
    with sqlite3.connect(run.path) as con:
        con.execute("UPDATE briefing_cache SET briefing=?, sources_json=?",
                    (f"## G \u2014 Now\n\n{line}\n", json.dumps([{"n": 1, "carried": True, "title": TRIAL}])))
    assert TRIAL in client.get("/api/now").json["briefing"]
    from routes import pages

    assert "no comparison group" in pages._now_html("")[0]


# --- the optional checked overview --------------------------------------------

PUMP = "The pump remains limited to adults while a study of children has not reported results."
MILL = "About 300 workers still do not know whether the second line will reopen this year."


def opening_sources(**second):
    base = {"outlet": "Wire", "link": "https://s.test/x"}
    return [dict(base, n=1, title="Regulator clears infusion pump", description=PUMP, carried=True, chosen=True),
            dict(base, **{"n": 2, "link": "https://s.test/y", "title": "Paper mill closes line", "description": MILL, "supporting": True,
                          "earlier": True, **second})]


def desk(sources=None, items=None, verdicts=None, **meta):
    calls = []
    items = [{"id": 1, "text": PUMP}, {"id": 2, "text": MILL}] if items is None else items

    def chat(prompt, max_tokens, temperature):
        calls.append(prompt)
        reply = items if "for a news desk" in prompt else {"1": "1.1", "2": "2.1"} if verdicts is None else verdicts
        return (reply if isinstance(reply, str) else json.dumps(reply)), {}

    meta = dict({"context_only": True}, **meta)
    return be.desk_opening(opening_sources() if sources is None else sources, meta, chat), calls, meta


def test_two_checked_sentences_cite_their_own_sources():
    text, calls, meta = desk()
    assert text == f"{PUMP} [1] {MILL} [2]" and len(calls) == 2
    assert set(meta["stage"]) == {"desk_opening", "desk_opening_check"}
    related = opening_sources(earlier=False, related=True)
    assert desk(related)[0] == f"{PUMP} [1] Related reporting: {MILL} [2]"
    # Related reporting cannot lead.
    assert not desk(related, items=[{"id": 2, "text": MILL}, {"id": 1, "text": PUMP}])[0]


@pytest.mark.parametrize(("sources", "meta"), [
    (opening_sources()[:1], {}), (opening_sources(link="https://s.test/x"), {}),
    (opening_sources(undated=True), {}), (opening_sources(description="Short."), {}),
    (opening_sources(outlet=""), {}), (opening_sources(supporting=False, earlier=False), {}),
    (None, {"context_only": False}), (None, {"fulltext_mode": True}), (None, {"current_freshness_failed": True}),
], ids=["one source", "same page", "undated", "thin", "no outlet", "not shown", "new news", "full text", "undatable"])
def test_no_call_without_two_shown_sources_on_a_quiet_page(sources, meta):
    text, calls, _ = desk(sources, **meta)
    assert text == "" and not calls


@pytest.mark.parametrize("items", [
    "not json", [{"id": 1, "text": PUMP}], [{"id": 1, "text": PUMP}, {"id": 1, "text": PUMP}],
    [{"id": 1, "text": PUMP}, {"id": 9, "text": MILL}], [{"id": "1", "text": PUMP}, {"id": 2, "text": MILL}],
    [{"id": 1, "text": PUMP}, {"id": 2, "text": MILL.replace("300", "900")}],
    [{"id": 1, "text": PUMP}, {"id": 2, "text": MILL.replace("second line", "7 lines")}],
    [{"id": 1, "text": PUMP}, {"id": 2, "text": MILL.replace("workers", "Zephyr workers")}],
    [{"id": 1, "text": "Regulator clears the infusion pump for the public."}, {"id": 2, "text": MILL}],
    [{"id": 1, "text": PUMP[:-1]}, {"id": 2, "text": MILL}],
    [{"id": 1, "text": PUMP.replace("results.", "results today.")}, {"id": 2, "text": MILL}],
], ids=["junk", "one", "same source", "unknown id", "string id", "number", "single digit", "name", "headline", "unfinished",
        "relative date"])
def test_a_doubtful_sentence_drops_the_whole_overview(items):
    text, calls, _ = desk(items=items)
    assert text == "" and len(calls) == 1


@pytest.mark.parametrize("verdicts", [
    {"1": "1.1", "2": None}, {"1": "2.1", "2": "1.1"}, {"1": "1.1"}, {"1": "1", "2": "2"}, "not json", [],
], ids=["rejected", "other source", "missing", "bare id", "junk", "not an object"])
def test_the_second_call_has_to_accept_both_from_their_own_source(verdicts):
    assert desk(verdicts=verdicts)[0] == ""


@pytest.mark.parametrize("description", [
    "The company cleared the site and moved every worker to another plant nearby.",
    "The device was cleared for adults after reviewers weighed two separate studies.",
    "Regulators approve a new infusion pump for home use by adult patients.",
])
def test_vague_or_restating_summaries_are_no_longer_quoted(description):
    title = "Regulators approve new infusion pump for home use by adult patients"
    before, page = quiet_page({"description": description, "title": title})
    assert page == before


@pytest.mark.parametrize("enabled", [True, False])
def test_the_overview_is_opt_in_and_leads_a_quiet_route_run(run, monkeypatch, enabled):
    monkeypatch.setenv("GDELT_DESK_OPENING", "1" if enabled else "0")
    pump = older("a", RULING, description=PUMP)
    mill = older("b", CLOSURE, description=MILL)
    asked = []
    monkeypatch.setattr(be, "desk_opening", lambda sources, meta, chat: asked.append(1)
                        or f"{PUMP} [1] {MILL} [2]")
    _, _, (briefing, meta, _, _) = run([pump, mill], earlier=[pick(1, RULING), pick(2, CLOSURE)])
    assert bool(asked) is enabled and bool(meta.get("desk_opening")) is enabled
    assert ("**In context**" in briefing) is enabled
    if enabled:
        assert briefing.index("**In context**") < briefing.index("**Earlier coverage")
    else:
        assert "In earlier coverage, Wire reported" in briefing


def test_the_prompt_puts_the_desks_own_source_first():
    base = opening_sources()
    listed = [dict(base[1], n=2, earlier=False, related=True), base[0]]
    text, calls, _ = desk(listed)
    assert "Use source 1 FIRST" in calls[0] and calls[0].index('"1": {') < calls[0].index('"2": {')
    assert "Never add consequences, implications" in calls[0] and "what is at stake" not in calls[0]
    assert text.startswith(PUMP) and '"1.1"' in calls[1] and '"2.1"' in calls[1]


def test_a_single_trial_story_keeps_its_bullet_and_whole_title():
    description = ("HLX43 earned breakthrough status after tumors shrank in 15 patients with rare thymic "
                   "cancer in an early trial.")
    before, page = quiet_page({"title": TRIAL, "description": description})
    assert page == before and "In earlier coverage" not in page
    assert rn._restates(description, TRIAL)
    briefing, _, _ = compose([], quiet=True, sources=[source(1, title=TRIAL, description=description)],
                             context_ids=[1])
    assert f"- **{TRIAL}** —" in briefing and "In earlier coverage" not in briefing
    assert description not in briefing


@pytest.mark.parametrize("second", [
    {"description": "The administration asked for a ruling that critics say would strip M"},
    {"description": MILL[:-1] + "..."}, {"description": MILL[:-1] + "\u2026"},
    {"description": MILL + " " + "More detail followed. " * 25}, {"title": "Paper mill closes " * 20},
    {"description": MILL + ' [caption id="attachment_1"] Photo of the mill.'},
    {"title": "State appeals ruling on Medicaid work requirements"},
    {"description": "The state has challenged a judge's injunction protecting medically frail enrollees."},
], ids=["cut off", "dots", "ellipsis", "long summary", "long title", "caption", "appeal headline",
        "challenge summary"])
def test_sources_that_could_be_read_backwards_are_never_sent(second):
    text, calls, _ = desk(opening_sources(**second))
    assert text == "" and not calls


# --- carried copies and site taglines -----------------------------------------

HOUSE_PASSES = "House passes AI chip export restrictions, sending bill to Trump\u2019s desk"
CONGRESS_PASSES = "US Congress passes sweeping chip export controls targeting China, pending Trump\u2019s signature"
TAGLINE = "Vulnerability intelligence and regulatory resources for product security incident response teams"


def carried_bill(n, title, hours, said):
    row = record(n, headline=title, hours=hours)
    row["text"] = said
    return row


def test_two_carried_wordings_of_one_bill_show_once():
    newer = carried_bill(2, CONGRESS_PASSES, 1, "Congress sent the measure on.")
    older_row = carried_bill(1, HOUSE_PASSES, 5, "The House acted last.")
    briefing, sources, meta = compose([newer, older_row], quiet=True)
    assert CONGRESS_PASSES in briefing and HOUSE_PASSES not in briefing
    assert [s["title"] for s in sources] == [CONGRESS_PASSES] and "[2]" not in briefing and "[1]" in briefing
    assert "The House acted last." not in briefing
    assert [r["headline"] for r in meta["rolling_stories"]] == [CONGRESS_PASSES]


def test_carried_bills_for_different_destinations_both_stay():
    other = CONGRESS_PASSES.replace("China", "Russia")
    china = HOUSE_PASSES.replace("restrictions", "restrictions targeting China")
    briefing, sources, _ = compose([carried_bill(2, other, 1, "One."), carried_bill(1, china, 5, "Two.")],
                                   quiet=True)
    assert other in briefing and china in briefing and len(sources) == 2


@pytest.mark.parametrize("description", [TAGLINE, TAGLINE + "."])
def test_a_site_tagline_is_not_a_summary(description):
    assert rn._short_description(description, "Flaw found in pump firmware") == ""
    briefing, _, _ = compose([], quiet=True, sources=[source(1, title="Flaw found in pump firmware",
                                                             description=description, outlet="Wire")],
                             context_ids=[1])
    assert "Flaw found in pump firmware" in briefing and "response teams" not in briefing
    assert "In earlier coverage" not in briefing
