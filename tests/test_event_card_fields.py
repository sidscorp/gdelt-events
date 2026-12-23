"""Every visible field on an event card must belong to its link target."""
import json
import sys
from pathlib import Path

import duckdb
import pytest
from flask import Flask, render_template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import articles  # noqa: E402


def member(host, hour):
    return {
        "url": f"https://{host}/report", "domain": host, "outlet": f"Outlet {host}",
        "title": f"Headline from {host}", "image": f"https://{host}/photo.jpg",
        "desc": f"The full account of the development according to {host}.",
        "crawled_at": 20261223000000 + hour * 10000,
    }


@pytest.mark.parametrize("winner,other", [
    (member("local.test", 9), member("news.yahoo.com", 11)),
    (member("reuters.com", 9), member("theverge.com", 11)),
    (member("theverge.com", 9), member("local.test", 11)),
    (member("apnews.com", 11), member("reuters.com", 9)),
])
def test_canonical_order_is_independent_of_input_order(winner, other):
    assert articles._pick_rep_member([other, winner]) == winner
    assert articles._pick_rep_member([winner, other]) == winner


@pytest.fixture
def disagreeing_cluster():
    original = member("aljazeera.com", 9)
    other = member("newstribune.com", 11)
    row = ("event1", other["url"], other["title"], other["image"], 2,
           original["crawled_at"], other["crawled_at"], json.dumps([other, original]))
    return row, original, other


def test_rendered_fields_all_resolve_to_the_same_member(disagreeing_cluster):
    row, original, other = disagreeing_cluster
    card = articles._card_from_cluster(*row)
    assert card["id"] == card["url"] == original["url"]
    assert card["source"] == card["outlet_name"] == original["outlet"]
    assert card["latest_seen"] == other["crawled_at"]
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    with app.test_request_context("/"):
        html = render_template("index.html", ssr_articles=[card])
    primary = html.split('class="article-row"', 1)[1].split('class="rollup"', 1)[0]
    for key in ("title", "outlet", "desc", "image", "url"):
        assert original[key] in primary
        assert other[key] not in primary


def test_missing_photo_and_description_never_borrow_from_another_member(disagreeing_cluster):
    row, original, other = disagreeing_cluster
    original.update(image=None, desc="")
    row = (*row[:-1], json.dumps([other, original]))
    for card in (articles._card_from_cluster(*row),
                 articles._inday_cluster_card(None, row, row[5], row[6])):
        assert card["url"] == original["url"]
        assert card["image"] is None
        assert card["description"] == ""


def test_topic_and_date_rollups_keep_the_canonical_row_and_other_variant(disagreeing_cluster):
    row, original, other = disagreeing_cluster
    rows = [(m["url"], m["crawled_at"], m["domain"], m["outlet"], m["title"],
             m["image"], m["desc"], "en") for m in (other, original)]
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cluster_members (article_url VARCHAR, cluster_id VARCHAR)")
        con.executemany("INSERT INTO cluster_members VALUES (?, 'event1')", [(r[0],) for r in rows])
        con.execute("CREATE TABLE clusters AS SELECT 'event1' cluster_id, 2 AS size, "
                    "? AS first_seen, ? AS latest_seen", [row[5], row[6]])
        topic = articles._cards_from_gal_rows(con, rows)
        date = articles._rollup_articles(con, [articles._gal_row_to_article(r) for r in rows])
    for cards in (topic, date):
        card, = cards
        assert card["url"] == original["url"]
        assert card["title"] == original["title"]
        assert card["description"] == original["desc"]
        assert card["image"] == original["image"]
        assert card["outlet_name"] == original["outlet"]
        assert [v["url"] for v in card["variants"]] == [other["url"]]
