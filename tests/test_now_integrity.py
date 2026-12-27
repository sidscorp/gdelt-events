"""Now editorial gates: what counts as published, repeated, changed or quiet.

Route tests run the real pipeline with a scripted model. No network, no real data.
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

import now_integrity as ni  # noqa: E402
from routes import api_briefing as route  # noqa: E402
from test_briefing_now_routes import client, users_db, worker_headers  # noqa: E402, F401


def stamp(**ago):
    return int((datetime.utcnow() - timedelta(**ago)).strftime("%Y%m%d%H%M%S"))


def text_stamp(**ago):
    return (datetime.utcnow() - timedelta(**ago)).strftime("%Y-%m-%d %H:%M:%S")


# --- published ---------------------------------------------------------------

SOURCES = [{"n": 1, "title": "One", "chosen": True}, {"n": 2, "title": "Passed over", "chosen": False},
           {"n": 3, "title": "Three", "chosen": True}]


def test_published_is_what_the_edition_showed():
    payload = {"what_matters_now": [{"id": 3, "headline": "Third", "what_happened": "It did."},
                                    {"id": 9, "headline": "Unknown"}]}
    shown = ni.published(SOURCES, payload)
    assert [(s["n"], s["headline"], s["text"]) for s in shown] == [(3, "Third", "It did.")]
    assert "headline" not in SOURCES[2]
    assert ni.published(SOURCES, {"what_matters_now": []}) == []
    assert [s["n"] for s in ni.published(SOURCES, None)] == [1, 3]
    assert [s["title"] for s in ni.published([{"title": "Legacy"}], None)] == ["Legacy"]


# --- same event --------------------------------------------------------------

BASE = "Court orders Harbor Authority to halt dredging in the northern channel"


@pytest.mark.parametrize("other", [
    BASE,
    BASE + " - Coastal Gazette",
    "Breaking: court orders the Harbor Authority to halt dredging in northern channel",
])
def test_the_same_words_in_the_same_order_are_one_event(other):
    assert ni.same_event({"title": BASE}, {"title": other})
    assert ni.same_event({"headline": BASE}, {"title": other})


@pytest.mark.parametrize("other", [
    "Court orders Harbor Authority to halt dredging in the southern channel",
    "Court orders Airport Authority to halt dredging in the northern channel",
    "Court orders Harbor Authority not to halt dredging in the northern channel",
    "Court orders Harbor Authority to resume dredging in the northern channel",
    "Harbor Authority orders court to halt dredging in the northern channel",
])
def test_a_different_place_actor_action_or_order_is_another_event(other):
    assert not ni.same_event({"title": BASE}, {"title": other})


def test_numbers_separate_events_and_links_join_them():
    assert not ni.same_event({"title": "Ferry fire leaves 3 dead near the old port"},
                             {"title": "Ferry fire leaves 5 dead near the old port"})
    assert not ni.same_event({"title": "Flight 214 diverted after engine warning light"},
                             {"title": "Flight 241 diverted after engine warning light"})
    assert not ni.same_event({"title": "Update"}, {"title": "Update"})
    assert ni.same_event({"title": "a", "link": "u"}, {"title": "b", "link": "u"})
    assert ni.same_event({"cluster_id": "c"}, {"cluster_id": "c"})
    assert not ni.same_event({"cluster_id": None, "link": ""}, {"cluster_id": None, "link": ""})


def test_syndicated_summary_needs_related_titles_and_matching_numbers():
    body = "The regional utility said crews restored power to most homes after the storm passed overnight"
    a = {"title": "Utility restores power after storm", "description": body}
    assert ni.same_event(a, {"title": "Power restored after storm, utility says", "description": body})
    assert not ni.same_event(a, {"title": "School board votes on budget plan", "description": body})
    assert not ni.same_event(dict(a, title="Utility restores power to 40 homes"),
                             {"title": "Utility restores power to 90 homes", "description": body})


def test_dedupe_keeps_the_first_in_order():
    items = [{"n": 2, "title": BASE}, {"n": 1, "title": "Something else happened at the old mill"},
             {"n": 3, "title": BASE + " | Wire"}]
    assert [i["n"] for i in ni.dedupe(items)] == [2, 1]


# --- change gate -------------------------------------------------------------

NOW = datetime(2026, 12, 26, 18, 0)
BASELINE = NOW - timedelta(hours=3)
CLAIM = "The judge extended the injunction through March"


def at(hours_before_now):
    return int((NOW - timedelta(hours=hours_before_now)).strftime("%Y%m%d%H%M%S"))


def member(url="https://new.test/1", hours=1, title="Judge extended dredging injunction through March",
           description=""):
    return {"url": url, "crawled_at": at(hours), "title": title, "description": description}


def event(members=(), latest=1, **extra):
    return {"title": BASE, "link": "https://site.test/event", "cluster_id": "c1",
            "latest_seen": at(latest), "new_coverage": list(members), "latest_coverage": [], **extra}


PRIOR = [{"cluster_id": "c1", "link": "https://site.test/event", "headline": BASE,
          "text": "A court halted dredging.", "evidence": ["https://old.test/1"],
          "latest_coverage": [{"url": "https://old.test/2", "title": "Court halts channel dredging work"}]}]


def gated(members=(), claim=CLAIM, baseline=BASELINE, prior=PRIOR, **extra):
    ev = {"material_change": claim}
    why = ni.gate(event(members, **extra), ev, prior, baseline, NOW)
    return ev, why


def test_a_new_dated_report_stating_the_change_qualifies():
    ev, why = gated([member()])
    assert why is None and ev["_repeat"]
    assert ev["material_change"] == CLAIM and ev["change_url"] == "https://new.test/1"


@pytest.mark.parametrize(("members", "kwargs"), [
    ([member(url="https://old.test/1")], {}),
    ([member(url="https://old.test/2")], {}),
    ([member(title="Court halts channel dredging work", description=CLAIM)], {}),
    ([member(title="Harbor board meets on unrelated parking fees")], {}),
    ([member(hours=5)], {}),
    ([member(hours=-1)], {}),
    ([member()], {"baseline": None}),
    ([member()], {"latest": 4}),
    ([member()], {"claim": "New story not previously briefed"}),
    ([member()], {"claim": "A court halted the dredging"}),
    ([member()], {"claim": "The judge extended the injunction through March 2028"}),
    ([], {}),
], ids=["recrawled evidence", "recrawled coverage", "new outlet, old headline", "wrong attribution",
        "before the baseline", "from the future", "no baseline", "event not updated", "generic claim",
        "already told", "unsupported number", "no report"])
def test_anything_less_is_not_a_change(members, kwargs):
    ev, why = gated(members, **kwargs)
    assert ev["material_change"] is None and ev["change_url"] is None and why


def test_a_single_article_uses_its_own_text_but_not_when_it_was_already_shown():
    own = member(url="https://site.test/one", title="")
    single = {"title": "Judge extended the injunction through March", "url": "https://site.test/one",
              "link": "https://site.test/one", "cluster_id": None}
    ev, _ = gated([own], prior=[], **single)
    assert ev["change_url"] == "https://site.test/one" and not ev["_repeat"]
    ev, _ = gated([own], prior=[{"link": "https://site.test/one"}], **single)
    assert ev["material_change"] is None and ev["_repeat"]


@pytest.mark.parametrize("title", [
    "Judge rejects bid to extend injunction through March",
    "Judge has not extended the injunction through March",
    "Judge didn't extend the injunction through March",
    "Judge may extend the injunction through March",
    "Judge denied the extended injunction through March",
    "Judge extended? The injunction through March is disputed",
    "Did the judge extend the injunction through March?",
    "Injunction through March extended the judge's term",
    "Judge sued by critic who extended the injunction through March",
    "Judge arrives. Extended injunction through March",
    "Opponents claim the judge extended the injunction through March",
    "Judge extended the injunction through March, opponents said",
    "Judge’s critic extended the injunction through March",
    "Critic of judge’s extended injunction through March",
    "Judge extended injunction through March 2028",
    "Judge extended the injunction through 9 March",
])
def test_a_report_that_does_not_say_the_claim_cannot_support_it(title):
    ev, why = gated([member(title=title)])
    assert ev["material_change"] is None and why, title


def test_the_claim_is_not_assembled_from_two_fields_or_reversed():
    ev, _ = gated([member(title="Judge extended", description="Injunction through March")])
    assert ev["material_change"] is None
    ev, _ = gated([member(title="Harbor Authority sues the city council over dredging")],
                  claim="The city council sues Harbor Authority", prior=[])
    assert ev["material_change"] is None
    ev, _ = gated([member()], claim="First report")
    assert ev["material_change"] is None
    ev, why = gated([member(title="Port update", description="Crews wait. The judge extended the "
                                                             "injunction through March, the clerk wrote.")])
    assert why is None and ev["material_change"] == CLAIM


@pytest.mark.parametrize(("claim", "source"), [
    ("Regulator fined the operator 5 million", "Regulator fined the operator $5 million"),
    ("Regulator fined the operator 5 million", "Regulator fined the operator 1.5 million"),
    ("Regulator fined the operator 5 million", "Regulator fined the operator 5 billion"),
    ("Regulator fined the operator 5", "Regulator fined the operator 5 percent"),
    ("Regulator fined the operator 5", "Regulator fined the operator 5.5"),
    ("Regulator fined the operator $5 million", "Regulator fined the operator €5 million"),
    ("Police charged Smith", "Police charged Smith’s brother"),
    ("Harbor sued the city", "The city sued Harbor"),
])
def test_magnitudes_units_and_owners_cannot_be_cut_off(claim, source):
    assert not ni._states(claim, source)


@pytest.mark.parametrize(("claim", "source"), [
    ("Regulator fined the operator $5 million", "Regulator fined the operator $5 million, records show."),
    ("The judge extended the injunction, citing new evidence",
     "The judge extended the injunction, citing new evidence."),
    ("Officials said the judge extended the injunction", "Officials said the judge extended the injunction."),
])
def test_a_sentence_copied_whole_is_accepted(claim, source):
    assert ni._states(claim, source)


LOTS = {"cluster_id": "c1", "title": "Maker recalls infusion pump lots",
        "headline": "Maker recalls infusion pump lots", "text": "Maker recalled 20 lots of infusion pumps."}


@pytest.mark.parametrize(("claim", "said", "kept"), [
    ("Maker recalled 25 lots of infusion pumps", "Maker recalled 25 lots of infusion pumps.", True),
    ("Maker recalled 30 lots of infusion pumps", "Maker recalled 25 lots of infusion pumps.", False),
    ("Maker recalled 20 lots of infusion pumps", "Maker recalled 20 lots of infusion pumps.", False),
    ("Maker recalled 25 lots of infusion pumps", "Critics claim maker recalled 25 lots of infusion pumps.", False),
], ids=["new figure", "wrong figure", "unchanged reprint", "attributed"])
def test_a_changed_figure_is_an_update_under_the_same_headline(claim, said, kept):
    report = member(title="Maker recalls infusion pump lots", description=said)
    ev, why = gated([report], claim=claim, prior=[LOTS])
    assert (ev["material_change"] == claim) is kept, why


PROCEDURE = ("Veterinary cardiologists implanted a pacemaker in a chimpanzee at a Florida sanctuary.")


def test_a_named_earlier_item_needs_more_than_two_shared_words():
    record = {"title": "Florida chimpanzee receives pacemaker", "description": PROCEDURE}
    assert ni.recalls({"title": "Heart device fitted to sanctuary ape", "description": PROCEDURE}, record)
    assert not ni.recalls({"title": "Florida sanctuary expands", "description": "More room for apes."}, record)
    barrier = "Mayor {} opened a new flood barrier beside the river in {} after years of delay."
    old = {"title": "Barrier opens", "description": barrier.format("Alice Jones", "Leeds")}
    assert not ni.recalls({"title": "Flood barrier opens",
                           "description": barrier.format("Carol Smith", "York")}, old)
    assert not ni.recalls({"title": "Flood barrier opens",
                           "description": barrier.format("Alice Jones", "Leeds") + " It cost 40 million."},
                          dict(old, text="It cost 90 million."))


@pytest.fixture
def widening(monkeypatch):
    """Full-text mode, the one path that still widens the main pipeline to 72 hours."""
    import briefing_evidence

    monkeypatch.setattr(briefing_evidence.fulltext_fetch, "enabled", lambda: True)
    monkeypatch.setattr(briefing_evidence.fulltext_fetch, "enrich", lambda selected: (selected, {}))


# --- frozen audit reports ----------------------------------------------------

def report(title, description):
    return {"title": title, "description": description}


CHIMP = report("Florida chimpanzee becomes the first to receive a lifesaving pacemaker",
               "An aging chimpanzee in Florida has become the first of his species to get a lifesaving "
               "pacemaker, according to the doctors who completed the operation.")
CHIMP_RETOLD = report("A Chimp\u2019s New Beat",
                      "A chimpanzee named Roger becomes the first of his species to receive a leadless "
                      "pacemaker, offering new hope for treating heart disease in great apes.")
HORMUZ = [
    report("Two ships catch fire after projectile strikes in Strait of Hormuz",
           "Two commercial vessels caught fire after unidentified projectiles struck them in separate "
           "incidents in the Strait of Hormuz on Sunday, December 20"),
    report("Two Vessels Struck, Set Ablaze in Hormuz",
           "Two vessels were struck by unknown projectiles in the Strait of Hormuz, sparking fires on "
           "board both ships on Sunday"),
    report("Strait of Hormuz Latest: Two More Ships Struck and Set Ablaze",
           "Two commercial vessels were hit by unidentified projectiles and caught fire in the Strait "
           "of Hormuz, according to UKMTO"),
]
MINES = [
    report("Four More Tankers Catch Fire After Striking Naval Mine in Strait of Hormuz, Iran Army Says",
           "Iran's Army said four additional oil tankers caught fire overnight after striking naval "
           "mines in a restricted area east of the Strait of Hormuz."),
    report("Two oil tankers struck sea mines in Strait of Hormuz",
           "Two oil tankers struck sea mines in the Strait of Hormuz and caught fire on Sunday."),
]


@pytest.mark.parametrize(("a", "b"), [(CHIMP, CHIMP_RETOLD), (HORMUZ[0], HORMUZ[1]),
                                      (HORMUZ[0], HORMUZ[2]), (HORMUZ[1], HORMUZ[2])])
def test_frozen_retellings_are_one_event_without_a_model(a, b):
    assert ni.same_event(a, b) and ni.same_event(b, a)
    assert ni.recalls(a, b) and ni.corroborates(a, b)


@pytest.mark.parametrize("other", MINES + [
    report("Texas chimpanzee receives pacemaker",
           "A chimpanzee in Texas has become the first of his species to get a pacemaker."),
    report("Chimpanzee pacemaker plan abandoned",
           "A chimpanzee will not become the first of his species to receive a pacemaker."),
    report("Zoo chimpanzee gets a new home",
           "An aging chimpanzee in Florida has moved, according to the doctors who completed checks."),
])
def test_lookalikes_stay_separate(other):
    assert not any(ni.same_event(source, other) for source in [CHIMP, CHIMP_RETOLD] + HORMUZ)


# Rows as captured, publisher suffix, dateline and truncation included.
ROW_9 = dict(report(CHIMP["title"] + " | Texarkana Gazette", CHIMP["description"]), outlet="Texarkana Gazette")
ROW_31 = dict(CHIMP_RETOLD)
ROW_6 = dict(report(
    HORMUZ[0]["title"],
    "ASM, Philippine Canadian Inquirer December 21, 2026 Two commercial vessels caught fire after "
    "unidentified projectiles struck them in separate incidents in the Strait of Hormuz on Sunday, "
    "December 20, raising [\u2026]"), outlet="Philippine Canadian Inquirer")
ROW_18 = report(
    "Two Vessels Struck, Set Ablaze in Hormuz",
    'Two vessels were struck by "unknown" projectiles in the Strait of Hormuz, sparking fires on board '
    "both ships on Sunday, the British maritime agency UKMTO said. Since the start of the Middle East "
    "war in late February, Teh")


@pytest.mark.parametrize(("a", "b"), [(ROW_9, ROW_31), (ROW_6, ROW_18)], ids=["rows 9/31", "rows 6/18"])
def test_captured_rows_are_one_event(a, b):
    assert ni.same_event(a, b) and ni.same_event(b, a)
    assert ni.recalls(a, b) and ni.recalls(b, a)


def test_only_a_dateline_naming_the_publisher_is_removed():
    body = "Police in Leeds arrested a man on March 3, 2026 after the fire."
    assert ni._summary_text(body, "Wire") == body == ni._summary_text(body, None)
    assert ni._summary_text(ROW_6["description"], ROW_6["outlet"]).startswith("Two commercial vessels")
    assert ni._summary_text(ROW_6["description"], "Another Paper") == ROW_6["description"]


def test_reports_without_a_summary_are_not_compared_loosely():
    assert not ni.same_event(HORMUZ[0], {"title": HORMUZ[1]["title"]})


def test_a_station_after_the_bar_is_not_part_of_the_headline():
    title = "Senate passes the water infrastructure funding bill"
    body = "Lawmakers approved the measure late on Tuesday."
    for tail in ("105.9 - KNRS", "News Radio 1040", "KNRS"):
        assert ni.same_event(report(f"{title} | {tail}", body), report(title, body)), tail
    assert not ni.same_event({"title": f"{title} | Veto expected"}, {"title": title})


def test_an_identical_headline_over_a_different_count_is_not_the_same_report():
    title = "Maker recalls infusion pumps over battery fault"
    assert not ni.same_event(report(title, "The maker recalled 20 lots."), report(title, "The maker recalled 25 lots."))
    assert ni.same_event(report(title, "Announced December 20: 25 lots."), report(title, "Announced December 21: 25 lots."))


def test_frozen_vessel_reports_reach_the_writer_once(run):
    events = [dict(story(str(i), r["title"]), description=r["description"]) for i, r in enumerate(HORMUZ)]
    _, calls, (_, _, sources, _) = run(events, picks(1, 2, 3), [fact(1)], writer(item(1, "Two ships struck")))
    assert "STORY 2" not in calls[1] and "STORY 3" not in calls[1]
    assert [s["n"] for s in sources if s["chosen"]] == [1]


def test_a_merged_report_stands_for_its_story_in_a_widened_window(run, widening):
    reports = [report("Dock workers approve new contract", "Dock workers approved a new contract."),
               report("Port labour deal approved by dock union",
                      "Dock workers approved a contract covering crane operators at the port."),
               report("Crane operators win port agreement", "Crane operators at the port are covered.")]
    assert not ni.corroborates(reports[0], reports[2])
    events = [dict(story(str(i), r["title"], hours=30, first=40), description=r["description"])
              for i, r in enumerate(reports)]
    consolidation = [fact(1), dict(fact(2), same_event_as=1), dict(fact(3), same_event_as=2)]
    _, _, (_, meta, sources, _) = run(events, picks(1, 2, 3), consolidation)
    assert meta["widened"] and [s["n"] for s in sources if s["chosen"]] == [1]


def test_a_widened_window_does_not_list_what_was_already_briefed(run, widening):
    run.previous([OLD])
    events = [story("dredge", BASE, hours=30, first=40),
              story("new", "Library reopens after a long roof replacement project", hours=30, first=40)]
    _, _, (briefing, meta, sources, _) = run(events, picks(1, 2), [fact(1), fact(2)])
    assert "Library reopens" in briefing and BASE not in briefing
    assert [s["n"] for s in sources if s["chosen"]] == [2]
    assert [(r["n"], r["why"]) for r in meta["gate_rejections"]] == [
        (1, "previously briefed; not repeated in earlier coverage")]

    run.previous([OLD])
    _, _, (briefing, _, sources, _) = run(events[:1], picks(1), [fact(1)])
    assert "widened to the last 72 hours" in briefing and BASE not in briefing
    assert not any(s["chosen"] for s in sources)


# --- cross-title repeats and memory ------------------------------------------

@pytest.mark.parametrize("named", [1, None], ids=["model names it", "model does not"])
def test_a_retitled_report_of_a_published_procedure_is_not_news(run, named):
    run.previous([{"title": "Florida chimpanzee receives pacemaker", "description": PROCEDURE,
                   "link": "https://site.test/chimp", "cluster_id": "chimp"}])
    # Overlapping enough for the model's reference to be believed, not to be matched without one.
    retold = story("retold", "Heart device fitted to sanctuary ape",
                   description="Specialists say the chimpanzee's pacemaker, implanted by veterinary "
                               "cardiologists in Florida, is working well for the sanctuary.")
    written = writer(item(1, "Ape gets heart device"))
    _, calls, (briefing, meta, _, _) = run([retold], picks(1), [dict(fact(1), prior_story=named)], written)
    assert "1. Florida chimpanzee receives pacemaker" in calls[1]
    assert bool(meta.get("context_only")) is (named == 1)


def test_memory_takes_the_time_and_wording_of_a_supported_update_only():
    early, later = text_stamp(hours=70), text_stamp(hours=1)
    history = [{"at": early, "link": "u", "title": "Old", "evidence": ["e1"]}]
    same = route._publications(history, [{"link": "u", "title": "Old again"}], later)
    assert [(e["at"], e["title"]) for e in same] == [(early, "Old")]
    updated = route._publications(history, [{"link": "u", "title": "New", "change_url": "e2"}], later)
    assert [(e["at"], e["title"], e["evidence"]) for e in updated] == [(later, "New", ["e2", "e1"])]
    assert history[0]["at"] == early


def test_memory_without_a_baseline_says_nothing_about_the_previous_briefing(run):
    ferry = story("ferry", "Ferry service resumes across the eastern strait")
    memory = [{"at": text_stamp(hours=60), "cluster_id": "ferry", "title": ferry["title"]}]
    with_memory = {"quiet": True, "recent_publications": memory,
                   "last_substantive": {"generated_at": None, "published": []}}

    def seed():
        run.previous([])
        with sqlite3.connect(run.path) as con:
            con.execute("UPDATE briefing_cache SET meta_json=?", (json.dumps(with_memory),))

    seed()
    _, _, (briefing, _, _, _) = run([ferry], picks(1), [fact(1)])
    assert "[ONGOING]" in briefing and "previous briefing" not in briefing and "[NEW]" not in briefing
    seed()
    _, _, (briefing, _, _, _) = run([story("x", "Paper mill announces closure of its second line")],
                                    picks(1), [fact(1)], writer(item(1, "Mill line closes")))
    assert "previous briefing" not in briefing and "What changed" not in briefing


def test_coverage_stamped_in_the_future_is_ignored_in_both_windows(run):
    response, calls, (briefing, meta, _, _) = run(
        [story("f", "Ferry service resumes across the eastern strait", hours=-3)])
    assert response.status_code == 200 and not calls and meta["quiet"]


@pytest.mark.parametrize("tail", ["Judge Denies Appeal", "Appeal Not Allowed", "Talks Collapse"])
def test_a_tail_that_is_not_a_publisher_is_part_of_the_headline(tail):
    assert not ni.same_event({"title": f"{BASE} - {tail}"}, {"title": BASE})
    assert ni.same_event({"title": f"{BASE} - Tidewater", "outlet": "Tidewater"}, {"title": BASE})


def vessels(text, n=1):
    return {"n": n, "title": text, "description": f"{text}. Officials are investigating."}


def test_a_named_copy_needs_shared_words_and_no_conflict():
    first = vessels("Two vessels struck by projectiles near the strait")
    assert ni.corroborates(first, vessels("Projectiles hit 2 commercial vessels in strait"))
    assert not ni.corroborates(first, vessels("Three vessels struck by projectiles near the strait"))
    assert not ni.corroborates(first, vessels("Two vessels not struck by projectiles near the strait"))
    assert not ni.corroborates(first, vessels("School board approves new budget"))
    assert not ni.corroborates(vessels("Ferry fire near the old port leaves 3 dead"),
                               vessels("Old port ferry blaze: 5 dead"))


# --- route, with the real pipeline and a scripted model ----------------------

# One clock for every story, so ties in the ranking do not depend on the second they were built.
T0 = datetime.utcnow().replace(microsecond=0)


def story(key, title, hours=1, first=2, members=(), **extra):
    def seen(ago):
        return int((T0 - timedelta(hours=ago)).strftime("%Y%m%d%H%M%S"))

    return {"title": title, "description": f"{title}. Officials gave further detail on the matter.",
            "outlet": "Wire", "n_sources": 2, "link": f"https://site.test/{key}", "url": f"https://site.test/{key}",
            "cluster_id": key, "first_seen": seen(first), "latest_seen": seen(hours),
            "new_coverage": list(members), "latest_coverage": [], **extra}


def fact(n, salience=4, change=None, relevance="direct", impact="Residents are affected.",
         reach="national"):
    return {"id": n, "relevance": relevance, "impact": impact, "reach": reach, "summary": "s", "facts": [{"text": "A fact.", "basis": "corroborated"}],
            "claims": [], "numbers": [], "uncertainty": "corroborated", "material_change": change,
            "salience": salience, "related": []}


def item(n, headline, happened="Officials reported it."):
    return {"id": n, "headline": headline, "what_happened": happened,
            "why_it_matters": "It could matter.", "cites": [n]}


def writer(*items, changed=()):
    return {"big_picture": [{"text": "A lead.", "cites": [i["id"] for i in items]}],
            "what_matters_now": list(items), "what_changed": list(changed)}


def picks(*ids):
    return [{"id": i, "include": True, "priority": i} for i in ids]


@pytest.fixture
def run(users_db, client, monkeypatch):  # noqa: F811
    monkeypatch.delenv("GDELT_BRIEFING_FULLTEXT", raising=False)
    monkeypatch.setattr(route, "_source_freshness", lambda url: {"fresh": True})
    headers = worker_headers(monkeypatch)

    def go(events, selection=(), consolidation=(), written=None, view="Global News", review=None,
           earlier=(), view_id="", related=()):
        calls = []
        replies = {"editor of a news briefing": selection, "fact extraction stage": consolidation,
                   "You are writing a briefing": written,
                   "whether a report states something concrete": review,
                   "earlier coverage editor": earlier,
                   "Select up to eight distinct reports": related}

        def chat(prompt, max_tokens, temperature):
            key = next(k for k in replies if k in prompt)
            calls.append(prompt)
            reply = replies[key]
            sequence = isinstance(reply, list) and reply and isinstance(reply[0], (list, str))
            if key == "You are writing a briefing" and isinstance(reply, list):
                reply = reply.pop(0)
            elif key in ("editor of a news briefing", "fact extraction stage") and sequence:
                reply = reply.pop(0)
            return reply if isinstance(reply, str) else json.dumps(reply), {}

        monkeypatch.setattr(route, "_evidence_chat", chat)
        monkeypatch.setattr(route, "_fetch_now_events",
                            lambda _: ([dict(e) for e in events], view, ""))
        response = client.post(f"/api/now?refresh=1&view={view_id}", headers=headers)
        with sqlite3.connect(users_db) as con:
            row = con.execute("SELECT briefing, meta_json, sources_json, generated_at FROM briefing_cache "
                              "WHERE cache_key=?", (f"now:{view_id or '_all'}",)).fetchone()
        return response, calls, row and (row[0], json.loads(row[1]), json.loads(row[2]), row[3])

    def previous(records, *, ago=3, titles=(), quiet=False, memory=None):
        sources = [{"n": i, "chosen": True, **r} for i, r in enumerate(records, 1)]
        sources += [{"n": len(sources) + i, "title": t, "chosen": False} for i, t in enumerate(titles, 1)]
        meta = {"quiet": quiet, "payload": {"what_matters_now": [
            {"id": i, "headline": r["title"], "what_happened": "It was reported."}
            for i, r in enumerate(records, 1)]}}
        if memory:
            meta["last_substantive"] = memory
        with sqlite3.connect(users_db) as con:
            con.execute("INSERT OR REPLACE INTO briefing_cache (cache_key, briefing, article_count, "
                        "generated_at, sources_json, meta_json, product) VALUES "
                        "('now:_all','## Old\n\nold text',1,?,?,?,'now')",
                        (text_stamp(hours=ago), json.dumps(sources), json.dumps(meta)))

    go.previous = previous
    go.path = users_db
    return go


OLD = {"title": BASE, "link": "https://site.test/dredge", "cluster_id": "dredge"}


def test_a_supported_change_is_stated_in_the_servers_words_with_its_citation(run):
    run.previous([OLD])
    proof = {"url": "https://new.test/ruling", "crawled_at": stamp(minutes=30),
             "title": "Judge extended dredging injunction through March", "description": ""}
    response, _, (briefing, meta, sources, _) = run(
        [story("dredge", BASE, first=30, members=[proof])], picks(1),
        [fact(1, change=CLAIM)],
        writer(item(1, "Dredging halt extended"),
               changed=[{"id": 1, "headline": "x", "change": "The court banned all dredging forever.",
                         "cites": [1, 4]}]))
    assert response.status_code == 200
    changed = briefing.split("**What changed since the previous briefing**")[1]
    assert f"{CLAIM} [1]" in changed and "forever" not in briefing
    assert sources[0]["section"] == "MATERIAL_UPDATE"
    assert sources[0]["change_url"] == sources[0]["evidence"][0] == "https://new.test/ruling"
    assert sources[0]["latest_coverage"][0]["crawled_at"] == proof["crawled_at"]
    assert meta["last_substantive"]["published"][0]["change_url"] == "https://new.test/ruling"


def test_only_repeats_is_a_quiet_edition_that_keeps_the_original_memory(run):
    run.previous([OLD])
    events = [story("dredge", BASE, first=2)]
    response, calls, (briefing, meta, sources, _) = run(
        events, picks(1), [fact(1, change="New story not previously briefed")])
    assert response.status_code == 200 and meta["context_only"] and len(calls) == 2
    assert "[ONGOING]" in briefing and "What changed" not in briefing and "[NEW]" not in briefing
    assert meta["payload"]["what_matters_now"] == [] and all(s["carried"] for s in sources if s["chosen"])
    assert meta["gate_rejections"] and meta["change_rejections"]
    original = meta["last_substantive"]["generated_at"]
    assert original == meta["baseline_generated_at"]

    _, _, (_, again, _, generated) = run(events, picks(1), [fact(1)])
    assert again["context_only"] and again["last_substantive"]["generated_at"] == original != generated
    assert "latest_coverage" in again["last_substantive"]["published"][0]
    assert "last_substantive" not in again["last_substantive"]["published"][0]


def test_quiet_editions_do_not_keep_an_old_baseline_alive(run):
    run.previous([], quiet=True, memory={"generated_at": text_stamp(hours=50), "published": [
        dict(OLD, headline=BASE)]})
    response, _, (_, meta, _, _) = run([story("other", "Ferry service resumes across the eastern strait")],
                                       picks(1), [fact(1)], writer(item(1, "Ferry service resumes")))
    assert meta["asof_reason"] == "no_recent_previous" and meta["delta_mode"] == "asof"


def test_context_is_every_published_item_and_no_rejected_candidate(run):
    records = [{"title": f"District {i} council approves flood barrier plan {i}",
                "link": f"https://site.test/p{i}"} for i in range(1, 21)]
    run.previous(records, titles=["A candidate the editor rejected"])
    _, calls, (_, meta, _, _) = run([story("x", "Ferry service resumes across the eastern strait")],
                                    picks(1), [fact(1)], writer(item(1, "Ferry service resumes")))
    assert "District 17 council approves flood barrier plan 17: It was reported." in calls[1]
    assert "rejected" not in calls[1].split("PREVIOUS BRIEFING")[1].split("STORIES:")[0]
    assert len(meta["continuity_titles"]) == 20


def test_repeats_and_copies_leave_genuine_developments_to_the_writer(run):
    run.previous([OLD])
    events = [story("dredge", BASE),
              story("a", "Ferry fire leaves 3 dead near the old port"),
              story("b", "Ferry fire leaves 3 dead near the old port - Harbor News"),
              story("c", "Ferry fire leaves 5 dead near the old port")]
    _, calls, (briefing, meta, sources, _) = run(
        events, picks(1, 2, 3, 4), [fact(1), fact(2), fact(4)],
        writer(item(2, "Three dead in ferry fire"), item(4, "Five dead in second ferry fire")))
    assert "STORY 2" in calls[1] and "STORY 3 " not in calls[1]
    assert "STORY 1" not in calls[2]
    assert [s["n"] for s in sources if s["chosen"] and not s.get("carried")] == [2, 4]
    assert [s["n"] for s in sources if s.get("carried")] == [1]
    assert "**Still in focus**" in briefing and "What changed" not in briefing
    assert {r["n"] for r in meta["gate_rejections"]} == {1, 3}


def test_two_items_written_as_one_event_leave_no_dangling_citations(run):
    events = [story("a", "Regulator opens inquiry into the dam operator"),
              story("b", "Watchdog begins probe of reservoir firm")]
    written = writer(item(1, "Regulator opens dam operator inquiry"),
                     item(2, "Regulator opens dam operator inquiry"))
    written["big_picture"] = [{"text": "Mixed prose.", "cites": [1, 2]},
                              {"text": "Only the copy.", "cites": [2]},
                              {"text": "The inquiry opened.", "cites": [1]}]
    _, _, (briefing, meta, sources, _) = run(events, picks(1, 2), [fact(1), fact(2)], written)
    assert briefing.count("Regulator opens dam operator inquiry") == 1
    assert "[2]" not in briefing and "Only the copy." not in briefing and "Mixed prose." not in briefing
    assert [s["n"] for s in sources if s["chosen"]] == [1]


@pytest.mark.parametrize(("selection", "consolidation", "calls"), [
    ([{"id": 1, "include": False}], (), 1),
    (picks(1), [fact(1, salience=2)], 2),
], ids=["editor passes on everything", "all below the floor"])
def test_a_thin_feed_is_quiet_without_a_writer(run, selection, consolidation, calls):
    response, made, (briefing, meta, sources, _) = run(
        [story("a", "Parish fete raffle draws a modest crowd")], selection, consolidation)
    assert response.status_code == 200 and len(made) == calls
    assert briefing == ("## Global News — Now\n\n"
                        "No significant new reporting was selected in the last 24 hours.\n")
    assert meta["quiet"] and meta["counts"] == {"new": 0, "material": 0, "continuing": 0}
    assert response.json["article_count"] == 0


@pytest.mark.parametrize("events", [[], [story("old", "Archive story about a closed bridge", hours=80,
                                               first=90)]], ids=["no candidates", "older than 72h"])
def test_an_empty_pool_is_quiet_without_any_model_call(run, events):
    response, calls, (briefing, meta, _, _) = run(events)
    assert response.status_code == 200 and not calls and meta["quiet"]
    assert "No significant new reporting" in briefing and "Earlier coverage" not in briefing


def test_widened_window_lists_earlier_coverage_without_writer_claims(run, widening):
    events = [story(str(i), title, hours=30 + i, first=40) for i, title in enumerate([
        "Bridge repairs finish ahead of the spring season",
        "Library reopens after a long roof replacement project",
        "Council approves a new night bus route downtown",
        "Museum returns artefacts to the island community",
        "Market traders move to the refurbished hall"])]
    response, calls, (briefing, meta, sources, _) = run(
        events, picks(1, 2, 3, 4, 5),
        [fact(1), fact(2, salience=1), fact(3, change="Something changed today"), fact(4), fact(5)])
    assert response.status_code == 200 and len(calls) == 2 and meta["quiet"] and meta["widened"]
    assert briefing.startswith("## Global News — Now\n\nNo significant new reporting was selected "
                               "in the last 24 hours.\n\n**Earlier coverage · last 72 hours**\n\n")
    listed = [line for line in briefing.splitlines() if line.startswith("- ")]
    assert len(listed) == 3 and all("first seen" in line for line in listed)
    assert "[1]" in listed[0] and not any("Library" in line for line in listed)
    assert "What changed" not in briefing and "[NEW]" not in briefing
    assert [s["section"] for s in sources if s["chosen"]] == ["ONGOING"] * 3
    assert len(meta["payload"]["what_matters_now"]) == 3


@pytest.mark.parametrize(("selection", "consolidation"), [
    ("not json", ()), ([], ()), ([{"id": 1}], ()), (picks(1), "not json"), (picks(1), []),
], ids=["editor garbage", "editor said nothing", "verdict without include", "facts garbage", "no facts"])
def test_a_broken_model_reply_keeps_the_previous_briefing(run, selection, consolidation):
    run.previous([OLD])
    response, _, (briefing, _, _, _) = run(
        [story("a", "Ferry service resumes across the eastern strait")], selection, consolidation)
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline"
    assert briefing == "## Old\n\nold text"


def test_paraphrased_reports_of_one_event_are_merged_and_conflicting_ones_are_not(run):
    events = [story("a", "Two vessels struck by projectiles near the strait"),
              story("b", "Projectiles hit two commercial vessels in strait"),
              story("c", "Shipping: strait attack sets two vessels ablaze after projectiles"),
              story("d", "Projectiles hit vessels in strait, leaving 4 sailors dead"),
              story("e", "Projectiles hit vessels in strait, leaving 9 sailors dead")]
    consolidation = [fact(1), dict(fact(2), same_event_as=1), dict(fact(3), same_event_as=2),
                     fact(4), dict(fact(5), same_event_as=4)]
    _, calls, (_, meta, sources, _) = run(
        events, picks(1, 2, 3, 4, 5), consolidation,
        writer(item(1, "Vessels struck"), item(4, "Four dead"), item(5, "Nine dead")))
    assert len(calls) == 3
    assert [s["n"] for s in sources if s["chosen"]] == [1, 4, 5]
    assert [r["why"] for r in meta["gate_rejections"]] == ["same event as story 1"] * 2


def test_a_story_that_recurs_after_another_edition_is_still_a_repeat(run):
    ferry = story("ferry", "Ferry service resumes across the eastern strait")
    mill = story("mill", "Paper mill announces closure of its second line")
    run([ferry], picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    _, _, (_, meta, _, _) = run([mill], picks(1), [fact(1)], writer(item(1, "Mill line closes")))
    assert [e["cluster_id"] for e in meta["recent_publications"]] == ["ferry", "mill"]
    first = meta["recent_publications"][0]["at"]

    response, calls, (briefing, meta, sources, _) = run([ferry], picks(1), [fact(1)])
    assert meta["context_only"] and len(calls) == 2 and "[NEW]" not in briefing
    assert "Ferry" not in calls[1].split("PREVIOUS BRIEFING")[1].split("STORIES:")[0]
    assert meta["recent_publications"][0]["at"] == first
    assert all("recent_publications" not in e for e in meta["recent_publications"])


def test_publication_memory_expires_and_is_bounded():
    old, fresh, later = text_stamp(hours=73), text_stamp(hours=2), text_stamp(hours=-1)
    entries = [{"at": at, "link": f"u{i}"} for i, at in enumerate([old, later] + [fresh] * 130)]
    kept = route._recent_publications({"meta": {"recent_publications": entries}})
    assert len(kept) == 120 and kept[-1]["link"] == "u131" and {e["at"] for e in kept} == {fresh}


def test_a_future_baseline_is_refused(run):
    run.previous([OLD], ago=-2)
    _, _, (_, meta, _, _) = run([story("x", "Ferry service resumes across the eastern strait")],
                                picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    assert meta["delta_mode"] == "asof" and meta["baseline_generated_at"] is not None


def test_a_quiet_edition_without_a_baseline_does_not_promote_what_it_listed(run, monkeypatch):
    import briefing_evidence

    old = story("old", "Library reopens after a long roof replacement project", hours=30, first=40)
    # Full-text mode, the one path that still widens, for the quiet edition only.
    with monkeypatch.context() as patch:
        patch.setattr(briefing_evidence.fulltext_fetch, "enabled", lambda: True)
        patch.setattr(briefing_evidence.fulltext_fetch, "enrich", lambda selected: (selected, {}))
        _, _, (briefing, meta, _, _) = run([old], picks(1), [fact(1)])
    assert "Earlier coverage" in briefing
    assert meta["last_substantive"] == {"generated_at": None, "published": []}
    _, _, (_, meta, _, _) = run([story("x", "Ferry service resumes across the eastern strait")],
                                picks(1), [fact(1)], writer(item(1, "Ferry resumes")))
    assert meta["delta_mode"] == "asof"


@pytest.mark.parametrize(("events", "selection", "consolidation"), [
    ([], (), ()),
    ([story("old", "Parish fete raffle draws a modest crowd", hours=30, first=40)],
     [{"id": 1, "include": False}], ()),
], ids=["nothing at all", "nothing selected"])
def test_the_wider_search_is_stated_even_with_nothing_to_list(run, events, selection, consolidation, widening):
    _, _, (briefing, meta, _, _) = run(events, selection, consolidation)
    assert meta["widened"] and "widened to the last 72 hours" in briefing


def test_a_string_false_is_a_broken_reply(run):
    run.previous([OLD])
    response, calls, (briefing, _, _, _) = run(
        [story("a", "Ferry service resumes across the eastern strait")],
        [{"id": 1, "include": "false"}])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and len(calls) == 1
    assert briefing == "## Old\n\nold text"


def claims_payload():
    return {"big_picture": [{"text": "A lead. A guess.", "cites": [1]}],
            "what_matters_now": [item(1, "Ferry resumes", "Service resumed. Fares doubled.")],
            "what_changed": [{"id": 1, "headline": "Ferry", "change": "Service resumed.", "cites": [1]}]}


def test_the_stored_payload_is_what_survived_entailment():
    from briefing_entailment import accept_now

    # Claims in order: lead, guess, headline, resumed, fares, matter, change headline, change.
    payload = claims_payload()
    accept_now(payload, {"supported": {1: "x", 4: "x", 8: "x"}})
    assert payload["big_picture"][0]["text"] == "A lead."
    assert payload["what_matters_now"][0]["what_happened"] == "Service resumed."
    assert payload["what_matters_now"][0]["headline"] == payload["what_matters_now"][0]["why_it_matters"] == ""


@pytest.mark.parametrize("supported", [{1: "x", 8: "x"}, {1: "x", 3: "x", 8: "x"}, {4: "x", 7: "x"}],
                         ids=["story gone", "only its headline", "change gone"])
def test_losing_a_story_or_a_change_to_entailment_refuses_the_edition(supported):
    from briefing_entailment import accept_now

    with pytest.raises(route.BriefingGenerationError):
        accept_now(claims_payload(), {"supported": supported})


# --- relevance ---------------------------------------------------------------

@pytest.mark.parametrize(("judged", "why"), [
    (fact(1, salience=5, relevance="background"), "background to this feed"),
    (fact(1, salience=5, relevance="incidental"), "incidental to this feed"),
    (fact(1, salience=5, impact=""), "no consequence stated in the reporting"),
    (fact(1, salience=5, impact="None."), "no consequence stated in the reporting"),
    (fact(1, salience=5, impact=None), "no consequence stated in the reporting"),
], ids=["background", "incidental", "empty impact", "none", "null"])
def test_a_high_salience_curiosity_is_not_briefed(run, judged, why):
    response, calls, (briefing, meta, sources, _) = run(
        [story("a", "Museum marks the anniversary of a famous comet")], picks(1), [judged])
    assert response.status_code == 200 and len(calls) == 2 and meta["quiet"]
    assert not any(s["chosen"] for s in sources) and "comet" not in briefing
    assert [r["why"] for r in meta["gate_rejections"]] == [why]


def test_an_incidental_theft_is_dropped_and_a_single_source_recall_leads(run):
    events = [story("theft", "Hearing aids stolen from a parked delivery van"),
              story("recall", "Regulator orders recall of hearing aids over battery burns", n_sources=1)]
    _, calls, (briefing, meta, sources, _) = run(
        events, picks(1, 2), [fact(1, salience=5, relevance="incidental"), fact(2)],
        writer(item(2, "Hearing aid recall ordered")), view="Medical Devices")
    assert len(calls) == 3, "no extra model stage"
    assert all('the feed "Medical Devices"' in prompt and "incidental" in prompt for prompt in calls[:2])
    assert [s["n"] for s in sources if s["chosen"]] == [2]
    assert "stolen" not in briefing and "Hearing aid recall ordered" in briefing


def test_global_scope_is_given_to_both_judging_passes(run):
    _, calls, _ = run([story("a", "Ferry service resumes across the eastern strait")], picks(1),
                      [fact(1)], writer(item(1, "Ferry resumes")))
    assert all("SCOPE: general world news" in prompt for prompt in calls[:2])
    assert "under-covered" not in calls[0] and "include false" in calls[0]
    assert "reported consequence: Residents are affected." in calls[2]


@pytest.mark.parametrize("damage", [
    {"relevance": None}, {"relevance": "yes"}, {"impact": 3}, "no relevance", "no impact",
], ids=["null relevance", "unknown relevance", "numeric impact", "missing relevance", "missing impact"])
def test_a_missing_relevance_judgement_keeps_the_previous_briefing(run, damage):
    judged = fact(1)
    if isinstance(damage, str):
        del judged[damage.split()[1]]
    else:
        judged.update(damage)
    run.previous([OLD])
    response, calls, (briefing, _, _, _) = run(
        [story("a", "Ferry service resumes across the eastern strait")], picks(1), [judged])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and len(calls) == 2
    assert briefing == "## Old\n\nold text"


def test_an_older_story_without_a_supported_change_is_left_out_whatever_its_salience(run):
    events = [story("old", "Dam operator faces inquiry over spillway cracks", first=40),
              story("new", "Ferry service resumes across the eastern strait")]
    _, calls, (briefing, meta, sources, _) = run(
        events, picks(1, 2), [fact(1, salience=5), fact(2, salience=3)],
        writer(item(2, "Ferry resumes")))
    assert [s["n"] for s in sources if s["chosen"] and not s.get("carried")] == [2]
    assert "spillway" not in briefing.split("**Still in focus**")[0]
    assert [r["why"] for r in meta["gate_rejections"]] == ["not classified as new and no supported update"]

    _, calls, (briefing, meta, _, _) = run(events[:1], picks(1), [fact(1, salience=5)])
    # The editor is not asked again about unchanged evidence.
    assert len(calls) == 1 and meta["context_only"] and not meta["widened"]


def two_stories():
    return [story("a", "Ferry service resumes across the eastern strait"),
            story("b", "Paper mill announces closure of its second line")]


def test_the_writer_is_corrected_once_to_open_on_the_top_story(run):
    events, facts = two_stories(), [fact(1, salience=5), fact(2, salience=3)]
    wrong = writer(item(2, "Mill line closes"), item(1, "Ferry resumes"))
    right = writer(item(1, "Ferry resumes"), item(2, "Mill line closes"))
    _, calls, (briefing, meta, _, _) = run(events, picks(1, 2), facts, [wrong, right])
    assert len(calls) == 4 and "must start with story 1" in calls[3]
    assert briefing.index("Ferry resumes") < briefing.index("Mill line closes")


def test_an_omitted_top_story_passes_the_lead_to_the_next_without_a_retry(run):
    _, calls, (_, meta, sources, _) = run(
        two_stories(), picks(1, 2), [fact(1, salience=5), fact(2, salience=3)],
        [writer(item(2, "Mill line closes"))])
    assert len(calls) == 3 and [s["n"] for s in sources if s["chosen"]] == [2]


def test_the_newest_of_equally_salient_reports_leads_without_a_retry(run):
    events = [story(str(i), title, hours=5 - i, first=6) for i, title in enumerate([
        "Ferry service resumes across the eastern strait",
        "Paper mill announces closure of its second line",
        "Council approves a new night bus route downtown",
        "Regulator orders inquiry into the dam operator"], 1)]
    items = [item(i, events[i - 1]["title"]) for i in (4, 3, 2, 1)]
    written = dict(writer(*items), big_picture=[{"text": "The inquiry leads.", "cites": [4]}])
    _, calls, (_, meta, sources, _) = run(events, picks(1, 2, 3, 4), [fact(i) for i in range(1, 5)], written)
    assert len(calls) == 3 and meta["payload"]["what_matters_now"][0]["id"] == 4
    assert sum(s["chosen"] for s in sources) == 4


def test_the_opening_paragraph_must_cite_the_top_story(run):
    events, facts = two_stories(), [fact(1, salience=5), fact(2, salience=3)]
    items = (item(1, "Ferry resumes"), item(2, "Mill line closes"))
    wrong = dict(writer(*items), big_picture=[{"text": "Mill first.", "cites": [2]},
                                              {"text": "Then ferry.", "cites": [1]}])
    _, calls, _ = run(events, picks(1, 2), facts, [wrong, writer(*items)])
    assert len(calls) == 4 and "must cite [1]" in calls[3]


@pytest.mark.parametrize(("title", "judged", "why"), [
    ("Police arrest man over break-in at corner shop",
     fact(1, salience=5, impact="Suspect arrested.", reach="local"), "local reach"),
    ("Neighbour arrested after garden dispute",
     fact(1, salience=5, impact="Suspect arrested.", reach="individual"), "individual reach"),
    ("Holiday footfall falls at high street shops",
     fact(1, salience=5, impact="Decline in retail footfall.", reach="local"), "local reach"),
    ("Chain announces new loyalty scheme",
     fact(1, salience=3, reach="sector"), "sector reach without high salience"),
], ids=["arrest", "one person", "seasonal footfall", "minor sector"])
def test_narrow_stories_are_left_out_of_global_news_whatever_their_salience(run, title, judged, why):
    _, calls, (_, meta, sources, _) = run([story("a", title)], picks(1), [judged])
    assert len(calls) == 2 and meta["quiet"] and not any(s["chosen"] for s in sources)
    assert [r["why"] for r in meta["gate_rejections"]] == [f"{why}, too narrow for Global News"]


@pytest.mark.parametrize(("reach", "salience"), [("national", 3), ("international", 3), ("sector", 4)])
def test_wide_disruption_stays_in_global_news(run, reach, salience):
    _, calls, (_, _, sources, _) = run(
        [story("a", "Software failure halts admissions at hospitals nationwide", n_sources=1)], picks(1),
        [fact(1, salience=salience, reach=reach)], writer(item(1, "Hospital admissions halted")))
    assert [s["n"] for s in sources if s["chosen"]] == [1]
    assert "WHO is directly affected" in calls[1] and "individual arrests" in calls[0]


@pytest.mark.parametrize("reach", [None, "regional", "missing"])
def test_global_news_needs_a_usable_reach(run, reach):
    judged = fact(1, reach=reach)
    if reach == "missing":
        del judged["reach"]
    run.previous([OLD])
    response, _, (briefing, _, _, _) = run(
        [story("a", "Ferry service resumes across the eastern strait")], picks(1), [judged])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline"
    assert briefing == "## Old\n\nold text"


def test_a_topic_feed_has_no_reach_requirement(run):
    events = [story("a", "Device makers face new battery testing rule"),
              story("b", "Hospital trust recalls infusion pumps")]
    second = fact(2, salience=3, reach="local")
    first = fact(1, salience=3, reach="sector")
    del first["reach"]
    _, calls, (_, _, sources, _) = run(
        events, picks(1, 2), [first, second],
        writer(item(1, "Battery testing rule"), item(2, "Infusion pumps recalled")), view="Medical Devices")
    assert [s["n"] for s in sources if s["chosen"]] == [1, 2]
    assert "individual arrests" not in calls[0]


# --- retitled milestones -----------------------------------------------------

ARCHIVED = {"at": "2026-12-25 10:00:00",
            "title": "Florida chimpanzee becomes the first to receive a lifesaving pacemaker | Texarkana Gazette"}
RETITLED = report("Meet Roger, the first chimpanzee to receive a lifesaving pacemaker",
                  "Roger is recovering well, keepers say in an interview.")


def test_a_retitled_first_matches_a_fingerprint_without_a_summary():
    assert ni.same_event(ARCHIVED, RETITLED) and ni.same_event(RETITLED, ARCHIVED)
    assert ni.same_event({"headline": ARCHIVED["title"].split(" | ")[0]}, RETITLED)
    ev = {"material_change": None}
    ni.gate(RETITLED, ev, [ARCHIVED], None, NOW)
    assert ev["_repeat"]


@pytest.mark.parametrize("title", [
    "Meet Roger, the second chimpanzee to receive a lifesaving pacemaker",
    "Meet Roger, the first chimpanzee not to receive a lifesaving pacemaker",
    "Meet Roger, the first chimpanzee given a pacemaker",
    "Meet Roger, the chimpanzee to receive a lifesaving pacemaker",
    "Texas chimpanzee is the first to receive a lifesaving pacemaker",
    "Meet the first chimpanzee in Japan to receive a lifesaving pacemaker",
])
def test_another_or_a_different_milestone_is_not_matched(title):
    assert not ni.same_event(ARCHIVED, {"title": title})


@pytest.mark.parametrize(("a", "b"), [
    ("Meet Alex, the first chimpanzee to receive a lifesaving pacemaker",
     "Meet Taylor, the first chimpanzee to receive a lifesaving pacemaker"),
    ("France becomes the first country to ban disposable electronic cigarettes",
     "Belgium becomes the first country to ban disposable electronic cigarettes nationwide"),
    ("Hospital performs first 2 lifesaving pacemaker transplants on chimpanzees",
     "Hospital performs first 3 lifesaving pacemaker transplants on chimpanzees"),
])
def test_two_firsts_by_different_people_places_or_counts_stay_apart(a, b):
    assert not ni.same_event({"title": a}, {"title": b})


def test_the_prompts_forbid_inferred_titles_and_recounted_milestones(run):
    _, calls, _ = run([story("a", "Ferry service resumes across the eastern strait")], picks(1),
                      [fact(1)], writer(item(1, "Ferry resumes")))
    assert "older milestone" in calls[0] and "older milestone" in calls[1]
    assert all("Never expand abbreviations" in prompt for prompt in calls[1:])


# --- release blockers --------------------------------------------------------

FERRY_EVENT = "Ferry service resumes across the eastern strait"


@pytest.mark.parametrize("empty", ["[]", " [ ] "])
def test_an_empty_selection_is_asked_for_once_more(run, empty):
    response, calls, (_, meta, _, _) = run([story("a", FERRY_EVENT)], [empty, [{"id": 1, "include": False}]])
    assert response.status_code == 200 and len(calls) == 2 and meta["quiet"]
    assert "An empty array is invalid" in calls[1] and "selection_fix" in meta["stage"]


def test_a_repeated_empty_selection_keeps_the_previous_page(run):
    run.previous([OLD])
    response, calls, (briefing, _, _, _) = run([story("a", FERRY_EVENT)], ["[]", "[]"])
    assert response.json["last_attempt_outcome"] == "failed:now_pipeline" and len(calls) == 2
    assert briefing == "## Old\n\nold text"


def test_a_change_verified_by_a_new_report_counts_as_an_update_on_a_fresh_cluster():
    event = {"n": 1, "first_seen": at(1), "latest_seen": at(1), "title": "x"}
    window = NOW - timedelta(hours=24)
    import briefing_evidence as be
    proven = {"material_change": CLAIM, "change_url": "https://new.test/ruling"}
    assert be.temporal_label(event, proven, window, now=NOW) == "MATERIAL_UPDATE"
    assert be.temporal_label(event, {"material_change": CLAIM}, window, now=NOW) == "BROKE_IN_WINDOW"


def test_an_overview_with_a_year_no_source_gives_is_left_out(run):
    written = writer(item(1, "Ferry resumes"))
    written["big_picture"][0]["text"] = "Service will run until 2032."
    response, _, (briefing, meta, sources, _) = run([story("a", FERRY_EVENT)], picks(1), [fact(1)], written)
    assert response.status_code == 200 and "2032" not in briefing and "**Ferry resumes**" in briefing
    assert "[1]" in briefing and meta["payload"]["big_picture"] == []
    assert any(f.startswith("big_picture: number not in sources:") for f in meta["flags"])
    assert [p["headline"] for p in meta["last_substantive"]["published"]] == ["Ferry resumes"]


HOUSE = "House passes AI chip export restrictions, sending bill to Trump’s desk"


def test_one_bill_awaiting_one_signature_is_one_story_in_an_edition():
    other = "US Congress passes sweeping chip export controls targeting China, pending Trump’s signature"
    assert ni.edition_copy({"title": HOUSE}, {"title": other})
    assert not ni.same_event({"title": HOUSE}, {"title": other})


@pytest.mark.parametrize("other", [
    "US Congress passes chip export controls, pending Biden’s signature",
    "House could pass chip export controls, sending bill to Trump’s desk",
    "Senate passes chip export controls, sending bill to Trump’s desk",
    "House passes drone export controls, sending bill to Trump’s desk",
])
def test_another_recipient_chamber_stage_or_subject_is_another_story(other):
    assert not ni.edition_copy({"title": HOUSE}, {"title": other})


def test_bills_with_differing_numbers_stay_apart():
    first = HOUSE.replace("restrictions", "restrictions worth 5 billion")
    second = "Congress passes chip export controls worth 9 billion, pending Trump’s signature"
    assert not ni.edition_copy({"title": first}, {"title": second})


def test_bills_aimed_at_different_countries_stay_apart():
    first = "House passes chip export controls targeting China, sending bill to Trump’s desk"
    assert ni.edition_copy({"title": first}, {"title": first.replace("House", "Congress")})
    assert not ni.edition_copy({"title": first},
                               {"title": first.replace("House", "Congress").replace("China", "Russia")})


@pytest.mark.parametrize("adjective", ["sweeping", "new", "tighter", "further"])
def test_an_adjective_is_not_what_a_bill_controls(adjective):
    first = f"House passes {adjective} export controls, sending bill to Trump’s desk"
    second = f"Congress passes {adjective} export controls, pending Trump’s signature"
    assert not ni.edition_copy({"title": first}, {"title": second})
