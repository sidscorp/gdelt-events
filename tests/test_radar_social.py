"""Offline tests for the grouped Under the Radar Bluesky thread publisher."""
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DASHBOARD) not in sys.path:
    sys.path.insert(0, str(DASHBOARD))

from pipeline import radar_social


def _seed_radar_cache(data_dir: Path, rows: list[tuple[str, list[dict], str]]):
    con = sqlite3.connect(str(data_dir / "users.db"))
    con.execute("""
        CREATE TABLE IF NOT EXISTS radar_cache (
            view_id TEXT PRIMARY KEY,
            picks_json TEXT NOT NULL,
            meta_json TEXT,
            generated_at TEXT NOT NULL,
            main_generated_at TEXT,
            candidate_count INTEGER NOT NULL DEFAULT 0,
            model TEXT
        )
    """)
    for view_id, picks, gen_at in rows:
        con.execute(
            "INSERT OR REPLACE INTO radar_cache (view_id, picks_json, generated_at) VALUES (?, ?, ?)",
            (view_id, json.dumps(picks), gen_at),
        )
    con.commit()
    con.close()


@pytest.fixture
def editor_keeps_all(monkeypatch):
    monkeypatch.setattr(radar_social.editor, "curate", lambda picks: [
        dict(p, hook=p["title"][:55], body=p["title"] + ".") for p in picks][:18])


def _span(text, facet):
    index = facet["index"]
    return text.encode("utf-8")[index["byteStart"]:index["byteEnd"]].decode("utf-8")


def test_reply_post_enforces_limit_and_exact_utf8_facet_bytes():
    pick = {
        "view_id": "semiconductors",
        "topic_label": "Semiconductors",
        "title": "Singapore — Malaysia propose pilot to accelerate US chip-control licensing reviews across the Johor–Singapore SEZ",
        "why": "Unpublished editorial note.",
        "outlet": "The Business Times",
        "url": "https://gdeltmonitor.com/event/cf66685185ed9283",
        "is_event": True,
        "hook": "Singapore and Malaysia propose a chip licensing pilot",
        "body": "Singapore — Malaysia plan to propose a pilot to speed up US chip-control licensing.",
    }
    text, facets, embed = radar_social.build_reply_post(pick, 1, 3)
    assert len(text) <= 300 and text.startswith(pick["body"]) and pick["why"] not in text
    assert len(facets) == 1
    assert _span(text, facets[0]) == "Event coverage →"
    assert facets[0]["features"][0]["uri"] == pick["url"]
    assert embed["external"] == {"uri": pick["url"], "title": pick["hook"],
                                 "description": "The Business Times"}


def test_publish_radar_thread_dedups_cross_view_chains_replies_and_is_idempotent(tmp_path, editor_keeps_all):
    now = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    gen = "2026-12-25 22:50:00"
    _seed_radar_cache(tmp_path, [
        ("semiconductors", [{
            "title": "Renesas partners with Atom on humanoid robot chips",
            "why": "Collaboration targets mass-produced humanoid robotics silicon.",
            "outlet": "Tuoi tre news",
            "url": "/event/c51f856502209625",
        }], gen),
        ("public-health", [{
            "title": "DR Congo floods kill at least 115 in Kinshasa, health ministry warns of possible cholera outbreak",
            "why": "Health ministry warns of possible cholera outbreak.",
            "outlet": "The Star",
            "url": "/event/c746c2af2b3c7fd6",
        }], gen),
        # Cross-view asymmetric-length duplicate of Kinshasa floods + one unique singleton
        ("supply-chain-alerts", [
            {
                "title": "Floods kill 115 in Kinshasa, Congo, health ministry says",
                "why": "Torrential rain floods Kinshasa.",
                "outlet": "KELO-AM",
                "url": "/event/c6bd19e90b7daef6",
            },
            {
                "title": "Lakshadweep cargo restrictions spark food crunch",
                "why": "Cargo curbs disrupted essential goods supplies across the islands.",
                "outlet": "The News Minute",
                "url": "https://www.thenewsminute.com/kerala/lakshadweep-cargo-curbs",
            },
        ], gen),
    ])

    posted = []

    def fake_record(did, access, rkey, record):
        n = len(posted)
        posted.append((rkey, record))
        return f"at://{did}/app.bsky.feed.post/{rkey}", f"cid-{n}"

    res = radar_social.publish_radar_thread(
        data_dir=tmp_path,
        now=now,
        session_fn=lambda: {"did": "did:plc:test", "accessJwt": "tok"},
        record_fn=fake_record,
        blob_fn=lambda *a: None,
    )
    assert res["status"] == "published"
    assert res["posted"] == 3, "cross-view duplicate Kinshasa floods should be posted only once"
    assert len(posted) == 4  # 1 root + 3 replies

    root_rkey, root_rec = posted[0]
    assert "reply" not in root_rec
    assert "Under the Radar" in root_rec["text"]
    assert "• Renesas" in root_rec["text"]
    assert "• DR Congo floods" in root_rec["text"]
    assert "• Lakshadweep" in root_rec["text"]
    assert len(root_rec["text"]) <= 300
    assert _span(root_rec["text"], root_rec["facets"][0]) == "Explore Radar →"
    assert root_rec["facets"][0]["features"][0]["uri"] == "https://gdeltmonitor.com/?tab=radar"
    assert root_rec["embed"]["external"]["uri"] == "https://gdeltmonitor.com/?tab=radar"

    # Verify proper Bluesky thread chaining: every reply points to root and previous parent
    prev_uri, prev_cid = f"at://did:plc:test/app.bsky.feed.post/{root_rkey}", "cid-0"
    for idx, (rk, rec) in enumerate(posted[1:], 1):
        assert rec["reply"]["root"] == {"uri": f"at://did:plc:test/app.bsky.feed.post/{root_rkey}", "cid": "cid-0"}
        assert rec["reply"]["parent"] == {"uri": prev_uri, "cid": prev_cid}
        assert len(rec["text"]) <= 300
        # Replies still link to their individual event or direct source evidence
        reply_uri = rec["facets"][0]["features"][0]["uri"]
        assert reply_uri != "https://gdeltmonitor.com/?tab=radar"
        assert rec["embed"]["external"]["uri"] == reply_uri
        prev_uri, prev_cid = f"at://did:plc:test/app.bsky.feed.post/{rk}", f"cid-{idx}"

    # Singleton link points to direct source URL with Source · host label
    assert any("thenewsminute.com →" in rec["text"] for _, rec in posted[1:])

    # Re-running immediately hits the 3h cooldown before touching Bluesky
    res2 = radar_social.publish_radar_thread(
        data_dir=tmp_path,
        now=now,
        session_fn=lambda: (_ for _ in ()).throw(AssertionError("should not log in during cooldown")),
        record_fn=fake_record,
        blob_fn=lambda *a: None,
    )
    assert res2["status"] == "skipped_cooldown"
    assert res2["posted"] == 0

    # After cooldown expires, already-posted items are still deduped (0 new posts)
    from datetime import timedelta
    res3 = radar_social.publish_radar_thread(
        data_dir=tmp_path,
        now=now + timedelta(hours=4),
        session_fn=lambda: (_ for _ in ()).throw(AssertionError("should not log in when 0 new picks")),
        record_fn=fake_record,
        blob_fn=lambda *a: None,
    )
    assert res3["status"] == "skipped_empty"
    assert res3["posted"] == 0


def test_root_post_leads_with_three_hooks_and_counts_the_thread():
    picks = [{"topic_label": label, "hook": hook} for label, hook in (
        ("Semiconductors", "Renesas partners with Atom on robot chips"),
        ("Cybersecurity", "Cloudflare reports a surge in AI hacking calls"),
        ("Public Health", "Congo floods kill 115 as cholera risk rises"),
        ("Supply Chain", "Lakshadweep cargo curbs spark a food crunch"),
    )]
    text, facets, embed = radar_social.build_root_post(picks)
    assert len(text) <= 300 and text.startswith("Under the Radar · 4 stories ↓")
    assert text.count("• ") == 3 and "Lakshadweep" not in text
    assert _span(text, facets[0]) == "Explore Radar →"
    assert facets[0]["features"][0]["uri"] == "https://gdeltmonitor.com/?tab=radar"
    assert embed["external"]["uri"] == "https://gdeltmonitor.com/?tab=radar"
    assert embed["external"]["description"] == (
        "Semiconductors · Cybersecurity · Public Health: developments Main Stories may have missed.")


def test_root_post_unicode_byte_offsets_and_deep_link():
    picks = [{"topic_label": "Semiconductors", "hook": "São Paulo — Zürich chip pact advances €2B hub"}]
    text, facets, embed = radar_social.build_root_post(picks)
    assert len(text) <= 300
    assert _span(text, facets[0]) == "Explore Radar →"
    assert facets[0]["features"][0]["uri"] == "https://gdeltmonitor.com/?tab=radar"
    assert embed["external"]["uri"] == "https://gdeltmonitor.com/?tab=radar"


def test_cached_picks_keep_the_original_headline_and_skip_future_rows(tmp_path):
    now = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    pick = {"title": "Rewritten headline", "original_title": "Publisher's own headline",
            "url": "https://site.test/a"}
    _seed_radar_cache(tmp_path, [
        ("semiconductors", [pick], "2026-12-25 22:50:00"),
        ("public-health", [dict(pick, url="https://site.test/b")], "2026-12-25 23:10:00"),
    ])
    found = radar_social.load_cached_radar_picks(tmp_path, now=now)
    assert [(p["url"], p["original_title"]) for p in found] == [
        ("https://site.test/a", "Publisher's own headline")]


def test_nothing_is_sent_when_the_editor_keeps_nothing(tmp_path, monkeypatch):
    now = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    _seed_radar_cache(tmp_path, [("semiconductors", [
        {"title": "Renesas partners with Atom on robot chips", "url": "https://site.test/a"}],
        "2026-12-25 22:50:00")])
    monkeypatch.setattr(radar_social.editor, "curate", lambda picks: [])

    def never(*a):
        raise AssertionError("should not be reached")

    res = radar_social.publish_radar_thread(data_dir=tmp_path, now=now, session_fn=never,
                                            record_fn=never, blob_fn=never)
    assert res == {"status": "skipped_editor", "posted": 0}


def test_a_pick_without_the_publishers_headline_is_never_sent_to_the_model(tmp_path, monkeypatch):
    now = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    _seed_radar_cache(tmp_path, [("semiconductors", [
        {"title": "Renesas partners with Atom on robot chips", "url": "https://site.test/a"}],
        "2026-12-25 22:50:00")])
    calls = []
    monkeypatch.setattr(radar_social.sp, "_gateway_call", lambda *a, **k: calls.append(a))

    def never(*a):
        calls.append(a)

    res = radar_social.publish_radar_thread(data_dir=tmp_path, now=now, session_fn=never,
                                            record_fn=never, blob_fn=never)
    assert res == {"status": "skipped_editor", "posted": 0} and not calls


@pytest.mark.parametrize("card", [b"\x89PNG-bytes", None], ids=["rendered", "fallback"])
def test_the_root_thumbnail_is_the_rendered_card_or_the_static_one(tmp_path, monkeypatch,
                                                                   editor_keeps_all, card):
    now = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    _seed_radar_cache(tmp_path, [("semiconductors", [
        {"title": "Renesas partners with Atom on robot chips", "url": "https://site.test/a"}],
        "2026-12-25 22:50:00")])
    drawn, uploaded, records = [], [], []
    monkeypatch.setattr(radar_social.social_card, "render_card",
                        lambda section, headline: drawn.append((section, headline)) or card)
    radar_social.publish_radar_thread(
        data_dir=tmp_path, now=now,
        session_fn=lambda: {"did": "did:plc:test", "accessJwt": "tok"},
        record_fn=lambda did, access, rkey, record: records.append(record) or ("at://x", "cid"),
        blob_fn=lambda access, image: uploaded.append(image) or {"ref": "blob"})
    assert drawn == [("Under the Radar", "Semiconductors")]
    assert uploaded == [card or ROOT / "dashboard" / "static" / "og-card.png"]
    assert records[0]["embed"]["external"]["thumb"] == {"ref": "blob"}


def test_a_full_thread_is_eighteen_replies_and_calls_no_model(tmp_path, monkeypatch):
    subjects = ("ferries", "vaccines", "harbours", "satellites", "orchards", "libraries", "tunnels",
                "glaciers", "railways", "reactors", "vineyards", "airports", "reefs", "bridges",
                "pipelines", "museums", "forests", "schools", "clinics", "stadiums", "markets",
                "reservoirs", "quarries", "lighthouses")
    picks = [{"title": f"{word.title()} reopen after repairs",
              "original_title": f"{word.title()} reopen after repairs", "outlet": "Wire",
              "is_event": False, "view_id": "semiconductors", "topic_label": "Semiconductors",
              "url": f"https://site.test/{word}"} for word in subjects]
    monkeypatch.setattr(radar_social, "load_cached_radar_picks", lambda *a, **k: picks)
    monkeypatch.setattr(radar_social, "select_unposted_picks", lambda *a, **k: picks)
    monkeypatch.setattr(radar_social.sp, "_gateway_call",
                        lambda *a, **k: pytest.fail("no model call expected"))

    res = radar_social.publish_radar_thread(dry_run=True, data_dir=tmp_path)
    assert res["status"] == "dry_run" and res["count"] == 18 == len(res["replies"])
    assert res["replies"][-1]["text"].endswith("18/18 · Semiconductors · site.test →")
    assert [r["url"] for r in res["replies"]] == [p["url"] for p in picks[:18]]
    assert res["root"]["text"].startswith("Under the Radar · 18 stories ↓")


def test_the_pool_is_deeper_than_the_thread(tmp_path):
    con = radar_social._connect_social(tmp_path)
    picks = [{"url": f"https://site.test/{i}", "title": f"alpha{i} beta{i} gamma{i} delta{i}"}
             for i in range(100)]
    assert radar_social.CURATION_POOL == 80
    assert len(radar_social.select_unposted_picks(picks, con)) == 80
    con.close()


def test_a_cached_excerpt_is_quoted_while_the_news_database_is_locked(tmp_path, monkeypatch):
    now = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    title = "Harbour dredging contract awarded to consortium"
    said = "The port authority awarded the dredging contract to a local consortium on Friday."
    _seed_radar_cache(tmp_path, [("semiconductors", [
        {"title": title, "original_title": title, "url": "https://site.test/a", "_social_excerpt": said}],
        "2026-12-25 22:50:00")])
    (tmp_path / "gdelt.duckdb").write_bytes(b"")
    monkeypatch.setattr(radar_social.editor.duckdb, "connect", lambda *a, **k: pytest.fail("opened"))
    res = radar_social.publish_radar_thread(dry_run=True, data_dir=tmp_path, now=now)
    assert res["replies"][0]["text"].startswith(f"“{said}”")
