"""Comprehensive offline tests for Milestones B, C, and D (story-aware briefings & connected events)."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parent.parent
DASH = ROOT / "dashboard"
for _p in (str(ROOT), str(DASH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pipeline import graph_derive, graph_schema, story_memory as sm  # noqa: E402
import event_context as ec  # noqa: E402
import story_context as sc  # noqa: E402


# ---------------------------------------------------------------------------
# Milestone B — Publication history, cutoff freeze, syndication, negative controls
# ---------------------------------------------------------------------------
def test_edition_history_survives_replace_graph_and_is_idempotent(tmp_path):
    # Populate story_memory.db with a published edition
    scon = sm.connect(tmp_path)
    sm.create(scon)
    ek1 = sm.index_edition(
        scon,
        product="daily",
        view_id="_all",
        generated_at="2026-12-25 02:00:00",
        briefing_text="## Global News — Daily Recap, 2026-12-24\n\n- **Zelenskyy proposes two-week ceasefire** — Zelenskyy called for a two-week ceasefire[1].",
        sources=[{
            "n": 1,
            "chosen": True,
            "cluster_id": "cfdcf61e41fc5ea5",
            "title": "Zelenskyy calls for two-week Christmas ceasefire in Ukraine",
            "outlet": "Reuters",
            "link": "https://www.reuters.com/world/ukraine-ceasefire?utm_source=x",
            "event_date": "2026-12-24",
            "first_seen": "20261224090000",
        }],
        recap_date="2026-12-24",
    )
    # Re-indexing the identical edition is strictly idempotent
    ek2 = sm.index_edition(
        scon,
        product="daily",
        view_id="",
        generated_at="2026-12-25 02:00:00",
        briefing_text="## Global News — Daily Recap, 2026-12-24\n\n- **Zelenskyy proposes two-week ceasefire** — Zelenskyy called for a two-week ceasefire[1].",
        sources=[{
            "n": 1,
            "chosen": True,
            "cluster_id": "cfdcf61e41fc5ea5",
            "title": "Zelenskyy calls for two-week Christmas ceasefire in Ukraine",
            "outlet": "Reuters",
            "link": "https://www.reuters.com/world/ukraine-ceasefire?utm_source=y",
            "event_date": "2026-12-24",
        }],
        recap_date="2026-12-24",
    )
    assert ek1 == ek2
    assert scon.execute("SELECT count(*) FROM editions").fetchone()[0] == 1
    assert scon.execute("SELECT canonical_view FROM editions").fetchone()[0] == "global"
    assert scon.execute("SELECT status FROM published_claims").fetchone()[0] == "cited"
    scon.close()

    # Running graph_schema.replace_graph on knowledge_graph.db must NEVER touch story_memory.db
    gcon = graph_schema.connect(tmp_path)
    graph_schema.create(gcon)
    graph_schema.replace_graph(
        gcon,
        nodes=[{
            "node_id": "pr:who_don:1", "kind": "primary_record", "subtype": "who_don",
            "title": "WHO alert", "source_label": "WHO", "valid_at": "2026-12-24T00:00:00Z",
        }],
        edges=[], storylines=[], members=[], elapsed_s=0.1,
    )
    gcon.close()

    # Missing public_feeds.db must NOT overwrite an existing valid knowledge_graph.db with empty
    res = graph_derive.build_graph(tmp_path, days=7, use_llm=False)
    assert res.get("skipped_empty") is True
    gcon2 = graph_schema.connect(tmp_path, read_only=True)
    assert gcon2.execute("SELECT count(*) FROM nodes").fetchone()[0] == 1
    gcon2.close()

    scon2 = sm.connect(tmp_path, read_only=True)
    assert scon2.execute("SELECT count(*) FROM editions").fetchone()[0] == 1
    assert scon2.execute("SELECT count(*) FROM published_claims").fetchone()[0] == 1
    scon2.close()


def test_cutoff_freeze_prevents_lookahead_and_handles_kyiv_ceasefire_example(tmp_path):
    scon = sm.connect(tmp_path)
    sm.create(scon)
    # Dec 24 proposal (before cutoff)
    sm.index_edition(
        scon,
        product="daily",
        view_id="global",
        generated_at="2026-12-25 02:00:00",
        briefing_text="- **Zelenskyy proposes two-week ceasefire** — Zelenskyy called for a two-week ceasefire[1].",
        sources=[{
            "n": 1, "chosen": True, "cluster_id": "cfdcf61e41fc5ea5",
            "title": "Zelenskyy proposes two-week Christmas ceasefire across Kyiv front",
            "outlet": "Reuters", "link": "https://reuters.com/ukraine-ceasefire-proposal",
            "event_date": "2026-12-24",
        }],
        recap_date="2026-12-24",
    )
    # Dec 25 truce observation (before Dec 26 cutoff)
    sm.index_edition(
        scon,
        product="daily",
        view_id="global",
        generated_at="2026-12-26 02:00:00",
        briefing_text="- **Sides trade accusations over Christmas truce** — Both sides accused each other during the two-day Christmas truce[1].",
        sources=[{
            "n": 1, "chosen": True, "cluster_id": "cbc9e66769b7e718",
            "title": "Ukraine and Russia trade accusations over two-day Christmas truce in Kyiv",
            "outlet": "AP", "link": "https://apnews.com/ukraine-christmas-truce",
            "event_date": "2026-12-25",
        }],
        recap_date="2026-12-25",
    )
    # Future Dec 27 edition (MUST NOT leak into Dec 26 cutoff!)
    sm.index_edition(
        scon,
        product="now",
        view_id="global",
        generated_at="2026-12-27 06:00:00",
        briefing_text="- **Future Kyiv summit** — Future development after cutoff[1].",
        sources=[{
            "n": 1, "chosen": True, "cluster_id": "c999999999999999",
            "title": "Future Kyiv ceasefire summit planned after Christmas truce",
            "outlet": "BBC", "link": "https://bbc.co.uk/future-kyiv",
            "event_date": "2026-12-27",
        }],
    )
    scon.close()

    story = {
        "n": 1,
        "cluster_id": "ceb99b0e9239fb57",
        "title": "Georgia Today reports Kyiv strike after two-day Christmas truce expired",
        "description": "Strike hit Kyiv after the Christmas truce ended.",
        "outlet": "Georgia Today",
        "link": "https://georgiatoday.ge/kyiv-strike-after-truce",
    }
    retrieved = sm.retrieve_for_stories(
        tmp_path,
        [story],
        cutoff_at=datetime(2026, 12, 26, 12, 0, 0),
        is_live_target=lambda cid: cid in {"cfdcf61e41fc5ea5", "cbc9e66769b7e718", "c999999999999999"},
    )
    accepted = retrieved[1]["accepted"]
    dst_ids = {a["dst_cluster_id"] for a in accepted}
    assert "cfdcf61e41fc5ea5" in dst_ids
    assert "cbc9e66769b7e718" in dst_ids
    assert "c999999999999999" not in dst_ids, "future edition leaked past cutoff"


def test_negative_controls_and_syndication_collapse(tmp_path):
    ref_now = datetime(2026, 12, 26, 12, 0, 0)

    # 1. Six syndicated chip-export intent-to-sign wire copies collapse to 1 family & reject as repeat
    scon = sm.connect(tmp_path)
    sm.create(scon)
    for i in range(6):
        sm.index_edition(
            scon,
            product="now",
            view_id="ai-regulation" if i == 0 else "global",
            generated_at=f"2026-12-25 0{i+1}:15:00",
            briefing_text="- **Trump intends to sign chip export bill** — President plans to sign AI chip export bill[1].",
            sources=[{
                "n": 1, "chosen": True, "cluster_id": f"c11111111111110{i}",
                "title": "Trump intends to sign AI chip export control bill passed by House",
                "outlet": "Reuters",
                "link": f"https://reuters.com/tech/chip-export-bill?utm_source=s{i}",
                "event_date": "2026-12-25",
            }],
        )
    scon.close()

    chip_story = {
        "n": 1,
        "cluster_id": "c222222222222222",
        "title": "Trump plans to sign House AI chip export control bill",
        "outlet": "Reuters",
        "link": "https://reuters.com/tech/chip-export-bill",
    }
    chip_ret = sm.retrieve_for_stories(tmp_path, [chip_story], cutoff_at=ref_now)
    assert chip_ret[1]["accepted"] == []
    assert chip_ret[1]["candidate_count"] == 1, "6 wire copies must collapse into 1 family"
    assert chip_ret[1]["rejected"][0]["relation"] == "repeat"

    # 2. Ebola: WHO warning accepted as related_background; Kenya declaration rejected as incompatible geography
    who_prior = {
        "cluster_id": "ce46a7329bd0cc99",
        "headline": "WHO warns of Ebola resurgence risks across Central Africa and DR Congo",
        "excerpt": "WHO issued regional Ebola surveillance warning for DR Congo.",
        "status": "cited",
        "edition_at": "2026-12-23 12:00:00",
        "event_time": "2026-12-23",
        "state_label": "reported",
    }
    kenya_prior = {
        "cluster_id": "c115a1c9b3b5b038",
        "headline": "Kenya declares end of localized viral fever alert in Nairobi",
        "excerpt": "Kenya health officials closed the Nairobi alert.",
        "status": "cited",
        "edition_at": "2026-12-24 12:00:00",
        "event_time": "2026-12-24",
        "state_label": "expired",
    }
    drc_ebola = {
        "cluster_id": "c333333333333333",
        "title": "DR Congo Ebola toll surpasses 7,000 deaths amid renewed surveillance",
        "description": "Health ministry in DR Congo reported over 7,000 Ebola deaths.",
        "outlet": "AFP",
        "link": "https://afp.com/drc-ebola-7000",
    }
    v_who = sm.classify_prior_candidate(drc_ebola, who_prior, ref_now=ref_now)
    assert v_who["decision"] == "accepted"
    assert v_who["relation"] == "related_background"
    v_kenya = sm.classify_prior_candidate(drc_ebola, kenya_prior, ref_now=ref_now)
    assert v_kenya["decision"] == "rejected"
    assert v_kenya["rejection_reason"] == "incompatible_geography_or_scope"

    # 3. NY bill S10462 with incompatible official title -> rejected
    v_bill = sm.classify_prior_candidate(
        {"cluster_id": "caaaaaaaa1111111", "title": "New York bill S10462 targets automated drone delivery zoning"},
        {"cluster_id": "cbbbbbbbb2222222", "headline": "Bill S10462 advances municipal sewer tax rebate schedule",
         "status": "selected", "edition_at": "2026-12-22 10:00:00"},
        ref_now=ref_now,
    )
    assert v_bill["decision"] == "rejected"
    assert v_bill["rejection_reason"] == "identifier_title_or_authority_mismatch"

    # 4. Same manufacturer, different FDA actions -> rejected
    v_fda = sm.classify_prior_candidate(
        {"cluster_id": "caaaaaaaa1111112", "title": "FDA clears Medtronic cardiac pacemaker firmware update"},
        {"cluster_id": "cbbbbbbbb2222223", "headline": "FDA recalls Medtronic insulin infusion pump tubing lot",
         "status": "selected", "edition_at": "2026-12-23 10:00:00"},
        ref_now=ref_now,
    )
    assert v_fda["decision"] == "rejected"
    assert v_fda["rejection_reason"] == "same_manufacturer_or_generic_fda_action"

    # 5. Old 2022/2023 Radar article -> rejected
    v_old = sm.classify_prior_candidate(
        {"cluster_id": "caaaaaaaa1111113", "title": "WHO reviews Ebola vaccine stockpile in DR Congo"},
        {"cluster_id": "cbbbbbbbb2222224", "headline": "2022 WHO Ebola vaccine stockpile report in DR Congo",
         "status": "selected", "edition_at": "2026-12-23 10:00:00"},
        ref_now=ref_now,
    )
    assert v_old["decision"] == "rejected"
    assert v_old["rejection_reason"] == "stale_dated_article"

    # 6. Generic "outbreak" overlap only -> rejected
    v_gen = sm.classify_prior_candidate(
        {"cluster_id": "caaaaaaaa1111114", "title": "Health officials monitor seasonal norovirus outbreak"},
        {"cluster_id": "cbbbbbbbb2222225", "headline": "Officials warn of poultry flu outbreak in farms",
         "status": "selected", "edition_at": "2026-12-24 10:00:00"},
        ref_now=ref_now,
    )
    assert v_gen["decision"] == "rejected"

    # 7. Self-link and expired target -> rejected
    v_self = sm.classify_prior_candidate(
        {"cluster_id": "caaaaaaaa1111115", "title": "Zelenskyy Kyiv ceasefire"},
        {"cluster_id": "caaaaaaaa1111115", "headline": "Zelenskyy Kyiv ceasefire", "status": "cited", "edition_at": "2026-12-24 10:00:00"},
        ref_now=ref_now,
    )
    assert v_self["decision"] == "rejected" and v_self["rejection_reason"] == "self_link_same_cluster"

    v_dead = sm.classify_prior_candidate(
        drc_ebola, who_prior, ref_now=ref_now, is_live_target=lambda _cid: False,
    )
    assert v_dead["decision"] == "rejected" and v_dead["rejection_reason"] == "target_event_expired_or_missing"

    # 8. Multi-story big_picture paragraph must NOT cross-contaminate Serbia election with Zelenskyy ceasefire
    scon2 = sm.connect(tmp_path)
    sm.create(scon2)
    sm.index_edition(
        scon2,
        product="now",
        view_id="global",
        generated_at="2026-12-25 18:00:00",
        briefing_text=(
            "## Global News — Now\n\n"
            "Zelenskyy called for a ceasefire while Serbia prepares for an election with Vucic boycott [1][2].\n\n"
            "**What matters now**\n\n"
            "- **Zelenskyy calls for ceasefire** — Zelenskyy proposed a two-week Christmas ceasefire [1].\n"
            "- **Serbia prepares election** — Three candidates compete as Vucic calls for boycott [2].\n"
        ),
        sources=[
            {"n": 1, "chosen": True, "cluster_id": "cfdcf61e41fc5ea5",
             "title": "Zelenskyy calls for two-week Christmas ceasefire between Russia and Ukraine",
             "outlet": "Reuters", "link": "https://reuters.com/ukraine-ceasefire-2"},
            {"n": 2, "chosen": True, "cluster_id": None,
             "title": "Serbia to elect a new president on Sunday as Vucic calls for boycott",
             "outlet": "Albeu", "link": "https://albeu.com/serbia-election"},
        ],
    )
    scon2.close()
    serbia_story = {
        "n": 28, "cluster_id": None,
        "title": "Serbia to elect a new president on Sunday as three candidates compete and Vucic calls for boycott",
        "outlet": "Albeu", "link": "https://albeu.com/serbia-election-2",
    }
    serbia_ret = sm.retrieve_for_stories(tmp_path, [serbia_story], cutoff_at=ref_now)
    assert serbia_ret[28]["accepted"] == [], f"Serbia must never match Zelenskyy ceasefire: {serbia_ret[28]}"

    # 10. Geo-only overlap (SpaceX Starlink in Ukraine vs Christmas ceasefire in Ukraine) -> rejected!
    v_geo_only = sm.classify_prior_candidate(
        {"cluster_id": "ceb99b0e9239fb57", "title": "Russia and Ukraine swap accusations over Christmas ceasefire"},
        {"cluster_id": "c6cdfac6aa25affd", "headline": "Musk's SpaceX says it restricted satellite speeds in Ukraine over drone use",
         "status": "cited", "edition_at": "2026-12-26 06:00:00"},
        ref_now=ref_now,
    )
    assert v_geo_only["decision"] == "rejected"
    assert v_geo_only["rejection_reason"] == "geo_only_no_shared_subject"

    # 11. Outlet chrome suffix (" | Arkansas Democrat Gazette") must NOT create false links
    v_outlet = sm.classify_prior_candidate(
        {"cluster_id": "caaaaaaaa1111119", "title": "FDA OKs trial of bleach cancer treatment | Arkansas Democrat Gazette"},
        {"cluster_id": "c3269ec8d1872eac", "headline": "US stocks rise, closing a 2nd-straight winning week | Arkansas Democrat Gazette",
         "status": "cited", "edition_at": "2026-12-26 02:00:00"},
        ref_now=ref_now,
    )
    assert v_outlet["decision"] == "rejected"

    # 9. Clean anchor trim drops dangling prepositions ("between…")
    trimmed = sm._sanitize_anchor_title(
        "Zelenskyy calls for two-week Christmas ceasefire between Russia and Ukraine", max_len=62
    )
    assert not trimmed.endswith("between…")
    assert trimmed == "Zelenskyy calls for two-week Christmas ceasefire…"


# ---------------------------------------------------------------------------
# Milestone C — Shadow/On/Off modes, digest check, validator, SSR/JS parity
# ---------------------------------------------------------------------------
def test_story_context_shadow_on_off_and_validation(tmp_path, monkeypatch):
    scon = sm.connect(tmp_path)
    sm.create(scon)
    sm.index_edition(
        scon,
        product="daily",
        view_id="global",
        generated_at="2026-12-25 02:00:00",
        briefing_text="- **Zelenskyy proposes two-week ceasefire** — Zelenskyy called for a two-week ceasefire[1].",
        sources=[{
            "n": 1, "chosen": True, "cluster_id": "cfdcf61e41fc5ea5",
            "title": "Zelenskyy proposes two-week Christmas ceasefire across Kyiv front",
            "outlet": "Reuters", "link": "https://reuters.com/ukraine-ceasefire",
            "event_date": "2026-12-24",
        }],
        recap_date="2026-12-24",
    )
    scon.close()

    baseline = (
        "## Global News — Now\n\n"
        "Georgia Today reported a strike on Kyiv after the Christmas truce ended [1].\n\n"
        "**What matters now**\n\n"
        "- **Kyiv strike reported after Christmas truce ends** — [ONGOING · SINCE DEC 24] "
        "Georgia Today reported a strike in Kyiv after the two-day truce expired [1].\n\n"
        "- **Unrelated municipal library reopens** — [NEW] "
        "Local residents attended the ribbon cutting for the renovated library [2].\n\n"
        "**What changed since the previous briefing**\n\n"
        "Nothing material changed.\n"
    )
    selected = [
        {
            "n": 1, "cluster_id": "ceb99b0e9239fb57",
            "title": "Georgia Today reports Kyiv strike after two-day Christmas truce expired",
            "description": "Strike reported in Kyiv after truce ended.",
            "outlet": "Georgia Today", "link": "https://georgiatoday.ge/kyiv-strike",
        },
        {
            "n": 2, "cluster_id": "c777777777777777",
            "title": "Renovated municipal library reopens after winter repairs",
            "description": "Local community library reopened.",
            "outlet": "Local Times", "link": "https://local.test/library",
        },
    ]

    # 1. Shadow mode builds sidecar but resolve_now_briefing serves plain baseline
    monkeypatch.setenv("GDELT_STORY_CONTEXT_MODE", "shadow")
    monkeypatch.setenv("GDELT_STORY_CONTEXT_VIEWS", "global,public-health")
    res = sc.enrich_now_edition(
        tmp_path,
        view_id="",
        baseline_briefing=baseline,
        selected=selected,
        generated_at="2026-12-26 12:00:00",
        cutoff_at=datetime(2026, 12, 26, 12, 0, 0),
        mode="shadow",
        is_live_target=lambda cid: cid == "cfdcf61e41fc5ea5",
    )
    assert res["enriched_briefing"] is not None
    assert "/event/cfdcf61e41fc5ea5" in res["enriched_briefing"]
    assert res["diagnostics"]["stories_enriched"] == 1  # unrelated story #2 abstained!
    assert res["diagnostics"]["reader_links"] == 1
    assert "Local residents attended the ribbon cutting for the renovated library [2]." in res["enriched_briefing"]

    served_shadow, links_shadow = sc.resolve_now_briefing(tmp_path, "", baseline)
    assert served_shadow == baseline and links_shadow == []

    # 2. On mode serves enriched prose for matching digest + enabled view only
    monkeypatch.setenv("GDELT_STORY_CONTEXT_MODE", "on")
    served_on, links_on = sc.resolve_now_briefing(tmp_path, "", baseline)
    assert served_on == res["enriched_briefing"]
    assert len(links_on) == 1

    # Wrong edition digest (modified baseline text) MUST NOT mix stale links!
    served_mismatch, links_mismatch = sc.resolve_now_briefing(tmp_path, "", baseline + "\nExtra line.")
    assert served_mismatch == baseline + "\nExtra line." and links_mismatch == []

    # Non-pilot view stays untouched even in on mode
    served_other, _ = sc.resolve_now_briefing(tmp_path, "semiconductors", baseline)
    assert served_other == baseline

    # Instant rollback: flipping mode to off immediately serves plain baseline
    monkeypatch.setenv("GDELT_STORY_CONTEXT_MODE", "off")
    served_off, _ = sc.resolve_now_briefing(tmp_path, "", baseline)
    assert served_off == baseline

    # 3. Strict validator rejects hostile URLs, HTML, invented citations, status shifts, invented deltas
    allowed = [{"cluster_id": "cfdcf61e41fc5ea5", "anchor_text": "ceasefire proposal", "prior_date": "2026-12-24"}]
    for bad, expected_err in [
        ("See https://evil.test and [ceasefire proposal](/event/cfdcf61e41fc5ea5).", "raw_url_forbidden"),
        ("<b>Bad</b> [ceasefire proposal](/event/cfdcf61e41fc5ea5).", "raw_html_forbidden"),
        ("Earlier [ceasefire proposal](/event/cfdcf61e41fc5ea5) [9].", "invented_citation_marker"),
        ("See [fake](/event/c000000000000000).", "unapproved_cluster_id:c000000000000000"),
        ("The strike breached the truce after [ceasefire proposal](/event/cfdcf61e41fc5ea5).", "unsupported_breach_claim"),
        ("Deaths rose by 41 since [ceasefire proposal](/event/cfdcf61e41fc5ea5).", "unsupported_number:41"),
    ]:
        ok, err = sc.validate_context_sentence(bad, selected[0], allowed)
        assert ok is False and err == expected_err

    # 4. Mock LLM rewrite falls back cleanly to deterministic when model violates guardrails
    def hostile_chat(prompt, max_tokens, temperature):
        return json.dumps([{"id": 1, "sentence": "The strike breached the truce {{E1}} <script>alert(1)</script>."}]), {
            "prompt_tokens": 120, "completion_tokens": 30
        }

    res_llm = sc.enrich_now_edition(
        tmp_path,
        view_id="",
        baseline_briefing=baseline,
        selected=selected,
        generated_at="2026-12-26 12:05:00",
        cutoff_at=datetime(2026, 12, 26, 12, 5, 0),
        mode="shadow",
        is_live_target=lambda cid: cid == "cfdcf61e41fc5ea5",
        chat=hostile_chat,
        use_llm_rewrite=True,
    )
    assert "<script>" not in (res_llm["enriched_briefing"] or "")
    assert res_llm["diagnostics"]["validation_fallbacks"][0]["source"] == "llm"
    assert "/event/cfdcf61e41fc5ea5" in res_llm["enriched_briefing"]


def test_python_ssr_and_js_markdown_render_enriched_links_identically(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for SSR/JS parity test")

    os.environ.setdefault("GDELT_DATA_DIR", str(tmp_path))
    from routes import pages

    md = (
        "## Global News — Now\n\n"
        "São Paulo — Zürich chip talks advanced [1][2].\n\n"
        "**What matters now**\n\n"
        "- **Kyiv strike reported after truce ends** — [ONGOING · SINCE DEC 24] "
        "Georgia Today reported the Kyiv strike after the truce ended[1]. "
        "Earlier coverage includes [Zelenskyy proposes two-week ceasefire](/event/cfdcf61e41fc5ea5) (Dec 24) "
        "and [Ukraine & Russia trade accusations](/event/cbc9e66769b7e718) (Dec 25).\n"
    )
    sources = [
        {
            "n": 1, "title": "Kyiv strike", "outlet": "Georgia Today",
            "link": "https://georgiatoday.ge/kyiv-strike",
            "event_url": "/event/ceb99b0e9239fb57", "n_sources": 3,
            "first_seen": "20261224080000", "temporal_tooltip": "Ongoing event since Dec 24.",
        },
        {
            "n": 2, "title": "Chip talks", "outlet": "Reuters",
            "link": "https://reuters.com/chip-talks", "n_sources": 2,
        },
    ]

    py_html = pages._render_briefing_markdown(md, sources)
    assert '<a href="/event/cfdcf61e41fc5ea5">Zelenskyy proposes two-week ceasefire</a>' in py_html
    assert '<a href="/event/cbc9e66769b7e718">Ukraine &amp; Russia trade accusations</a>' in py_html
    assert '<a class="temporal-badge tb-ongoing" href="/event/ceb99b0e9239fb57"' in py_html
    assert '<sup class="cite"><a href="https://georgiatoday.ge/kyiv-strike"' in py_html
    assert "<a " in py_html and "</a></a>" not in py_html

    # Plain-text stripping for RSS/social leaves zero markdown links or HTML
    plain = sc.strip_internal_links(md)
    assert "/event/" not in plain
    assert "Zelenskyy proposes two-week ceasefire" in plain

    # Compare directly against dashboard/static/js/markdown.js renderMd + linkifyCitations
    md_js = (DASH / "static" / "js" / "markdown.js").read_text(encoding="utf-8")
    cut = md_js.index("// AI Briefing — streams")
    runner = (
        md_js[:cut]
        + "\nconst md = process.argv[1]; const src = JSON.parse(process.argv[2]);\n"
        + "process.stdout.write(linkifyCitations(renderMd(md), src));\n"
    )
    js_html = subprocess.check_output([node, "-e", runner, md, json.dumps(sources)], text=True)
    assert py_html == js_html, f"SSR/JS mismatch:\nPY: {py_html}\nJS: {js_html}"


# ---------------------------------------------------------------------------
# Milestone D — Connected /event/<cluster_id> pages
# ---------------------------------------------------------------------------
def test_event_detail_related_events_bidirectional_verified_and_missing_db_safe(tmp_path, monkeypatch):
    # Create synthetic DuckDB with two live clusters (and one absent dead cluster)
    duck_path = tmp_path / "gdelt.duckdb"
    dcon = duckdb.connect(str(duck_path))
    dcon.execute("""
        CREATE TABLE clusters (
            cluster_id VARCHAR, rep_url VARCHAR, title VARCHAR, image VARCHAR,
            size INTEGER, first_seen BIGINT, latest_seen BIGINT, members_json VARCHAR
        )
    """)
    m1 = json.dumps([{"url": "https://georgiatoday.ge/kyiv", "title": "Kyiv strike", "outlet": "Georgia Today", "crawled_at": 20261226100000}])
    m2 = json.dumps([{"url": "https://reuters.com/ceasefire", "title": "Two-week ceasefire proposal", "outlet": "Reuters", "crawled_at": 20261224090000}])
    dcon.execute("INSERT INTO clusters VALUES (?, ?, ?, NULL, 3, 20261224080000, 20261226100000, ?)",
                 ["ceb99b0e9239fb57", "https://georgiatoday.ge/kyiv", "Kyiv strike reported after Christmas truce", m1])
    dcon.execute("INSERT INTO clusters VALUES (?, ?, ?, NULL, 5, 20261224090000, 20261224180000, ?)",
                 ["cfdcf61e41fc5ea5", "https://reuters.com/ceasefire", "Zelenskyy proposes two-week ceasefire", m2])

    # 1. Missing story_memory.db returns [] gracefully (no crash)
    assert ec.load_related_events(tmp_path, "ceb99b0e9239fb57", duckdb_con=dcon) == []

    # 2. Persist accepted edge + repeat edge + dead target edge
    sm.persist_connections(
        tmp_path,
        [
            {
                "src_cluster_id": "ceb99b0e9239fb57",
                "dst_cluster_id": "cfdcf61e41fc5ea5",
                "relation": "changed_action",
                "direction": "prior_to_current",
                "forward_label": "Earlier proposal",
                "reverse_label": "Subsequent development",
                "dst_title": "Zelenskyy proposes two-week ceasefire",
                "dst_date": "2026-12-24",
                "decision": "accepted",
                "basis": "test",
            },
            {
                "src_cluster_id": "ceb99b0e9239fb57",
                "dst_cluster_id": "cdead00000000000",
                "relation": "related_background",
                "direction": "prior_to_current",
                "forward_label": "Dead target",
                "reverse_label": "Dead target",
                "dst_title": "Expired cluster",
                "dst_date": "2026-12-20",
                "decision": "accepted",
                "basis": "test",
            },
            {
                "src_cluster_id": "ceb99b0e9239fb57",
                "dst_cluster_id": "cfdcf61e41fc5ea5",
                "relation": "repeat",
                "direction": "prior_to_current",
                "forward_label": "Repeat",
                "reverse_label": "Repeat",
                "dst_title": "Duplicate",
                "dst_date": "2026-12-24",
                "decision": "accepted",
                "basis": "test",
            },
        ],
        src_title_by_cid={"ceb99b0e9239fb57": "Kyiv strike reported after Christmas truce"},
        src_date_by_cid={"ceb99b0e9239fb57": "2026-12-26"},
        reference_version="test-ref-1",
    )

    # Forward direction (from Kyiv strike -> ceasefire proposal)
    fwd = ec.load_related_events(tmp_path, "ceb99b0e9239fb57", duckdb_con=dcon, from_view="public-health")
    assert len(fwd) == 1  # dead target & repeat suppressed
    assert fwd[0]["cluster_id"] == "cfdcf61e41fc5ea5"
    assert fwd[0]["relation_label"] == "Earlier proposal"
    assert fwd[0]["href"] == "/event/cfdcf61e41fc5ea5?from=public-health"
    assert fwd[0]["date_fmt"] == "Dec 24, 2026"

    # Reverse direction (from ceasefire proposal -> Kyiv strike)
    rev = ec.load_related_events(tmp_path, "cfdcf61e41fc5ea5", duckdb_con=dcon, from_view="public-health")
    assert len(rev) == 1
    assert rev[0]["cluster_id"] == "ceb99b0e9239fb57"
    assert rev[0]["relation_label"] == "Subsequent development"
    assert rev[0]["href"] == "/event/ceb99b0e9239fb57?from=public-health"
    assert rev[0]["date_fmt"] == "Dec 26, 2026"
    dcon.close()

    # Render through Flask /event/<cluster_id> route end-to-end
    from flask import Flask
    from routes import pages
    import _paths

    monkeypatch.setattr(_paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(pages, "get_db", lambda: duckdb.connect(str(duck_path), read_only=True))
    app = Flask(__name__, template_folder=str(DASH / "templates"))
    app.register_blueprint(pages.bp)
    with app.test_client() as client:
        resp = client.get("/event/ceb99b0e9239fb57?from=public-health")
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert "Related events" in body
        assert "Earlier proposal" in body
        assert 'href="/event/cfdcf61e41fc5ea5?from=public-health"' in body
        assert "Back to Public Health" in body

        # Follow the related link to the reverse page
        resp2 = client.get("/event/cfdcf61e41fc5ea5?from=public-health")
        assert resp2.status_code == 200
        body2 = resp2.get_data(as_text=True)
        assert "Related events" in body2
        assert "Subsequent development" in body2
        assert 'href="/event/ceb99b0e9239fb57?from=public-health"' in body2
        assert "Back to Public Health" in body2


def test_roundup_cleanup_demotes_digests_in_rep_score_timeline_and_display():
    from pipeline import build_clusters, event_timeline as et

    roundup = {
        "title": "Holiday travel faces major chaos. And, temporary ceasefire begins in Ukraine, Russia",
        "url": "https://www.wknofm.org/up-first-npr/2026-12-24/holiday-travel-faces-major-chaos",
        "domain": "wknofm.org",
        "outlet": "WKNO FM",
        "image": "https://img.test/x.jpg",
        "desclen": 280,
        "crawled_at": 20261224120100,
    }
    single = {
        "title": "Russia and Ukraine accuse each other of violating Christmas ceasefire",
        "url": "https://www.wgal.com/article/us-brokered-christmas-truce/74789044",
        "domain": "wgal.com",
        "outlet": "WGAL",
        "image": None,
        "desclen": 90,
        "crawled_at": 20261224144600,
    }
    assert ec.is_roundup_article(roundup["title"], roundup["url"]) is True
    assert ec.is_roundup_article(single["title"], single["url"]) is False
    # Single-topic article must beat higher-desclen/image roundup in cluster rep_score
    assert build_clusters.rep_score(single) > build_clusters.rep_score(roundup)
    # Display title fallback replaces roundup title with clean single-topic headline
    assert ec.pick_display_title(roundup["title"], [roundup, single]) == single["title"]
    assert ec.pick_display_title(
        roundup["title"], [roundup], briefing_ctx={"headline": "Russia, Ukraine blame each other for ceasefire violations"}
    ) == "Russia, Ukraine blame each other for ceasefire violations"
    # Tier 1 extractive sequence skips roundup when single-topic article exists
    seq = et.build_extractive_sequence([{"date_iso": "2026-12-24", "articles": [roundup, single]}])
    assert "Holiday travel" not in seq["2026-12-24"]["summary"]
    assert "ceasefire" in seq["2026-12-24"]["summary"].lower()
