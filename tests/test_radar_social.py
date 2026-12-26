"""Offline tests for the grouped Under the Radar Bluesky thread publisher."""
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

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


def test_reply_post_enforces_limit_and_exact_utf8_facet_bytes():
    pick = {
        "view_id": "semiconductors",
        "topic_label": "Semiconductors",
        "title": "Singapore — Malaysia propose pilot to accelerate US chip-control licensing reviews across the Johor–Singapore SEZ",
        "why": "The Business Times reports the neighbours plan to pitch Washington on a pilot to speed up licensing for cross-border chip flows.",
        "outlet": "The Business Times",
        "url": "https://gdeltmonitor.com/event/cf66685185ed9283",
        "is_event": True,
    }
    text, facets, embed = radar_social.build_reply_post(pick, 1, 3)
    assert len(text) <= 300
    assert len(facets) == 1
    idx = facets[0]["index"]
    raw_bytes = text.encode("utf-8")
    assert raw_bytes[idx["byteStart"]:idx["byteEnd"]].decode("utf-8") == "Evidence · gdeltmonitor.com"
    assert facets[0]["features"][0]["uri"] == pick["url"]
    assert embed["external"]["uri"] == pick["url"]


def test_publish_radar_thread_dedups_cross_view_chains_replies_and_is_idempotent(tmp_path):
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
    assert "Details in thread ↓ · gdeltmonitor.com" in root_rec["text"]
    assert len(root_rec["text"]) <= 300
    ridx = root_rec["facets"][0]["index"]
    assert root_rec["text"].encode("utf-8")[ridx["byteStart"]:ridx["byteEnd"]].decode("utf-8") == "gdeltmonitor.com"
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
    assert any("Source · thenewsminute.com" in rec["text"] for _, rec in posted[1:])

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


def test_root_post_summarizes_top_four_and_counts_remaining():
    picks = [
        {"view_id": "", "topic_label": "World", "title": "World headline one"},
        {"view_id": "semiconductors", "topic_label": "Semiconductors", "title": "Renesas partners with Atom on humanoid robot chips"},
        {"view_id": "cyber-attacks", "topic_label": "Cybersecurity", "title": "Cloudflare reports 3,000% AI hacking call surge"},
        {"view_id": "public-health", "topic_label": "Public Health", "title": "DR Congo floods kill 115 in Kinshasa amid cholera risk"},
        {"view_id": "supply-chain-alerts", "topic_label": "Supply Chain", "title": "Lakshadweep cargo curbs spark food crunch and unrest"},
        {"view_id": "semiconductors", "topic_label": "Semiconductors", "title": "Singapore and Malaysia consider US chip licensing pilot"},
    ]
    text, facets, embed = radar_social.build_root_post(
        picks, now=datetime(2026, 12, 25, 23, 0, tzinfo=timezone.utc)
    )
    assert len(text) <= 300
    assert text.count("• ") == 4
    assert "+2 more in thread ↓ · gdeltmonitor.com" in text
    # Specialist beats prioritized ahead of generic World in the 4 teaser bullets
    assert "Renesas" in text and "Cloudflare" in text and "Lakshadweep" in text
    idx = facets[0]["index"]
    assert text.encode("utf-8")[idx["byteStart"]:idx["byteEnd"]].decode("utf-8") == "gdeltmonitor.com"
    assert facets[0]["features"][0]["uri"] == "https://gdeltmonitor.com/?tab=radar"
    assert embed["external"]["uri"] == "https://gdeltmonitor.com/?tab=radar"


def test_root_post_unicode_byte_offsets_and_deep_link():
    picks = [
        {"view_id": "semiconductors", "topic_label": "Semiconductors",
         "title": "São Paulo — Zürich chip pact advances €2B silicon hub"},
    ]
    text, facets, embed = radar_social.build_root_post(
        picks, now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    )
    assert len(text) <= 300
    idx = facets[0]["index"]
    assert text.encode("utf-8")[idx["byteStart"]:idx["byteEnd"]].decode("utf-8") == "gdeltmonitor.com"
    assert facets[0]["features"][0]["uri"] == "https://gdeltmonitor.com/?tab=radar"
    assert embed["external"]["uri"] == "https://gdeltmonitor.com/?tab=radar"
