"""Build the derived SQLite knowledge graph (data/knowledge_graph.db).

Fuses immutable primary records (data/public_feeds.db) with recent GDELT press
clusters and articles (data/gdelt.duckdb, opened read-only and closed BEFORE
any HTTP calls) using three progressively stronger tiers:

  * Tier 1 (Deterministic, confidence=100, $0): exact CVE joins between
    CISA KEV, GHSA, and real GDELT press (excluding securityfocus.com stubs).
  * Tier 2a (Local GPU, $0): topic-scoped cosine similarity via Ollama
    nomic-embed-text:v1.5 (candidate floor cos >= 0.68).
  * Tier 2b (Optional batched LLM edge verifier, ~$0.0005/run): ONE batched
    call to the existing briefing gateway alias (Venice Private gpt-oss-120b)
    verifying whether each candidate semantic pair genuinely refers to the same
    event/outbreak/rule/flaw and classifying the edge relation. With --no-llm,
    accepts only high-precision pairs (cos >= 0.78).

Outputs Two-Track Storyline Dossiers (converged Primary+Press timelines and
high-signal Uncovered Primary Actions) into data/knowledge_graph.db.

Usage:
    python pipeline/graph_derive.py --days 14
    python pipeline/graph_derive.py --days 14 --no-llm
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import duckdb

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "dashboard") not in sys.path:
    sys.path.insert(0, str(REPO / "dashboard"))

from pipeline import graph_schema as gs  # noqa: E402
from pipeline import public_feeds_schema as pfs  # noqa: E402

log = logging.getLogger("gdelt.graph_derive")

OLLAMA_URL = os.environ.get("GDELT_OLLAMA_EMBED_URL", "http://localhost:11434/api/embed")
EMBED_MODEL = "nomic-embed-text:v1.5"
CANDIDATE_COS_MIN = 0.68
NO_LLM_COS_MIN = 0.78
MAX_UNCOVERED_PRIMARY = 18

VIEW_TO_CAT = {
    "semiconductors": "semiconductors",
    "supply-chain-alerts": "supply_chain",
    "cyber-attacks": "cyber_attacks",
    "oss-vulnerabilities": "oss_vulnerabilities",
    "public-health": "public_health",
    "fda-agency": "fda_agency",
    "medical-devices": "medical_devices",
    "energy-climate": "energy_climate",
    "ai-regulation": "ai_regulation",
}

STUB_DOMAINS = frozenset({"securityfocus.com"})


def parse_dt(value) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if re.fullmatch(r"\d{14}", s):
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def embed_texts(texts: list[str], *, ollama_url: str = OLLAMA_URL) -> list[list[float]]:
    if not texts:
        return []
    out: list[list[float]] = []
    for i in range(0, len(texts), 64):
        payload = json.dumps({"model": EMBED_MODEL, "input": texts[i: i + 64]}).encode("utf-8")
        req = urllib.request.Request(
            ollama_url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            vecs = json.loads(resp.read().decode("utf-8")).get("embeddings") or []
        for v in vecs:
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
    return out


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _edge_id(src: str, dst: str, relation: str) -> str:
    return "e_" + hashlib.sha256(f"{src}|{dst}|{relation}".encode("utf-8")).hexdigest()[:16]


def _storyline_id(seed: str) -> str:
    return "st_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:14]


def _load_primaries(data_dir: Path, cutoff_date: str) -> list[dict]:
    p_path = pfs.db_path(data_dir)
    if not p_path.exists():
        return []
    con = pfs.connect(data_dir, read_only=True)
    try:
        rows = con.execute(
            """
            SELECT source, source_label, external_id, title, summary, url,
                   published_at, updated_at, first_seen_at, item_type, severity,
                   agency_or_vendor, cve_id, topics_json, raw_json
            FROM feed_items
            WHERE published_at >= ?
              AND (
                  source IN ('who_don', 'cdc_han', 'cisa_kev')
                  OR (source = 'federal_register' AND (
                      item_type IN ('Rule', 'Proposed Rule', 'Presidential Document')
                      OR agency_or_vendor LIKE '%Industry and Security%'
                      OR agency_or_vendor LIKE '%Trade Representative%'
                      OR title LIKE '%Guidance for Industry%'
                  ))
                  OR (source = 'ghsa' AND severity = 'critical')
              )
            ORDER BY published_at DESC
            LIMIT 120
            """,
            (cutoff_date,),
        ).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        d = dict(r)
        d["topics"] = json.loads(d.pop("topics_json") or "[]")
        d["raw"] = json.loads(d.pop("raw_json") or "{}")
        d["node_id"] = f"pr:{d['source']}:{d['external_id']}"
        out.append(d)
    return out


def _load_gdelt_snapshot(
    source_dir: Path, days: int, cve_set: set[str], *, temp_dir: Path | None = None
) -> tuple[dict, dict, list[dict]]:
    """Read recent topic clusters + exact CVE GAL rows, then close DuckDB immediately."""
    duck_path = source_dir / "gdelt.duckdb"
    if not duck_path.exists():
        return {}, {}, []
    cutoff_int = int((datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y%m%d%H%M%S"))
    con = duckdb.connect(str(duck_path), read_only=True)
    try:
        spill_dir = temp_dir or (source_dir / "duckdb_tmp")
        spill_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = str(spill_dir).replace("\\", "/")
        con.execute(f"SET temp_directory='{tmp_dir}'")

        # 1. Exact CVE press rows in gal_recent
        cve_rows: list[dict] = []
        if cve_set:
            raw_cve = con.execute("""
                SELECT g.url, g.crawled_at, g.domain, g.outlet_name, g.title,
                       coalesce(g.description, '') AS description,
                       regexp_extract(g.title || ' ' || coalesce(g.description, ''), '(CVE-20\\d{2}-\\d{4,7})', 1) AS cve,
                       m.cluster_id
                FROM gal_recent g
                LEFT JOIN cluster_members m ON m.article_url = g.url
                WHERE g.language = 'en'
                  AND (g.title ILIKE '%CVE-20%' OR g.description ILIKE '%CVE-20%')
            """).fetchall()
            for url, crawled, dom, outlet, title, desc, cve, cid in raw_cve:
                cve_u = (cve or "").upper()
                if cve_u in cve_set:
                    cve_rows.append({
                        "cve_id": cve_u, "url": url, "crawled_at": crawled,
                        "domain": (dom or "").lower(), "outlet": outlet or dom or "source",
                        "title": title or "", "description": desc[:320],
                        "cluster_id": cid, "is_stub": (dom or "").lower() in STUB_DOMAINS,
                    })

        # 2. Topic-tagged clusters (last `days`, size >= 2)
        cats = tuple(VIEW_TO_CAT.values())
        placeholders = ",".join("?" for _ in cats)
        cl_rows = con.execute(f"""
            SELECT DISTINCT t.category, c.cluster_id, c.title, c.size,
                   c.first_seen, c.latest_seen, c.rep_url
            FROM article_tags t
            JOIN cluster_members m ON m.article_url = t.article_id
            JOIN clusters c ON c.cluster_id = m.cluster_id
            WHERE t.source_type = 'gal'
              AND t.category IN ({placeholders})
              AND t.crawled_at >= ?
              AND c.size >= 2
              AND c.title IS NOT NULL
        """, [*cats, cutoff_int]).fetchall()

        clusters_by_cat: dict[str, set[str]] = {}
        clusters: dict[str, dict] = {}
        for cat, cid, title, size, fseen, lseen, rurl in cl_rows:
            clusters_by_cat.setdefault(cat, set()).add(cid)
            if cid not in clusters:
                clusters[cid] = {
                    "cluster_id": cid,
                    "node_id": f"cl:{cid}",
                    "title": title,
                    "size": int(size or 1),
                    "first_seen": fseen,
                    "latest_seen": lseen,
                    "rep_url": rurl,
                    "url": f"/event/{cid}",
                    "categories": [],
                }
            if cat not in clusters[cid]["categories"]:
                clusters[cid]["categories"].append(cat)
        return clusters_by_cat, clusters, cve_rows
    finally:
        # Ironclad rule: close DuckDB before Ollama or LLM network calls.
        con.close()


def verify_semantic_edges_llm(pairs: list[dict], *, chat=None) -> dict[int, dict]:
    """One batched Venice/gateway call verifying whether candidate pairs share one specific event."""
    if not pairs:
        return {}
    if chat is None:
        from briefing import _chat, _trace_generation
        chat = _chat
    else:
        _trace_generation = None

    from briefing_evidence import _json_payload

    lines = []
    for idx, p in enumerate(pairs, 1):
        pr, cl = p["primary"], p["cluster"]
        lines.append(
            f"{idx}. PRIMARY [{pr['source_label']} | {pr['published_at']}]: {pr['title']} — {(pr['summary'] or '')[:220]}\n"
            f"   PRESS CLUSTER [{str(cl['first_seen'])[:8]}..{str(cl['latest_seen'])[:8]}, n={cl['size']}]: {cl['title']} (cos={p['sim']:.3f})"
        )
    prompt = (
        "You are verifying cross-source knowledge-graph links between official primary records and news clusters.\n"
        "For EACH numbered pair below, decide whether the press cluster is genuinely about the EXACT SAME "
        "specific real-world event, outbreak, regulatory action, or vulnerability as the primary record.\n\n"
        "STRICT RULES:\n"
        "- Same broad topic or same country is NOT enough (e.g. DRC Ebola != Kenya Ebola; Nipah India != India road accidents; US MPXV != China MERS).\n"
        "- Classify each pair as one of:\n"
        "  * 'primary_source_for': same exact event/outbreak/rule/CVE, direct press coverage of it\n"
        "  * 'followup_reaction': same exact event/outbreak/rule, later reaction/response/aftermath\n"
        "  * 'unrelated': different event, different country, or coincidental topic overlap\n"
        "- Include a concise one-line rationale (<= 110 chars).\n\n"
        "PAIRS:\n" + "\n\n".join(lines) + "\n\n"
        'Return ONLY a JSON array: [{"id": 1, "relation": "primary_source_for|followup_reaction|unrelated", "confidence": 85, "rationale": "..."}]'
    )
    raw, usage = chat(prompt, max_tokens=2500, temperature=0.0, timeout=120, reasoning_effort="low")
    if _trace_generation is not None:
        _trace_generation("gdelt-kg-edge-verify", prompt, raw, usage, metadata={"pairs": len(pairs)})
    parsed = _json_payload(raw)
    if isinstance(parsed, dict):
        parsed = [parsed]
    verdicts: dict[int, dict] = {}
    for item in (parsed or []):
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        rel = (item.get("relation") or "").strip().lower()
        if rel in ("primary_source_for", "followup_reaction"):
            conf = max(60, min(98, int(item.get("confidence") or 85)))
            verdicts[pid] = {
                "relation": rel,
                "confidence": conf,
                "rationale": " ".join(str(item.get("rationale") or "").split())[:140],
            }
    return verdicts


def _lead_lag_hours(primary_dt: datetime | None, press_dt: datetime | None) -> float | None:
    """Positive = primary record appeared BEFORE press; negative = press broke first."""
    if not primary_dt or not press_dt:
        return None
    return round((press_dt - primary_dt).total_seconds() / 3600.0, 1)


def build_graph(data_dir: Path, *, days: int = 14, use_llm: bool = True,
                source_data_dir: Path | None = None,
                embed_fn: Callable[[list[str]], list[list[float]]] = embed_texts,
                verify_fn=None) -> dict:
    """Derive nodes, edges, and Two-Track Storyline Dossiers into knowledge_graph.db.

    When ``source_data_dir`` is supplied, reads ``public_feeds.db`` and ``gdelt.duckdb``
    read-only from ``source_data_dir`` while writing ONLY ``knowledge_graph.db`` (and
    DuckDB spill files) into ``data_dir``.
    """
    t0 = time.monotonic()
    src_dir = source_data_dir or data_dir
    cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

    primaries = _load_primaries(src_dir, cutoff_date)
    cve_primaries: dict[str, list[dict]] = {}
    for p in primaries:
        if p.get("cve_id"):
            cve_primaries.setdefault(p["cve_id"], []).append(p)

    # Read GDELT snapshot then close DuckDB before any network I/O
    clusters_by_cat, clusters, cve_rows = _load_gdelt_snapshot(
        src_dir, days=days, cve_set=set(cve_primaries.keys()),
        temp_dir=data_dir / "duckdb_tmp",
    )

    nodes_map: dict[str, dict] = {}
    edges_map: dict[str, dict] = {}

    def add_primary_node(pr: dict) -> str:
        nid = pr["node_id"]
        if nid not in nodes_map:
            nodes_map[nid] = {
                "node_id": nid,
                "kind": "primary_record",
                "subtype": pr["source"],
                "title": pr["title"],
                "summary": pr.get("summary") or "",
                "url": pr["url"],
                "source_label": pr["source_label"],
                "source_reliability": "A",
                "valid_at": iso_utc(parse_dt(pr.get("published_at"))),
                "latest_at": iso_utc(parse_dt(pr.get("updated_at") or pr.get("published_at"))),
                "first_seen_at": pr.get("first_seen_at") or gs.utc_now_iso(),
                "article_count": 1,
                "topics": pr.get("topics") or [],
                "meta": {
                    "external_id": pr["external_id"],
                    "item_type": pr.get("item_type"),
                    "severity": pr.get("severity"),
                    "agency_or_vendor": pr.get("agency_or_vendor"),
                    "cve_id": pr.get("cve_id"),
                },
            }
        return nid

    def add_cluster_node(cl: dict) -> str:
        nid = cl["node_id"]
        if nid not in nodes_map:
            nodes_map[nid] = {
                "node_id": nid,
                "kind": "cluster",
                "subtype": "gdelt_cluster",
                "title": cl["title"],
                "summary": "",
                "url": cl["url"],
                "source_label": "GDELT Press",
                "source_reliability": "B" if cl["size"] >= 5 else "C",
                "valid_at": iso_utc(parse_dt(cl.get("first_seen"))),
                "latest_at": iso_utc(parse_dt(cl.get("latest_seen"))),
                "article_count": cl["size"],
                "topics": cl.get("categories") or [],
                "meta": {"cluster_id": cl["cluster_id"], "rep_url": cl.get("rep_url")},
            }
        return nid

    # Track linked press nodes per primary node_id
    primary_to_press: dict[str, list[dict]] = {}
    primary_peers: dict[str, set[str]] = {}

    # ── Tier 1: Exact CVE links (confidence=100, deterministic) ──
    for cve_id, pr_list in cve_primaries.items():
        if len(pr_list) > 1:
            for i in range(len(pr_list)):
                add_primary_node(pr_list[i])
                for j in range(i + 1, len(pr_list)):
                    add_primary_node(pr_list[j])
                    a, b = pr_list[i]["node_id"], pr_list[j]["node_id"]
                    primary_peers.setdefault(a, set()).add(b)
                    primary_peers.setdefault(b, set()).add(a)
                    eid = _edge_id(a, b, "same_cve_advisory")
                    edges_map[eid] = {
                        "edge_id": eid, "src_id": a, "dst_id": b,
                        "relation": "same_cve_advisory", "confidence": 100,
                        "method": "exact_id", "rationale": f"Shared {cve_id}",
                        "valid_from": iso_utc(parse_dt(pr_list[i].get("published_at"))),
                        "prov_activity": "graph_derive:tier1_cve",
                    }

    for row in cve_rows:
        if row["is_stub"]:
            continue
        cve_id = row["cve_id"]
        pr_list = cve_primaries.get(cve_id) or []
        if not pr_list:
            continue
        if row["cluster_id"] and row["cluster_id"] in clusters:
            press_nid = add_cluster_node(clusters[row["cluster_id"]])
            press_occ = iso_utc(parse_dt(clusters[row["cluster_id"]].get("first_seen")))
        else:
            press_nid = "art:" + hashlib.sha256(row["url"].encode("utf-8")).hexdigest()[:16]
            press_occ = iso_utc(parse_dt(row["crawled_at"]))
            nodes_map[press_nid] = {
                "node_id": press_nid,
                "kind": "press_article",
                "subtype": "gdelt_article",
                "title": row["title"],
                "summary": row["description"],
                "url": row["url"],
                "source_label": row["outlet"],
                "source_reliability": "C",
                "valid_at": press_occ,
                "latest_at": press_occ,
                "article_count": 1,
                "topics": ["oss-vulnerabilities", "cyber-attacks"],
                "meta": {"domain": row["domain"], "cve_id": cve_id},
            }
        for pr in pr_list:
            p_nid = add_primary_node(pr)
            eid = _edge_id(p_nid, press_nid, "exact_cve")
            edges_map[eid] = {
                "edge_id": eid, "src_id": p_nid, "dst_id": press_nid,
                "relation": "exact_cve", "confidence": 100, "method": "exact_id",
                "rationale": f"Exact identifier match on {cve_id}",
                "valid_from": iso_utc(parse_dt(pr.get("published_at"))),
                "prov_activity": "graph_derive:tier1_cve",
            }
            primary_to_press.setdefault(p_nid, []).append({
                "node_id": press_nid, "occurred_at": press_occ,
                "relation": "exact_cve", "confidence": 100,
                "rationale": f"Exact identifier match on {cve_id}",
            })

    # ── Tier 2a: Local GPU topic-scoped semantic nomination ($0) ──
    candidate_pairs: list[dict] = []
    if primaries and clusters:
        p_texts = [f"{p['title']}. {(p.get('summary') or '')[:240]}" for p in primaries]
        cids = list(clusters.keys())
        c_texts = [clusters[cid]["title"] for cid in cids]
        try:
            p_vecs = embed_fn(p_texts)
            c_vecs = embed_fn(c_texts)
            c_vec_map = dict(zip(cids, c_vecs))
            for pr, pv in zip(primaries, p_vecs):
                cand_cids: set[str] = set()
                for t in pr.get("topics") or []:
                    cat = VIEW_TO_CAT.get(t)
                    if cat:
                        cand_cids |= clusters_by_cat.get(cat, set())
                scored = []
                for cid in cand_cids:
                    sim = cosine(pv, c_vec_map[cid])
                    if sim >= CANDIDATE_COS_MIN:
                        scored.append((sim, clusters[cid]))
                scored.sort(key=lambda x: -x[0])
                for sim, cl in scored[:3]:
                    candidate_pairs.append({"primary": pr, "cluster": cl, "sim": sim})
        except Exception as exc:
            log.warning("local embedding step skipped: %s", exc)

    # ── Tier 2b: Batched LLM verification (or strict cos >= 0.78 when --no-llm) ──
    llm_verifications = 0
    if candidate_pairs:
        if use_llm:
            verifier = verify_fn or verify_semantic_edges_llm
            verdicts = verifier(candidate_pairs)
            llm_verifications = len(candidate_pairs)
            for idx, pair in enumerate(candidate_pairs, 1):
                v = verdicts.get(idx)
                if not v:
                    continue
                pr, cl = pair["primary"], pair["cluster"]
                p_nid = add_primary_node(pr)
                c_nid = add_cluster_node(cl)
                eid = _edge_id(p_nid, c_nid, v["relation"])
                edges_map[eid] = {
                    "edge_id": eid, "src_id": p_nid, "dst_id": c_nid,
                    "relation": v["relation"], "confidence": v["confidence"],
                    "method": "embedding_llm_verified", "similarity": round(pair["sim"], 4),
                    "rationale": v["rationale"],
                    "valid_from": iso_utc(parse_dt(pr.get("published_at"))),
                    "prov_activity": "graph_derive:tier2_verified",
                }
                primary_to_press.setdefault(p_nid, []).append({
                    "node_id": c_nid, "occurred_at": iso_utc(parse_dt(cl.get("first_seen"))),
                    "relation": v["relation"], "confidence": v["confidence"],
                    "rationale": v["rationale"],
                })
        else:
            for pair in candidate_pairs:
                if pair["sim"] < NO_LLM_COS_MIN:
                    continue
                pr, cl = pair["primary"], pair["cluster"]
                p_nid = add_primary_node(pr)
                c_nid = add_cluster_node(cl)
                eid = _edge_id(p_nid, c_nid, "same_storyline")
                conf = min(92, int(round(pair["sim"] * 100)))
                edges_map[eid] = {
                    "edge_id": eid, "src_id": p_nid, "dst_id": c_nid,
                    "relation": "same_storyline", "confidence": conf,
                    "method": "embedding", "similarity": round(pair["sim"], 4),
                    "rationale": f"Topic-scoped semantic match (cos={pair['sim']:.2f})",
                    "valid_from": iso_utc(parse_dt(pr.get("published_at"))),
                    "prov_activity": "graph_derive:tier2_embedding",
                }
                primary_to_press.setdefault(p_nid, []).append({
                    "node_id": c_nid, "occurred_at": iso_utc(parse_dt(cl.get("first_seen"))),
                    "relation": "same_storyline", "confidence": conf,
                    "rationale": f"Topic-scoped semantic match (cos={pair['sim']:.2f})",
                })

    # ── Assemble Two-Track Storylines (Converged + High-Signal Uncovered Primary) ──
    storylines: list[dict] = []
    members: list[dict] = []
    used_primaries: set[str] = set()
    primary_by_nid = {p["node_id"]: p for p in primaries}

    # 1. Converged storylines (Primary + Press linked)
    for p_nid, press_links in primary_to_press.items():
        if p_nid in used_primaries:
            continue
        group_primaries = [p_nid] + [peer for peer in sorted(primary_peers.get(p_nid, set())) if peer not in used_primaries]
        for gp in group_primaries:
            used_primaries.add(gp)

        pr_objs = [primary_by_nid[gp] for gp in group_primaries if gp in primary_by_nid]
        lead_pr = pr_objs[0]
        sid = _storyline_id("conv:" + "|".join(sorted(group_primaries)))

        # Dedupe press links across peer primaries
        press_by_nid: dict[str, dict] = {}
        for gp in group_primaries:
            for pl in primary_to_press.get(gp, []):
                if pl["node_id"] not in press_by_nid or pl["confidence"] > press_by_nid[pl["node_id"]]["confidence"]:
                    press_by_nid[pl["node_id"]] = pl

        primary_dts = [parse_dt(p.get("published_at")) for p in pr_objs if parse_dt(p.get("published_at"))]
        press_first_dts = [parse_dt(nodes_map[pn]["valid_at"]) for pn in press_by_nid if parse_dt(nodes_map[pn].get("valid_at"))]
        press_latest_dts = [parse_dt(nodes_map[pn].get("latest_at")) for pn in press_by_nid if parse_dt(nodes_map[pn].get("latest_at"))]

        earliest_primary = min(primary_dts) if primary_dts else None
        earliest_press = min(press_first_dts) if press_first_dts else None
        latest_press = max(press_latest_dts) if press_latest_dts else earliest_press
        first_occ = min(d for d in (earliest_primary, earliest_press) if d is not None) if (earliest_primary or earliest_press) else None

        chips = []
        for p in pr_objs:
            if p.get("cve_id"):
                chips.append(p["cve_id"])
            if p.get("agency_or_vendor"):
                chips.append(p["agency_or_vendor"].split(";")[0].strip()[:40])
            chips.append(p["source_label"])
        chips = list(dict.fromkeys(chips))[:6]

        storylines.append({
            "storyline_id": sid,
            "title": lead_pr["title"],
            "topic_id": (lead_pr.get("topics") or [""])[0],
            "stage": "converged",
            "first_occurred_at": iso_utc(first_occ),
            "first_press_at": iso_utc(earliest_press),
            "latest_press_at": iso_utc(latest_press),
            "lead_lag_hours": _lead_lag_hours(earliest_primary, earliest_press),
            "primary_count": len(pr_objs),
            "press_cluster_count": len(press_by_nid),
            "press_article_count": sum(nodes_map[pn]["article_count"] for pn in press_by_nid),
            "entity_chips": chips,
            "summary": (lead_pr.get("summary") or "")[:280],
        })
        for p in pr_objs:
            members.append({
                "storyline_id": sid, "node_id": p["node_id"], "track": "primary",
                "occurred_at": iso_utc(parse_dt(p.get("published_at"))),
                "relation": "primary_record", "confidence": 100,
                "rationale": f"Authoritative {p['source_label']} record",
            })
        for pn, pl in press_by_nid.items():
            members.append({
                "storyline_id": sid, "node_id": pn, "track": "press",
                "occurred_at": pl["occurred_at"], "relation": pl["relation"],
                "confidence": pl["confidence"], "rationale": pl["rationale"],
            })

    # 2. High-signal Uncovered Primary Actions (0 matching press clusters yet)
    uncovered_added = 0
    per_source_cap = {"cisa_kev": 5, "federal_register": 6, "who_don": 3, "cdc_han": 3, "ghsa": 3}
    per_source_seen: dict[str, int] = {}
    for pr in primaries:
        if uncovered_added >= MAX_UNCOVERED_PRIMARY:
            break
        nid = pr["node_id"]
        if nid in used_primaries:
            continue
        src = pr["source"]
        if per_source_seen.get(src, 0) >= per_source_cap.get(src, 3):
            continue
        add_primary_node(pr)
        used_primaries.add(nid)
        per_source_seen[src] = per_source_seen.get(src, 0) + 1
        uncovered_added += 1

        sid = _storyline_id("uncov:" + nid)
        pub_iso = iso_utc(parse_dt(pr.get("published_at")))
        chips = [c for c in (
            pr.get("cve_id"),
            (pr.get("agency_or_vendor") or "").split(";")[0].strip()[:40] or None,
            pr["source_label"],
            pr.get("item_type"),
        ) if c]
        storylines.append({
            "storyline_id": sid,
            "title": pr["title"],
            "topic_id": (pr.get("topics") or [""])[0],
            "stage": "uncovered_primary",
            "first_occurred_at": pub_iso,
            "first_press_at": None,
            "latest_press_at": None,
            "lead_lag_hours": None,
            "primary_count": 1,
            "press_cluster_count": 0,
            "press_article_count": 0,
            "entity_chips": list(dict.fromkeys(chips))[:5],
            "summary": (pr.get("summary") or "")[:280],
        })
        members.append({
            "storyline_id": sid, "node_id": nid, "track": "primary",
            "occurred_at": pub_iso, "relation": "primary_record",
            "confidence": 100, "rationale": "Official primary record with 0 matched press clusters",
        })

    elapsed = time.monotonic() - t0
    gcon = gs.connect(data_dir)
    try:
        gs.create(gcon)
        # Missing inputs (e.g. absent public_feeds.db) must never overwrite a valid
        # existing graph with an empty build.
        if not nodes_map:
            existing_nodes = gcon.execute("SELECT count(*) FROM nodes").fetchone()[0]
            if existing_nodes > 0:
                log.warning(
                    "Skipping graph replace: 0 nodes derived (existing graph has %d nodes)",
                    existing_nodes,
                )
                return {
                    "nodes": existing_nodes,
                    "edges": 0,
                    "storylines": 0,
                    "converged": 0,
                    "uncovered_primary": 0,
                    "llm_verifications": llm_verifications,
                    "elapsed_s": round(elapsed, 2),
                    "skipped_empty": True,
                }
        gs.replace_graph(
            gcon,
            nodes=list(nodes_map.values()),
            edges=list(edges_map.values()),
            storylines=storylines,
            members=members,
            elapsed_s=elapsed,
            llm_verifications=llm_verifications,
            note=f"days={days} use_llm={use_llm}",
        )
    finally:
        gcon.close()

    return {
        "nodes": len(nodes_map),
        "edges": len(edges_map),
        "storylines": len(storylines),
        "converged": sum(1 for s in storylines if s["stage"] == "converged"),
        "uncovered_primary": sum(1 for s in storylines if s["stage"] == "uncovered_primary"),
        "llm_verifications": llm_verifications,
        "elapsed_s": round(elapsed, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    parser.add_argument("--no-llm", action="store_true", help="Skip batched LLM edge verification (cos >= 0.78 only)")
    parser.add_argument("--data-dir", type=Path, default=None, help="Output data directory for knowledge_graph.db")
    parser.add_argument("--source-data-dir", type=Path, default=None, help="Optional read-only source dir for public_feeds.db and gdelt.duckdb")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)
    data_dir = args.data_dir or Path(os.environ.get("GDELT_DATA_DIR") or (REPO / "data"))
    res = build_graph(data_dir, days=args.days, use_llm=not args.no_llm, source_data_dir=args.source_data_dir)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
