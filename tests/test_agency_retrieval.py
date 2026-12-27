"""Wider retrieval and ranking for agency related reporting. Synthetic DuckDB; no network."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT / "tests"))

import agency_retrieval as ar  # noqa: E402
import briefing_evidence as be  # noqa: E402
from routes import api_briefing as route  # noqa: E402
from test_briefing_now_routes import client, users_db  # noqa: E402, F401
from test_now_integrity import T0, fact, item, picks, run, story, writer  # noqa: E402, F401

NOW = datetime(2026, 12, 26, 20, 0)


def stamp(hours, now=NOW):
    return int((now - timedelta(hours=hours)).strftime("%Y%m%d%H%M%S"))


@pytest.fixture
def con(tmp_path):
    with duckdb.connect(str(tmp_path / "g.duckdb")) as db:
        db.execute("CREATE TABLE gal(url VARCHAR, crawled_at BIGINT, domain VARCHAR, outlet_name VARCHAR, "
                   "title VARCHAR, description VARCHAR, language VARCHAR)")
        db.execute("CREATE TABLE article_tags(article_id VARCHAR, category VARCHAR, source_type VARCHAR)")
        db.execute("CREATE TABLE fda_match_cache(article_id VARCHAR, source_type VARCHAR)")
        yield db


def add(db, key, title, hours=5, language="en", outlet="Wire", description="Details followed.",
        tags=(), registry=False):
    url = f"https://r.test/{key}"
    db.execute("INSERT INTO gal VALUES (?,?,?,?,?,?,?)",
               [url, stamp(hours), "r.test", outlet, title, description, language])
    for tag in tags:
        db.execute("INSERT INTO article_tags VALUES (?,?,'gal')", [url, tag])
    if registry:
        db.execute("INSERT INTO fda_match_cache VALUES (?,'gal')", [url])


def urls(found):
    return [e["url"].rsplit("/", 1)[1] for e in found if not e.get("_interest_failed")]


def test_only_recent_english_reports_the_desk_tag_missed(con):
    add(con, "plain", "FDA reviews a new filing")
    add(con, "tagged", "FDA reviews another filing", tags=["fda_agency"])
    add(con, "near", "FDA trial enrolment widens", tags=["public_health"])
    add(con, "company", "Device maker reports FDA filing", registry=True)
    add(con, "old", "FDA reviews an older filing", hours=169)
    add(con, "edge", "FDA reviews a week-old filing", hours=168)
    add(con, "future", "FDA reviews a filing early", hours=-1)
    add(con, "french", "FDA examine un dossier", language="fr")
    add(con, "other", "Council opens a new library")
    add(con, "described", "Maker waits on its pump", description="The company awaits a drug approval.")
    found = ar.retrieve(con, "fda-agency", "fda_agency", NOW)
    assert sorted(urls(found)) == ["company", "described", "edge", "near", "plain"]
    paths = {e["url"].rsplit("/", 1)[1]: e["_paths"] for e in found}
    assert paths["plain"] == ["terminology"] and paths["near"] == ["terminology", "adjacent"]
    assert paths["company"] == ["terminology", "registry"]
    one = next(e for e in found if e["url"].endswith("plain"))
    assert one["_interest_only"] and one["n_sources"] == 1 and one["link"] == one["url"]
    assert one["first_seen"] == one["latest_seen"] == stamp(5) and one["outlet"] == "Wire"


def test_each_provenance_is_ranked_apart_and_bounded(con):
    for n in range(100):
        add(con, f"a{n}", f"Medicare update number {n}", hours=1 + n / 100)
    for n in range(3):
        add(con, f"b{n}", f"Medicaid waiver number {n}", hours=100, tags=["public_health"])
    found = urls(ar.retrieve(con, "cms-news", "cms_news", NOW))
    assert len(found) == 83 and {"b0", "b1", "b2"} <= set(found) and "a99" not in found


def test_the_registry_is_only_for_the_fda_and_its_absence_is_partial(con):
    add(con, "v", "Veterans Affairs widens home care", registry=True)
    add(con, "f", "FDA reviews a new filing")
    assert ar.retrieve(con, "va-news", "va_news", NOW)[0]["_paths"] == ["terminology"]
    con.execute("DROP TABLE fda_match_cache")
    found = ar.retrieve(con, "fda-agency", "fda_agency", NOW)
    assert urls(found) == ["f"] and found[-1]["_interest_partial"] and found[-1]["_interest_failed"]
    assert urls(ar.retrieve(con, "va-news", "va_news", NOW)) == ["v"]
    con.execute("DROP TABLE article_tags")
    assert ar.retrieve(con, "va-news", "va_news", NOW) == [
        {"_interest_only": True, "_interest_failed": True, "_interest_partial": False}]


def test_other_feeds_and_full_text_never_query(monkeypatch):
    import articles
    import briefing

    class Refuse:
        def execute(self, *args):
            raise AssertionError("queried")

        def close(self):
            pass

    assert ar.retrieve(Refuse(), "semiconductors", "semiconductors", NOW) == []
    asked = []
    monkeypatch.setattr(briefing, "get_db", lambda: Refuse())
    monkeypatch.setattr(articles, "_window_events", lambda *a, **k: [])
    monkeypatch.setattr(briefing, "_attach_new_coverage", lambda *a: None)
    monkeypatch.setattr(briefing, "_earlier_now_events", lambda *a: [])
    monkeypatch.setattr(ar, "retrieve", lambda *a: asked.append(a[1]) or [
        {"_interest_only": True, "_interest_failed": True},
        {"_interest_only": True, "title": "short"},
        {"_interest_only": True, "title": "Medicare coverage rules change"}])
    events = briefing._fetch_now_events("cms-news")[0]
    assert asked == ["cms-news"] and [e.get("title") for e in events] == [None, "Medicare coverage rules change"]
    monkeypatch.setattr(briefing.fulltext_fetch, "enabled", lambda: True)
    assert briefing._fetch_now_events("cms-news")[0] == [] and len(asked) == 1


def test_narrow_names_are_retrieved_only_beside_a_health_tag_or_registry(con):
    add(con, "pump", "Acme seeks premarket review of its pump", registry=True)
    add(con, "pump-plain", "Bolt seeks premarket review of its pump")
    add(con, "labs", "NCI grant cuts force labs to close", tags=["public_health"])
    add(con, "labs-plain", "NCI grant cuts force labs to shut")
    add(con, "unrelated", "Council opens a new library", tags=["public_health"], registry=True)
    add(con, "lower", "medicare premiums climb for retirees")
    add(con, "vha", "Veterans Health Administration cuts clinic services", tags=["public_health"])
    add(con, "clinics", "New VA clinics open for rural veterans")
    add(con, "acts", "VA announces new claims office")
    fda = ar.retrieve(con, "fda-agency", "fda_agency", NOW)
    assert urls(fda) == ["pump"] and fda[0]["_paths"] == ["registry"]
    nih = ar.retrieve(con, "nih-news", "nih_news", NOW)
    assert urls(nih) == ["labs"] and nih[0]["_paths"] == ["adjacent"]
    assert urls(ar.retrieve(con, "cms-news", "cms_news", NOW)) == ["lower"]
    va = ar.retrieve(con, "va-news", "va_news", NOW)
    assert sorted(urls(va)) == ["acts", "clinics", "vha"]
    for view, found in (("fda-agency", fda), ("nih-news", nih), ("va-news", va)):
        assert all(be.interest_rank(view, event)[0] != "incidental" for event in found), view
    assert be.interest_rank("cms-news", ar.retrieve(con, "cms-news", "cms_news", NOW)[0])[0] == "consequential"


def test_a_narrow_name_still_has_to_earn_its_place(con):
    add(con, "company", "Acme investors cheer premarket filing as shares jump", registry=True)
    add(con, "nida", "NIDA hosts its annual gathering", tags=["public_health"])
    add(con, "vha", "VHA league announces new care schedule", tags=["public_health"])
    add(con, "foreign", "Taiwan firm seeks premarket review of its pump", registry=True)
    for view, category in (("fda-agency", "fda_agency"), ("nih-news", "nih_news"), ("va-news", "va_news")):
        found = ar.retrieve(con, view, category, NOW)
        assert found and all(be.interest_rank(view, event)[0] == "incidental" for event in found), view


# --- ranking -----------------------------------------------------------------

def rank(view, title, description="", paths=None):
    return be.interest_rank(view, {"title": title, "description": description, "_paths": paths,
                                   "url": "https://n.test/a", "outlet": "Wire"})[0]


@pytest.mark.parametrize(("view", "title", "description", "tier"), [
    ("fda-agency", "FDA grants priority review to a U.S. heart drug", "", "direct"),
    ("cms-news", "CMS proposes new Medicare payment terms", "", "direct"),
    ("nih-news", "NIH awards research grants to rural universities", "", "direct"),
    ("va-news", "VA announces new claims office", "", "direct"),
    ("fda-agency", "Heart drug approved by the FDA for U.S. adults", "", "direct"),
    ("fda-agency", "Drug developer gets FDA clearance for its pump", "", "material"),
    ("fda-agency", "US health regulators weigh a depression drug", "A decision is pending.", "material"),
    ("fda-agency", "U.S. voluntary recall pulls frozen food over salmonella", "", "material"),
    ("cms-news", "Families lose Medicaid coverage as paperwork lapses", "", "consequential"),
    ("nih-news", "Labs brace as NIH funding stalls", "", "consequential"),
    ("va-news", "Veterans' health appointments face longer waits in rural areas", "", "consequential"),
    ("cms-news", "Opinion: my thoughts on Medicare", "", "incidental"),
    ("cms-news", "Police arrest man in Medicare office shooting", "", "incidental"),
    ("fda-agency", "FDA approval lifts stock price of drug developer", "", "incidental"),
    ("fda-agency", "Taiwan FDA recalls snack food", "", "incidental"),
    ("va-news", "Ukrainian veterans affairs expands care for Americans who fought", "", "incidental"),
    ("va-news", "Canadian veterans wait for disability benefits", "", "incidental"),
    ("nih-news", "NIH Kumar wins local chess title", "", "incidental"),
    ("fda-agency", "Device company opens a new office", "", "incidental"),
])
def test_tiers(view, title, description, tier):
    assert rank(view, title, description) == tier


EMPTIED = "A look at the week. The initial verified report was ."


@pytest.mark.parametrize(("view", "title", "description"), [
    ("fda-agency", "Weekend Wrap-Up: FDA decisions and drug trial news", EMPTIED),
    ("fda-agency", "FDA drug news from the past week", EMPTIED),
    ("fda-agency", "Top 5 FDA Drug Approval Articles of 2026", ""),
    ("fda-agency", "Optimizing Chronic Cough Phase 3 Trials With Point-Of-Need Eye Assessments",
     "A case study of how Company W met FDA trial safety requirements."),
    ("fda-agency", "Faster FDA drug trials with home testing", "Company W cut visits in its FDA trial."),
    ("va-news", "Las Vegas man accused of receiving VA benefits meant for late father", ""),
    ("cms-news", "Woman charged with fraud over Medicaid claims", ""),
    ("fda-agency", "Drug stocks facing an FDA decision this month", ""),
    ("cms-news", "Medicare news round-up for the week", ""),
    ("cms-news", "Medicare coverage changes " + "and more " * 25, ""),
])
def test_digests_lists_case_studies_and_allegations_are_left_out(view, title, description):
    assert rank(view, title, description) == "incidental"


@pytest.mark.parametrize(("view", "title", "description", "tier"), [
    ("cms-news", "State challenges Medicaid fraud rule", "", "material"),
    ("va-news", "VA announces new health clinics", "", "direct"),
    ("fda-agency", "FDA reviews a drug filing", "The company a regulator cited filed again.", "material"),
    ("cms-news", "Families lose access as Medicaid rule changes", "", "consequential"),
    ("cms-news", "Community groups push back on Medicare rule costs", "", "consequential"),
    ("cms-news", "CMS proposes Medicare rule changes for patients", "", "direct"),
    ("cms-news", "Court ruling on Medicare rule expected", "", "material"),
])
def test_developments_near_those_shapes_stay(view, title, description, tier):
    assert rank(view, title, description) == tier


def test_a_registry_company_needs_filing_language():
    title = "Acme files an IND application for its implant"
    assert rank("fda-agency", title, paths=["terminology", "registry"]) == "material"
    assert rank("fda-agency", title) == "incidental"
    assert rank("fda-agency", "Acme hires a new chief", paths=["registry"]) == "incidental"


def report(key, title, hours=5, extra=False, outlet=None):
    event = {"title": title, "description": "", "url": f"https://n.test/{key}", "outlet": outlet or key,
             "latest_seen": stamp(hours)}
    return dict(event, _interest_only=True, _paths=["terminology"]) if extra else event


TOPICS = ["premium", "enrolment", "hospital", "nursing", "pharmacy", "dental", "transport", "appeals",
          "clinic", "paperwork", "therapy", "vision", "hearing", "maternity", "hospice", "dialysis"]


def many(prefix, count, extra, word="coverage", hours=50):
    return [report(f"{prefix}{n}", f"Medicare {TOPICS[n]} {word} shift troubles {prefix}{n}ville", hours + n,
                   extra) for n in range(count)]


def test_an_older_weightier_report_outlasts_recent_noise():
    noise = [report(f"n{n}", f"Opinion {n}: thoughts on Medicare", hours=1) for n in range(30)]
    weighty = report("w", "CMS proposes Medicare payment rule", hours=150, extra=True)
    pool = be._related_candidates("cms-news", noise + many("c", 3, False) + [weighty], [], NOW)
    assert pool[0]["url"].endswith("/w") and pool[0]["tier"] == "direct" and len(pool) == 4
    assert pool[0]["paths"] == ["terminology"] and pool[-1]["paths"] == ["native"]


def test_neither_stream_crowds_out_the_other_and_a_thin_one_is_backfilled():
    native, extra = many("own", 16, False, "coverage", 2), many("new", 16, True, "costs", 30)
    pool = be._related_candidates("cms-news", native + extra, [], NOW)
    assert len(pool) == 24 and sum(bool(e.get("_interest_only")) for e in pool) == 12
    assert [e["score"] for e in pool] == sorted((e["score"] for e in pool), reverse=True)
    pool = be._related_candidates("cms-news", native + extra[:3], [], NOW)
    assert len(pool) == 19 and sum(bool(e.get("_interest_only")) for e in pool) == 3
    pool = be._related_candidates("cms-news", native[:1] + extra, [], NOW)
    assert len(pool) == 17


def test_copies_across_streams_count_once_and_other_products_stay():
    a = report("a", "FDA approves COMP360 filing review for depression drug")
    copy = dict(a, _interest_only=True)
    b = report("b", "FDA approves NEXA900 filing review for migraine device", extra=True)
    pool = be._related_candidates("fda-agency", [a, copy, b], [], NOW)
    assert sorted(e["url"][-1] for e in pool) == ["a", "b"]


# --- the route ---------------------------------------------------------------

def extra_story(key, title, hours=30):
    return dict(story(key, title, hours=hours, first=hours, description=f"{title}. Residents described it."),
                cluster_id=None, n_sources=1, _interest_only=True, _paths=["terminology", "adjacent"])


def test_wider_reports_never_reach_the_main_or_earlier_editors(run, monkeypatch):
    monkeypatch.setattr(route, "_source_freshness",
                        lambda url: {"fresh": True, "published_at": (T0 - timedelta(days=1)).isoformat()})
    main = story("main", "CMS finalizes Medicare home care payment rule for next year")
    wider = [extra_story("now", "Medicaid coverage shift leaves county families adjusting", hours=2),
             extra_story("old", "Medicare dialysis costs rise for rural patients", hours=40)]
    sentinel = {"_interest_only": True, "_interest_failed": True, "_interest_partial": True}
    _, calls, row = run([main] + wider + [sentinel], picks(1), [fact(1)], writer(item(1, "Home care rule")),
                        view="CMS", view_id="cms-news", related=[1, 2])
    briefing, meta, sources, _ = row
    related = [c for c in calls if "Select up to eight" in c]
    assert len(related) == 1 and all("county families" not in c and "dialysis" not in c
                                     for c in calls if c not in related)
    assert "hint: " in related[0] and "not proof of agency action" in related[0]
    assert meta["n_candidates"] == 1 and meta["interest_retrieval"] == {"native": 1, "extra": 2,
                                                                        "status": "partial"}
    assert {tuple(r["paths"]) for r in meta["interest_ranking"]} == {("terminology", "adjacent")}
    assert set(meta["interest_ranking"][0]) == {"id", "tier", "reason", "paths", "url", "score"}
    added = [s for s in sources if s.get("related")]
    assert len(added) == 2 and all(not s["chosen"] and s["supporting"] and s["section"] is None for s in added)
    assert all(s["interest_tier"] and s["interest_paths"] and s["interest_reason"] for s in added)
    assert briefing.count("· Impact and access · Covered ") == 2
    assert [s["chosen"] for s in sources].count(True) == 1
    assert "county families" not in str([meta["recent_publications"], meta["editorial_memory"],
                                         meta["rolling_stories"]])


@pytest.mark.parametrize(("sentinel", "status"), [
    (None, "ok"), ({"_interest_only": True, "_interest_failed": True, "_interest_partial": False}, "failed"),
])
def test_a_failed_wider_query_does_not_break_the_briefing(run, sentinel, status):
    events = [story("main", "CMS finalizes Medicare home care payment rule for next year")]
    events += [sentinel] if sentinel else []
    response, _, row = run(events, picks(1), [fact(1)], writer(item(1, "Home care rule")), view="CMS",
                           view_id="cms-news")
    assert response.status_code == 200 and row[1]["interest_retrieval"] == {"native": 1, "extra": 0,
                                                                            "status": status}
    _, _, row = run(events[:1], picks(1), [fact(1)], writer(item(1, "Home care rule")))
    assert "interest_retrieval" not in row[1] and "interest_ranking" not in row[1]
