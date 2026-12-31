"""Original-report estimates from the same cluster snapshots the feed reads."""
import json
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

import articles  # noqa: E402
from test_cluster_coverage import APP, render_both  # noqa: E402
from pipeline.cluster_schema import create_cluster_tables  # noqa: E402

TITLE = "City council approves new railway station after long debate"
DESC = ("The new station will serve commuters from the northern suburbs and connect "
        "the university with the airport for the first time in nearly thirty years.")


def member(i, title=TITLE, desc=DESC):
    return dict(url=f"https://outlet{i}.test/story", title=title, desc=desc,
                crawled_at=20261223110000)


def card(members, size=None):
    return articles._card_from_cluster("event", None, None, None, size or len(members),
                                       20261223110000, 20261223110000, json.dumps(members))


def test_twelve_wire_copies_rank_as_one_and_render_both_counts(monkeypatch):
    members = [member(i, TITLE.upper() + "!" if i % 2 else TITLE) for i in range(12)]
    monkeypatch.setattr(articles, "_hours_cutoff", lambda h: 20261223000000)
    with duckdb.connect(":memory:") as db, APP.test_request_context("/?hours=24"):
        create_cluster_tables(db)
        db.execute("""INSERT INTO clusters (cluster_id, size, first_seen, latest_seen, members_json)
                      VALUES ('wire', 12, 20261223110000, 20261223110000, ?)""", [json.dumps(members)])
        event, = articles._api_articles_inner(db).get_json()["articles"]
        assert event["source_count"] == event["n_sources"] == 12
        assert event["original_reports"] == event["importance"]["source_count"] == 1
        assert "1 original report" in event["importance"]["explanation"]
        for html in render_both(event):
            assert "12 outlets · ~1 original report" in html


def test_three_genuinely_different_writeups():
    reports = [member(1),
               member(2, "Travel time to university set to halve", "Students welcomed the vote."),
               member(3, "Neighbors raise concerns over late trains", "Residents fear noise.")]
    assert card(reports)["original_reports"] == 3


@pytest.mark.parametrize("description", ["", "Railway update", DESC.replace("northern", "southern")])
def test_related_summaries_remain_separate(description):
    other = "City council approves new railway station despite cost warnings"
    assert card([member(1, desc=description), member(2, other)])["original_reports"] == 2


def test_near_identical_title_and_long_description():
    other = TITLE + " today"
    assert card([member(1), member(2, other)])["original_reports"] == 1


def test_no_estimate_from_ambiguous_text_or_truncated_snapshot():
    for event in [card([member(1), member(2, "News today", "")]),
                  card([member(1), member(2)], size=3)]:
        assert event.get("original_reports") is None
        assert articles.compute_importance([event])[0]["importance"]["source_count"] == event["n_sources"]


def test_only_publisher_aliases_get_the_lower_near_copy_threshold():
    a = dict(member(1), url="https://www.bbc.co.uk/news/1")
    b = dict(member(2, TITLE + " today here"), url="https://bbc.com/news/1")
    assert card([a, b])["original_reports"] == 1
    assert card([a, dict(b, url="https://other.test/news/1")])["original_reports"] == 2
    assert card([a, dict(b, desc="Short summary")])["original_reports"] == 2


def test_topic_estimate_uses_complete_snapshot_and_respects_day_bounds():
    members = [member(1), member(2), dict(member(3), crawled_at=20261224010000)]
    with duckdb.connect(":memory:") as db:
        create_cluster_tables(db)
        db.execute("INSERT INTO clusters (cluster_id, size, members_json) VALUES ('event', 3, ?)",
                   [json.dumps(members)])
        daily = {"cluster_id": "event", "variant_count": 2}
        articles._snapshot_reports(db, [daily], (20261223000000, 20261223235959))
        assert daily["report_label"] == "2 outlets · ~1 original report"
        topic = {"cluster_id": "event", "variant_count": 3}
        articles._snapshot_reports(db, [topic])
        assert topic["report_label"] == "3 outlets · ~1 original report"


@pytest.mark.parametrize("titles", [
    (TITLE, TITLE + " today", TITLE + " Monday"),
    (TITLE + " today", TITLE + " Monday", TITLE),
])
def test_inconsistent_matches_fall_back_regardless_of_url_order(titles):
    event = card([member(i, title) for i, title in enumerate(titles)])
    assert event.get("original_reports") is None
    assert articles.compute_importance([event])[0]["importance"]["source_count"] == 3


def test_indexed_count_reports_matches_brute_force_and_scales():
    import time
    import wire_fingerprint as wf

    def brute_force(by_url, domain_for):
        reports = []
        for url in sorted(by_url):
            fp = wf._fingerprint(domain_for(by_url[url]), by_url[url])
            if fp is None:
                return None
            match = None
            for grp in reports:
                agreements = [wf._same_report(fp, o) for o in grp]
                if not any(agreements):
                    continue
                if not all(agreements) or match is not None:
                    return None
                match = grp
            if match is None:
                reports.append({fp})
            else:
                match.add(fp)
        return len(reports)

    # 300 members spanning 40 distinct wire groups + near-duplicates
    by_url = {}
    for i in range(300):
        g = i % 40
        suffix = " today" if (i % 7 == 0 and g % 2 == 0) else ""
        t = f"Regional authority group {g} approves transport budget package{suffix}"
        d = f"Officials in district {g} approved the transport budget plan to expand commuter rail service across northern and eastern corridors for regional riders."
        url = f"https://outlet{i % 25}.test/story/{i}"
        by_url[url] = dict(url=url, title=t, desc=d, crawled_at=20261223110000 + i)

    dom = lambda m: m["url"].split("/")[2]
    expected = brute_force(by_url, dom)
    t0 = time.perf_counter()
    actual = wf.count_reports(by_url, dom)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert actual == expected == 40
    assert elapsed_ms < 250, f"count_reports took {elapsed_ms:.1f}ms for 300 members"
