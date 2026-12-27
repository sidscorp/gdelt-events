"""Offline unit tests for Prototype A (derived knowledge graph + /dossier)
and Prototype B (four-timestamp event temporality in briefing_evidence).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "dashboard"))

import briefing_evidence as be  # noqa: E402
from pipeline import graph_derive as gd  # noqa: E402
from pipeline import graph_schema as gs  # noqa: E402
from pipeline import public_feeds_schema as pfs  # noqa: E402


# ---------------------------------------------------------------------------
# Prototype B — Four-timestamp event temporality
# ---------------------------------------------------------------------------
NOW = datetime(2026, 12, 25, 18, 0, 0)
WINDOW_START = NOW - timedelta(hours=24)
STAMP = lambda dt: int(dt.strftime("%Y%m%d%H%M%S"))  # noqa: E731


def _cand(n, *, first=None, title="Story"):
    return {
        "n": n,
        "title": title,
        "description": "Details.",
        "outlet": "Wire",
        "n_sources": 4,
        "link": f"https://example.test/{n}",
        "first_seen": STAMP(first or (NOW - timedelta(hours=2))),
        "latest_seen": STAMP(NOW - timedelta(minutes=10)),
        "new_coverage": [],
        "latest_coverage": [],
    }


def _ev(n, *, event_date=None, event_date_evidence=None, coverage_role=None, change=None):
    return {
        "id": n,
        "summary": "Neutral summary.",
        "facts": [{"text": "A corroborated fact.", "basis": "corroborated"}],
        "claims": [],
        "numbers": [],
        "uncertainty": "corroborated",
        "event_date": event_date,
        "event_date_evidence": event_date_evidence,
        "coverage_role": coverage_role,
        "material_change": change,
        "salience": 4,
        "related": [],
    }


def test_consolidation_prompt_includes_current_time_and_temporal_schema():
    prompt = be.consolidation_prompt([_cand(1)], None, None, now=NOW)
    assert "CURRENT TIME: Friday, December 25, 2026, 18:00 UTC." in prompt
    assert '"event_date"' in prompt
    assert '"event_date_evidence"' in prompt
    assert '"coverage_role"' in prompt


def test_parse_evidence_sanitizes_event_date_and_coverage_role():
    selected = [_cand(1), _cand(2)]
    raw = json.dumps([
        {
            **_ev(1),
            "event_date": "2026-12-24",
            "event_date_evidence": "  struck  on  Thursday  ",
            "coverage_role": "Reaction_Followup",
        },
        {
            **_ev(2),
            "event_date": "yesterday",  # invalid format -> dropped
            "event_date_evidence": "yesterday",
            "coverage_role": "bogus_role",
        },
    ])
    parsed, missing = be.parse_evidence(raw, selected)
    assert not missing
    assert parsed[1]["event_date"] == "2026-12-24"
    assert parsed[1]["event_date_evidence"] == "struck on Thursday"
    assert parsed[1]["coverage_role"] == "reaction_followup"
    assert parsed[2]["event_date"] is None
    assert parsed[2]["event_date_evidence"] is None
    assert parsed[2]["coverage_role"] is None


def test_yesterday_event_covered_today_never_claims_new():
    """Core fix: GDELT cluster appeared 2h ago, but the event occurred yesterday."""
    fresh_cluster = _cand(1, first=NOW - timedelta(hours=2))
    ev = _ev(1, event_date="2026-12-24", event_date_evidence="occurred Thursday",
             coverage_role="reaction_followup")
    assert be.temporal_label(fresh_cluster, ev, WINDOW_START, now=NOW) == "PRIOR_EVENT_COVERAGE"
    assert be.temporal_display(fresh_cluster, ev, WINDOW_START, now=NOW) == "YESTERDAY · FOLLOW-UP"


def test_two_day_old_event_covered_today_shows_event_date():
    fresh_cluster = _cand(1, first=NOW - timedelta(hours=3))
    ev = _ev(1, event_date="2026-12-23", event_date_evidence="on Dec 23",
             coverage_role="ongoing_process")
    assert be.temporal_label(fresh_cluster, ev, WINDOW_START, now=NOW) == "PRIOR_EVENT_COVERAGE"
    assert be.temporal_display(fresh_cluster, ev, WINDOW_START, now=NOW) == \
        "EVENT DEC 23 · STILL IN COVERAGE"


def test_midnight_crossing_new_event_still_qualifies_as_new():
    """At 02:00 UTC on Dec 25, a genuinely new event from late Dec 24 stays NEW."""
    early_utc = datetime(2026, 12, 25, 2, 0, 0)
    win = early_utc - timedelta(hours=24)
    fresh_cluster = _cand(1, first=early_utc - timedelta(hours=2))
    ev = _ev(1, event_date="2026-12-24", event_date_evidence="late Thursday",
             coverage_role="new_event")
    assert be.temporal_label(fresh_cluster, ev, win, now=early_utc) == "BROKE_IN_WINDOW"
    assert be.temporal_display(fresh_cluster, ev, win, now=early_utc) == "NEW"


def test_prior_event_with_material_change_renders_material_update_with_date():
    fresh_cluster = _cand(1, first=NOW - timedelta(hours=2))
    ev = _ev(1, event_date="2026-12-23", coverage_role="reaction_followup",
             change="Parliament voted to open an inquiry.")
    assert be.temporal_label(fresh_cluster, ev, WINDOW_START, now=NOW) == "MATERIAL_UPDATE"
    assert be.temporal_display(fresh_cluster, ev, WINDOW_START, now=NOW) == \
        "MATERIAL UPDATE · EVENT DEC 23"


def test_validate_blocks_prior_event_in_what_changed_without_material_change():
    selected = [_cand(1, first=NOW - timedelta(hours=2))]
    ev = _ev(1, event_date="2026-12-24", coverage_role="reaction_followup", change=None)
    payload = {
        "big_picture": [{"text": "Lead paragraph.", "cites": [1]}],
        "what_matters_now": [{
            "id": 1, "headline": "Story", "what_happened": "Aftermath continued.",
            "why_it_matters": "It could matter.", "uncertainty": "corroborated", "cites": [1],
        }],
        "what_changed": [{"id": 1, "headline": "Story", "change": "Still covered.", "cites": [1]}],
    }
    problems, _ = be.validate(payload, selected, {1: ev}, WINDOW_START, now=NOW)
    assert any("without a new fact" in p for p in problems)


def test_render_displays_prior_day_badge_instead_of_new():
    selected = [_cand(1, first=NOW - timedelta(hours=2))]
    ev = _ev(1, event_date="2026-12-24", coverage_role="reaction_followup")
    payload = {
        "big_picture": [{"text": "Lead paragraph.", "cites": [1]}],
        "what_matters_now": [{
            "id": 1, "headline": "Port strike aftermath",
            "what_happened": "Following Thursday's walkout, terminals remained closed.",
            "why_it_matters": "Delays could spill into regional freight.",
            "uncertainty": "corroborated", "cites": [1],
        }],
        "what_changed": [],
    }
    out = be.render(payload, "Global News", 24, selected, {1: ev}, WINDOW_START, None, now=NOW)
    assert "[YESTERDAY · FOLLOW-UP]" in out
    assert "[NEW]" not in out


def test_api_briefing_meta_counts_accepts_prior_event_coverage():
    from routes.api_briefing import meta_counts
    counts = meta_counts({
        1: "BROKE_IN_WINDOW",
        2: "MATERIAL_UPDATE",
        3: "PRIOR_EVENT_COVERAGE",
        4: "ONGOING",
    })
    assert counts == {"new": 1, "material": 1, "continuing": 2}


def test_future_event_date_is_rejected_by_server():
    """Scheduled future dates (2027-01-01, upcoming Sunday) must never become event_date."""
    fresh = _cand(1, first=NOW - timedelta(hours=3))
    ev_future = _ev(1, event_date="2027-01-01", event_date_evidence="starting January 1, 2027",
                    coverage_role="new_event")
    assert be.temporal_label(fresh, ev_future, WINDOW_START, now=NOW) == "BROKE_IN_WINDOW"
    assert be.temporal_display(fresh, ev_future, WINDOW_START, now=NOW) == "NEW"


def test_ongoing_cluster_never_shows_later_event_date_than_first_seen():
    """Cluster first seen Dec 18 with a Dec 24 quote must anchor to SINCE DEC 18."""
    old = _cand(1, first=datetime(2026, 12, 18, 20, 0, 0))
    old["cluster_id"] = "cl-storm-18"
    ev_later = _ev(1, event_date="2026-12-24", event_date_evidence="on Christmas Eve",
                   coverage_role="new_event")
    assert be.temporal_label(old, ev_later, WINDOW_START, now=NOW) == "ONGOING"
    assert be.temporal_display(old, ev_later, WINDOW_START, now=NOW) == "ONGOING · SINCE DEC 18"
    tip = be.temporal_tooltip(old, ev_later, WINDOW_START, now=NOW)
    assert "Dec 18" in tip
    assert "Open full timeline" in tip


def test_weekday_mismatch_is_rejected_and_static_singleton_renders_reported_date():
    # Mis-computed weekday ("Thursday" mapped to Sunday Dec 20) must be ignored
    cl = _cand(1, first=datetime(2026, 12, 21, 22, 0, 0))
    cl["cluster_id"] = "cl-bill"
    bad_ev = _ev(1, event_date="2026-12-20", event_date_evidence="told NBC News on Thursday")
    assert be.temporal_display(cl, bad_ev, WINDOW_START, now=NOW) == "ONGOING · SINCE DEC 21"

    # Single static older article (n=1, first==latest) says REPORTED DEC 23, not ONGOING
    single = _cand(2, first=datetime(2026, 12, 23, 9, 0, 0))
    single["n_sources"] = 1
    single["latest_seen"] = single["first_seen"]
    single["outlet"] = "Army Times"
    assert be.temporal_display(single, _ev(2), NOW - timedelta(hours=72), now=NOW) == "REPORTED DEC 23"
    tip = be.temporal_tooltip(single, _ev(2), NOW - timedelta(hours=72), now=NOW)
    assert "Single report published Dec 23 from Army Times" in tip


def test_widened_quiet_window_never_stamps_old_story_as_new():
    """A 72h widened window on a quiet view (va-news) must not stamp a 65h-old story NEW."""
    widened_start = NOW - timedelta(hours=72)
    old_in_widened = _cand(1, first=NOW - timedelta(hours=65))  # Dec 23 01:00
    ev = _ev(1, coverage_role="new_event")
    assert be.temporal_label(old_in_widened, ev, widened_start, now=NOW) == "ONGOING"
    assert be.temporal_display(old_in_widened, ev, widened_start, now=NOW) == "ONGOING · SINCE DEC 23"


def test_ssr_renders_clickable_temporal_badge_with_event_url_and_tooltip():
    from routes.pages import _render_briefing_markdown
    md = (
        "**What matters now**\n\n"
        "- **House passes AI chip bill** — [ONGOING · SINCE DEC 21] The House passed the package. [1]\n"
    )
    sources = [{
        "n": 1,
        "link": "https://example.test/article",
        "event_url": "/event/cl-ai-bill",
        "cluster_id": "cl-ai-bill",
        "outlet": "Wire",
        "title": "House passes AI chip bill",
        "n_sources": 9,
        "first_seen": "20261221013100",
        "temporal_tooltip": "Continuation of an event that began Dec 21, 2026 (on Monday, Dec. 21), tracked across 9 articles. Click to open the full event page.",
    }]
    rendered = _render_briefing_markdown(md, sources)
    assert 'class="temporal-badge tb-ongoing"' in rendered
    assert 'href="/event/cl-ai-bill"' in rendered
    assert 'data-tip="Continuation of an event that began Dec 21, 2026' in rendered
    assert "ONGOING · SINCE DEC 21 · Event</a>" in rendered
    external = _render_briefing_markdown(md, [dict(sources[0], event_url=sources[0]["link"])])
    assert 'href="https://example.test/article"' in external
    assert "ONGOING · SINCE DEC 21 · Source</a>" in external and "· Event</a>" not in external


# ---------------------------------------------------------------------------
# Prototype A — Derived knowledge graph + /dossier route
# ---------------------------------------------------------------------------
def _seed_sample_dbs(src_dir: Path):
    src_dir.mkdir(parents=True, exist_ok=True)
    # 1. public_feeds.db
    pcon = pfs.connect(src_dir)
    pfs.create(pcon)
    now_iso = datetime.utcnow().strftime("%Y-%m-%d")
    yesterday_iso = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
    two_days_iso = (datetime.utcnow() - timedelta(days=2)).strftime("%Y-%m-%d")
    pfs.upsert_items(pcon, [
        {
            "source": "cisa_kev", "source_label": "CISA KEV", "external_id": "CVE-2026-99999",
            "title": "Cisco ASA Remote Code Execution (CVE-2026-99999)",
            "summary": "CISA added CVE-2026-99999 affecting Cisco ASA appliances.",
            "url": "https://www.cisa.gov/known-exploited-vulnerabilities-catalog",
            "published_at": two_days_iso, "updated_at": two_days_iso,
            "item_type": "kev", "severity": "critical", "agency_or_vendor": "Cisco",
            "cve_id": "CVE-2026-99999", "topics": ["cyber-attacks", "oss-vulnerabilities"],
        },
        {
            "source": "who_don", "source_label": "WHO DON", "external_id": "DON-2026-TEST",
            "title": "Middle East respiratory syndrome - China",
            "summary": "WHO reported a laboratory-confirmed MERS-CoV case in China.",
            "url": "https://www.who.int/emergencies/disease-outbreak-news/item/DON-2026-TEST",
            "published_at": yesterday_iso, "updated_at": yesterday_iso,
            "item_type": "outbreak_notice", "severity": None, "agency_or_vendor": "WHO",
            "cve_id": None, "topics": ["public-health"],
        },
        {
            "source": "federal_register", "source_label": "Federal Register", "external_id": "FR-2026-100",
            "title": "Export Controls on Advanced Semiconductor Lithography Tools",
            "summary": "BIS final rule tightening export licensing.",
            "url": "https://www.federalregister.gov/d/FR-2026-100",
            "published_at": now_iso, "updated_at": now_iso,
            "item_type": "Rule", "severity": None,
            "agency_or_vendor": "Bureau of Industry and Security",
            "cve_id": None, "topics": ["semiconductors", "supply-chain-alerts"],
        },
    ])
    pcon.close()

    # 2. gdelt.duckdb
    duck = duckdb.connect(str(src_dir / "gdelt.duckdb"))
    duck.execute("""
        CREATE TABLE gal_recent (
            url VARCHAR, crawled_at BIGINT, domain VARCHAR, outlet_name VARCHAR,
            language VARCHAR, title VARCHAR, description VARCHAR
        );
        CREATE TABLE clusters (
            cluster_id VARCHAR, title VARCHAR, size INTEGER,
            first_seen BIGINT, latest_seen BIGINT, rep_url VARCHAR
        );
        CREATE TABLE cluster_members (
            cluster_id VARCHAR, article_url VARCHAR
        );
        CREATE TABLE article_tags (
            source_type VARCHAR, article_id VARCHAR, category VARCHAR, crawled_at BIGINT
        );
    """)
    now_dt = datetime.utcnow()
    press_ts = int(now_dt.strftime("%Y%m%d%H%M%S"))
    earlier_ts = int((now_dt - timedelta(hours=6)).strftime("%Y%m%d%H%M%S"))

    # Exact CVE press article (real outlet) + securityfocus stub (must be ignored)
    duck.execute("""
        INSERT INTO gal_recent VALUES
        ('https://bleeping.test/cisco-cve', ?, 'bleepingcomputer.com', 'BleepingComputer', 'en',
         'Cisco warns of active CVE-2026-99999 exploitation on ASA firewalls', 'Active attacks seen.'),
        ('https://securityfocus.com/bid/999', ?, 'securityfocus.com', 'SecurityFocus', 'en',
         'Cisco CVE-2026-99999 stub', 'Stub listing.')
    """, [press_ts, press_ts])

    # Semantic clusters: 1 real MERS match + 1 unrelated public-health cluster
    duck.execute("""
        INSERT INTO clusters VALUES
        ('cl-mers', 'China reports laboratory-confirmed MERS-CoV case after travel', 7, ?, ?, 'https://news.test/mers'),
        ('cl-kenya', 'Kenya declares separate cholera alert in coastal county', 4, ?, ?, 'https://news.test/kenya')
    """, [earlier_ts, press_ts, earlier_ts, press_ts])
    duck.execute("""
        INSERT INTO cluster_members VALUES
        ('cl-mers', 'https://news.test/mers'),
        ('cl-kenya', 'https://news.test/kenya')
    """)
    duck.execute("""
        INSERT INTO article_tags VALUES
        ('gal', 'https://news.test/mers', 'public_health', ?),
        ('gal', 'https://news.test/kenya', 'public_health', ?)
    """, [press_ts, press_ts])
    duck.close()


def test_graph_derive_builds_converged_and_uncovered_storylines_and_closes_duckdb(tmp_path):
    src_dir = tmp_path / "prod_ro"
    out_dir = tmp_path / "dev_out"
    out_dir.mkdir()
    _seed_sample_dbs(src_dir)

    duck_closed_before_embed = {"checked": False}

    def fake_embed(texts):
        # Verify DuckDB write lock can be acquired -> meaning graph_derive closed read_only handle!
        test_con = duckdb.connect(str(src_dir / "gdelt.duckdb"))
        test_con.close()
        duck_closed_before_embed["checked"] = True
        vecs = []
        for t in texts:
            tl = t.lower()
            if "mers" in tl:
                vecs.append([1.0, 0.0, 0.0])
            elif "cholera" in tl:
                vecs.append([0.72, 0.694, 0.0])  # passes cos>=0.68 candidate bar, verifier rejects!
            else:
                vecs.append([0.0, 0.0, 1.0])
        return vecs

    def fake_verify(pairs):
        verdicts = {}
        for idx, p in enumerate(pairs, 1):
            if "mers" in p["cluster"]["title"].lower():
                verdicts[idx] = {
                    "relation": "primary_source_for",
                    "confidence": 94,
                    "rationale": "Same China MERS-CoV case.",
                }
        return verdicts

    res = gd.build_graph(
        out_dir, days=14, use_llm=True, source_data_dir=src_dir,
        embed_fn=fake_embed, verify_fn=fake_verify,
    )
    assert duck_closed_before_embed["checked"] is True
    assert not (src_dir / "knowledge_graph.db").exists(), "must never write into source_data_dir"
    assert (out_dir / "knowledge_graph.db").exists()
    assert res["converged"] == 2  # Cisco CVE exact match + China MERS LLM-verified match
    assert res["uncovered_primary"] == 1  # BIS Semiconductor Rule (0 press clusters)

    con = gs.connect(out_dir, read_only=True)
    try:
        data = gs.read_dossiers(con)
    finally:
        con.close()

    by_stage = {s["stage"]: [] for s in data["dossiers"]}
    for s in data["dossiers"]:
        by_stage[s["stage"]].append(s)

    assert len(by_stage["converged"]) == 2
    assert len(by_stage["uncovered_primary"]) == 1

    # Verify securityfocus stub was excluded from Cisco CVE storyline
    cisco = [s for s in by_stage["converged"] if "CVE-2026-99999" in s["title"]][0]
    assert len(cisco["press_track"]) == 1
    assert cisco["press_track"][0]["source_label"] == "BleepingComputer"
    assert cisco["lead_lag_hours"] is not None and cisco["lead_lag_hours"] > 0

    # Verify Kenya cholera was rejected by fake_verify
    mers = [s for s in by_stage["converged"] if "respiratory syndrome" in s["title"]][0]
    assert [n["title"] for n in mers["press_track"]] == [
        "China reports laboratory-confirmed MERS-CoV case after travel"
    ]


def test_dossier_flask_routes_render_from_knowledge_graph(tmp_path, monkeypatch):
    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _seed_sample_dbs(src_dir)
    gd.build_graph(
        out_dir, days=14, use_llm=False, source_data_dir=src_dir,
        embed_fn=lambda texts: [[1.0, 0.0] if "mers" in t.lower() else [0.0, 1.0] for t in texts],
    )

    from flask import Flask
    import routes.dossier as dossier_mod

    monkeypatch.setattr(dossier_mod, "DATA_DIR", out_dir)
    app = Flask(__name__, template_folder=str(REPO / "dashboard" / "templates"))
    app.register_blueprint(dossier_mod.bp)
    client = app.test_client()

    r_json = client.get("/api/dossier")
    assert r_json.status_code == 200
    payload = r_json.get_json()
    assert payload["summary"]["converged"] == 2
    assert payload["summary"]["uncovered_primary"] == 1
    assert len(payload["dossiers"]) == 3

    r_html = client.get("/dossier")
    assert r_html.status_code == 200
    html = r_html.get_data(as_text=True)
    assert "Storyline Dossiers" in html
    assert "CVE-2026-99999" in html
    assert "Middle East respiratory syndrome - China" in html


# ---------------------------------------------------------------------------
# Upgraded /event/<cluster_id> page (event_context + event_detail.html)
# ---------------------------------------------------------------------------
def test_event_context_analytics_briefing_and_primary_records(tmp_path):
    import sqlite3
    import event_context as ec

    # 1. Timeline grouping & analytics
    members = [
        {"url": "https://reuters.test/a", "title": "First report", "outlet": "Reuters",
         "domain": "reuters.test", "crawled_at": 20261221013100, "description": "Initial vote."},
        {"url": "https://ap.test/b", "title": "Second report", "outlet": "AP",
         "domain": "ap.test", "crawled_at": 20261221140000, "description": "More details."},
        {"url": "https://cnbc.test/c", "title": "Day 2 surge 1", "outlet": "CNBC",
         "domain": "cnbc.test", "crawled_at": 20261223080000, "description": "Reaction 1."},
        {"url": "https://reuters.test/d", "title": "Day 2 surge 2", "outlet": "Reuters",
         "domain": "reuters.test", "crawled_at": 20261223120000, "description": "Reaction 2."},
        {"url": "https://bbc.test/e", "title": "Day 2 surge 3", "outlet": "BBC",
         "domain": "bbc.test", "crawled_at": 20261223160000, "description": "Reaction 3."},
    ]
    a = ec.build_timeline_analytics(
        members, rep_url="https://reuters.test/a",
        first_seen=20261221013100, latest_seen=20261223160000,
    )
    assert a["unique_outlets"] == 4
    assert a["span_text"] == "2d 14h"
    assert len(a["days"]) == 2
    assert a["days"][0]["is_first_day"] is True
    assert a["days"][1]["is_peak_day"] is True
    assert a["days"][1]["count"] == 3
    assert a["milestones"]["origin"]["title"] == "First report"
    assert a["milestones"]["latest"]["title"] == "Day 2 surge 3"

    # 2. Briefing synthesis lookup from users.db
    udb = sqlite3.connect(":memory:")
    udb.row_factory = sqlite3.Row
    udb.execute(
        "CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, generated_at TEXT, sources_json TEXT, meta_json TEXT)"
    )
    udb.execute(
        "INSERT INTO briefing_cache VALUES (?, ?, ?, ?)",
        (
            "now:ai-defense",
            "2026-12-26 02:00:00",
            json.dumps([{
                "n": 1, "chosen": True, "cluster_id": "cl-mers", "event_url": "/event/cl-mers",
                "link": "https://news.test/mers", "salience": 4, "uncertainty": "corroborated",
                "temporal_display": "ONGOING · SINCE DEC 21", "event_date": "2026-12-21",
                "event_date_evidence": "on Monday, Dec. 21", "new_fact": "New lab results shared.",
            }]),
            json.dumps({"payload": {"what_matters_now": [{
                "id": 1, "headline": "MERS lab findings shared",
                "what_happened": "China shared lab findings with WHO.",
                "why_it_matters": "Helps assess transmission risk.",
            }]}}),
        ),
    )
    bctx = ec.load_briefing_context(udb, "cl-mers", {"https://news.test/mers"})
    udb.close()
    assert bctx is not None
    assert bctx["what_happened"] == "China shared lab findings with WHO."
    assert bctx["why_it_matters"] == "Helps assess transmission risk."
    assert bctx["uncertainty_label"] == "Corroborated across outlets"
    assert bctx["featured_views"][0]["name"] == "AI & Defense"

    # 3. Optional primary record lookup from knowledge_graph.db
    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _seed_sample_dbs(src_dir)
    gd.build_graph(
        out_dir, days=14, use_llm=False, source_data_dir=src_dir,
        embed_fn=lambda texts: [[1.0, 0.0] if "mers" in t.lower() else [0.0, 1.0] for t in texts],
    )
    primaries = ec.load_primary_records(out_dir, "cl-mers")
    assert len(primaries) == 1
    assert primaries[0]["source_label"] == "WHO DON"
    assert ec.load_primary_records(tmp_path / "nonexistent", "cl-mers") == []

    # 4. Back-link resolution
    assert ec.resolve_back_link(None, "http://localhost:8016/?view=ai-defense") == {
        "href": "/?view=ai-defense", "label": "Back to AI & Defense"
    }
    assert ec.resolve_back_link(None, None) == {"href": "/", "label": "Back to Dashboard"}


def test_daily_recap_temporality_badges_archive_safe_and_event_links():
    import sqlite3
    from routes import api_briefing, pages
    from pipeline import event_timeline as et

    udb = sqlite3.connect(":memory:")
    udb.row_factory = sqlite3.Row
    et.ensure_table(udb)
    # Seed a Dec 24 progression AND a Dec 25 progression — Dec 24 recap must NOT leak Dec 25!
    udb.execute(
        "INSERT INTO event_day_summaries (cluster_id, day_iso, summary, kind, article_count, frozen) "
        "VALUES (?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?)",
        (
            "cl-export", "2026-12-24", "House passed the AI chip bill 331-0.", "progression", 12, 1,
            "cl-export", "2026-12-25", "Future Dec 25 reaction that must not leak.", "progression", 18, 0,
        ),
    )
    udb.commit()

    events = [
        {
            "n": 1, "cluster_id": "cl-export", "link": "https://reuters.test/chip",
            "outlet": "Reuters", "title": "House passes AI chip export controls",
            "n_sources": 14,
            "first_seen": 20261224030100,          # day-bounded in-day first_seen
            "origin_first_seen": 20261221100000,   # true cluster origin -> ONGOING · SINCE DEC 21
            "latest_seen": 20261226010000,         # later than recap_date -> must clamp to Dec 24
        },
        {
            "n": 2, "cluster_id": "cl-new", "link": "https://ap.test/storm",
            "outlet": "AP", "title": "Winter storm hits Northeast",
            "n_sources": 9,
            "first_seen": 20261224143000,
            "latest_seen": 20261224221500,
        },
        {
            "n": 3, "cluster_id": None, "link": "https://local.test/report",
            "outlet": "Virginia Mercury", "title": "Grid report released",
            "n_sources": 1,
            "first_seen": 20261222110000,
            "latest_seen": 20261222110000,
        },
    ]
    sources = api_briefing._daily_sources_payload(events, events, "2026-12-24", user_db=udb)
    udb.close()

    assert sources[0]["temporal_display"] == "ONGOING · SINCE DEC 21"
    assert sources[0]["event_url"] == "/event/cl-export"
    assert sources[0]["latest_seen"] == "20261224235959"
    assert "House passed the AI chip bill 331-0." in sources[0]["temporal_tooltip"]
    assert "Future Dec 25" not in sources[0]["temporal_tooltip"]
    assert "today" not in sources[0]["temporal_tooltip"].lower()
    assert "yesterday" not in sources[0]["temporal_tooltip"].lower()

    assert sources[1]["temporal_display"] == "NEW"
    assert sources[1]["event_url"] == "/event/cl-new"
    assert "Dec 24" in sources[1]["temporal_tooltip"]
    assert "today" not in sources[1]["temporal_tooltip"].lower()

    assert sources[2]["temporal_display"] == "REPORTED DEC 22"
    assert sources[2]["event_url"] == "https://local.test/report"
    assert "Dec 22" in sources[2]["temporal_tooltip"]

    md = (
        "## Global News — Daily Recap, 2026-12-24\n\n"
        "Executive summary of the day [1][2].\n\n"
        "- **House passes AI chip export controls** — Lawmakers voted 331-0 [1].\n"
        "- **Northeast winter storm:** Snow snarled holiday flights [2].\n"
        "- Single static grid report published earlier [3].\n\n"
        "**What to watch:** Follow-up votes next week.\n"
    )
    stamped = be.stamp_daily_temporal_badges(md, sources)
    assert "- **House passes AI chip export controls** — [ONGOING · SINCE DEC 21] Lawmakers voted 331-0 [1]." in stamped
    assert "- **Northeast winter storm:** [NEW] Snow snarled holiday flights [2]." in stamped
    assert "- [REPORTED DEC 22] Single static grid report published earlier [3]." in stamped
    # Idempotent: running a second time changes nothing
    assert be.stamp_daily_temporal_badges(stamped, sources) == stamped

    # SSR /daily/<date> markdown renderer turns badges into clickable pills with tooltips
    rendered = pages._render_briefing_markdown(stamped, sources)
    assert 'class="temporal-badge tb-ongoing" href="/event/cl-export"' in rendered
    assert 'class="temporal-badge tb-new" href="/event/cl-new"' in rendered
    assert 'class="temporal-badge tb-prior" href="https://local.test/report"' in rendered
    assert "House passed the AI chip bill 331-0." in rendered

    # organize_daily_sections deterministically buckets into New on <MMM DD> + Still developing
    md_with_desk = (
        "## Global News — Daily Recap, 2026-12-24\n\n"
        "Executive summary of the day [1][2].\n\n"
        "**Desk note:** Two stories collided quietly on Dec 24 [1][2].\n\n"
        "- **House passes AI chip export controls** — [ONGOING · SINCE DEC 21] Lawmakers voted 331-0 [1].\n"
        "- **Northeast winter storm:** [NEW] Snow snarled holiday flights [2].\n"
        "- [REPORTED DEC 22] Single static grid report published earlier [3].\n\n"
        "**What to watch:** Follow-up votes next week.\n"
    )
    grouped = be.organize_daily_sections(md_with_desk, sources, "2026-12-24")
    assert "**Desk note:** Two stories collided quietly on Dec 24 [1][2]." in grouped
    assert "### New on Dec 24" in grouped
    assert "### Still developing" in grouped
    pos_desk = grouped.index("**Desk note:**")
    pos_new_hdr = grouped.index("### New on Dec 24")
    pos_new_item = grouped.index("Northeast winter storm")
    pos_ong_hdr = grouped.index("### Still developing")
    pos_ong_item = grouped.index("House passes AI chip export controls")
    pos_watch = grouped.index("**What to watch:**")
    assert pos_desk < pos_new_hdr < pos_new_item < pos_ong_hdr < pos_ong_item < pos_watch
    # Idempotent
    assert be.organize_daily_sections(grouped, sources, "2026-12-24") == grouped

    # _annotate_daily_carryover flags Dec 25 syndicated reprints of a Dec 24 announcement,
    # leaves genuinely new Dec 25 developments unflagged, and ignores after-midnight rows.
    import briefing
    reprint_ev = {
        "title": "Trump to sign bill on export controls | Arkansas Democrat Gazette",
        "description": "President Donald Trump plans to sign bipartisan export control bill.",
        "n_sources": 13,
    }
    reprint_members = [
        {"url": f"https://radio{i}.test/a", "crawled_at": 20261224140000 + i,
         "title": "Trump to sign bipartisan bill on AI chip export controls",
         "desc": "President Donald Trump plans to sign bipartisan export control bill."}
        for i in range(19)
    ] + [
        {"url": f"https://reprint{i}.test/b", "crawled_at": 20261225090000 + i,
         "title": "Trump to sign bill on export controls",
         "desc": "President Donald Trump plans to sign bipartisan export control bill."}
        for i in range(13)
    ] + [
        {"url": "https://future.test/c", "crawled_at": 20261226020000,
         "title": "FUTURE_AFTER_MIDNIGHT_TOKEN_MUST_NOT_LEAK",
         "desc": "After midnight text."}
    ]
    briefing._annotate_daily_carryover(reprint_ev, reprint_members, 20261225000000, 20261225235959)
    assert reprint_ev.get("carryover") is True
    assert "Dec 24 (19 articles)" in (reprint_ev.get("prior_peak_label") or "")
    assert "FUTURE_AFTER_MIDNIGHT" not in (reprint_ev.get("prior_summary") or "")

    # Genuine new Day-2 development (e.g. ceasefire broken by strikes) is NOT carryover
    escalation_ev = {
        "title": "Drones and artillery shatter holiday truce across frontline neighborhoods",
        "description": "Overnight missile barrages damaged apartment blocks and knocked out substations.",
        "n_sources": 9,
    }
    escalation_members = [
        {"url": f"https://day1-{i}.test/a", "crawled_at": 20261224120000 + i,
         "title": "Diplomats announce 48-hour holiday ceasefire framework in Geneva",
         "desc": "Envoys agreed to pause hostilities starting at midnight."}
        for i in range(4)
    ] + [
        {"url": f"https://day2-{i}.test/b", "crawled_at": 20261225100000 + i,
         "title": "Drones and artillery shatter holiday truce across frontline neighborhoods",
         "desc": "Overnight missile barrages damaged apartment blocks and knocked out substations."}
        for i in range(9)
    ]
    briefing._annotate_daily_carryover(escalation_ev, escalation_members, 20261225000000, 20261225235959)
    assert not escalation_ev.get("carryover")

    # _normalize_daily moves bolded trailing dashes cleanly outside **...**
    norm = briefing._normalize_daily(
        "## Global News — Daily Recap, 2026-12-25\n\n- **Export-Control Bill —** Text [1].",
        "Global News", "2026-12-25",
    )
    assert "- **Export-Control Bill** — Text[1]." in norm

    # Morning-after previous-weekday carryover detector catches Thursday news printed Friday
    thu_reprint = {
        "title": "Trump to sign bill on export controls | Arkansas Democrat Gazette",
        "description": "WASHINGTON -- President Donald Trump told NBC News on Thursday that he planned to sign a bipartisan bill.",
    }
    briefing._annotate_prev_weekday_carryover(thu_reprint, "2026-12-25")
    assert thu_reprint.get("carryover") is True
    assert "Dec 24" in (thu_reprint.get("prior_peak_label") or "")

    # Story mentioning BOTH Thursday and Friday stays active (not carryover)
    fri_active = {
        "title": "Ceasefire breaks on Friday after Thursday truce deal",
        "description": "Following the truce announced on Thursday, strikes resumed Friday morning.",
    }
    briefing._annotate_prev_weekday_carryover(fri_active, "2026-12-25")
    assert not fri_active.get("carryover")

    # prewarm_briefings adds repo root to sys.path so `from pipeline import radar_social` works
    from pipeline import prewarm_briefings
    assert prewarm_briefings._REPO_ROOT in sys.path
