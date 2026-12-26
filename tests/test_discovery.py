"""Discovery index build and search on a small isolated DuckDB."""
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
DAY = 20261222000000


def gal(url, title, description="", minute=0, outlet="Wire", domain="wire.test"):
    return (url, DAY + minute * 100, domain, outlet, title, description)


ARTICLES = [
    gal("https://a.test/1", "Old headline about Medtronic", minute=1),
    gal("https://a.test/1", "Medtronic recalls a pump", minute=2),
    gal("https://a.test/2", "Device maker update", "Shares of MEDTRONIC rose after the filing.", minute=3),
    gal("https://a.test/3", "Anthropic unveils Claude", minute=4, outlet=""),
    gal("https://a.test/4", "Anthropic ships Claude today", minute=5),
    gal("https://a.test/5", "Claude Monet exhibition opens", minute=6),
    gal("https://a.test/6", "GLP-1 demand climbs", minute=7),
    gal("https://a.test/7", "GLP 1 supply eases", minute=8),
    gal("https://a.test/8", "Anthropic Ships Claude!", minute=9),
    gal("ftp://a.test/9", "Anthropic over ftp", minute=10),
    gal("https://a.test/10", "   ", "Anthropic with no title", minute=11),
    gal("https://a.test/11", 'He said "stop" NEAR the line', minute=12),
]


def make_data(path, articles=ARTICLES):
    with duckdb.connect(str(path / "gdelt.duckdb")) as con:
        con.execute("CREATE TABLE gal(url VARCHAR, crawled_at BIGINT, domain VARCHAR, "
                    "outlet_name VARCHAR, title VARCHAR, description VARCHAR)")
        if articles:
            con.executemany("INSERT INTO gal VALUES (?,?,?,?,?,?)", articles)
        con.execute("CREATE TABLE article_tags(article_id VARCHAR, source_type VARCHAR, category VARCHAR)")
        con.executemany("INSERT INTO article_tags VALUES (?,?,?)", [
            ("https://a.test/1", "gal", "medical_devices"),
            ("https://a.test/1", "gal", "medical_devices"),
            ("https://a.test/1", "gal", "custom_42"),
            ("https://a.test/2", "gkg", "fda_agency"),
            ("https://a.test/3", "gal", "ai_general"),
            ("https://a.test/4", "gal", "ai_general"),
            ("https://a.test/4", "gal", "semiconductors"),
        ])
        con.execute("CREATE TABLE clusters(cluster_id VARCHAR)")
        con.execute("CREATE TABLE cluster_members(article_url VARCHAR, cluster_id VARCHAR)")
        con.execute("INSERT INTO clusters VALUES ('cabc123')")
        con.executemany("INSERT INTO cluster_members VALUES (?,?)", [
            ("https://a.test/3", "cabc123"), ("https://a.test/4", "cabc123"),
            ("https://a.test/6", "cgone"),
        ])
        con.execute("CREATE TABLE gkg(V2DOCUMENTIDENTIFIER VARCHAR, V2ENHANCEDORGANIZATIONS VARCHAR, "
                    "V2ENHANCEDPERSONS VARCHAR, V2ENHANCEDLOCATIONS VARCHAR)")
        con.executemany("INSERT INTO gkg VALUES (?,?,?,?)", [
            ("u1", "Medtronic,10;Medtronic,200;Medtronic Diabetes,5", "Claude Monet,3",
             "1#Medford#US#US##0#0#x#7;1#Medford#US#US##0#0#x#90"),
            ("u1", "medtronic,400", None, None),
            ("u2", "Medtronic,1", "Claude Monet,9;Claude Shannon,20", ""),
        ])
        con.execute("CREATE TABLE fda_companies(firm_name VARCHAR)")
        con.executemany("INSERT INTO fda_companies VALUES (?)",
                        [("Medtronic",), (" MEDTRONIC ",), ("Medtronic Sofamor Danek",), ("ab",)])


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "dashboard"))
    from routes import api_feed

    monkeypatch.setattr(api_feed, "DATA_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(api_feed.bp)
    return app.test_client()


@pytest.fixture
def built(client, tmp_path):
    make_data(tmp_path)
    subprocess.run([sys.executable, str(ROOT / "scripts/build_discovery.py"),
                    "--data-dir", str(tmp_path)], check=True, capture_output=True)
    assert not list(tmp_path.glob("discovery-*.tmp"))

    def search(q):
        response = client.get("/api/discovery", query_string={"q": q})
        assert response.status_code == 200, response.json
        assert response.headers["Cache-Control"] == "private, no-store"
        return response.json

    return search


def titles(result):
    return [story["title"] for story in result["stories"]]


def test_latest_url_version_title_first_and_description_only(built):
    result = built("medtronic")
    assert result["matched"] == 2 and result["truncated"] is False
    assert titles(result) == ["Medtronic recalls a pump", "Device maker update"]
    first, second = result["stories"]
    assert (first["matched_in"], first["excerpt"], first["cluster"]) == ("title", "", None)
    assert first["url"] == "https://a.test/1" and first["stamp"] == "2026-12-22T00:02:00Z"
    assert second["matched_in"] == "article" and "MEDTRONIC rose" in second["excerpt"]
    assert result["start"] == "2026-12-22T00:01:00Z" and result["end"] == "2026-12-22T00:12:00Z"


def test_events_group_and_private_tags_are_omitted(built):
    result = built("ANTHROPIC")
    assert result["matched"] == 3
    # The older member of the same cluster is not listed twice.
    assert titles(result) == ["Anthropic Ships Claude!", "Anthropic ships Claude today"]
    assert result["topics"] == [{"id": "ai-general", "count": 2}, {"id": "semiconductors", "count": 1}]
    clustered = built("claude today")["stories"]
    assert [(s["url"], s["cluster"], s["outlet"]) for s in clustered] == [("/event/cabc123", "cabc123", "Wire")]
    assert built("medtronic")["topics"] == [{"id": "medical-devices", "count": 1}]


def test_names_count_documents_once_and_stay_separate(built):
    result = built("med")
    assert result["entities"] == [
        {"name": "Medtronic", "kind": "Organization", "documents": 2},
        {"name": "Medford", "kind": "Place", "documents": 1},
        {"name": "Medtronic Diabetes", "kind": "Organization", "documents": 1},
    ]
    assert built("claude")["entities"][0] == {"name": "Claude Monet", "kind": "Person", "documents": 2}
    assert built("medtronic")["entities"][0]["name"] == "Medtronic"


def test_registry_is_names_only(built):
    result = built("medtr")
    assert result["registry"] == ["MEDTRONIC", "Medtronic Sofamor Danek"]
    assert result["matched"] == 0 and result["topics"] == [] and result["stories"] == []


def test_literal_phrases_punctuation_and_no_matches(built):
    assert titles(built("GLP-1")) == ["GLP-1 demand climbs", "GLP 1 supply eases"]
    assert built("GLP-1")["stories"][0]["cluster"] is None
    assert built('said "stop')["matched"] == 1
    for query in ('Medtronic OR Claude', 'Medtr*', 'title:Claude', '"); DROP TABLE docs;--', "zzzz"):
        result = built(query)
        assert result["matched"] == 0 and result["stories"] == [], query
    assert built("medtronic")["matched"] == 2


@pytest.mark.parametrize("query", ["", "  ab  ", "---", "x" * 81, "ab\x00c"])
def test_rejected_queries(client, query):
    response = client.get("/api/discovery", query_string={"q": query})
    assert response.status_code == 400
    assert response.headers["Cache-Control"] == "private, no-store"


def test_same_normalized_title_collapses(client, tmp_path):
    make_data(tmp_path, [gal("https://c.test/1", "Port strike ends.", minute=1),
                         gal("https://c.test/2", "PORT STRIKE ENDS", minute=2)])
    from build_discovery import build

    build(tmp_path)
    result = client.get("/api/discovery?q=strike").json
    assert result["matched"] == 2 and titles(result) == ["PORT STRIKE ENDS"]


def test_cap_keeps_newest_500(client, tmp_path):
    make_data(tmp_path, [gal(f"https://b.test/{i}", f"Capped story {i}", minute=i) for i in range(502)])
    from build_discovery import build

    build(tmp_path)
    result = client.get("/api/discovery?q=capped").json
    assert result["matched"] == 500 and result["truncated"] is True
    assert titles(result)[0] == "Capped story 501"


def test_missing_broken_and_empty_index(client, tmp_path):
    response = client.get("/api/discovery?q=medtronic")
    assert response.status_code == 503 and response.json == {"error": "Search is unavailable"}
    assert not (tmp_path / "discovery.sqlite3").exists()
    (tmp_path / "discovery.sqlite3").write_bytes(b"previous index")
    assert client.get("/api/discovery?q=medtronic").status_code == 503
    make_data(tmp_path, [])
    from build_discovery import build

    with pytest.raises(RuntimeError):
        build(tmp_path)
    assert (tmp_path / "discovery.sqlite3").read_bytes() == b"previous index"
    assert not list(tmp_path.glob("discovery-*.tmp"))


def make_registry(path):
    """entities.duckdb: one live Medtronic, a dead namesake and a shared ticker."""
    live = "2026-12-20 04:00:00"
    with duckdb.connect(str(path / "entities.duckdb")) as con:
        con.execute("CREATE TABLE entity_registry(entity_id VARCHAR, canonical_name VARCHAR, "
                    "norm_name VARCHAR, cik BIGINT, tickers VARCHAR[], exchange VARCHAR, "
                    "live BOOLEAN, built_at TIMESTAMP)")
        con.executemany("INSERT INTO entity_registry VALUES (?,?,?,?,?,?,?,?)", [
            ("sec:1613103", "Medtronic plc", "MEDTRONIC", 1613103, ["MDT"], "NYSE", True, live),
            ("sec:2", "MEDTRONIC INC", "MEDTRONIC", 2, ["MDTX"], "NYSE", False, live),
            ("fda:3", "Medtronic Private", "MEDTRONIC", None, [], None, True, live),
            ("sec:4", "Alpha Systems", "ALPHA SYSTEMS", 4, ["AMBI", "ALSY"], "Nasdaq", True, live),
            ("sec:5", "Beta Systems", "BETA SYSTEMS", 5, ["AMBI"], None, True, live),
        ])
        con.execute("CREATE TABLE entity_alias(entity_id VARCHAR, alias VARCHAR, "
                    "norm_alias VARCHAR, tier VARCHAR, auto_join BOOLEAN)")
        con.executemany("INSERT INTO entity_alias VALUES (?,?,?,?,?)", [
            ("sec:1613103", "Medtronic Public", "MEDTRONIC", "T1_NAME_SINGLE", True),
            ("sec:1613103", "Covidien", "COVIDIEN", "T2_SUCCESSOR", True),
            ("sec:1613103", "Unjoined Name", "UNJOINED NAME", "T1_NAME_DISTINCT", False),
            ("sec:1613103", "Fuzzy Name", "FUZZY NAME", "T3_FUZZY", True),
        ])


def add_source_rows(path, statements):
    with duckdb.connect(str(path / "gdelt.duckdb")) as con:
        for sql, rows in statements:
            con.executemany(sql, rows)


def rebuild(client, tmp_path):
    from build_discovery import build

    build(tmp_path)

    def search(q):
        response = client.get("/api/discovery", query_string={"q": q})
        assert response.status_code == 200, response.json
        return response.json

    return search


def test_companies_need_an_exact_key_and_change_no_counts(client, tmp_path):
    make_data(tmp_path, [gal("https://d.test/1", "MDT timetable for the metro", minute=1),
                         gal("https://d.test/2", "Medtronic results due", minute=2)])
    make_registry(tmp_path)
    search = rebuild(client, tmp_path)

    ticker = search("mdt")
    assert ticker["companies"] == [{
        "id": "sec:1613103", "name": "Medtronic plc", "symbol": "MDT", "exchange": "NYSE",
        "lookup": "MEDTRONIC", "via": "Ticker", "as_of": "2026-12-20"}]
    # The article search stays literal: the company adds no stories.
    assert ticker["matched"] == 1 and titles(ticker) == ["MDT timetable for the metro"]
    for query, via in [("medtronic", "Company name"), ("Medtronic  PLC", "Company name"),
                       ("covidien", "Registry alias")]:
        assert [(c["id"], c["via"], c["symbol"]) for c in search(query)["companies"]] == [
            ("sec:1613103", via, "MDT")], query
    for query in ("medtronic pl", "medtroni", "mdtx", "unjoined name", "fuzzy name",
                  "medtronic private"):
        assert search(query)["companies"] == [], query
    assert [(c["name"], c["symbol"], c["exchange"]) for c in search("ambi")["companies"]] == [
        ("Alpha Systems", "AMBI", "Nasdaq"), ("Beta Systems", "AMBI", "")]


def test_index_without_the_newer_tables_still_answers(client, tmp_path):
    make_data(tmp_path)
    search = rebuild(client, tmp_path)
    with sqlite3.connect(tmp_path / "discovery.sqlite3") as con:
        con.execute("DROP TABLE companies")
        con.execute("DROP TABLE mentions")
    result = search("medtronic")
    assert result["companies"] == [] and result["related"] == [] and result["matched"] == 2


def test_corrupt_registry_keeps_the_previous_index(client, tmp_path):
    make_data(tmp_path)
    (tmp_path / "discovery.sqlite3").write_bytes(b"previous index")
    (tmp_path / "entities.duckdb").write_bytes(b"not a database" * 100)
    from build_discovery import build

    with pytest.raises(duckdb.Error):
        build(tmp_path)
    assert (tmp_path / "discovery.sqlite3").read_bytes() == b"previous index"
    assert not list(tmp_path.glob("discovery-*.tmp"))


def test_frequent_names_past_the_first_eighty_are_still_suggested(client, tmp_path):
    make_data(tmp_path)
    rows = [(f"z{i}", f"Zed Alpha {i:03},1", None, None) for i in range(100)]
    rows += [(f"y{i}", "Zed Zulu,1", None, None) for i in range(3)]
    add_source_rows(tmp_path, [("INSERT INTO gkg VALUES (?,?,?,?)", rows)])
    result = rebuild(client, tmp_path)("zed")
    assert result["entities"][0] == {"name": "Zed Zulu", "kind": "Organization", "documents": 3}
    assert len(result["entities"]) == 5


def test_reporting_outranks_listings_quote_pages_and_roundups(client, tmp_path):
    make_data(tmp_path, [
        gal("https://e.test/news/1", "Gadgets fall as traders react in stock markets", minute=1),
        gal("https://e.test/news/2", "Sector update", "Gadgets makers guided higher.", minute=2),
        gal("https://e.test/news/3", "Regulator opens an inquiry into gadgets",
            "Buy now pay later plans and free shipping offers are under review.", minute=3),
        gal("https://e.test/news/4", "5 things to know about gadgets", minute=4),
        gal("https://e.test/shop/5", "Gadgets: Buy now", minute=5),
        gal("https://e.test/quotes/6", "Gadgets", minute=6),
        gal("https://e.test/news/7", "Gadgets cheap gadgets best gadgets deals on every model "
            "for all homes this season", minute=7),
    ])
    result = rebuild(client, tmp_path)("gadgets")
    assert result["matched"] == 7
    assert [s["url"].removeprefix("https://e.test/") for s in result["stories"]] == [
        "news/3", "news/1", "news/2", "news/7", "quotes/6"]


def test_near_copies_collapse_unless_a_figure_differs(client, tmp_path):
    base = "Medtronic recalls insulin pumps after reports of battery faults in hospitals across the country"
    units = "Medtronic says the fix will reach all affected patients in the coming weeks covering {} devices"
    make_data(tmp_path, [
        gal("https://f.test/1", base, minute=1),
        gal("https://f.test/2", base + " today", minute=2),
        gal("https://f.test/3", units.format(100), minute=3),
        gal("https://f.test/4", units.format(200), minute=4),
    ])
    result = rebuild(client, tmp_path)("medtronic")
    assert titles(result) == [units.format(200), units.format(100), base + " today"]


def test_related_names_need_separate_stories_and_outlets(client, tmp_path):
    make_data(tmp_path, [
        gal("https://g.test/1", "Medtronic trial starts", minute=1, outlet="Alpha"),
        gal("https://g.test/2", "Medtronic wins approval", minute=2, outlet="Beta"),
        gal("https://g.test/3", "Medtronic expands", minute=3, outlet="Alpha"),
        gal("https://g.test/4", "Medtronic merger talk", minute=4, outlet="Gamma"),
        gal("https://g.test/5", "Medtronic merger rumour", minute=5, outlet="Delta"),
        gal("https://g.test/6", "Unrelated story", minute=6, outlet="Beta"),
    ])
    add_source_rows(tmp_path, [
        ("INSERT INTO clusters VALUES (?)", [("cmerge",)]),
        ("INSERT INTO cluster_members VALUES (?,?)",
         [("https://g.test/4", "cmerge"), ("https://g.test/5", "cmerge")]),
        ("INSERT INTO gkg VALUES (?,?,?,?)", [
            ("https://g.test/1", "Acme Clinic,1;Acme Clinic,50;Same Outlet,2;Medtronic Group,3;A 1 2,4",
             "Jane Roe,5", ""),
            ("https://g.test/2", "ACME Clinic,1;Medtronic Group,3;A 1 2,4", "Jane Roe,9", ""),
            ("https://g.test/3", "Same Outlet,2", None, ""),
            ("https://g.test/4", "Same Cluster,2", None, ""),
            ("https://g.test/5", "Same Cluster,2", None, ""),
            ("https://g.test/6", "Once Matched,2", None, ""),
            ("https://g.test/1", "Once Matched,2", None, ""),
        ]),
    ])
    assert rebuild(client, tmp_path)("medtronic")["related"] == [
        {"name": "ACME Clinic", "kind": "Organization", "stories": 2},
        {"name": "Jane Roe", "kind": "Person", "stories": 2},
    ]


def test_person_names_that_start_like_a_company_are_kept_and_labelled(client, tmp_path):
    make_data(tmp_path, [gal("https://h.test/1", "Medtronic and Claude", minute=1, outlet="Alpha"),
                         gal("https://h.test/2", "Claude tours Medtronic", minute=2, outlet="Beta")])
    people = "Claude Monet,1;Medtronic Hugo,2;Medtronic,3"
    add_source_rows(tmp_path, [("INSERT INTO gkg VALUES (?,?,?,?)", [
        (url, "Claude,1", people, "") for url in ("https://h.test/1", "https://h.test/2")
    ])])
    make_registry(tmp_path)
    search = rebuild(client, tmp_path)
    kinds = lambda q: {e["name"]: e["kind"] for e in search(q)["entities"]}
    # An organization called Claude says nothing about whether Claude Monet is a person.
    assert kinds("claude")["Claude Monet"] == "Person" and kinds("claude")["Claude"] == "Organization"
    for query in ("medtr", "Medtronic Hugo"):
        assert kinds(query)["Medtronic Hugo"] == "Unverified name", query
    assert [(r["name"], r["kind"]) for r in search("medtronic")["related"]] == [
        ("Claude", "Organization"), ("Claude Monet", "Person")]
    assert [(r["name"], r["kind"]) for r in search("tours")["related"]] == []
    assert ("Medtronic Hugo", "Unverified name") in [
        (r["name"], r["kind"]) for r in search("claude")["related"]]


def test_the_same_rules_apply_to_any_company_and_sector(client, tmp_path):
    make_data(tmp_path, [
        gal("https://k.test/1", "CSM Harvest report on Cascade", minute=1, outlet="Alpha"),
        gal("https://k.test/2", "Why CSM and Harvest matter", minute=2, outlet="Beta"),
    ])
    make_registry(tmp_path)
    live = "2026-12-20 04:00:00"
    with duckdb.connect(str(tmp_path / "entities.duckdb")) as con:
        con.executemany("INSERT INTO entity_registry VALUES (?,?,?,?,?,?,?,?)", [
            ("sec:20", "Cascade Motors Inc", "CASCADE MOTORS", 20, ["CSM", "CSMX"], "NYSE", True, live),
            ("sec:21", "Harvest Foods Co", "HARVEST FOODS", 21, ["HVF"], "Nasdaq", True, live),
        ])
        con.execute("INSERT INTO entity_alias VALUES "
                    "('sec:20','Cascade Auto','CASCADE AUTO','T1_NAME_DISTINCT',TRUE)")
    people = ("Cascade Motors Sprint,1;Cascade Motors,2;Cascade Robbins,3;Cascade Auto Smith,4;"
              "CSMX Jones,5;Harvest Foods Crunch,6;Harvest Moon,7")
    add_source_rows(tmp_path, [("INSERT INTO gkg VALUES (?,?,?,?)", [
        (url, "Cascade Motors,1", people, "1#Cascade Mountains#US#US##0#0#x#7")
        for url in ("https://k.test/1", "https://k.test/2")
    ])])
    search = rebuild(client, tmp_path)

    assert [(c["id"], c["via"]) for c in search("csm")["companies"]] == [("sec:20", "Ticker")]
    assert [(c["id"], c["via"]) for c in search("cascade motors")["companies"]] == [("sec:20", "Company name")]
    expected = {
        ("Cascade Motors Sprint", "Unverified name"), ("Cascade Motors", "Unverified name"),
        ("Cascade Motors", "Organization"), ("Cascade Auto Smith", "Person"),
        ("Cascade Mountains", "Place"), ("Cascade Robbins", "Person"),
    }
    for query in ("casc", "cascade"):
        found = {(e["name"], e["kind"]) for e in search(query)["entities"]}
        assert found <= expected and len(found) == 5, query
    assert [(e["name"], e["kind"]) for e in search("cascade robbins")["entities"]] == [
        ("Cascade Robbins", "Person")]
    for name, kind in [("harvest foods crunch", "Unverified name"), ("harvest moon", "Person"),
                       ("csmx jones", "Person"), ("cascade motors sprint", "Unverified name")]:
        assert [e["kind"] for e in search(name)["entities"]] == [kind], name
    related = {(r["name"], r["kind"]) for r in search("why csm")["related"] + search("csm")["related"]}
    assert ("Cascade Motors", "Unverified name") in related
    assert not any(kind == "Person" and name.startswith("Cascade Motors") for name, kind in related)


def test_a_company_name_that_is_also_its_ticker_still_casts_doubt(client, tmp_path):
    make_data(tmp_path)
    make_registry(tmp_path)
    with duckdb.connect(str(tmp_path / "entities.duckdb")) as con:
        con.execute("INSERT INTO entity_registry VALUES "
                    "('sec:30','Pine Holdings','PINE',30,['PINE'],'NYSE',TRUE,'2026-12-20 04:00:00')")
    add_source_rows(tmp_path, [("INSERT INTO gkg VALUES (?,?,?,?)", [("u9", None, "Pine Valley,1", "")])])
    search = rebuild(client, tmp_path)
    assert [(c["id"], c["via"]) for c in search("pine")["companies"]] == [("sec:30", "Ticker")]
    assert [(e["name"], e["kind"]) for e in search("pine valley")["entities"]] == [
        ("Pine Valley", "Unverified name")]


def short_name_fixture(client, tmp_path):
    make_data(tmp_path, [gal("https://m.test/1", "River Light opens a harvest office", minute=1)])
    make_registry(tmp_path)
    live = "2026-12-20 04:00:00"
    with duckdb.connect(str(tmp_path / "entities.duckdb")) as con:
        con.executemany("INSERT INTO entity_registry VALUES (?,?,?,?,?,?,?,?)", [
            (f"sec:{cik}", name, norm, cik, tickers, "NYSE", True, live) for cik, name, norm, tickers in [
                (40, "River Light Inc", "RIVER LIGHT", ["RLT"]),
                (41, "Harvest Foods Co", "HARVEST FOODS", ["HVF"]),
                (42, "Harvest Energy Corp", "HARVEST ENERGY", ["HVE"]),
                (43, "Harvest Capital Trust", "HARVEST CAPITAL", ["HVC"]),
                (44, "Harvest Logistics Group", "HARVEST LOGISTICS", ["HVL"]),
                (45, "Orchard Software", "ORCHARD SOFTWARE", ["ORSW"]),
                (46, "Sun Power Works", "SUN POWER", ["SPWX"]),
                (47, "Lumen Stone Holdings", "LUMEN STONE", ["LMS"]),
            ]])
        con.execute("INSERT INTO entity_alias VALUES "
                    "('sec:47','River-Light','RIVER-LIGHT','T2_SUCCESSOR',TRUE)")
    people = "Harvest Engine,1;Orchard Keeper,2;Sun Ra,3;River Light Jones,4"
    add_source_rows(tmp_path, [("INSERT INTO gkg VALUES (?,?,?,?)", [
        ("v1", "Harvest,1;Sun,2;Orchard,3;Claude,4", people, ""),
        ("v2", "Harvest,1;Sun,2;Claude,4", "Harvest Engine,1", ""),
    ])])
    return rebuild(client, tmp_path)


def companies(search, query):
    return [(c["id"], c["via"]) for c in search(query)["companies"]]


def test_punctuation_matches_names_without_creating_tickers_or_changing_articles(client, tmp_path):
    search = short_name_fixture(client, tmp_path)
    # The exact alias comes first; the same words without the hyphen follow.
    assert companies(search, "River-Light") == [
        ("sec:47", "Registry alias"), ("sec:40", "Normalized name")]
    assert companies(search, "River, Light!") == [("sec:40", "Normalized name")]
    assert companies(search, "river light") == [("sec:40", "Company name")]
    assert companies(search, "rlt") == [("sec:40", "Ticker")]
    assert companies(search, "$RLT") == [] and companies(search, "(r)") == []
    assert titles(search("River-Light")) == titles(search("river light")) != []


def test_possible_companies_need_a_whole_word_and_organization_evidence(client, tmp_path):
    search = short_name_fixture(client, tmp_path)
    possible = "Possible name · starts with"
    assert companies(search, "Harvest") == [
        ("sec:41", possible), ("sec:42", possible), ("sec:43", possible)]
    assert search("harvest")["matched"] == 1
    assert companies(search, "harvest foods") == [("sec:41", "Company name")]
    # One document, three letters, part of a word, or no organization at all.
    for query in ("orchard", "sun", "harv", "harvest fo", "lumen"):
        assert companies(search, query) == [], query


def test_short_forms_cast_doubt_on_people_only_with_both_kinds_of_evidence(client, tmp_path):
    search = short_name_fixture(client, tmp_path)
    for name, kind, documents in [
            ("harvest engine", "Unverified name", 2), ("river light jones", "Unverified name", 1),
            ("orchard keeper", "Person", 1), ("sun ra", "Person", 1), ("claude monet", "Person", 2)]:
        assert [(e["kind"], e["documents"]) for e in search(name)["entities"]] == [(kind, documents)], name
    assert companies(search, "claude") == []


def test_copies_and_unknown_outlets_are_not_co_mention_evidence(client, tmp_path):
    base = "Medtronic recalls insulin pumps after reports of battery faults in hospitals across the country"
    make_data(tmp_path, [
        gal("https://i.test/1", base, minute=1, outlet="Alpha"),
        gal("https://i.test/2", base + " today", minute=2, outlet="Beta"),
        gal("https://i.test/3", "Medtronic shares move", minute=3, outlet="Alpha"),
        gal("https://i.test/4", "Medtronic names a chair", minute=4, outlet=None, domain=None),
        gal("https://i.test/5", "Medtronic opens a lab", minute=5, outlet="Unknown"),
    ])
    add_source_rows(tmp_path, [("INSERT INTO gkg VALUES (?,?,?,?)", [
        ("https://i.test/1", "Copied Name,1", None, ""),
        ("https://i.test/2", "Copied Name,1", None, ""),
        ("https://i.test/3", "Blank Outlet,1", None, ""),
        ("https://i.test/4", "Blank Outlet,1", None, ""),
        ("https://i.test/5", "Blank Outlet,1", None, ""),
    ])])
    assert rebuild(client, tmp_path)("medtronic")["related"] == []


def article(url, stamp, title="Medtronic update"):
    return (url, stamp, "wire.test", "Wire", f"{title} {url[-1]}", "")


def test_window_is_the_72_hours_before_the_newest_article(client, tmp_path):
    make_data(tmp_path, [article("https://j.test/a", 20261225120000),
                         article("https://j.test/b", 20261222120000),
                         article("https://j.test/c", 20261222115959)])
    with duckdb.connect(str(tmp_path / "gdelt.duckdb")) as con:
        con.execute("ALTER TABLE gkg ADD COLUMN V1DATE BIGINT")
        con.execute("DELETE FROM gkg")
        con.executemany("INSERT INTO gkg VALUES (?,?,?,?,?)", [
            ("u1", "Zed Inside,1", None, "", 20261222120000),
            ("u2", "Zed Before,1", None, "", 20261222115959),
            ("u3", "Zed After,1", None, "", 20261225120001),
        ])
    search = rebuild(client, tmp_path)
    result = search("medtronic")
    assert result["matched"] == 2
    assert result["start"] == "2026-12-22T12:00:00Z" and result["end"] == "2026-12-25T12:00:00Z"
    assert [e["name"] for e in search("zed")["entities"]] == ["Zed Inside"]


def test_recent_table_is_preferred(client, tmp_path):
    make_data(tmp_path)
    with duckdb.connect(str(tmp_path / "gdelt.duckdb")) as con:
        con.execute("CREATE TABLE gal_recent AS SELECT * FROM gal WHERE url='https://a.test/6'")
    search = rebuild(client, tmp_path)
    assert search("glp-1")["matched"] == 1 and search("medtronic")["matched"] == 0


def test_unchanged_inputs_skip_and_failures_keep_the_old_index(client, tmp_path, monkeypatch):
    import build_discovery

    make_data(tmp_path)
    index = tmp_path / "discovery.sqlite3"
    build_discovery.build(tmp_path, if_changed=True)
    first = index.stat()
    build_discovery.build(tmp_path, if_changed=True)
    assert (index.stat().st_ino, index.stat().st_mtime_ns) == (first.st_ino, first.st_mtime_ns)

    add_source_rows(tmp_path, [("INSERT INTO gal VALUES (?,?,?,?,?,?)",
                                [gal("https://a.test/new", "Medtronic new story", minute=30)])])
    build_discovery.build(tmp_path, if_changed=True)
    assert client.get("/api/discovery?q=medtronic").json["matched"] == 3

    good = index.read_bytes()
    (tmp_path / "data_version.txt").write_text("2")
    with monkeypatch.context() as patch:
        def change_source(*_):
            (tmp_path / "data_version.txt").write_text("3")
            return set()

        patch.setattr(build_discovery, "_companies", change_source)
        with pytest.raises(RuntimeError, match="changed during build"):
            build_discovery.build(tmp_path, if_changed=True)
    add_source_rows(tmp_path, [("DELETE FROM gkg WHERE V2DOCUMENTIDENTIFIER=?", [("u1",)])])
    with duckdb.connect(str(tmp_path / "gdelt.duckdb")) as con:
        con.execute("ALTER TABLE gkg RENAME TO gkg_gone")
    with pytest.raises(duckdb.Error):
        build_discovery.build(tmp_path, if_changed=True)
    assert index.read_bytes() == good
    assert not list(tmp_path.glob("discovery-*.tmp"))


def test_replace_waits_for_a_reader_to_let_go(tmp_path, monkeypatch):
    import build_discovery

    real, attempts, waits = build_discovery.os.replace, [], []

    def busy_twice(source, target):
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError("in use")
        real(source, target)

    monkeypatch.setattr(build_discovery.os, "replace", busy_twice)
    monkeypatch.setattr(build_discovery.time, "sleep", waits.append)
    make_data(tmp_path)
    assert build_discovery.build(tmp_path).is_file()
    assert waits == [0.25, 0.25]


def test_ingest_refreshes_only_an_existing_index_within_its_budget(tmp_path, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import gdelt_ingest as ingest

    worker = Mock()
    elapsed = [100.0]
    monkeypatch.setattr(ingest, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ingest.subprocess, "run", worker)
    monkeypatch.setattr(ingest, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    caplog.set_level("INFO", logger="gdelt_ingest")

    ingest._refresh_discovery(0.0)
    worker.assert_not_called()

    (tmp_path / "discovery.sqlite3").write_bytes(b"index")
    ingest._refresh_discovery(0.0)
    command = worker.call_args.args[0]
    assert command[command.index("--data-dir") + 1] == str(tmp_path) and "--if-changed" in command
    staging = Path(command[command.index("--staging-dir") + 1])
    assert staging.parent == tmp_path and not staging.exists()
    assert worker.call_args.kwargs["timeout"] == 180 and worker.call_args.kwargs["check"] is True

    elapsed[0] = 400.0
    ingest._refresh_discovery(0.0)
    assert worker.call_args.kwargs["timeout"] == 125

    elapsed[0] = 440.0
    ingest._refresh_discovery(0.0)
    assert worker.call_count == 2 and "Discovery refresh deferred" in caplog.text

    elapsed[0] = 100.0
    for error in (subprocess.TimeoutExpired("build", 180), OSError("cannot start"),
                  subprocess.CalledProcessError(1, "build", stderr=b"no room on disk")):
        worker.side_effect = error
        ingest._refresh_discovery(0.0)
    assert caplog.text.count("Discovery refresh failed (non-fatal)") == 3
    assert "no room on disk" in caplog.text
    assert not list(tmp_path.glob("discovery-staging-*"))


def make_registry_inputs(path):
    """sec.db and the columns a real registry derivation reads, with one listed issuer."""
    with closing(sqlite3.connect(path / "sec.db")) as con, con:
        con.execute("CREATE TABLE companies(cik INTEGER,name TEXT,ticker TEXT,sic TEXT,"
                    "sic_description TEXT,exchange TEXT)")
        con.execute("CREATE TABLE tickers(ticker TEXT,cik INTEGER,is_primary INTEGER)")
        con.execute("CREATE TABLE snapshots(cik INTEGER,period_end TEXT)")
        con.execute("INSERT INTO companies VALUES (7,'River Motors Inc','RIV','3711','Autos','NYSE')")
        con.execute("INSERT INTO tickers VALUES ('RIV',7,1)")
        con.execute("INSERT INTO snapshots VALUES (7,'2026-09-30')")
    with duckdb.connect(str(path / "gdelt.duckdb")) as con:
        con.execute("ALTER TABLE gkg ADD COLUMN V1ORGANIZATIONS VARCHAR")
        con.execute("UPDATE gkg SET V1ORGANIZATIONS='River Motors'")
        con.execute("ALTER TABLE fda_companies ADD COLUMN owner_operator_number BIGINT")
        con.execute("ALTER TABLE fda_companies ADD COLUMN device_classes VARCHAR")
        con.execute("ALTER TABLE fda_companies ADD COLUMN medical_specialties VARCHAR")
        con.execute("UPDATE fda_companies SET owner_operator_number=rowid+1")


def run_builder(path, *flags):
    return subprocess.run([sys.executable, str(ROOT / "scripts/build_discovery.py"),
                           "--data-dir", str(path), *flags], capture_output=True, text=True)


def test_registry_refresh_writes_only_discoverys_own_file(client, tmp_path):
    make_data(tmp_path)
    make_registry(tmp_path)
    make_registry_inputs(tmp_path)
    shared = (tmp_path / "entities.duckdb").read_bytes()

    result = run_builder(tmp_path, "--refresh-registry")
    assert result.returncode == 0, result.stderr
    own = tmp_path / "discovery-companies.duckdb"
    assert own.is_file() and not (tmp_path / "discovery.sqlite3").exists()
    assert (tmp_path / "entities.duckdb").read_bytes() == shared
    assert not list(tmp_path.glob("registry-*"))

    assert run_builder(tmp_path, "--if-changed").returncode == 0
    search = lambda q: client.get("/api/discovery", query_string={"q": q}).json["companies"]
    assert [(c["id"], c["name"], c["via"]) for c in search("RIV")] == [
        ("sec:7", "River Motors Inc", "Ticker")]
    assert search("mdt") == []
    assert run_builder(tmp_path, "--refresh-registry", "--if-changed").returncode == 2


@pytest.mark.parametrize("damage", ["empty SEC", "unreadable SEC", "missing column", "no tickers"])
def test_failed_registry_refresh_keeps_the_last_good_file(tmp_path, damage):
    make_data(tmp_path)
    make_registry_inputs(tmp_path)
    assert run_builder(tmp_path, "--refresh-registry").returncode == 0
    own = tmp_path / "discovery-companies.duckdb"
    good = own.read_bytes()
    if damage == "empty SEC":
        with closing(sqlite3.connect(tmp_path / "sec.db")) as con, con:
            con.execute("DELETE FROM companies")
    elif damage == "unreadable SEC":
        (tmp_path / "sec.db").write_bytes(b"not a database" * 100)
    elif damage == "missing column":
        with duckdb.connect(str(tmp_path / "gdelt.duckdb")) as con:
            con.execute("ALTER TABLE gkg DROP COLUMN V1ORGANIZATIONS")
    else:
        with closing(sqlite3.connect(tmp_path / "sec.db")) as con, con:
            con.execute("DELETE FROM tickers")
            con.execute("UPDATE companies SET ticker=NULL")
    assert run_builder(tmp_path, "--refresh-registry").returncode != 0
    assert own.read_bytes() == good
    assert not list(tmp_path.glob("registry-*"))


def test_interrupted_registry_write_keeps_the_previous_tables(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import entity_registry

    make_data(tmp_path)
    make_registry_inputs(tmp_path)
    entities, aliases, report = entity_registry.build(data_dir=tmp_path)
    path = str(tmp_path / "registry.duckdb")
    entity_registry.write(entities, aliases, report, path=path)
    # Fails at the alias insert, after both tables have been replaced.
    with pytest.raises(duckdb.Error):
        entity_registry.write(entities, [dict(aliases[0], confidence="unknown")], report, path=path)
    with duckdb.connect(path, read_only=True) as con:
        assert con.execute("SELECT count(*) FROM entity_registry").fetchone()[0] == len(entities)
        assert con.execute("SELECT count(*) FROM entity_alias").fetchone()[0] == len(aliases)


def test_bulk_insert_keeps_every_column_per_entity(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import entity_registry

    def entity(entity_id, **values):
        return entity_registry.Entity(**{
            "entity_id": entity_id, "tickers": [], "fda_firm_ids": [], "alt_names": [],
            "sources": [], "live": False, **values})

    entities = {e.entity_id: e for e in [
        entity("sec:1", canonical_name="Alpha", norm_name="ALPHA", cik=1, tickers=["AA", "AAB"],
               exchange="NYSE", sic="3711", sic_description="Autos", fda_firm_ids=[5, 6],
               device_classes="2", medical_specialties="CV", alt_names=["Alpha Co"],
               last_filing="2026-09-30", live=True, sources=["sec", "fda"],
               match_tier="T1_NAME_SINGLE", confidence=1.0),
        entity("fda:9", canonical_name="Beta", norm_name="BETA", fda_firm_ids=[9], sources=["fda"],
               confidence=0.5),
        entity("sec:3", canonical_name="Gamma", norm_name="GAMMA", cik=3, confidence=0.9),
    ]}
    aliases = [dict(entity_id=i, alias=n, norm_alias=n.upper(), alias_source="sec_name", tier="T1",
                    auto_join=auto, confidence=c, gkg_mentions=m)
               for i, n, auto, c, m in [("sec:1", "Alpha", True, 0.95, 12), ("fda:9", "Beta", False, 0.3, 0)]]
    report = {"built_at": "2026-12-20T04:05:06"}
    path = str(tmp_path / "registry.duckdb")
    entity_registry.write(entities, aliases, report, path=path)

    fields = [f for f in entity_registry.Entity.__slots__]
    with duckdb.connect(path, read_only=True) as con:
        stored = {row[0]: dict(zip(fields, row)) for row in con.execute(
            f"SELECT {','.join(fields)} FROM entity_registry").fetchall()}
        extra = con.execute("SELECT DISTINCT domains,CAST(built_at AS VARCHAR) FROM entity_registry").fetchall()
        saved = con.execute("SELECT entity_id,alias,norm_alias,alias_source,tier,auto_join,confidence,"
                            "gkg_mentions FROM entity_alias ORDER BY entity_id").fetchall()
    assert stored == {i: {f: getattr(e, f) for f in fields} for i, e in entities.items()}
    assert extra == [([], "2026-12-20 04:05:06")]
    assert saved == sorted(tuple(a.values()) for a in aliases)

    # Columns that are entirely NULL or empty still take their declared types.
    bare = {"sec:4": entity("sec:4", canonical_name="Delta", norm_name="DELTA")}
    entity_registry.write(bare, [], report, path=path)
    with duckdb.connect(path, read_only=True) as con:
        assert con.execute("SELECT entity_id,tickers,cik,exchange FROM entity_registry").fetchall() == [
            ("sec:4", [], None, None)]
        assert con.execute("SELECT count(*) FROM entity_alias").fetchone() == (0,)


def test_ingest_waits_an_hour_after_a_failed_registry_refresh(tmp_path, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import gdelt_ingest as ingest

    monkeypatch.setattr(ingest, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ingest, "time", SimpleNamespace(monotonic=lambda: 100.0, time=time.time))
    calls, failing = [], [True]

    def worker(command, **kwargs):
        flag = command[command.index("--staging-dir") - 1]
        calls.append(flag)
        if flag == "--refresh-registry" and failing[0]:
            raise subprocess.CalledProcessError(1, "build", stderr=b"too slow")

    monkeypatch.setattr(ingest.subprocess, "run", worker)
    (tmp_path / "discovery.sqlite3").write_bytes(b"index")
    registry = tmp_path / "discovery-companies.duckdb"
    registry.write_bytes(b"registry")
    day_old = time.time() - 25 * 3600
    os.utime(registry, (day_old, day_old))
    marker = tmp_path / "discovery-registry.retry"

    ingest._refresh_discovery(0.0)
    assert calls == ["--refresh-registry", "--if-changed"] and marker.exists()
    calls.clear()
    ingest._refresh_discovery(0.0)
    assert calls == ["--if-changed"]

    stale = time.time() - 3700
    os.utime(marker, (stale, stale))
    calls.clear()
    failing[0] = False
    ingest._refresh_discovery(0.0)
    assert calls == ["--refresh-registry", "--if-changed"] and not marker.exists()


def test_ingest_still_refreshes_the_index_when_the_registry_cannot_be_read(tmp_path, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import gdelt_ingest as ingest

    class Guarded:
        def __truediv__(self, name):
            if name == "discovery-companies.duckdb":
                raise PermissionError("denied")
            return tmp_path / name

        def __str__(self):
            return str(tmp_path)

        def __fspath__(self):
            return str(tmp_path)

    worker = Mock()
    monkeypatch.setattr(ingest, "DATA_DIR", Guarded())
    monkeypatch.setattr(ingest.subprocess, "run", worker)
    (tmp_path / "discovery.sqlite3").write_bytes(b"index")
    ingest._refresh_discovery(time.monotonic())
    assert worker.call_count == 1 and "--if-changed" in worker.call_args.args[0]
    assert "Discovery registry check failed (non-fatal)" in caplog.text


def test_ingest_refreshes_an_old_registry_before_the_index(tmp_path, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import gdelt_ingest as ingest

    elapsed = [100.0]
    monkeypatch.setattr(ingest, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ingest, "time",
                        SimpleNamespace(monotonic=lambda: elapsed[0], time=time.time))
    caplog.set_level("INFO", logger="gdelt_ingest")
    calls = []

    def worker(command, **kwargs):
        flag = command[command.index("--staging-dir") - 1]
        calls.append((flag, kwargs["timeout"]))
        if flag == "--refresh-registry" and hang:
            elapsed[0] = 400.0
            raise subprocess.TimeoutExpired("build", kwargs["timeout"])

    monkeypatch.setattr(ingest.subprocess, "run", worker)
    hang = False
    (tmp_path / "discovery.sqlite3").write_bytes(b"index")
    registry = tmp_path / "discovery-companies.duckdb"

    ingest._refresh_discovery(0.0)
    assert calls == [("--if-changed", 180)] and not registry.exists()

    registry.write_bytes(b"registry")
    calls.clear()
    ingest._refresh_discovery(0.0)
    assert calls == [("--if-changed", 180)]

    day_old = time.time() - 25 * 3600
    os.utime(registry, (day_old, day_old))
    calls.clear()
    ingest._refresh_discovery(0.0)
    assert calls == [("--refresh-registry", 120), ("--if-changed", 180)]
    assert "Discovery --refresh-registry complete in" in caplog.text

    calls.clear()
    elapsed[0] = 230.0  # 295 seconds left: not enough to start on the registry.
    ingest._refresh_discovery(0.0)
    assert calls == [("--if-changed", 180)]

    calls.clear()
    elapsed[0], hang = 100.0, True
    ingest._refresh_discovery(0.0)
    assert calls == [("--refresh-registry", 120), ("--if-changed", 125)]
    assert "Discovery refresh failed (non-fatal) --refresh-registry" in caplog.text


def test_ingest_survives_unreadable_discovery_files(tmp_path, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(ROOT))
    from pipeline import gdelt_ingest as ingest

    class Denied:
        def __truediv__(self, _name):
            raise PermissionError("denied")

        def __fspath__(self):
            raise PermissionError("denied")

    monkeypatch.setattr(ingest, "DATA_DIR", Denied())
    monkeypatch.setattr(ingest.subprocess, "run", Mock())
    ingest._refresh_discovery(time.monotonic())
    assert "non-fatal" in caplog.text


@pytest.fixture(autouse=True)
def builder_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
