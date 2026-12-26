"""Discovery index build and search on a small isolated DuckDB."""
import subprocess
import sys
from pathlib import Path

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


@pytest.fixture(autouse=True)
def builder_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
