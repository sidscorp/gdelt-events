"""Offline tests for event-page duplicate and near-identical headline grouping (#105)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import event_context as ec  # noqa: E402
from routes import pages  # noqa: E402


def _art(url, title, outlet, domain, ts=20261230120000, desc=""):
    return {
        "url": url,
        "title": title,
        "outlet": outlet,
        "domain": domain,
        "crawled_at": ts,
        "description": desc,
    }


def test_exact_syndicated_and_near_identical_headlines_collapse():
    members = [
        _art("https://fox4.test/1", "Dozens of new Polymarket accounts created just ahead of Cuba strikes, report says", "FOX 4 Dallas", "fox4news.com", 20261230120100),
        _art("https://fox32.test/2", "Dozens of new Polymarket accounts created just ahead of Cuba strikes, report says", "FOX 32 Chicago", "fox32chicago.com", 20261230120200),
        _art("https://fox5.test/3", "Dozens of new Polymarket accounts created just ahead of Cuba strikes, report says | FOX 5 New York", "FOX 5 New York", "fox5ny.com", 20261230120300),
        _art("https://adn.test/4", "Suspicious Polymarket bets hit big just before US strike on Cuba", "Anchorage Daily News", "adn.com", 20261230120500),
        _art("https://nbcct.test/5", "Suspicious Polymarket bets hit big just before the U.S. strike on Cuba", "NBC Connecticut", "nbcconnecticut.com", 20261230120600),
        _art("https://wttf.test/6", "Suspicious Polymarket bets hit big just before the US strike on Cuba", "wttf.com", "wttf.com", 20261230120700),
        _art("https://dailycaller.test/7", "Polymarket Users Cash In On Cuba Strikes As Concerns Over Military Secrets Mount", "Daily Caller", "dailycaller.com", 20261230121000),
    ]
    a = ec.build_timeline_analytics(members)
    assert a["unique_headline_count"] == 3
    assert a["collapsed_count"] == 4
    day = a["days"][0]
    assert day["count"] == 7
    assert day["unique_headline_count"] == 3
    assert day["collapsed_count"] == 4
    sizes = [g["count"] for g in day["groups"]]
    assert sizes == [3, 3, 1]
    # All 7 underlying articles are still preserved in flat day['articles'] and across lead + siblings
    assert len(day["articles"]) == 7
    flattened = sum(1 + len(g["siblings"]) for g in day["groups"])
    assert flattened == 7


def test_same_outlet_duplicate_crawls_flagged_cleanly():
    members = [
        _art(f"https://ghanamma.com/p/{i}", "Uniting the past with the present to create the future Ghana deserves – Ghanamma.com",
             "ghanamma.com", "ghanamma.com", 20261230120000 + i)
        for i in range(6)
    ]
    a = ec.build_timeline_analytics(members)
    assert a["unique_headline_count"] == 1
    assert a["collapsed_count"] == 5
    grp = a["days"][0]["groups"][0]
    assert grp["same_outlet_only"] is True
    assert len(grp["siblings"]) == 5


def test_distinct_numbers_and_distinct_angles_never_merge():
    members = [
        _art("https://a.test/1", "Earthquake leaves 3 dead and dozens injured in northern coastal town", "Outlet A", "a.test", 20261230120100),
        _art("https://b.test/2", "Earthquake leaves 12 dead and dozens injured in northern coastal town", "Outlet B", "b.test", 20261230130100),
        _art("https://c.test/3", "Rescuers search collapsed hospital after coastal earthquake", "Outlet C", "c.test", 20261230140100),
    ]
    a = ec.build_timeline_analytics(members)
    assert a["unique_headline_count"] == 3
    assert a["collapsed_count"] == 0


def test_canonical_lead_prefers_non_aggregator_and_higher_authority():
    members = [
        _art("https://news.yahoo.com/copy", "Central bank holds rates steady amid inflation debate", "Yahoo News", "news.yahoo.com", 20261230120100),
        _art("https://reuters.com/orig", "Central bank holds rates steady amid inflation debate | Reuters", "Reuters", "reuters.com", 20261230120500, desc="Original wire story."),
    ]
    a = ec.build_timeline_analytics(members)
    assert a["unique_headline_count"] == 1
    grp = a["days"][0]["groups"][0]
    assert grp["lead"]["outlet"] == "Reuters"
    assert len(grp["siblings"]) == 1 and grp["siblings"][0]["outlet"] == "Yahoo News"


def test_event_detail_template_renders_expandable_sibling_provenance():
    app = Flask(
        __name__,
        template_folder=str(ROOT / "dashboard" / "templates"),
        static_folder=str(ROOT / "dashboard" / "static"),
    )
    app.register_blueprint(pages.bp)
    members = [
        _art("https://reuters.com/1", "Central bank holds rates steady amid inflation debate", "Reuters", "reuters.com", 20261230120100, desc="Wire report."),
        _art("https://local.test/2", "Central bank holds rates steady amid inflation debate", "Local Paper", "local.test", 20261230120200),
        _art("https://other.test/3", "Markets rally after central bank keeps rates unchanged", "Market Desk", "other.test", 20261230120500),
    ]
    analytics = ec.build_timeline_analytics(members, rep_url="https://reuters.com/1")
    cluster = {
        "id": "c111111111111111",
        "rep_url": "https://reuters.com/1",
        "title": "Central bank holds rates steady",
        "image": None,
        "size": 3,
        "shown_count": 3,
        "first_seen": analytics["first_seen_fmt"],
        "latest_seen": analytics["latest_seen_fmt"],
        "first_seen_iso": analytics["first_seen_iso"],
        "latest_seen_iso": analytics["latest_seen_iso"],
        "span_text": analytics["span_text"],
        "unique_outlets": analytics["unique_outlets"],
        "unique_headline_count": analytics["unique_headline_count"],
        "collapsed_count": analytics["collapsed_count"],
        "top_outlets": analytics["top_outlets"],
        "days": analytics["days"],
        "milestones": analytics["milestones"],
        "members": analytics["members_latest"],
        "members_chrono": analytics["members_chrono"],
        "topics": [],
    }
    with app.test_request_context("/event/c111111111111111"):
        html = pages.render_template(
            "event_detail.html",
            cluster=cluster, social=None, briefing_ctx=None, primary_records=[],
            related_events=[], unfolded=[], has_ai_sequence=False,
            back_link={"href": "/", "label": "Back to Dashboard"},
            error=None, archived=False, snapshot_age_s=None,
            canonical="https://gdeltmonitor.com/event/c111111111111111",
            og_image="https://gdeltmonitor.com/static/og-card.png",
        )
    assert "2 distinct headlines" in html
    assert "+1 similar headline" in html
    assert "Local Paper" in html
    assert 'href="https://local.test/2"' in html
    assert 'data-group-count="2"' in html
