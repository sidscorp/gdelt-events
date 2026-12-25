"""Offline unit tests for the 5-source public feeds ingestion pipeline."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DASHBOARD) not in sys.path:
    sys.path.insert(0, str(DASHBOARD))

from pipeline import public_feeds_ingest as ingest
from pipeline import public_feeds_schema as schema
from views import VIEWS


def test_all_mapped_topic_ids_exist_in_curated_views():
    valid_ids = {v["id"] for v in VIEWS}
    for slug, topics in ingest.FED_REG_AGENCY_TOPICS.items():
        assert topics, f"empty topics for {slug}"
        for tid in topics:
            assert tid in valid_ids, f"unknown topic {tid!r} for {slug}"


def test_normalize_cisa_kev_filters_cutoff_and_escalates_ransomware():
    payload = {
        "catalogVersion": "2026.12.23",
        "dateReleased": "2026-12-23T18:00:00Z",
        "count": 2,
        "vulnerabilities": [
            {
                "cveID": "CVE-2026-156442",
                "vendorProject": "Quantum",
                "product": "CatDV",
                "vulnerabilityName": "Quantum CatDV SQL Injection",
                "dateAdded": "2026-12-23",
                "shortDescription": "SQL injection in CatDV server.",
                "requiredAction": "Apply vendor mitigations.",
                "dueDate": "2027-01-13",
                "knownRansomwareCampaignUse": "Known",
                "cwes": ["CWE-89"],
            },
            {
                "cveID": "CVE-2024-00001",
                "vendorProject": "OldVendor",
                "product": "OldApp",
                "vulnerabilityName": "Old flaw",
                "dateAdded": "2024-01-01",
                "shortDescription": "Old.",
                "requiredAction": "Patch.",
                "knownRansomwareCampaignUse": "Unknown",
            },
        ],
    }
    items, cursor = ingest.normalize_cisa_kev(payload, cutoff_date="2026-12-01")
    assert len(items) == 1
    assert items[0]["external_id"] == "CVE-2026-156442"
    assert items[0]["cve_id"] == "CVE-2026-156442"
    assert items[0]["severity"] == "critical"
    assert items[0]["agency_or_vendor"] == "Quantum / CatDV"
    assert set(items[0]["topics"]) == {"oss-vulnerabilities", "cyber-attacks"}
    assert cursor["catalogVersion"] == "2026.12.23"


def test_normalize_federal_register_maps_agencies_and_skips_untracked():
    results = [
        {
            "document_number": "2026-26073",
            "title": "DPAS Directive Allocation Order for Critical Minerals",
            "type": "Rule",
            "publication_date": "2026-12-22",
            "html_url": "https://www.federalregister.gov/documents/2026/12/22/2026-26073/dpas",
            "abstract": "<p>BIS clarifies black mass items under DPAS rule.</p>",
            "agencies": [{"slug": "industry-and-security-bureau", "name": "Industry and Security Bureau"}],
        },
        {
            "document_number": "2026-99999",
            "title": "Unrelated Postal Notice",
            "type": "Notice",
            "publication_date": "2026-12-22",
            "html_url": "https://www.federalregister.gov/documents/2026/12/22/2026-99999/post",
            "agencies": [{"slug": "postal-service", "name": "Postal Service"}],
        },
        {
            "document_number": "2026-26355",
            "title": "Agency Forms Undergoing Paperwork Reduction Act Review",
            "type": "Notice",
            "publication_date": "2026-12-22",
            "html_url": "https://www.federalregister.gov/documents/2026/12/22/2026-26355/pra",
            "abstract": "",
            "agencies": [{"slug": "centers-for-disease-control-and-prevention", "name": "CDC"}],
        },
    ]
    items = ingest.normalize_federal_register(results)
    assert len(items) == 1
    assert items[0]["external_id"] == "2026-26073"
    assert items[0]["summary"] == "BIS clarifies black mass items under DPAS rule."
    assert set(items[0]["topics"]) == {"semiconductors", "supply-chain-alerts", "ai-regulation"}


def test_normalize_who_don_strips_html_and_builds_canonical_url():
    payload = {
        "value": [{
            "DonId": "2026-DON638",
            "Title": "Middle East respiratory syndrome (MERS) - China",
            "Summary": None,
            "Overview": "<p>China notified WHO of three laboratory-confirmed cases.</p>",
            "PublicationDate": "2026-12-20T16:32:44Z",
            "LastModified": "2026-12-20T16:33:31Z",
            "UrlName": "2026-DON638",
        }]
    }
    items = ingest.normalize_who_don(payload)
    assert len(items) == 1
    assert items[0]["external_id"] == "2026-DON638"
    assert items[0]["url"] == "https://www.who.int/emergencies/disease-outbreak-news/item/2026-DON638"
    assert items[0]["summary"] == "China notified WHO of three laboratory-confirmed cases."
    assert items[0]["topics"] == ["public-health"]


def test_normalize_ghsa_skips_withdrawn_and_extracts_packages():
    rows = [
        {
            "ghsa_id": "GHSA-wm65-64rq-rh8r",
            "cve_id": "CVE-2026-55560",
            "severity": "high",
            "summary": "WsgiDAV symlink escape",
            "description": "Prior to 4.3.5, lexical check can be bypassed.",
            "html_url": "https://github.com/advisories/GHSA-wm65-64rq-rh8r",
            "published_at": "2026-12-23T22:00:01Z",
            "updated_at": "2026-12-23T22:00:03Z",
            "withdrawn_at": None,
            "cvss": {"score": 7.4},
            "vulnerabilities": [{
                "package": {"ecosystem": "pip", "name": "wsgidav"},
                "first_patched_version": "4.3.5",
            }],
        },
        {
            "ghsa_id": "GHSA-xxxx-yyyy-zzzz",
            "cve_id": "CVE-2026-00001",
            "severity": "critical",
            "summary": "Withdrawn advisory",
            "html_url": "https://github.com/advisories/GHSA-xxxx-yyyy-zzzz",
            "published_at": "2026-12-23T22:00:01Z",
            "withdrawn_at": "2026-12-24T00:00:00Z",
        },
    ]
    items = ingest.normalize_ghsa(rows, cutoff_iso="2026-12-01T00:00:00Z")
    assert len(items) == 1
    assert items[0]["external_id"] == "GHSA-wm65-64rq-rh8r"
    assert items[0]["cve_id"] == "CVE-2026-55560"
    assert items[0]["agency_or_vendor"] == "pip/wsgidav"
    assert items[0]["raw"]["cvss_score"] == 7.4


def test_cdc_han_parses_index_and_only_fetches_unseen_or_top_notices():
    index_html = """
    <a href="/han/php/notices/han00535.html">CDCHAN-00535: Clade Ib MPXV</a>
    <a href="/han/php/notices/han00534.html">HAN-00534: Ongoing Measles</a>
    <a href="/han/php/notices/han00533.html">CDCHAN-00533: Rabies PEP</a>
    """
    notice_html = """<!doctype html><html><head>
      <meta property="og:title" content="Domestic Transmission of Clade Ib MPXV"/>
      <meta property="og:image" content="https://www.cdc.gov/han/media/images/2025/03/HAN-Health-Advisory.png"/>
      <meta name="DC.date" content="2026-12-21T16:53:54Z"/>
      <meta property="cdc:first_published" content="December 21, 2026"/>
    </head><body>
      <header><p>A .gov website belongs to an official government organization in the United States.</p></header>
      <main>
        <p>CDC is issuing this Health Advisory to notify clinicians of increasing domestic transmission of clade Ib monkeypox virus across several jurisdictions.</p>
      </main>
    </body></html>"""

    fetched_urls = []

    def fake_fetch(url, **kwargs):
        fetched_urls.append(url)
        if url == ingest.CDC_HAN_INDEX_URL:
            return index_html.encode()
        return notice_html.encode()

    items, cursor = ingest.fetch_cdc_han(
        limit=3, known_ids={"CDCHAN-00534", "CDCHAN-00533"}, refresh_top=1, fetcher=fake_fetch
    )
    assert len(items) == 1
    assert items[0]["external_id"] == "CDCHAN-00535"
    assert items[0]["item_type"] == "Health Advisory"
    assert items[0]["published_at"] == "2026-12-21T16:53:54Z"
    assert "increasing domestic transmission" in items[0]["summary"]
    assert cursor["fetched_pages"] == 1
    assert len(fetched_urls) == 2


def test_sqlite_upsert_idempotency_preserves_first_seen_and_isolates_errors(tmp_path):
    con = schema.connect(tmp_path)
    schema.create(con)

    item = {
        "source": "who_don",
        "external_id": "2026-DON638",
        "title": "MERS - China",
        "summary": "Initial summary",
        "url": "https://www.who.int/emergencies/disease-outbreak-news/item/2026-DON638",
        "published_at": "2026-12-20T16:32:44Z",
        "source_label": "WHO DON",
        "topics": ["public-health"],
    }
    ins1, upd1 = schema.upsert_items(con, [item], seen_at="2026-12-25T10:00:00Z")
    assert (ins1, upd1) == (1, 0)

    item2 = dict(item, summary="Updated summary", topics=["public-health", "asia"])
    ins2, upd2 = schema.upsert_items(con, [item2], seen_at="2026-12-25T12:00:00Z")
    assert (ins2, upd2) == (0, 1)

    row = con.execute(
        "SELECT first_seen_at, last_seen_at, summary FROM feed_items WHERE external_id='2026-DON638'"
    ).fetchone()
    assert row["first_seen_at"] == "2026-12-25T10:00:00Z"
    assert row["last_seen_at"] == "2026-12-25T12:00:00Z"
    assert row["summary"] == "Updated summary"

    topics = [r[0] for r in con.execute(
        "SELECT topic_id FROM feed_item_topics WHERE external_id='2026-DON638' ORDER BY 1"
    ).fetchall()]
    assert topics == ["asia", "public-health"]

    # Non-HTTPS URL rejected cleanly
    with pytest.raises(ValueError, match="HTTPS"):
        schema.upsert_items(con, [dict(item, external_id="bad", url="http://insecure.test/x")])

    # Per-source failure isolation and failure counter reset on recovery
    err_res = ingest.run_source(
        con, "who_don", fetcher=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("upstream 503"))
    )
    assert err_res["status"] == "error"
    st = schema.status_summary(con)["sources"]["who_don"]
    assert st["consecutive_failures"] == 1
    assert "upstream 503" in st["last_error"]

    ok_res = ingest.run_source(
        con, "who_don",
        fetcher=lambda *a, **k: json.dumps({"value": [{
            "DonId": "2026-DON638", "Title": "MERS - China", "Summary": "Recovered",
            "PublicationDate": "2026-12-20T16:32:44Z", "UrlName": "2026-DON638",
        }]}).encode(),
    )
    assert ok_res["status"] == "ok"
    st2 = schema.status_summary(con)["sources"]["who_don"]
    assert st2["consecutive_failures"] == 0
    assert st2["last_error"] is None
    con.close()
