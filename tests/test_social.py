"""Social signal selection, formatting, workflow, and safety contracts."""

import importlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pytest


@pytest.fixture()
def social_modules(tmp_path, monkeypatch):
    monkeypatch.setenv("GDELT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GDELT_SOCIAL_DB", str(tmp_path / "social.db"))
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "dashboard"))
    monkeypatch.syspath_prepend(str(root / "pipeline"))
    for name in ["_paths", "config", "social_store", "social_publisher"]:
        sys.modules.pop(name, None)
    store = importlib.import_module("social_store")
    publisher = importlib.import_module("social_publisher")
    store.init_social_db()
    return store, publisher, tmp_path


def _candidate(now=None):
    now = now or datetime.now(timezone.utc)
    latest = int(now.strftime("%Y%m%d%H%M%S"))
    first = int((now - timedelta(hours=2)).strftime("%Y%m%d%H%M%S"))
    return {
        "cluster_id": "c0123456789abcde",
        "topic_id": "cyber-attacks",
        "topic_name": "Cybersecurity",
        "title": "Three hospitals report a shared ransomware disruption",
        "title_key": "three hospitals report a shared ransomware disruption",
        "source_count": 4,
        "coverage_span_hours": 2.0,
        "first_seen": first,
        "latest_seen": latest,
        "importance_score": 0.72,
        "member_tags": 3,
        "event_url": "https://gdeltmonitor.com/event/c0123456789abcde?src=bsky",
        "members": [],
        "explanation": "Three hospitals reported disruption from the same ransomware incident.",
        "explanation_kind": "facts",
        "grounding": {"supported": False, "reason": "test fallback"},
        "post_text": "preview",
        "status": "pending",
        "expires_at": (now + timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S"),
    }


def test_post_format_is_bounded_and_link_facet_uses_utf8_bytes(social_modules):
    _, publisher, _ = social_modules
    candidate = _candidate()
    text = publisher.build_post_text(candidate, "Équipes report a disruption at three hospitals.")
    assert text == ("Équipes report a disruption at three hospitals.\n\n"
                    "4 outlets · Sources & timeline →")
    assert len(text) <= publisher.POST_LIMIT and candidate["event_url"] not in text
    # Oversized copy is refused, never clipped.
    with pytest.raises(ValueError):
        publisher.build_post_text(candidate, "Évidence remains limited. " * 20)
    description = publisher._card_description(candidate)
    assert description == "Coverage from 4 outlets · Reporting spans 2h"
    facet = publisher._link_facet(text, candidate["event_url"])
    raw = text.encode("utf-8")
    assert raw[facet["index"]["byteStart"]:facet["index"]["byteEnd"]].decode() == "Sources & timeline →"
    assert facet["index"]["byteEnd"] == len(raw)
    assert facet["features"][0]["uri"] == candidate["event_url"]


def test_the_shadow_check_reads_the_copy_that_would_be_posted(social_modules, monkeypatch):
    _, publisher, _ = social_modules
    candidate = _candidate()
    seen = []
    draft = "Hospitals confirmed that one ransomware incident disrupted three sites."
    monkeypatch.setattr(publisher, "scan_candidates", lambda: [candidate])
    monkeypatch.setattr(publisher, "grounded_explanation",
                        lambda c: (draft, "generated", {"supported": True}, "Ransomware hits hospitals"))
    monkeypatch.setattr(publisher, "shadow_verdict",
                        lambda c: seen.append((c["title"], c["explanation"]))
                        or {"post": True, "reason": "ok", "search_hits": 0})
    assert publisher.queue_candidates(dry_run=True) == (1, 1)
    assert seen == [("Ransomware hits hospitals", draft)]


def test_copy_too_long_to_post_is_queued_without_a_preview(social_modules, monkeypatch):
    store, publisher, _ = social_modules
    candidate = _candidate()
    monkeypatch.setattr(publisher, "scan_candidates", lambda: [candidate])
    monkeypatch.setattr(publisher, "grounded_explanation",
                        lambda c: ("Clipped facts…", "facts", {"supported": False}, c["title"]))
    monkeypatch.setattr(publisher, "shadow_verdict", lambda c: None)
    assert publisher.queue_candidates() == (1, 1)
    with store.get_social_db() as con:
        row = con.execute("SELECT status, post_text FROM social_candidates").fetchone()
    assert tuple(row) == ("pending", "")


def test_an_unsafe_old_approval_is_passed_over(social_modules, monkeypatch):
    _, publisher, _ = social_modules
    bad = dict(_candidate(), cluster_id="old", explanation="They reported a clipped…", reviewed_by=1)
    good = dict(_candidate(), cluster_id="new", reviewed_by=1)
    sent = []
    monkeypatch.setattr(publisher, "approved_queue", lambda limit: [bad, good])
    monkeypatch.setattr(publisher, "publish_candidate",
                        lambda c: sent.append(c["cluster_id"]) or ("at://x", "cid"))
    monkeypatch.setattr(publisher, "mark_published", lambda *a: None)
    assert publisher.publish_one() == 1
    assert sent == ["new"]


def test_a_number_must_appear_whole_in_the_reporting_itself(social_modules):
    _, publisher, _ = social_modules
    draft = "Officials confirmed 3 hospitals were disrupted by the outage."
    for sources in ("1. [ap] Outage disrupts 30 hospitals.", "3. [ap] Outage disrupts hospitals."):
        assert not publisher._deterministic_grounding(draft, sources)[0]
    assert publisher._deterministic_grounding(draft, "1. [ap] Hospitals disrupted by outage: 3.")[0]
    assert publisher._deterministic_grounding(
        "Officials confirmed the outage disrupted hospitals numbering 3.",
        "1. [ap] Outage disrupts 3, officials say.")[0]


def test_publication_caps_are_six_total_and_two_per_topic(social_modules):
    _, publisher, _ = social_modules
    assert publisher.MAX_POSTS_24H == 6
    assert publisher.MAX_TOPIC_POSTS_24H == 2
    assert all(cap <= 2 for cap in publisher.TOPIC_POST_CAPS.values())


def test_deterministic_grounding_rejects_predictions_and_new_numbers(social_modules):
    _, publisher, _ = social_modules
    sources = "The agency issued a recall covering 12 devices."
    assert publisher._deterministic_grounding(
        "The recall covers 12 devices in the filing.", sources
    )[0]
    assert not publisher._deterministic_grounding(
        "The recall will likely pressure markets.", sources
    )[0]
    assert not publisher._deterministic_grounding(
        "The recall covers 30 devices in the filing.", sources
    )[0]


def test_title_dedupe_and_domain_count(social_modules):
    _, publisher, _ = social_modules
    assert publisher._near_duplicate(
        "hospital network reports ransomware disruption",
        "hospital network reports major ransomware disruption",
    )
    members = [
        {"domain": "www.example.com", "url": "https://example.com/a"},
        {"domain": "example.com", "url": "https://example.com/b"},
        {"url": "https://second.test/c"},
    ]
    assert publisher._source_count(members) == 2


def test_review_workflow_and_idempotent_candidate_insert(social_modules):
    store, publisher, _ = social_modules
    candidate = _candidate()
    assert store.upsert_candidate(candidate)
    assert not store.upsert_candidate(candidate)
    ok, state = store.review_candidate(
        candidate["cluster_id"], "approve", 1,
        explanation="Hospitals reported a shared ransomware disruption.",
    )
    assert ok and state == "approved"
    row = store.get_candidate(candidate["cluster_id"])
    assert row["review_decision"] == "approve"
    assert row["explanation_kind"] == "edited"

    # d4a20ca replaced the old `evt-<cluster>` record key with a deterministic
    # atproto TID, because bsky.social rejects non-TID rkeys on
    # app.bsky.feed.post ("Invalid TID string format"). The key must be a valid
    # TID, stable across retries (so a retry after a lost response hits the 409
    # getRecord branch instead of duplicating the post), and vary per candidate.
    record_key = publisher._tid_for(candidate["cluster_id"], row["created_at"])
    assert len(record_key) == 13
    assert set(record_key) <= set(publisher._TID_ALPHABET)
    assert not record_key.startswith("evt-")
    assert record_key == publisher._tid_for(candidate["cluster_id"], row["created_at"])
    assert record_key != publisher._tid_for("cfffffffffffffff", row["created_at"])

    # ...and the TID is the record key actually persisted for the publication,
    # which is what publish_candidate sends as `rkey` to createRecord.
    store.mark_publishing(candidate, record_key, "Three hospitals reported a disruption.")
    con = store.get_social_db()
    persisted = con.execute(
        "SELECT record_key, topic_id FROM social_publications WHERE cluster_id=?",
        (candidate["cluster_id"],),
    ).fetchone()
    con.close()
    assert persisted[0] == record_key
    assert persisted[1] == candidate["topic_id"]


def test_auto_mode_stays_locked_before_calibration(social_modules):
    store, _, _ = social_modules
    ok, message = store.set_mode("auto")
    assert not ok
    assert "locked" in message
    assert store.setting("mode") == "review"


def test_scan_builds_one_ranked_operational_candidate(social_modules):
    _, publisher, tmp_path = social_modules
    now = datetime.now(timezone.utc)
    latest = int(now.strftime("%Y%m%d%H%M%S"))
    first = int((now - timedelta(hours=2)).strftime("%Y%m%d%H%M%S"))
    members = [
        {"url": f"https://source{i}.test/a", "domain": f"source{i}.test",
         "outlet": f"Source {i}", "title": "Hospitals report ransomware disruption",
         "desc": "The hospital network reported a ransomware disruption.",
         "crawled_at": latest}
        for i in range(1, 5)
    ]
    con = duckdb.connect(str(tmp_path / "gdelt.duckdb"))
    con.execute("CREATE TABLE clusters(cluster_id VARCHAR, title VARCHAR, first_seen BIGINT, latest_seen BIGINT, members_json VARCHAR, status VARCHAR)")
    con.execute("CREATE TABLE cluster_members(article_url VARCHAR, cluster_id VARCHAR)")
    con.execute("CREATE TABLE article_tags(article_id VARCHAR, source_type VARCHAR, category VARCHAR)")
    con.execute(
        "INSERT INTO clusters VALUES (?, ?, ?, ?, ?, 'active')",
        ["cfeed123", "Hospitals report ransomware disruption", first, latest, json.dumps(members)],
    )
    con.execute(
        "INSERT INTO clusters VALUES "
        "('cold123', ?, ?, ?, ?, 'active'), ('cinactive123', ?, ?, ?, ?, 'inactive')",
        ["Hospitals report ransomware disruption",
         int((now - timedelta(hours=25)).strftime("%Y%m%d%H%M%S")), latest, json.dumps(members),
         "Hospitals report ransomware disruption", first, latest, json.dumps(members)],
    )
    con.executemany(
        "INSERT INTO cluster_members VALUES (?, ?)",
        [(m["url"], cid) for cid in ("cfeed123", "cold123", "cinactive123") for m in members],
    )
    con.executemany(
        "INSERT INTO article_tags VALUES (?, 'gal', 'cyber_attacks')",
        [(m["url"],) for m in [*members[:3], members[0]]],
    )
    con.close()
    candidates = publisher.scan_candidates()
    assert len(candidates) == 1
    assert candidates[0]["cluster_id"] == "cfeed123"
    assert candidates[0]["topic_name"] == "Cybersecurity"
    assert candidates[0]["source_count"] == 4
    assert candidates[0]["member_tags"] == 3


def test_one_judged_member_can_assign_topic_to_multisource_cluster(social_modules):
    _, publisher, tmp_path = social_modules
    now = datetime.now(timezone.utc)
    latest = int(now.strftime("%Y%m%d%H%M%S"))
    first = int((now - timedelta(hours=1)).strftime("%Y%m%d%H%M%S"))
    members = [
        {"url": f"https://publisher{i}.test/a", "domain": f"publisher{i}.test",
         "title": "FDA announces a product recall", "crawled_at": latest}
        for i in range(1, 4)
    ]
    con = duckdb.connect(str(tmp_path / "gdelt.duckdb"))
    con.execute("CREATE TABLE clusters(cluster_id VARCHAR, title VARCHAR, first_seen BIGINT, latest_seen BIGINT, members_json VARCHAR, status VARCHAR)")
    con.execute("CREATE TABLE cluster_members(article_url VARCHAR, cluster_id VARCHAR)")
    con.execute("CREATE TABLE article_tags(article_id VARCHAR, source_type VARCHAR, category VARCHAR)")
    con.execute("INSERT INTO clusters VALUES (?, ?, ?, ?, ?, 'active')",
                ["cfda123", "FDA announces a product recall", first, latest, json.dumps(members)])
    con.executemany("INSERT INTO cluster_members VALUES (?, 'cfda123')",
                    [(m["url"],) for m in members])
    con.execute("INSERT INTO article_tags VALUES (?, 'gal', 'fda_agency')", [members[0]["url"]])
    con.close()
    candidates = publisher.scan_candidates()
    assert len(candidates) == 1
    assert candidates[0]["topic_name"] == "FDA"
    assert candidates[0]["source_count"] == 3
    assert candidates[0]["member_tags"] == 1


@pytest.mark.parametrize("failing_stage", ["scan", "publish", "both"])
def test_worker_preserves_other_stage_when_one_fails(social_modules, monkeypatch, failing_stage):
    store, publisher, _ = social_modules
    monkeypatch.setattr(sys, "argv", ["social_publisher.py"])
    calls = []

    def publish():
        calls.append("publish")
        if failing_stage in {"publish", "both"}:
            raise OSError("publication unavailable")
        return 1

    def scan(*, dry_run):
        calls.append("scan")
        assert not dry_run
        if failing_stage in {"scan", "both"}:
            raise duckdb.OutOfMemoryException("discovery memory limit")
        return 4, 2

    monkeypatch.setattr(publisher, "publish_one", publish)
    monkeypatch.setattr(publisher, "queue_candidates", scan)
    assert publisher.main() == 1
    assert calls == ["publish", "scan"]
    with store.get_social_db() as con:
        outcome, scanned, queued, published, error = con.execute(
            "SELECT outcome, scanned, queued, published, error_message FROM social_runs"
        ).fetchone()
    assert outcome == "error"
    assert (scanned, queued) == ((4, 2) if failing_stage == "publish" else (0, 0))
    assert published == int(failing_stage == "scan")
    assert ("scan: discovery memory limit" in error) == (failing_stage != "publish")
    assert ("publish: publication unavailable" in error) == (failing_stage != "scan")


@pytest.mark.parametrize("published", [True, False])
def test_event_evidence_remains_public_only_after_publication(social_modules, monkeypatch, published):
    from flask import Flask
    from routes import pages

    store, _, _ = social_modules
    candidate = _candidate()
    candidate["members"] = [{
        "url": "https://example.test/original", "title": "Hospital confirms disruption",
        "outlet": "Example News", "crawled_at": candidate["latest_seen"],
    }, {
        "url": "javascript:invalid", "title": "Invalid source",
    }]
    assert store.upsert_candidate(candidate)
    cid = candidate["cluster_id"]
    if published:
        store.mark_publishing(candidate, "3example-test", candidate["post_text"])
        store.mark_published(cid, "at://fixture/app.bsky.feed.post/3example-test", "cid")

    app = Flask(__name__, template_folder=str(Path(pages.__file__).resolve().parents[1] / "templates"))
    app.register_blueprint(pages.bp)
    monkeypatch.setattr(pages, "get_db", lambda: None)
    with app.test_client() as client:
        response = client.get(f"/event/{cid}?src=bsky")
        body = response.get_data(as_text=True)
        if published:
            assert response.status_code == 200
            assert "https://example.test/original" in body
            assert f'rel="canonical" href="https://gdeltmonitor.com/event/{cid}"' in body
            assert "reporting saved for this published signal" in body
            assert "javascript:invalid" not in body
        else:
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "15"
            assert "Hospital confirms disruption" not in body

        con = duckdb.connect()
        con.execute("""CREATE TABLE clusters AS SELECT
            'other' AS cluster_id, 'https://paper.test/' AS rep_url, 'Other' AS title,
            NULL AS image, 1 AS size, NULL AS first_seen, NULL AS latest_seen,
            '[]' AS members_json""")
        monkeypatch.setattr(pages, "get_db", lambda: con)
        assert client.get(f"/event/{cid}").status_code == (200 if published else 404)


def test_calibration_requires_real_pilot_data(social_modules):
    _, publisher, _ = social_modules
    ready, report = publisher.calibrate()
    assert not ready
    assert report["reviewed"] == 0
    assert "50" in report["reason"]


def test_busy_reader_has_bounded_retries(social_modules, monkeypatch):
    _, publisher, _ = social_modules
    waits = []

    def busy():
        raise duckdb.IOException("already open in another process")

    monkeypatch.setattr(publisher, "_connect_news_db", busy)
    monkeypatch.setattr(publisher.time, "sleep", waits.append)
    with pytest.raises(duckdb.IOException):
        publisher.scan_candidates()
    assert waits == [3, 9]


def test_limit_applies_to_tagged_pairs_not_recent_clusters(social_modules):
    _, publisher, _ = social_modules
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE clusters AS SELECT i AS cluster_id, 'Title' AS title,
                20261228090000 AS first_seen, 20261228100000 AS latest_seen,
                '[]' AS members_json, 'active' AS status FROM range(900) t(i);
            CREATE TABLE cluster_members AS SELECT cluster_id, cluster_id::VARCHAR AS article_url
                FROM clusters;
            CREATE TABLE article_tags AS SELECT article_url AS article_id,
                CASE WHEN cluster_id < 200 THEN 'gkg' ELSE 'gal' END AS source_type,
                'cyber_attacks' AS category FROM cluster_members
        """)
        rows = publisher._candidate_rows(con, datetime(2026, 12, 28, 16, tzinfo=timezone.utc))
        assert [row[0] for row in rows] == list(range(200, 800))


def test_tagged_requests_are_not_visitors(social_modules):
    from flask import Flask, render_template

    store, _, _ = social_modules
    browser = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1"}
    for headers in [browser, {}, dict(browser, Purpose="prefetch"), {"User-Agent": "ExampleBot/1"}]:
        store.record_visit("event", "bsky", headers=headers)
    store.record_visit("event", "bsky", method="HEAD", headers=browser)
    store.record_visit("event", "other", headers=browser)
    summary = store.status_summary()
    assert summary["traffic"] == {"head": 1, "automation": 2, "navigation": 1, "unknown": 1}
    assert summary["bluesky_visits_30d"] == 5
    app = Flask(__name__, template_folder=str(Path(store.__file__).parent / "templates"))
    with app.test_request_context("/admin/social"):
        html = render_template("social_admin.html", summary=summary, current_user=None,
                               csrf_token=lambda: "", candidates=[], expired_count=0)
    assert "1 user-initiated browser" in html and "0 pre-classification" in html


def test_engagement_rotation_does_not_convert_unknowns_to_zero(social_modules):
    store, publisher, _ = social_modules
    prefix = "at://did:plc:test/app.bsky.feed.post/"
    post = _candidate()
    store.upsert_candidate(post)
    store.mark_publishing(post, "000", post["post_text"])
    store.mark_published(post["cluster_id"], prefix + "000", "cid")
    with store.get_social_db() as con:
        con.execute("CREATE TABLE radar_social_posts(post_uri TEXT, published_at TEXT)")
        con.executemany("INSERT INTO radar_social_posts VALUES (?, datetime('now'))",
                        [(prefix + f"{i:03}",) for i in range(1, 27)])
    batches = []

    def fetch(uris):
        batches.append(uris)
        return [dict(uri=uris[0], likeCount=2, repostCount=1, replyCount=0, quoteCount=1),
                dict(uri=uris[1], likeCount=9)]

    assert publisher.refresh_engagement(fetch) == 1
    assert publisher.refresh_engagement(fetch) == 0
    assert len(batches) == 1 and len(batches[0]) == 25
    store.set_setting("engagement_attempt", "2000-01-01")
    assert publisher.refresh_engagement(fetch) == 1
    assert batches[1][0] == prefix + "025"
    with store.get_social_db() as con:
        assert con.execute("SELECT like_count FROM social_publications").fetchone()[0] == 2
    assert {r["kind"]: r["sampled"] for r in store.status_summary()["engagement"]} == {
        "Standalone": 1, "Radar replies": 1}
